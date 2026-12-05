"""Accept signed Factory CI events and wake the existing Inbox delivery service."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import hmac
import json
from pathlib import Path
import re
import socket
import subprocess


REPOSITORY_ID = 1468972869
WORKFLOW = '.github/workflows/factory-ci.yml'
BRANCH = 'factory/upstream-maintenance'
MAINTENANCE = '.github/workflows/factory-upstream.yml'
PORT = 13015
ROUTE = '/factory-maintenance-ci'
MAX_BODY = 1024 * 1024
SECRET_PATH = Path.home() / '.config/factory/inbox-watch/webhook-secret'


def delivery_service(payload):
    run = payload['workflow_run']
    if not (
        payload['action'] == 'completed'
        and payload['repository']['id'] == REPOSITORY_ID
        and run['head_repository']['id'] == REPOSITORY_ID
        and run['status'] == 'completed'
        and re.fullmatch(r'[0-9a-f]{40}', run['head_sha']) is not None
    ):
        return None
    path = payload['workflow']['path']
    if (path == WORKFLOW and run['head_branch'] == BRANCH
            and run['conclusion'] == 'success'
            and run['event'] in {'push', 'pull_request', 'workflow_dispatch'}):
        return 'factory-maintenance-inbox.service'
    if path == MAINTENANCE and run['head_branch'] == 'main' and run['event'] in {'schedule', 'workflow_dispatch'}:
        return 'factory-upstream-repair.service'
    return None


class GitHubWebhook(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def finish_request(self, code):
        self.close_connection = True
        self.send_response_only(code)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()

    def do_POST(self):
        if self.path != ROUTE:
            self.finish_request(404)
            return
        supplied = self.headers.get('X-Hub-Signature-256', '')
        if not re.fullmatch(r'sha256=[0-9a-f]{64}', supplied):
            self.finish_request(401)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            self.finish_request(400)
            return
        if not 0 < length <= MAX_BODY or self.headers.get('Transfer-Encoding'):
            self.finish_request(413)
            return
        try:
            body = self.rfile.read(length)
        except (TimeoutError, socket.timeout):
            self.finish_request(408)
            return
        signed = hmac.new(self.server.secret, body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(supplied, f'sha256={signed}'):
            self.finish_request(401)
            return

        event = self.headers.get('X-GitHub-Event')
        if event == 'ping':
            print('Accepted a signed GitHub webhook ping.', flush=True)
            self.finish_request(204)
            return
        if event != 'workflow_run':
            self.finish_request(204)
            return
        try:
            service = delivery_service(json.loads(body))
        except (KeyError, ValueError, TypeError, AttributeError):
            self.finish_request(400)
            return
        if service is None:
            self.finish_request(204)
            return
        try:
            subprocess.run(['/usr/bin/systemctl', '--user', 'start', '--no-block',
                            service], check=True, timeout=4)
        except (OSError, subprocess.SubprocessError):
            self.finish_request(503)
            return
        print(f'Queued {service} for a signed GitHub workflow completion.', flush=True)
        self.finish_request(202)

    def do_GET(self):
        self.finish_request(404)

    def log_message(self, *args):
        # Keep request paths, headers, and payloads out of the service journal.
        pass


if __name__ == '__main__':
    secret = SECRET_PATH.read_bytes().strip()
    if not re.fullmatch(rb'[0-9a-f]{64}', secret):
        raise SystemExit('Configure a 32-byte GitHub webhook secret.')
    with ThreadingHTTPServer(('127.0.0.1', PORT), GitHubWebhook) as server:
        server.secret = secret
        server.serve_forever()
