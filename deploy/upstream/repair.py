"""Apply a proposed Omnigent overlay repair to a disposable maintenance checkout."""

import re
import subprocess


REPAIR_BRANCH = 'automation/omnigent-overlay-repair'
OVERLAYS = frozenset(f'integrations/omnigent/native/{name}' for name in ('upstream.patch', 'chat-ui.patch'))
MAX_PATCH = 8 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{40}')
BLOCKED_OVERLAY = 'Omnigent overlay preflight failed. Reapply the current overlay to the candidate.'


def git(root, *arguments, data=None):
    return subprocess.run(
        ['git', '-c', 'core.hooksPath=/dev/null', '-C', str(root), *arguments],
        input=data, capture_output=True, check=True, timeout=120,
    ).stdout


def changed_files(root, before, after):
    return set(git(root, 'diff', '--name-only', '-z', before, after).decode().split('\0')) - {''}


def metadata(base, current, candidate):
    if not all(SHA.fullmatch(value) for value in (base, current, candidate)) or current == candidate:
        raise ValueError('The repair must identify its base and two exact Omnigent revisions')
    return f'Factory-Overlay-Repair: {base} {current} {candidate}'


def proposal_revisions(root, branch_commit, scan_base):
    """Return the proposal's exact pin pair when it belongs to this scan base."""
    if not SHA.fullmatch(branch_commit):
        raise ValueError('The repair commit is invalid')
    header = git(root, 'cat-file', '-p', branch_commit).decode().split('\n\n', 1)[0]
    parents = [line[7:] for line in header.splitlines() if line.startswith('parent ')]
    message = git(root, 'show', '-s', '--format=%B', branch_commit).decode()
    trailers = re.findall(r'^Factory-Overlay-Repair: ([0-9a-f]{40}) ([0-9a-f]{40}) ([0-9a-f]{40})$',
                          message, re.MULTILINE)
    if parents != [scan_base] or len(trailers) != 1 or trailers[0][0] != scan_base:
        return None
    _, current, candidate = trailers[0]
    metadata(scan_base, current, candidate)
    return current, candidate


def proposal(root, branch_commit, scan_base, result):
    """Validate one repair commit against the exact source snapshot and upstream pin pair."""
    if proposal_revisions(root, branch_commit, scan_base) != (result['current'], result['candidate']):
        return None
    files = changed_files(root, scan_base, branch_commit)
    modes = git(root, 'diff', '--summary', scan_base, branch_commit)
    if not files or files - OVERLAYS or modes.strip():
        raise ValueError('A repair may only update the two existing Omnigent overlay files')
    patches = {path: git(root, 'show', f'{branch_commit}:{path}') for path in sorted(files)}
    if any(not 0 < len(data) <= MAX_PATCH for data in patches.values()):
        raise ValueError('The repair overlay is empty or too large')
    for path, data in patches.items():
        original = git(root, 'show', f'{scan_base}:{path}')
        if (overlay_paths(root, data) != overlay_paths(root, original)
                or git(root, 'apply', '--summary', '-', data=data) != git(root, 'apply', '--summary', '-', data=original)):
            raise ValueError('The repair changes the files or modes used by Factory customizations')
    return patches


def overlay_paths(root, patch):
    return {
        row.split(b'\t', 2)[-1] for row in git(root, 'apply', '--numstat', '-z', '-', data=patch).split(b'\0')
        if row
    }


def apply_proposal(root, branch_commit, scan_base, entry, result, apply_pins):
    """Keep the original overlay when a proposal cannot be applied and preflighted."""
    if not branch_commit:
        return False
    originals = {}
    try:
        patches = proposal(root, branch_commit, scan_base, result)
        if patches is None:
            return False
        originals = {path: (root / path).read_bytes() for path in patches}
        for path, data in patches.items():
            (root / path).write_bytes(data)
        apply_pins(root, entry, result, None)
    except (OSError, ValueError, subprocess.SubprocessError):
        for path, data in originals.items():
            (root / path).write_bytes(data)
        return False
    return True
