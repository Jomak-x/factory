"""Run the Omnigent overlay repair only when a verified weekly scan needs it."""

from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from urllib.request import ProxyHandler, Request, build_opener

from deploy.release.main_release import GitHub, private, read_config, require
from factory.live import GitHubUser
from .publish import report_data
from .repair import BLOCKED_OVERLAY, MAX_PATCH, OVERLAYS, REPAIR_BRANCH, git, metadata, proposal
from .stage import WORKFLOW, latest_report, save_receipts
from .upkeep import inventory


HOME = Path.home()
CONFIG = HOME / '.config/factory'
ROOT = HOME / '.local/share/factory-upstream-repair'
WORK = ROOT / 'work'
RECEIPT = ROOT / 'receipt.json'
TASK_NAME = 'Factory weekly upgrade repairs'
UPSTREAM = 'https://github.com/omnigent-ai/omnigent.git'
OMNIGENT = 'http://127.0.0.1:13012'
GITHUB_REF = f'refs/heads/{REPAIR_BRANCH}'
REPAIR_WINDOW = timedelta(hours=24)


def omnigent_api():
    owner = json.loads(private(CONFIG / 'canonical/owner.json', directory=False).read_text())
    http = build_opener(ProxyHandler({}))
    token = None

    def request(path, method='GET', payload=None):
        headers = {'Content-Type': 'application/json'}
        if token:
            headers['Authorization'] = f'Bearer {token}'
        data = json.dumps(payload).encode() if payload is not None else None
        with http.open(Request(f'{OMNIGENT}{path}', data=data, headers=headers, method=method), timeout=30) as response:
            return json.load(response)

    token = request('/auth/login', 'POST', {key: owner[key] for key in ('username', 'password')})['token']
    return request


def forge_git(forge, directory, *arguments, publish=False, token=None):
    env = forge.git_env('publish' if publish else 'checkout', token=token)
    return subprocess.run(
        ['git', '-c', 'core.hooksPath=/dev/null', '-C', str(directory), *arguments],
        env=env, capture_output=True, check=True, timeout=120,
    ).stdout.decode().strip()


def fresh_checkout(forge, scratch, base):
    git(scratch, 'init', '--quiet', '--template=')
    forge_git(forge, scratch, 'fetch', '--no-tags', '--depth=1', f'https://github.com/{forge.repository}.git', base)
    git(scratch, 'checkout', '--quiet', '--detach', base)


def prepare(forge, receipt):
    scratch = ROOT / 'preparing'
    if scratch.exists():
        shutil.rmtree(scratch)
    (scratch / 'factory').mkdir(parents=True)
    fresh_checkout(forge, scratch / 'factory', receipt['base'])
    upstream = scratch / 'upstream.git'
    upstream.mkdir()
    git(upstream, 'init', '--quiet', '--bare', '--template=')
    for revision in (receipt['current'], receipt['candidate']):
        git(upstream, 'fetch', '--quiet', '--depth=1', '--no-tags', UPSTREAM, revision)
    (scratch / 'repair-request.json').write_text(json.dumps({
        key: receipt[key] for key in ('key', 'base', 'current', 'candidate')
    }, indent=2) + '\n')
    if WORK.exists():
        shutil.rmtree(WORK)
    scratch.rename(WORK)


def read_output(path, max_size):
    """Take a bounded regular-file snapshot from the agent's workspace."""
    require(path.resolve() == path, 'Repair output used a symlink')
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as source:
        require(stat.S_ISREG(os.fstat(source.fileno()).st_mode), 'Repair output must be a regular file')
        content = source.read(max_size + 1)
    require(0 < len(content) <= max_size, 'Repair output was empty or exceeded its size limit')
    return content


def stage_proposal(forge, receipt):
    from tempfile import TemporaryDirectory

    marker = metadata(receipt['base'], receipt['current'], receipt['candidate'])
    with TemporaryDirectory(dir=ROOT, prefix='verified-input-') as folder:
        scratch = Path(folder)
        fresh_checkout(forge, scratch, receipt['base'])
        for path in OVERLAYS:
            (scratch / path).write_bytes(read_output(WORK / 'factory' / path, MAX_PATCH))
        git(scratch, 'add', '--', *sorted(OVERLAYS))
        git(scratch, '-c', 'user.name=Factory Omnigent Repair', '-c', 'user.email=factory-ci@users.noreply.github.com',
            'commit', '-m', 'Propose an Omnigent overlay repair', '-m', marker)
        head = git(scratch, 'rev-parse', 'HEAD').decode().strip()
        require(proposal(scratch, head, receipt['base'], receipt), 'Repair metadata or files did not match the request')
        publish = forge.token('publish')
        git_url = f'https://github.com/{forge.repository}.git'
        previous = forge_git(forge, scratch, 'ls-remote', '--heads', git_url, GITHUB_REF).split()
        expected = previous[0] if previous else ''
        if expected:
            forge_git(forge, scratch, 'fetch', '--no-tags', '--depth=1', git_url, GITHUB_REF)
            old = git(scratch, 'show', '-s', '--format=%B', expected).decode()
            require(re.search(r'^Factory-Overlay-Repair: (?:[0-9a-f]{40} ){2}[0-9a-f]{40}$', old, re.MULTILINE),
                    'The repair input branch contains outside changes')
            if old.splitlines()[-1] == marker and not git(scratch, 'diff', expected, head):
                return
        forge_git(forge, scratch, 'push', f'--force-with-lease={GITHUB_REF}:{expected}',
                  git_url, f'{head}:{GITHUB_REF}', publish=True, token=publish)


def rerun_weekly(forge):
    # A dispatch is independent from model execution and does not approve a PR.
    token = forge.token('publish')
    env = {**os.environ, 'GH_TOKEN': token, 'GH_PROMPT_DISABLED': '1'}
    subprocess.run([str(forge.gh_binary), 'workflow', 'run', WORKFLOW, '--repo', forge.repository,
                    '--ref', 'main', '--field', 'report_only=false'],
                   env=env, check=True, timeout=45, stdout=subprocess.DEVNULL)


def run():
    ROOT.mkdir(mode=0o700, exist_ok=True)
    config = read_config(CONFIG / 'main-release.json')
    github = GitHub(config)
    binding = json.loads(private(CONFIG / 'canonical/live-template.json', directory=False).read_text())['live']
    require(binding['repository'] == github.repo and binding['github_user']['repository_id'] == github.repo_id,
            'The repair publisher and release reader must use the same repository')
    forge = GitHubUser(github.repo, binding)
    receipt = json.loads(RECEIPT.read_text()) if RECEIPT.exists() else {}
    scan = latest_report(github, {receipt['key']} if receipt else set())
    current_main = github.main()
    now = datetime.now(timezone.utc)

    pending = receipt.get('state') in {'waiting', 'staged'} and current_main == receipt['base']
    if pending and now - datetime.fromisoformat(receipt['created_at']) < REPAIR_WINDOW:
        if receipt['state'] == 'waiting':
            ready = WORK / 'repair-ready.txt'
            if not ready.exists() or read_output(ready, 100).decode().strip() != receipt['key']:
                return 'waiting for Omnigent'
            stage_proposal(forge, receipt)
            receipt['state'] = 'staged'
            save_receipts(RECEIPT, receipt)
        rerun_weekly(forge)
        receipt['state'] = 'submitted'
        save_receipts(RECEIPT, receipt)
        return 'queued the full GitHub verification'

    if scan is None:
        return 'no new weekly scan'
    key, report = scan
    entries = {entry['id']: entry for entry in inventory(Path(__file__).resolve().parents[2])['components']}
    result = report_data(report, entries)['omnigent-host']
    if (report['base'] != current_main or result['status'] != 'blocked' or result.get('detail') != BLOCKED_OVERLAY):
        return 'no current Omnigent overlay conflict'
    # Keep pre-enrollment reports and reruns of old weeks from launching model work.
    enrollment = json.loads(private(CONFIG / 'upstream-repair.json', directory=False).read_text())
    identity = github.api(f"/actions/runs/{key.split('-')[0]}")
    started = datetime.fromisoformat(identity['created_at']).astimezone(timezone.utc)
    if started <= datetime.fromisoformat(enrollment['enabled_since']):
        return 'waiting for the first weekly scan after enrollment'
    if (receipt and receipt['base'] == current_main and receipt['candidate'] == result['candidate']
            and (identity['event'] != 'schedule' or started <= datetime.fromisoformat(receipt['created_at']))):
        return 'already attempted this exact overlay upgrade this week'
    receipt = {'key': key, 'base': current_main, 'current': result['current'],
               'candidate': result['candidate'], 'state': 'waiting', 'created_at': now.isoformat()}
    metadata(current_main, receipt['current'], receipt['candidate'])
    task_id = enrollment['task_id']
    require(re.fullmatch(r'[0-9a-f]{32}', task_id), 'The native repair automation ID is invalid')
    api = omnigent_api()
    task_path = f'/v1/scheduled-tasks/{task_id}'
    task = api(task_path)
    require(task['name'] == TASK_NAME and task['state'] == 'paused' and task['workspace'] == str(WORK),
            'Repair task must be the isolated, event-driven Automation')
    prepare(forge, receipt)
    save_receipts(RECEIPT, receipt)
    api(f'{task_path}/run', 'POST')
    return 'started Omnigent on the blocked overlay upgrade'


if __name__ == '__main__':
    print(f'Factory Omnigent repair: {run()}')
