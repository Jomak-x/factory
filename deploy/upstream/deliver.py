"""Deliver one verified weekly update using Factory's existing GitHub login."""

from datetime import datetime
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from deploy.release.main_release import GitHub, private, read_config, require
from factory.live import GitHubUser
from . import repair_dispatch
from .repair import git
from .stage import WORKFLOW, latest_report, load_artifact, save_receipts


RELEASE = Path(__file__).resolve().parents[2]
REPAIR_DEADLINE_SECONDS = 45 * 60


def publish_verified(github, forge, key):
    run_id, _, attempt = key.partition('-')
    require(run_id.isdecimal() and attempt.isdecimal(), 'Expected a verified maintenance attempt')
    run = github.api(f'/actions/runs/{run_id}')
    require(run['path'] == f'.github/workflows/{WORKFLOW}' and run['head_branch'] == 'main'
            and run['run_attempt'] == int(attempt) and run['status'] == 'completed'
            and run['repository']['id'] == github.repo_id and run['head_repository']['id'] == github.repo_id,
            'The completed maintenance run no longer matches the verified attempt')

    with TemporaryDirectory(prefix='factory-upstream-publication-') as folder:
        scratch = Path(folder)
        patch = scratch / 'updates.patch'
        report = load_artifact(github, run, patch)
        if not report or not report['deliver'] or not patch.stat().st_size:
            return False
        report_path = scratch / 'report.json'
        report_path.write_text(json.dumps(report))
        checkout = scratch / 'factory'
        checkout.mkdir()
        repair_dispatch.fresh_checkout(forge, checkout, report['base'])
        git(checkout, 'remote', 'add', 'origin', f'https://github.com/{github.repo}.git')
        env = {
            'PATH': f'{forge.gh_binary.parent}:{os.defpath}', 'HOME': str(Path.home()),
            'PYTHONPATH': str(RELEASE), 'GH_TOKEN': forge.token('publish'), 'GH_PROMPT_DISABLED': '1',
            'GITHUB_REPOSITORY': github.repo, 'GITHUB_RUN_ID': run_id, 'GITHUB_SHA': report['base'],
        }
        subprocess.run([sys.executable, '-PB', '-m', 'deploy.upstream.publish', 'pr', str(report_path), str(patch)],
                       cwd=checkout, env=env, check=True, timeout=360)
        return True


def wait_for_repair():
    deadline = time.monotonic() + REPAIR_DEADLINE_SECONDS
    handoff = repair_dispatch.WORK / 'repair-ready.txt'
    receipt_path = repair_dispatch.RECEIPT
    receipt = json.loads(receipt_path.read_text())
    requested = int(datetime.fromisoformat(receipt['created_at']).timestamp())
    config = private(repair_dispatch.CONFIG / 'upstream-repair.json', directory=False)
    task_id = json.loads(config.read_text())['task_id']
    request = repair_dispatch.omnigent_api()
    while not handoff.is_file() and time.monotonic() < deadline:
        try:
            task = request(f'/v1/scheduled-tasks/{task_id}')
        except OSError:
            time.sleep(15)
            continue
        terminal = task['last_run_status'] in {'succeeded', 'failed', 'cancelled', 'canceled', 'skipped'}
        if terminal and (task['last_run_at'] or 0) >= requested:
            break
        time.sleep(15)
    if handoff.is_file():
        return True
    receipt['state'] = 'finished_without_repair'
    save_receipts(receipt_path, receipt)
    return False


def run():
    config_dir = repair_dispatch.CONFIG
    config = read_config(config_dir / 'main-release.json')
    github = GitHub(config)
    binding = json.loads(private(config_dir / 'canonical/live-template.json', directory=False).read_text())['live']
    require(binding['repository'] == github.repo and binding['github_user']['repository_id'] == github.repo_id,
            'The maintenance publisher and release reader must use the same repository')
    forge = GitHubUser(github.repo, binding)
    scan = latest_report(github, set())
    if scan is None:
        return 'no verified maintenance report'
    key, _ = scan
    outcome = repair_dispatch.run()
    if outcome in {'started Omnigent on the blocked overlay upgrade', 'waiting for Omnigent'} and wait_for_repair():
        outcome = repair_dispatch.run()
    if outcome == 'queued the full GitHub verification':
        return outcome
    if publish_verified(github, forge, key):
        return 'published the verified weekly upgrade PR'
    if repair_dispatch.RECEIPT.is_file():
        receipt = json.loads(repair_dispatch.RECEIPT.read_text())
        if receipt['key'] != key and receipt['base'] == github.main() and receipt['state'] == 'submitted':
            if publish_verified(github, forge, receipt['key']):
                return 'published the verified upgrades after repair verification failed'
    return 'no changes passed the weekly verification'


if __name__ == '__main__':
    print(f'Factory weekly maintenance: {run()}')
