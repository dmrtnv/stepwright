"""Runner tests: a fake `sbx` keeps each sandbox in a fixture directory (its home and its own clone of the runner's
clean clone) and runs `exec` on the host; fake `claude`, `pnpm` and `curl` on PATH; real git with a bare origin standing
in for GitHub; a fake GitHub API.

Run: python3 -m unittest discover tests
"""
import base64
import contextlib
import http.client
import io
import json
import lzma
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import adapter  # noqa: E402
import backend  # noqa: E402
import core  # noqa: E402
from test_sbx_host import STALE_DAEMON  # noqa: E402

SPAWN = core.spawn_feature_run  # the real one: RunnerCase patches core's
NOTIFY = core.notify  # the real one too
GITHUB_API = core.github_api  # the real ones too
GITHUB_RAW = core.github_raw
CI_UNITS = core.ci_units  # the real one: RunnerCase stubs it to {}

RESTART_THE_UNIT = ('docker-sbx was upgraded and the daemon is older than the client. When no VM runs: '
                    'systemctl --user restart sbx.service')

FAKE_SBX = r'''#!/usr/bin/python3
"""Fake sbx: each sandbox is <root>/<name>/{home,workspace}; exec runs on the host with HOME=<home>, in its own
session, marked FAKE_SBX_NAME=<name> so stop can end whatever it left (as a VM stop would)."""
import fcntl, json, os, pathlib, shlex, shutil, signal, subprocess, sys, time

root = pathlib.Path(os.environ['FAKE_SBX_ROOT'])
root.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]

with open(root / 'calls.jsonl', 'a') as handle:
    handle.write(json.dumps(args) + '\n')

lock = open(root / 'meta.lock', 'a+')
GITHUB_URL = 'https://github.invalid/acme/shop.git'


def load():
    path = root / 'meta.json'
    return json.loads(path.read_text()) if path.exists() else {}


def save(meta):
    (root / 'meta.json').write_text(json.dumps(meta))


def git(*arguments):
    subprocess.run(['git', *arguments], check=True, capture_output=True)


def add_remote(name, info):
    """The remote as sbx 0.54 writes it: no real URL, only the remote's own uploadpack command reaches the clone."""
    remote, source = f'sandbox-{name}', info.get('source')

    if not source:
        return
    serve = ' '.join(shlex.quote(part) for part in ('env', f'FAKE_SBX_ROOT={root}', os.path.abspath(sys.argv[0]),
                                                     'upload-pack', name))
    subprocess.run(['git', '-C', source, 'remote', 'remove', remote], capture_output=True)
    git('-C', source, 'remote', 'add', remote, f'/sandbox/{name}')
    git('-C', source, 'config', '--add', f'remote.{remote}.fetch', f'+refs/heads/*:refs/sandboxes/{name}/*')
    git('-C', source, 'config', f'remote.{remote}.uploadpack', serve)


def kill(name):
    marker = f'FAKE_SBX_NAME={name}'.encode()

    for _ in range(3):
        found = False

        for entry in os.listdir('/proc'):
            if not entry.isdigit() or int(entry) == os.getpid():
                continue

            try:
                environ = pathlib.Path(f'/proc/{entry}/environ').read_bytes().split(b'\0')
            except OSError:
                continue

            if marker in environ:
                found = True

                try:
                    os.kill(int(entry), signal.SIGKILL)
                except OSError:
                    pass

        if not found:
            return

        time.sleep(0.2)


def stop(meta, name):
    info = meta[name]
    kill(name)

    if info.get('source'):
        subprocess.run(['git', '-C', info['source'], 'remote', 'remove', f'sandbox-{name}'], capture_output=True)
    info['status'] = 'stopped'


def fail(message, code=1):
    print(message, file=sys.stderr)
    sys.exit(code)


if 'SBX_NO_TELEMETRY' in os.environ:  # sbx 0.57.0 retired it: a client that sees it does nothing else
    fail('error: SBX_NO_TELEMETRY is no longer supported; save telemetry.disabled=true before continuing\n'
         '  try: sbx settings set telemetry.disabled true && sbx daemon restart')

if os.environ.get('FAKE_SBX_FAIL'):
    fail(os.environ['FAKE_SBX_FAIL'])

command = args[0]

if command == 'create':
    name = args[args.index('--name') + 1]

    source = None if args[-1] == 'claude' else args[-1]  # no source: a mountless VM with an empty workspace
    image = args[args.index('-t') + 1] if '-t' in args else None

    if os.environ.get('FAKE_SBX_CREATE_FAIL'):
        fail(f"✓ Git repository detected: {source}\nerror: create failed: no kvm\nSee 'sbx diagnose'.")

    if image and image not in json.loads((root / 'templates.json').read_text()):
        fail(f"✓ Git repository detected: {source}\nerror: image \"{image}\" is not cached locally and "
             'pull_policy=never; pre-pull the image or use pull_policy=missing')

    home, workspace = root / name / 'home', root / name / 'workspace'
    home.mkdir(parents=True)

    if source:
        git('clone', '--quiet', source, str(workspace))

        for key, value in (('user.email', 'agent@t'), ('user.name', 'agent'), ('commit.gpgsign', 'false')):
            git('-C', str(workspace), 'config', key, value)

        # A real --clone copies the source's config, so origin is the source's GitHub URL, unreachable from the VM.
        git('-C', str(workspace), 'remote', 'set-url', 'origin', GITHUB_URL)
    else:
        workspace.mkdir(parents=True)

    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load()
        size = args[args.index('-m') + 1] if '-m' in args else '8g'
        memory_mib = int(size[:-1]) * (1024 if size.endswith('g') else 1)
        meta[name] = {'status': 'running', 'source': source, 'rules': [], 'clone': '--clone' in args, 'image': image,
                      'memory_mib': memory_mib}

        if source:
            add_remote(name, meta[name])

        save(meta)

    print(f'Created sandbox {name}')
elif command == 'ls':
    meta = load()
    print(json.dumps([{'name': name, 'status': info['status'], 'workspaces': [info.get('source')],
                       'memory_mib': info.get('memory_mib', 8192)} for name, info in meta.items()]))
elif command == 'exec':
    rest, env, workdir, interactive, terminal = args[1:], {}, None, False, False

    while rest[0].startswith('-'):
        flag = rest.pop(0)

        if flag == '-e':
            key, _, value = rest.pop(0).partition('=')
            env[key] = value
        elif flag == '-w':
            workdir = rest.pop(0)
        elif flag == '-i':
            interactive = True
        elif flag in ('-it', '-ti', '-t'):
            interactive = terminal = True

    name = rest.pop(0)
    assert rest.pop(0) == '--'

    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load()

        if name not in meta:
            fail(f'sandbox {name} not found')

        if meta[name]['status'] != 'running':
            meta[name]['status'] = 'running'
            add_remote(name, meta[name])
            # Every start rewrites origin to the source's URL, as a real one does.
            if meta[name].get('source'):
                git('-C', str(root / name / 'workspace'), 'remote', 'set-url', 'origin', GITHUB_URL)
            save(meta)
            print(f'Sandbox {name} started successfully', file=sys.stderr)

    if rest == ['cat', '/proc/net/dev']:
        # The VM's eth0 counters: 540 MB received and 3 MB sent between one read and the next.
        if os.environ.get('FAKE_SBX_TRAFFIC_FAIL'):
            fail('cat: /proc/net/dev: Input/output error')

        reads = root / name / 'traffic-reads'
        count = int(reads.read_text()) if reads.exists() else 0
        reads.write_text(str(count + 1))
        print('Inter-|   Receive                                                |  Transmit\n'
              ' face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls '
              'carrier compressed\n'
              '    lo:    1000      10    0    0    0     0          0         0     1000      10    0    0    0     0'
              '       0          0\n'
              f'  eth0: {2_000_000 + count * 540_000_000} 742 0 0 0 0 0 0 {1_000_000 + count * 3_000_000} 568 0 0 0 0 0 0')
        sys.exit(0)

    if rest[0] == 'pkill':
        # Only this sandbox's processes: a real pkill in a VM never reaches the host.
        signal_name = rest[1].lstrip('-')
        marker = f'FAKE_SBX_NAME={name}'.encode()
        hit = 0

        for entry in os.listdir('/proc'):
            if not entry.isdigit() or int(entry) == os.getpid():
                continue

            try:
                environ = pathlib.Path(f'/proc/{entry}/environ').read_bytes().split(b'\0')
                argv = pathlib.Path(f'/proc/{entry}/cmdline').read_bytes().split(b'\0')
            except OSError:
                continue

            if marker in environ and any(part.endswith(b'/claude') or part == b'claude' for part in argv[:2]):
                os.kill(int(entry), getattr(signal, f'SIG{signal_name}'))
                hit += 1

        sys.exit(0 if hit else 1)

    child_env = dict(os.environ, HOME=str(root / name / 'home'), FAKE_SBX_NAME=name, **env,
                     **({'FAKE_SBX_TERMINAL': '1'} if terminal else {}))
    process = subprocess.Popen(rest, cwd=workdir or str(root / name / 'workspace'), env=child_env,
                               stdin=None if interactive else subprocess.DEVNULL, start_new_session=True)
    sys.exit(process.wait())
elif command == 'stop':
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load()

        if args[1] in meta:
            stop(meta, args[1])
            save(meta)
elif command == 'rm':
    name = [arg for arg in args[1:] if not arg.startswith('-')][0]

    if os.environ.get('FAKE_SBX_RM_FAIL'):
        fail(f'error: remove {name}: device or resource busy')

    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load()

        if name in meta:
            stop(meta, name)
            del meta[name]
            save(meta)
            shutil.rmtree(root / name, ignore_errors=True)
elif command == 'cp':
    rest = [arg for arg in args[1:] if arg != '-L']
    follow = '-L' in args
    source, target = rest
    meta = load()

    def resolve(spec):
        if ':' in spec and not spec.startswith('/'):
            name, _, path = spec.partition(':')

            if name not in meta:
                fail(f'sandbox {name} not found')

            if not path.startswith('/'):
                fail('sandbox paths must be absolute')

            return path, True

        return spec, False

    source_path, source_vm = resolve(source)
    target_path, _ = resolve(target)

    if os.environ.get('FAKE_SBX_CP_FAIL') and os.environ['FAKE_SBX_CP_FAIL'] in source_path:
        fail(f'error: copy {source_path}: connection reset by peer')

    if not os.path.lexists(source_path.rstrip('/')):
        fail(f'error: path "{source_path}" not found in {"container" if source_vm else "host"}')

    source_path = source_path.rstrip('/')
    destination = pathlib.Path(target_path.rstrip('/'))

    if target_path.endswith('/') or destination.is_dir():
        destination = destination / pathlib.Path(source_path).name

    destination.parent.mkdir(parents=True, exist_ok=True)
    item = pathlib.Path(source_path)

    if item.is_symlink() and not follow:
        os.symlink(os.readlink(item), destination)
    elif item.is_fifo():
        os.mkfifo(destination)
    elif item.is_dir():
        shutil.copytree(item, destination, symlinks=not follow)
    else:
        shutil.copy2(item, destination)
elif command == 'policy':
    verb = args[1]

    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        meta = load()

        if verb == 'ls':
            print(json.dumps({'rules': [{'decision': 'allow',
                                         'resources': ['api.anthropic.com:443', '*.claude.ai', 'statsig.example.org']}]}))
        elif verb in ('allow', 'deny'):
            if verb == 'allow' and os.environ.get('FAKE_POLICY_ALLOW_FAIL'):
                fail('error: allow failed')

            resources = [resource for resource in args[-1].split(',') if resource]

            if not resources:
                fail('ERROR: RESOURCES must contain at least one non-empty value')

            name = args[args.index('--sandbox') + 1]
            meta[name]['rules'] += [[verb, resource] for resource in resources]
            save(meta)
        elif verb == 'rm':
            if os.environ.get('FAKE_POLICY_RM_FAIL'):
                fail('error: rm failed')

            name = args[args.index('--sandbox') + 1]
            host = args[args.index('--resource') + 1]
            meta[name]['rules'] = [rule for rule in meta[name]['rules'] if rule != ['allow', host]]
            save(meta)
elif command == 'template':
    path = root / 'templates.json'
    listed = json.loads(path.read_text())

    if args[1] == 'ls' and '--json' in args:
        print(json.dumps([{'id': '549730947ed8', 'repository': 'docker.io/docker/sandbox-templates',
                           'tag': 'claude-code-docker', 'size': 900_000_000}] +
                         [{'id': f'{index:012x}', 'repository': tag.rpartition(':')[0],
                           'tag': tag.rpartition(':')[2], 'size': 1_100_000_000}
                          for index, tag in enumerate(listed)]))
    elif args[1] == 'ls':
        print('REPOSITORY TAG\n' + '\n'.join(tag.replace(':', ' ', 1) for tag in listed))
    elif args[1] == 'rm':
        if args[-1] not in listed:
            fail(f'Error: delete template: image not found: request failed: 404 Not Found: no image "{args[-1]}"')

        path.write_text(json.dumps([tag for tag in listed if tag != args[-1]]))
elif command == 'inspect':
    name = args[-1]
    meta = load()

    if os.environ.get('FAKE_SBX_INSPECT_FAIL') == name or name not in meta:
        fail(f'sandbox {name} not found')

    print(json.dumps({'name': name, 'state': meta[name]['status'], 'image': meta[name].get('image')}))
elif command == 'upload-pack':
    os.execvp('git', ['git', 'upload-pack', str(root / args[1] / 'workspace')])
else:
    fail(f'fake sbx: unknown command {command}')
'''

FAKE_CLAUDE = r'''#!/usr/bin/python3
import json, os, pathlib, subprocess, sys, time

arguments = sys.argv[1:]

if arguments == ['--version']:
    print('2.1.285 (Claude Code)')
    sys.exit(0)

if arguments[:2] == ['auth', 'status']:
    auth = pathlib.Path(os.environ['FAKE_CLAUDE_SCRIPT']).with_name('claude-auth.json')
    answer = json.loads(auth.read_text()) if auth.exists() else {'stdout': json.dumps(
        {'loggedIn': True, 'authMethod': 'claude.ai', 'apiProvider': 'firstParty', 'loginExpiresAt': None}), 'exit': 0}
    print(answer['stdout'])
    sys.exit(answer['exit'])


def value(flag):
    return arguments[arguments.index(flag) + 1] if flag in arguments else None


beside = pathlib.Path(os.environ['FAKE_CLAUDE_SCRIPT']).parent

if not arguments:
    # The interactive session (`sbx exec -it <vm> -- claude`): it records where it ran and whether it had the terminal.
    with (beside / 'claude-sessions.jsonl').open('a') as handle:
        handle.write(json.dumps({'vm': os.environ.get('FAKE_SBX_NAME'),
                                 'terminal': os.environ.get('FAKE_SBX_TERMINAL') == '1'}) + '\n')
    sys.exit(0)

if value('-p') == 'Reply with OK only.' and os.environ.get('FAKE_SBX_NAME'):
    # The login probe in a VM: claude-probe.json scripts its answers in turn (ok, login, error); ok once they run out.
    script, seen = beside / 'claude-probe.json', beside / 'claude-probes.jsonl'
    answers = json.loads(script.read_text()) if script.exists() else []
    index = len(seen.read_text().splitlines()) if seen.exists() else 0
    answer = answers[index] if index < len(answers) else 'ok'

    with seen.open('a') as handle:
        handle.write(json.dumps({'vm': os.environ['FAKE_SBX_NAME'], 'argv': arguments, 'answer': answer}) + '\n')

    if answer == 'login':
        print(json.dumps({'type': 'assistant', 'error': 'authentication_failed', 'message': {'content': [
            {'type': 'text', 'text': 'Failed to authenticate.'}]}}), flush=True)
        print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,
                          'result': 'Failed to authenticate.'}), flush=True)
        sys.exit(1)

    if answer == 'error':
        print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True,
                          'result': 'API Error: 529 Overloaded'}), flush=True)
        sys.exit(1)

    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'OK'}), flush=True)
    sys.exit(0)


name, session = value('--name'), value('--session-id') or value('--resume')
calls = pathlib.Path(os.environ['FAKE_CLAUDE_CALLS'])
previous = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []
keys = ('ANTHROPIC_DEFAULT_OPUS_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL', 'CLAUDE_CODE_SUBAGENT_MODEL_FORCE',
        'HEAVY_MIN_FREE_GB', 'GIT_EDITOR', 'GIT_TERMINAL_PROMPT', 'CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS', 'HOME',
        'FAKE_SBX_NAME', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS')

with calls.open('a') as handle:
    handle.write(json.dumps({'name': name, 'argv': arguments, 'prompt': value('-p'), 'cwd': os.getcwd(),
                             'resume': '--resume' in arguments, 'session': session,
                             'env': {key: os.environ.get(key) for key in keys}}) + '\n')

behaviors = json.loads(pathlib.Path(os.environ['FAKE_CLAUDE_SCRIPT']).read_text()).get(name, [])
index = sum(1 for call in previous if call['name'] == name)
behavior = behaviors[index] if index < len(behaviors) else {}
transcript = pathlib.Path(os.environ['HOME'], '.claude/projects/project', f'{session}.jsonl')
transcript.parent.mkdir(parents=True, exist_ok=True)

with transcript.open('a') as handle:
    handle.write('{"type":"custom-title"}\n' + ('' if behavior.get('header_only') else '{"type":"user"}\n'))

print('{"type":"system","subtype":"hook_started"}', flush=True)
print(json.dumps({'type': 'system', 'subtype': 'init', 'permissionMode': behavior.get('mode', 'auto'),
                  'model': behavior.get('model', value('--model'))}), flush=True)
print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'unifiedWindows': {
    'five_hour': {'utilization': 0.1, 'resetsAt': int(time.time()) + 3600},
    'seven_day': {'utilization': behavior.get('weekly', 0.2), 'resetsAt': int(time.time()) + 86400}}}}), flush=True)

for command in behavior.get('run', []):
    if subprocess.run(command, shell=True).returncode != 0:
        print(f'fake claude: command failed: {command}', flush=True)
        sys.exit(3)

time.sleep(behavior.get('sleep', 0))

if behavior.get('no_result'):
    sys.exit(1)

if behavior.get('budget'):
    print(json.dumps({'type': 'result', 'subtype': 'error_max_budget_usd', 'is_error': True, 'result': None,
                      'total_cost_usd': 61.5}), flush=True)
    sys.exit(1)

if 'rate_limit_in' in behavior:
    print(json.dumps({'type': 'rate_limit_event', 'rate_limit_info': {
        'status': 'rejected', 'resetsAt': int(time.time()) + behavior['rate_limit_in'], 'rateLimitType': 'seven_day'}}),
        flush=True)

if 'login' in behavior:
    print(json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'content': [
        {'type': 'text', 'text': behavior['login']}]}, 'error': 'authentication_failed', 'parent_tool_use_id': None}),
        flush=True)
    print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': True, 'result': behavior['login'],
                      'api_error_status': None}), flush=True)
    sys.exit(1)

if 'error' in behavior:
    print(json.dumps({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True,
                      'result': behavior['error']}), flush=True)
    sys.exit(1)

result = {'status': 'done', 'summary': 'ok', 'questions': [], 'flags': [], 'owed': [], 'deferred': []}
result.update(behavior.get('result', {}))
print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'ok',
                  'structured_output': result, 'permission_denials': behavior.get('denials', [])}), flush=True)
'''

FAKE_NODE = r'''#!/bin/bash
echo v24.21.0
'''

FAKE_BUILD = r'''#!/usr/bin/python3
"""Fake build-template.sh: logs its argv, then "loads" the tag into the fake sbx's templates (or fails)."""
import json, os, pathlib, subprocess, sys

root = pathlib.Path(os.environ['FAKE_SBX_ROOT'])

with open(root / 'builds.jsonl', 'a') as handle:
    handle.write(json.dumps(sys.argv[1:]) + '\n')

if os.environ.get('FAKE_BUILD_FAIL'):
    print('#7 [3/3] RUN curl -fsSL https://claude.ai/install.sh | bash\n'
          'ERROR: failed to solve: process did not complete successfully: exit code: 22\n'
          'View build details: docker-desktop://dashboard/build', file=sys.stderr)
    sys.exit(1)

version = sys.argv[1] if len(sys.argv) > 1 else subprocess.run(['claude', '--version'], capture_output=True,
                                                               text=True).stdout.split()[0]
tag = os.environ.get('FAKE_BUILD_TAG') or f'pipeline-sandbox:claude-{version}-node-24.21.0'
path = root / 'templates.json'
path.write_text(json.dumps(json.loads(path.read_text()) + [f'docker.io/library/{tag}']))
print('#8 exporting layers done', file=sys.stderr)
print(tag)
'''

FAKE_DOCKER = r'''#!/usr/bin/python3
"""Fake docker: only `image ls` (from docker-images.json) and `image rm`, logged."""
import json, os, pathlib, sys

root = pathlib.Path(os.environ['FAKE_SBX_ROOT'])
args = sys.argv[1:]

with open(root / 'docker.jsonl', 'a') as handle:
    handle.write(json.dumps(args) + '\n')

path = root / 'docker-images.json'
images = json.loads(path.read_text()) if path.exists() else []

if args[:2] == ['image', 'ls']:
    print('\n'.join(images))
elif args[:2] == ['image', 'rm']:
    if args[2] not in images:
        print(f'Error response from daemon: No such image: {args[2]}', file=sys.stderr)
        sys.exit(1)

    path.write_text(json.dumps([image for image in images if image != args[2]]))
'''

FAKE_PNPM = r'''#!/usr/bin/python3
import json, os, pathlib, subprocess, sys

arguments = sys.argv[1:]
key = ' '.join(arguments)

with open(os.environ['FAKE_PNPM_CALLS'], 'a') as handle:
    handle.write(json.dumps({'argv': arguments, 'cwd': os.getcwd()}) + '\n')

control_path = pathlib.Path(os.environ['FAKE_PNPM_CONTROL'])
control = json.loads(control_path.read_text()) if control_path.exists() else {}

for prefix, outcomes in control.items():
    if key.startswith(prefix) and outcomes:
        outcome = outcomes.pop(0)
        control_path.write_text(json.dumps(control))

        if outcome.get('spawn'):
            sleeper = subprocess.Popen(['sleep', '300'], start_new_session=True, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL)
            pathlib.Path(os.environ['FAKE_SPAWN_PID']).write_text(str(sleeper.pid))

        if outcome.get('commit'):
            subprocess.run(outcome['commit'], shell=True, check=True)

        print(outcome.get('output', ''))
        sys.exit(outcome.get('code', 0))

print(f'pnpm {key}: ok')
'''

FAKE_CURL = r'''#!/bin/bash
if [ "${FAKE_EGRESS:-}" = open ]; then
  printf 'hello\n200'
  exit 0
fi
printf '\n000'
echo 'curl: (56) blocked by sandbox policy' >&2
exit 56
'''

PIPELINE_JSON = {
    'base': 'main',
    'setup': ['pnpm install --frozen-lockfile'],
    'setupEgress': ['registry.npmjs.org'],
    'checkFast': [{'name': 'check', 'run': 'pnpm check'}, {'name': 'test', 'run': 'pnpm test', 'flakeReruns': 1}],
    'protected': ['pnpm-workspace.yaml', '.npmrc', 'pnpm-lock.yaml', '.pnpmfile.cjs', '.github/**'],
    'gateConfig': ['turbo.json', 'vitest.config.*', 'tsconfig*.json', 'scripts/check-*'],
    'dependencyFields': ['dependencies', 'devDependencies', 'peerDependencies', 'optionalDependencies', 'pnpm',
                         'packageManager', 'engines'],
    'migrations': {'dir': 'packages/db/drizzle', 'journal': 'packages/db/drizzle/meta/_journal.json',
                   'generate': 'drizzle-generate.py'},
    'ci': {'requiredChecks': ['check', 'test']},
    'github': {'protected': ['staging']},
}

REPO = 'acme/shop'
FEATURE = 'thing'
STEP = '01-thing'
BRANCH = 'agent/thing-01-thing'
SANDBOX = 'pl-shop-thing-01'
REF = 'refs/pipeline/thing/01'
TAG = 'docker.io/library/pipeline-sandbox:claude-2.1.285-node-24.21.0'  # fake claude --version, fake node


def tag_of(version):
    return f'docker.io/library/pipeline-sandbox:claude-{version}-node-24.21.0'


PLAN = {'run': ["printf '# Plan\\n\\nDigest.\\n' > {step}/plan.md"]}
PLAN_ASKS = {'run': PLAN['run'], 'result': {'questions': ['Q1? Rec: A']}}
IMPLEMENT = {'run': ["echo code > thing.txt && git add -A && git commit -qm 'fix: Do the thing'"]}
REVIEW = {'run': ['echo findings > {step}/review-1.md']}
RESPOND = {'run': ["printf 'fix: Do the thing\\n\\nWhy it matters.\\n\\nNo migrations.\\n' > {step}/pr.md"],
           'result': {'flags': ['⚑ kept the old label'], 'owed': ['after merge: pnpm db:migrate on shop'],
                      'learnings': ['a trap worth remembering']}}
BLOCKED = {'result': {'status': 'blocked', 'summary': 'needs a product call', 'questions': ['Q1? Rec: A']}}
RESOLVE = {'run': ["git reset -q --hard origin/main && echo resolved > thing.txt && git add -A && "
                   "git commit -qm 'fix: Do the thing'"]}
MOVE_MAIN = ("git -C {other} pull -q && echo CONTENT > {other}/FILE && git -C {other} add -A && "
             "git -C {other} commit -qm 'chore: main moved' && git -C {other} push -q origin main")
FAKE_TOKEN = 'ghp_' + '0123456789abcdefghijklmnopqrstuv'
BOT = 'test-pipeline[bot] 99+test-pipeline[bot]@users.noreply.github.com'
REVIEW_RULES = [{'type': 'pull_request', 'parameters': {'required_approving_review_count': 1,
                                                       'require_code_owner_review': True}}]


def move_main(content, file):
    return MOVE_MAIN.replace('CONTENT', content).replace('FILE', file)


REAL_KIT = Path(__file__).resolve().parent.parent / 'kit'


def fixture_kit(base):
    """A copy of the repo's kit dir under base, with host __pycache__ in it, so a test never writes into kit/."""
    kit = Path(base) / 'kit'
    shutil.copytree(REAL_KIT, kit, ignore=shutil.ignore_patterns('__pycache__'))
    write(kit / 'skills/pr-text/__pycache__/check.cpython-312.pyc', 'bytecode')
    write(kit / 'skills/__pycache__/x.pyc', 'bytecode')

    return kit


def relative_files(directory):
    return {str(path.relative_to(directory)) for path in Path(directory).rglob('*') if path.is_file()}


def write_rules(base, rules_link):
    """A ~/.claude/rules that is a link to a dotfiles dir holding a linked file, a linked dir and __pycache__.
    Returns {relative path: content} of what a VM must get."""
    base = Path(base)
    dotfiles = base / 'dotfiles/rules'
    write(dotfiles / 'code.md', '# code\n')
    write(dotfiles / 'sub/typescript.md', '# typescript\n')
    write(dotfiles / '__pycache__/a.pyc', 'bytecode')
    write(base / 'outside/linked.md', '# linked\n')
    write(base / 'outside/shared/x.md', '# x\n')
    (dotfiles / 'linked.md').symlink_to(base / 'outside/linked.md')
    (dotfiles / 'shared').symlink_to(base / 'outside/shared')
    rules_link.parent.mkdir(parents=True, exist_ok=True)
    rules_link.symlink_to(dotfiles)

    return {'code.md': '# code\n', 'sub/typescript.md': '# typescript\n', 'linked.md': '# linked\n',
            'shared/x.md': '# x\n'}


def write(path, content, mode=None):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)

    if mode:
        path.chmod(mode)


def git(directory, *arguments):
    return subprocess.run(['git', '-C', str(directory), *arguments], capture_output=True, text=True,
                          check=True).stdout.strip()


def git_result(directory, *arguments):
    return subprocess.run(['git', '-C', str(directory), *arguments], capture_output=True, text=True)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False

    return Path(f'/proc/{pid}/status').exists() and 'State:\tZ' not in Path(f'/proc/{pid}/status').read_text()


def step(name, status='completed', conclusion='success'):
    return {'name': name, 'status': status, 'conclusion': conclusion}


def job(job_id, name, conclusion, completed_at, *steps):
    return {'id': job_id, 'name': name, 'status': 'completed', 'conclusion': conclusion, 'completed_at': completed_at,
            'steps': [step('Set up job'), *steps] if steps != (None,) else []}


NOISE = {'annotation_level': 'notice', 'message': '"The ubuntu-latest label will migrate to Ubuntu 26 beginning '
                                                  'October 19, 2026. For more information, see …"'}
# Real payloads (repo renamed, trimmed to the fields the runner reads; steps that passed dropped). PR #245's
# `test` hit timeout-minutes 20: cancelled, its step left in_progress, logs 404 (run 37615714066 attempt 1).
TIMEOUT_RUN = {'id': 37615714066, 'workflow_id': 337897504, 'status': 'completed', 'conclusion': 'cancelled',
               'run_attempt': 1, 'check_suite_id': 101897021083}
TIMEOUT_JOBS = [job(112773421896, 'test', 'cancelled', '2026-10-07T12:05:53Z', step('Run pnpm test', 'in_progress', None),
                    step('Post Run pnpm/action-setup@ea17c68', 'pending', None)),
                job(112773422206, 'check', 'success', '2026-10-07T11:44:16Z'),
                job(112773422262, 'e2e', 'success', '2026-10-07T11:51:09Z')]
TIMEOUT_ANNOTATIONS = [{'annotation_level': 'failure',
                        'message': 'The job has exceeded the maximum execution time of 20m0s'}, NOISE]
# Superseded by a newer push to PR #238 (cancel-in-progress; the newer run was on another commit): run 37597201319.
SUPERSEDED_RUN = {'id': 37597201319, 'workflow_id': 337897504, 'status': 'completed', 'conclusion': 'cancelled',
                  'run_attempt': 1, 'check_suite_id': 101846174788}
SUPERSEDED_JOBS = [job(112712622693, 'test', 'cancelled', '2026-10-07T09:08:34Z', step('Run pnpm test', 'completed', 'cancelled')),
                   job(112712623008, 'check', 'success', '2026-10-07T09:02:16Z'),
                   job(112712623086, 'e2e', 'cancelled', '2026-10-07T09:08:35Z',
                       step('Run pnpm test:e2e', 'completed', 'cancelled'))]
SUPERSEDED_ANNOTATIONS = [{'annotation_level': 'failure', 'message': 'Canceling since a higher priority waiting request '
                                                                     'for check-refs/pull/238/merge exists'},
                          {'annotation_level': 'failure', 'message': 'The operation was canceled.'}, NOISE]
# A failing test: run 37328350172 attempt 1.
CODE_RUN = {'id': 37328350172, 'workflow_id': 337897504, 'status': 'completed', 'conclusion': 'failure', 'run_attempt': 1,
            'check_suite_id': 101105769830}
CODE_JOBS = [job(111824748686, 'test', 'failure', '2026-10-05T15:09:53Z', step('Run pnpm test', 'completed', 'failure')),
             job(111824749113, 'check', 'success', '2026-10-05T14:57:43Z'),
             job(111824749174, 'e2e', 'success', '2026-10-05T15:04:42Z')]
CODE_ANNOTATIONS = [{'annotation_level': 'failure', 'message': 'Process completed with exit code 1.'},
                    {'annotation_level': 'failure', 'message': 'AssertionError: expected [ …(31) ] to deeply equal'}]
# Its re-run: no runner took `test` (cancelled, no steps, the run concluded failure): attempt 2.
NOT_ACQUIRED_RUN = dict(CODE_RUN, run_attempt=2)
NOT_ACQUIRED_JOBS = [job(111977558495, 'test', 'cancelled', '2026-10-05T21:22:22Z', None),
                     job(111977560382, 'e2e', 'success', '2026-10-05T15:04:42Z'),
                     job(111977560660, 'check', 'success', '2026-10-05T14:57:43Z')]
# Actions billing blocked every job (run 37643381384): failure, no steps.
BILLING_JOBS = [job(112867740806, 'check', 'failure', '2026-10-07T15:22:40Z', None)]
BILLING_ANNOTATIONS = [{'annotation_level': 'failure', 'message': 'The job was not started because recent account payments '
                        "have failed or your spending limit needs to be increased. Please check the 'Billing & plans' "
                        'section in your settings'}, NOISE]
# Runner lost mid-step: failure, but no step failed (the killed step stays in_progress). Seen live 2026-10-07 on the
# self-hosted CI runner (its VM removed mid-step): annotation "The self-hosted runner lost communication with the
# server…", the job failed ~9.5 min after the kill.
RUNNER_LOST_JOBS = [job(1, 'test', 'failure', '2026-10-07T12:05:53Z', step('Run pnpm test', 'in_progress', None)),
                    job(2, 'check', 'success', '2026-10-07T11:44:16Z')]
# Synthetic. fail-fast: the failing leg ends first, its sibling is cancelled after it.
FAIL_FAST_JOBS = [job(1, 'test (1)', 'cancelled', '2026-10-07T12:00:09Z', step('Run pnpm test', 'completed', 'cancelled')),
                  job(2, 'test (2)', 'failure', '2026-10-07T12:00:02Z', step('Run pnpm test', 'completed', 'failure'))]
# Synthetic. A `needs:` gate: `test` times out first, the gate fails on its result later.
GATE_JOBS = [job(1, 'test', 'cancelled', '2026-10-07T12:05:53Z', step('Run pnpm test', 'in_progress', None)),
             job(2, 'ci-ok', 'failure', '2026-10-07T12:06:10Z', step('Run test "$RESULT" = success', 'completed', 'failure'))]


def playwright_log(*failing, line=164, passing=3):
    """An e2e job log as Playwright prints it (PR #324, run 38657891700): `passing` green test ids, then each failing
    source line in its code frame from `line` on, a caret under it, once per attempt."""
    passed = ''.join(f'  ✓  {index} [chromium] › e2e/other-{index}.spec.ts:{20 + index}:3 › test {index} (2.1s)\n'
                     for index in range(1, passing + 1))
    frames = ''.join(f'    Error: expect(received).toBe(expected) // Object.is equality\n\n'
                     f'      {number - 1} |       const produced = await read();\n'
                     f'    > {number} |       {source}\n'
                     f'          |       ^\n'
                     f'      {number + 1} |       expect(produced.lineItems).toHaveLength(2);\n'
                     f'        at /home/agent/shop/apps/web/e2e/mixed.spec.ts:{number}:31\n\n'
                     for _ in range(3) for number, source in enumerate(failing, line))

    return f'Running 229 tests using 1 worker\n{passed}\n  1) [chromium] › e2e/mixed.spec.ts:64:3 › funnel\n\n{frames}'


class FakeGitHub:
    """The GitHub API as the App sees it: one installation, rules, PRs, check runs, comments and GraphQL. Records every
    call as (method, path, token, body)."""

    def __init__(self):
        self.calls = []
        self.rules = {'main': REVIEW_RULES, 'staging': [{'type': 'update'}]}
        self.pulls = {}
        self.next_number = 5
        self.check_runs = {}
        self.comments = {}
        self.reviews, self.inline, self.conversation = {}, {}, {}
        self.logs = {}
        self.origin = None
        self.requested = {}
        self.refuse_review_request = False
        self.workflow_runs = {}
        self.jobs = {}
        self.annotations = {}
        self.missing_logs = set()
        self.refuse_rerun = None
        self.actions_permission = 'write'
        self.runs_error = False

    def pull(self, number):
        return self.pulls[int(number)]

    def __call__(self, method, path, token, body=None, repeatable=False):
        import re

        self.calls.append((method, path, token, body))
        route = path.split('?')[0]
        match = re.match(r'^/repos/acme/shop/(.*)$', route)
        rest = match.group(1) if match else None

        if route == '/repos/acme/shop/installation':
            return {'id': 7}

        if route == '/users/test-pipeline[bot]':
            return {'id': 99, 'login': 'test-pipeline[bot]', 'type': 'Bot'}

        if route.endswith('/access_tokens'):
            return {'token': 'ghs_test', 'expires_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + 3600)),
                    'permissions': {'contents': 'write', 'pull_requests': 'write', 'checks': 'read',
                                    'actions': self.actions_permission, 'metadata': 'read'}}

        if route == '/graphql':
            for pull in self.pulls.values():
                if pull['node_id'] == body['variables'].get('id'):
                    pull['draft'] = False

            return {'data': {'markPullRequestReadyForReview': {'pullRequest': {'isDraft': False}}}}

        if rest and rest.startswith('rules/branches/'):
            rules = self.rules.get(rest.split('/', 2)[2])

            if rules is None:
                raise core.PipelineError(f'GitHub {method} {path}: 404')

            return rules

        if rest == 'pulls' and method == 'GET':
            head = path.split('head=acme:')[1] if 'head=acme:' in path else None

            return [dict(pull) for pull in self.pulls.values() if pull['state'] == 'open'
                    and (head is None or pull['head'] == head.replace('%2F', '/'))]

        if rest == 'pulls' and method == 'POST':
            number = self.next_number
            self.next_number += 1
            self.pulls[number] = {'number': number, 'html_url': f'https://example/pull/{number}',
                                  'node_id': f'PR_{number}', 'state': 'open', 'draft': body.get('draft', False),
                                  'merged': False, 'mergeable': True, 'mergeable_state': 'clean', 'head': body['head'],
                                  'title': body['title'], 'body': body['body']}
            return dict(self.pulls[number])

        match = re.match(r'^pulls/(\d+)$', rest or '')

        if match:
            pull = self.pull(match.group(1))

            if method == 'PATCH':
                pull.update(body)

            # The real shape: head is {ref, sha}, sha the branch's tip on GitHub (the fixture origin).
            tip = subprocess.run(['git', '-C', str(self.origin), 'rev-parse', f"refs/heads/{pull['head']}"],
                                 capture_output=True, text=True).stdout.strip() if self.origin else None

            return dict(pull, head={'ref': pull['head'], 'sha': tip or None})

        match = re.match(r'^pulls/(\d+)/requested_reviewers$', rest or '')

        if match and method == 'GET':
            return {'users': [{'login': login} for login in self.requested.get(int(match.group(1)), [])]}

        if match:
            if self.refuse_review_request:
                # Seen live: the ready flip makes CODEOWNERS request the owner, and a request racing it gets a 422.
                if self.refuse_review_request != 'lost':
                    self.requested.setdefault(int(match.group(1)), []).extend(body['reviewers'])

                raise core.PipelineError(f'GitHub {method} {path}: 422 {{"message":"Validation Failed","errors":'
                                         '["Could not add requested reviewers to pull request."]}')

            return {'number': int(match.group(1))}

        match = re.match(r'^commits/(\w+)/check-runs$', rest or '')

        if match:
            return {'check_runs': self.check_runs.get(match.group(1), [])}

        if rest == 'actions/runs':
            if self.runs_error:
                raise core.PipelineError(f'GitHub {method} {path}: 502 Bad Gateway')

            sha = path.split('head_sha=')[1].split('&')[0]

            return {'workflow_runs': [dict(run) for run in self.workflow_runs.get(sha, [])]}

        match = re.match(r'^actions/runs/(\d+)/attempts/(\d+)/jobs$', rest or '')

        if match:
            jobs = self.jobs.get((int(match.group(1)), int(match.group(2))))

            return {'jobs': jobs} if jobs is not None else {}

        match = re.match(r'^check-runs/(\d+)/annotations$', rest or '')

        if match:
            return self.annotations.get(int(match.group(1)), [])

        match = re.match(r'^actions/runs/(\d+)/rerun-failed-jobs$', rest or '')

        if match and method == 'POST':
            if self.refuse_rerun:
                raise core.PipelineError(f'GitHub {method} {path}: {self.refuse_rerun}')

            for runs in self.workflow_runs.values():
                for run in runs:
                    if run['id'] == int(match.group(1)):
                        run.update(status='queued', conclusion=None, run_attempt=run['run_attempt'] + 1)

            return {}

        match = re.match(r'^issues/(\d+)/comments$', rest or '')

        if match and method == 'POST':
            comment_id = 1000 + len(self.comments)
            self.comments[comment_id] = body['body']
            return {'id': comment_id}

        if match:
            return self.conversation.get(int(match.group(1)), [])

        match = re.match(r'^issues/comments/(\d+)$', rest or '')

        if match:
            self.comments[int(match.group(1))] = body['body']
            return {}

        match = re.match(r'^pulls/(\d+)/(reviews|comments)$', rest or '')

        if match:
            return (self.reviews if match.group(2) == 'reviews' else self.inline).get(int(match.group(1)), [])

        return {}

    def raw(self, path, token):
        self.calls.append(('RAW', path, token, None))

        if path in self.missing_logs:
            raise core.PipelineError(f'GitHub GET {path}: 404')

        return self.logs.get(path, 'setup\nFAIL src/thing.test.ts > thing > works\nError: expected 1 to be 2\n')

    def methods(self):
        return [(method, path.split('?')[0]) for method, path, _, _ in self.calls]


class Fixture:
    def __init__(self):
        self.base = Path(tempfile.mkdtemp(prefix='core-test-'))
        self.origin = self.base / 'origin.git'
        self.main = self.base / 'shop'
        self.other = self.base / 'other'
        self.bin = self.base / 'bin'
        self.home = self.base / 'home'
        self.sbx = self.base / 'sbx'
        self.plans = self.main / '.claude/plans'
        self.feature = self.plans / FEATURE
        self.step = self.feature / STEP
        self.clone = self.base / 'clones' / REPO
        git(self.base, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        git(self.base, 'clone', '-q', str(self.origin), str(self.main))
        self.configure(self.main)
        write(self.main / '.gitignore', '.claude/plans/\n.env\nnode_modules/\n')
        write(self.main / 'package.json', '{"name": "shop", "scripts": {"test": "turbo run test"}}\n')
        write(self.main / 'pnpm-lock.yaml', "lockfileVersion: '9.0'\n")
        write(self.main / '.github/workflows/check.yml', 'name: check\n')
        write(self.main / 'packages/db/drizzle/0000_init.sql', 'CREATE TABLE "t" ("id" integer);\n')
        write(self.main / 'packages/db/drizzle/meta/_journal.json',
              json.dumps({'entries': [{'idx': 0, 'when': 1, 'tag': '0000_init'}]}) + '\n')
        write(self.main / 'src/thing.test.ts', "it('works', () => {})\n")
        write(self.main / '.claude/pipeline.json', json.dumps(PIPELINE_JSON, indent=2) + '\n')
        git(self.main, 'add', '-A')
        git(self.main, 'commit', '-qm', 'init')
        git(self.main, 'push', '-q', 'origin', 'main')
        git(self.base, 'clone', '-q', str(self.origin), str(self.other))
        self.configure(self.other)
        write(self.feature / '00-overview.md', '# Thing\n')
        write(self.step / 'brief.md', '# 01 Thing (brief)\n')
        write(self.bin / 'sbx', FAKE_SBX, 0o755)
        write(self.bin / 'claude', FAKE_CLAUDE, 0o755)
        write(self.bin / 'pnpm', FAKE_PNPM, 0o755)
        write(self.bin / 'curl', FAKE_CURL, 0o755)
        write(self.bin / 'node', FAKE_NODE, 0o755)
        write(self.bin / 'docker', FAKE_DOCKER, 0o755)
        write(self.bin / 'build-template', FAKE_BUILD, 0o755)
        write(self.sbx / 'templates.json', json.dumps([TAG]))
        write(self.home / '.claude/CLAUDE.md', '# rules\n')
        write(self.home / '.claude/skills/plan-harden/SKILL.md', '# skill\n')
        write(self.home / '.claude/agents/web-researcher.md', '# agent\n')
        self.memory = self.base / 'projects' / re.sub(r'[^A-Za-z0-9]', '-', str(self.main.resolve())) / 'memory'
        write(self.memory / 'MEMORY.md', '- one\n- two\n')
        self.key = self.base / 'app.pem'
        subprocess.run(['openssl', 'genrsa', '-out', str(self.key), '2048'], capture_output=True, check=True)
        self.key.chmod(0o600)
        self.config = self.base / 'config.json'
        write(self.config, json.dumps({
            'app': {'id': 42, 'slug': 'test-pipeline', 'privateKey': str(self.key), 'reviewer': 'reviewer1'},
            'repos': {REPO: str(self.main)},
            'admission': {'slots': 2, 'weeklyMax': 80, 'fiveHourMax': 70}}))
        self.sbx_host_config = self.base / 'sbx-host.json'
        write(self.sbx_host_config, json.dumps({'floorGib': 0}))

    @staticmethod
    def configure(repository):
        for key, value in (('user.email', 't@t'), ('user.name', 't'), ('commit.gpgsign', 'false')):
            git(repository, 'config', key, value)

    def cleanup(self):
        subprocess.run(['chmod', '-R', 'u+w', str(self.base)], capture_output=True)
        shutil.rmtree(self.base, ignore_errors=True)


class RunnerCase(unittest.TestCase):
    """The fixture and helpers every runner test shares."""

    def setUp(self):
        self.fixture = fixture = Fixture()
        self.addCleanup(fixture.cleanup)
        self.notifications = []
        self.spawned = []
        self.kicks = []
        self.clicks = []
        self.github = FakeGitHub()
        self.github.origin = fixture.origin
        logs = fixture.base / 'logs'
        patches = [
            mock.patch.multiple(adapter, CONFIG=fixture.config, LOGS=logs, CLONES=fixture.base / 'clones',
                                remote_url=lambda repo: str(fixture.origin)),
            mock.patch.multiple(backend, HOME=fixture.home, HOME_TEMPLATE=str(fixture.sbx / '{name}/home'),
                                WORKSPACE_TEMPLATE=str(fixture.sbx / '{name}/workspace'),
                                SOURCE_MOUNT=str(fixture.clone), BUILD_TEMPLATE=fixture.bin / 'build-template',
                                TEMPLATE_CACHE=fixture.base / 'cache'),
            mock.patch.multiple(core, LOGS=logs, STOP_FLAG=logs / 'STOP', USAGE=logs / 'usage.json',
                                CLAUDE_LOGIN=logs / 'claude-login.json', CONTROL=logs / 'control.json',
                                kick_tick=lambda: self.kicks.append(1),
                                TEMPLATE_FAILED=logs / 'template-failed.json', UPKEEP_RESULT=logs / 'upkeep.json',
                                PROJECTS=fixture.base / 'projects', NTFY_TOPIC=fixture.base / 'ntfy-topic',
                                STOP_GRACE_SECONDS=5, MERGEABLE_RETRY_SECONDS=0, github_api=self.github,
                                github_raw=self.github.raw, push_url=lambda repo: str(fixture.origin),
                                notify=lambda state, message, click=None, priority=None: (
                                    self.notifications.append(message), self.clicks.append(click)),
                                spawn_feature_run=lambda repo, feature: self.spawned.append((repo, feature)),
                                stop_units=lambda: None, sbx_service_active=lambda: True),
            mock.patch.multiple(core.sbx_host, active=lambda: True, cgroup=lambda: None, PROC=fixture.base / 'proc',
                                STATE=fixture.base / 'sbx-host', CONFIG=fixture.sbx_host_config,
                                ci_lane=lambda: False),
            mock.patch.multiple(core, ci_units=lambda: {}, CI_STATE=fixture.base / 'ci-runner'),
        ]

        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

        for cache in (core.REPO_CONFIG, core.KIT_COPIED, core.ACTIVE_SANDBOXES, core.TOKEN_CACHE, core.BOT_IDENTITY):
            cache.clear()

        core.release_slot()
        self.addCleanup(core.release_slot)
        environment = {
            'PATH': f"{fixture.bin}{os.pathsep}{os.environ['PATH']}",
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'FAKE_SBX_ROOT': str(fixture.sbx),
            'FAKE_CLAUDE_CALLS': str(fixture.base / 'claude-calls.jsonl'),
            'FAKE_CLAUDE_SCRIPT': str(fixture.base / 'claude-script.json'),
            'FAKE_PNPM_CALLS': str(fixture.base / 'pnpm-calls.jsonl'),
            'FAKE_PNPM_CONTROL': str(fixture.base / 'pnpm-control.json'),
            'FAKE_SPAWN_PID': str(fixture.base / 'spawned.pid'),
        }
        environment_patch = mock.patch.dict(os.environ, environment)
        environment_patch.start()
        self.addCleanup(environment_patch.stop)
        self.usage(0.2)
        self.script({})
        self.addCleanup(self.kill_leftovers)

    def kill_leftovers(self):
        subprocess.run([str(self.fixture.bin / 'sbx'), 'rm', '--force', SANDBOX], env=dict(
            os.environ, FAKE_SBX_ROOT=str(self.fixture.sbx)), capture_output=True)

    # ------------------------------------------------------------------------------------------ helpers

    def usage(self, weekly, five_hour=0.1, age=0, resets_in=86400):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time() - age,
            'five_hour': {'utilization': five_hour, 'resetsAt': time.time() + 3600},
            'seven_day': {'utilization': weekly, 'resetsAt': time.time() + resets_in}}))

    def vm_step(self):
        return self.fixture.sbx / SANDBOX / 'home/plans' / FEATURE / STEP

    def workspace(self):
        return self.fixture.sbx / SANDBOX / 'workspace'

    def script(self, behaviors):
        def render(command):
            return (command.replace('{step}', str(self.vm_step()))
                    .replace('{feature}', str(self.vm_step().parent)).replace('{other}', str(self.fixture.other)))

        rendered = {name: [dict(behavior, run=[render(command) for command in behavior.get('run', [])])
                           for behavior in steps] for name, steps in behaviors.items()}
        write(self.fixture.base / 'claude-script.json', json.dumps(rendered))

    def pnpm(self, control):
        write(self.fixture.base / 'pnpm-control.json', json.dumps(control))

    def claude_calls(self, name=None):
        path = self.fixture.base / 'claude-calls.jsonl'
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

        return [call for call in calls if name is None or call['name'] == name]

    def pnpm_calls(self):
        path = self.fixture.base / 'pnpm-calls.jsonl'

        return [' '.join(json.loads(line)['argv']) for line in path.read_text().splitlines()] if path.exists() else []

    def sbx_calls(self):
        path = self.fixture.sbx / 'calls.jsonl'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def templates(self, *tags):
        path = self.fixture.sbx / 'templates.json'

        if tags:
            write(path, json.dumps(list(tags)))

        return json.loads(path.read_text())

    def builds(self):
        path = self.fixture.sbx / 'builds.jsonl'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def docker_calls(self):
        path = self.fixture.sbx / 'docker.jsonl'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def created_from(self, name=SANDBOX):
        return [call[call.index('-t') + 1] for call in self.sbx_calls() if call[0] == 'create' and name in call]

    def configure(self, **template):
        config = json.loads(self.fixture.config.read_text())
        config['template'] = template
        write(self.fixture.config, json.dumps(config))

    def budget(self, *others):
        """sbx-host's live shape: a 26.5 GiB budget (19.5 hard + 8 swap − 1), stages reserve 8.0 and CI VMs 8.3; the
        `others` VMs running beside this feature's."""
        cgroup = self.fixture.base / 'cgroup/sbx.service'
        write(cgroup / 'memory.max', f'{int(19.5 * 2**30)}\n')
        write(cgroup / 'memory.swap.max', f'{8 * 2**30}\n')
        write(self.fixture.sbx_host_config, json.dumps({'reserve': {'pl': 8192, 'ci': 8512}, 'floorGib': 0,
                                                        'budget': 'max+swap-1G'}))
        patch = mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup)
        patch.start()
        self.addCleanup(patch.stop)
        self.others(*others)

    def others(self, *names):
        path = self.fixture.sbx / 'meta.json'
        meta = {name: value for name, value in (json.loads(path.read_text()) if path.exists() else {}).items()
                if name.startswith(f'pl-shop-{FEATURE}-')}
        write(path, json.dumps(dict(meta, **{name: {'status': 'running', 'memory_mib': 8192} for name in names})))

    def claims(self):
        pending = self.fixture.base / 'sbx-host/pending'

        return sorted(path.name for path in pending.iterdir()) if pending.exists() else []

    def seeing(self, behavior):
        """The behavior, also recording the memory claims while its stage runs (seen())."""
        pending, seen = self.fixture.base / 'sbx-host/pending', self.fixture.base / 'seen-claims'

        return dict(behavior, run=behavior.get('run', []) + [f'ls {pending} | paste -sd, >> {seen}'])

    def seen(self):
        path = self.fixture.base / 'seen-claims'

        return path.read_text().splitlines() if path.exists() else []

    def sandbox_status(self, name=SANDBOX):
        path = self.fixture.sbx / 'meta.json'
        meta = json.loads(path.read_text()) if path.exists() else {}

        return (meta.get(name) or {}).get('status')

    def state(self, step_id='01'):
        return core.load_state(REPO, FEATURE, step_id)

    def save(self, state):
        core.save_state(state)

    def main(self, *argv):
        with redirect_stdout(io.StringIO()) as output, mock.patch('sys.stderr', io.StringIO()) as errors:
            code = core.main(list(argv))

        self.output = output.getvalue()
        self.errors = errors.getvalue()

        return code

    def happy_path(self, **behaviors):
        self.script(dict({'thing-01-plan': [PLAN], 'thing-01-implement': [IMPLEMENT], 'thing-01-review-1': [REVIEW],
                          'thing-01-respond-1': [RESPOND]}, **behaviors))

    def ref(self):
        return git(self.fixture.clone, 'rev-parse', REF)

    def origin_branch(self):
        return git(self.fixture.origin, 'branch', '--list', BRANCH)

    def assertOnTopOfRemoteMain(self):
        remote_main = git(self.fixture.other, 'rev-parse', 'HEAD')
        ancestor = subprocess.run(['git', '-C', str(self.fixture.clone), 'merge-base', '--is-ancestor', remote_main, REF])
        self.assertEqual(ancestor.returncode, 0, 'the branch is not on top of the remote main')

    def ci(self, sha, *conclusions):
        """Required check runs on a commit: `check` and `test` with these conclusions (None = still running), the jobs
        of one workflow run. A red job's step ends the same way, so `failure` is a code failure."""
        offset = len(self.github.check_runs) * 10
        jobs = [{'id': 100 + index + offset, 'name': name, 'status': 'completed' if conclusion else 'in_progress',
                 'conclusion': conclusion, 'completed_at': f'2026-10-07T12:00:0{index}Z' if conclusion else None,
                 'steps': [step('Set up job'), step('Run pnpm test', *(('completed', conclusion) if conclusion
                                                                      else ('in_progress', None)))]}
                for index, (name, conclusion) in enumerate(zip(('check', 'test'), conclusions))]
        self.actions(sha, {'id': 900 + offset, 'workflow_id': 1, 'status': 'completed' if all(conclusions) else
                           'in_progress', 'run_attempt': 1, 'check_suite_id': 9000 + offset}, jobs)

        for run in self.github.check_runs[sha]:
            run['output'] = {'title': f"{run['name']} output"}

    def actions(self, sha, run, jobs, annotations=None, keep=False):
        """A workflow run on a commit as GitHub reports it: the run, its attempt's jobs, and their check runs (a job is
        its check run, same id). keep=True adds to the commit's runs and check runs (a rerun, another workflow)."""
        self.github.workflow_runs[sha] = [other for other in self.github.workflow_runs.get(sha, [])
                                          if keep and other['id'] != run['id']] + [dict(run)]
        self.github.jobs[(run['id'], run['run_attempt'])] = jobs
        self.github.annotations.update(annotations or {})
        self.github.check_runs[sha] = (self.github.check_runs.get(sha, []) if keep else []) + [
            {'id': job['id'], 'name': job['name'], 'status': job['status'], 'conclusion': job['conclusion'],
             'app': {'slug': 'github-actions'}, 'check_suite': {'id': run['check_suite_id']},
             'output': {'title': None, 'summary': None}} for job in jobs]

    def move_main(self, file='fresh.txt'):
        git(self.fixture.other, 'pull', '-q')
        write(self.fixture.other / file, 'fresh\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'chore: main moved')
        git(self.fixture.other, 'push', '-q', 'origin', 'main')

    def published(self, **behaviors):
        """Runs the happy path to a published draft PR."""
        self.happy_path(**behaviors)
        self.assertEqual(self.main(FEATURE), 0)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])

        return state


class RunnerTest(RunnerCase):
    """The runner end to end on the fake sandbox."""

    # ------------------------------------------------------------------------------------------ happy path

    def vm_argv(self):
        create = next(call for call in self.sbx_calls() if call[0] == 'create')

        return create[create.index('--cpus') + 1], create[create.index('-m') + 1]

    def test_stage_vms_get_6_cpus_and_8_gb_by_default(self):
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0)
        self.assertEqual(self.vm_argv(), ('6', '8g'))

    def test_stage_vms_follow_the_vm_config_key(self):
        config = json.loads(self.fixture.config.read_text())
        config['vm'] = {'cpus': 4, 'memoryGb': 12}
        write(self.fixture.config, json.dumps(config))
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0)
        self.assertEqual(self.vm_argv(), ('4', '12g'))

    def test_a_run_writes_nothing_under_the_code_dir(self):
        def snapshot():
            return {path: path.stat().st_mtime_ns for path in core.PIPELINE_DIR.rglob('*') if path.is_file()
                    and not {'.git', '__pycache__'} & set(path.relative_to(core.PIPELINE_DIR).parts)}

        before = snapshot()
        self.published()
        self.assertEqual(snapshot(), before)

    def test_a_plan_without_questions_runs_unattended_to_a_draft_pr(self):
        state = self.published()
        self.assertEqual(state['branch'], BRANCH)
        calls = self.claude_calls()
        self.assertEqual([call['name'] for call in calls],
                         ['thing-01-plan', 'thing-01-implement', 'thing-01-review-1', 'thing-01-respond-1'])
        plan = self.vm_step() / 'plan.md'
        self.assertEqual(calls[0]['prompt'], f"/plan-harden {self.vm_step() / 'brief.md'}")
        self.assertEqual(calls[1]['prompt'], f'/plan-implement {plan}')
        self.assertEqual(calls[2]['prompt'], f'/review-branch {plan} 1')
        self.assertEqual(calls[3]['prompt'], f'/review-respond {plan} 1')

        for call in calls:
            self.assertEqual(Path(call['cwd']), self.workspace(), call['name'])
            self.assertEqual(call['env']['FAKE_SBX_NAME'], SANDBOX, 'every stage runs inside the step sandbox')

        implement = calls[1]
        argv = ' '.join(implement['argv'])

        for expected in ('--permission-mode auto', '--permission-prompts none', '--session-id', '--json-schema',
                         '--output-format stream-json', '--model claude-opus-5-6 --effort medium',
                         '--fallback-model claude-sonnet-5-6', '--max-budget-usd 60',
                         f'--add-dir {self.vm_step().parent}', 'throwaway sandbox VM', '## This stage',
                         f'Step dir: {self.vm_step()}', 'check: `pnpm check`'):
            self.assertIn(expected, argv)

        for call, expected in zip(calls, ('high', 'medium', 'high', 'medium')):
            self.assertIn(f'--model claude-opus-5-6 --effort {expected}', ' '.join(call['argv']), call['name'])

        self.assertEqual({key: implement['env'][key] for key in ('ANTHROPIC_DEFAULT_OPUS_MODEL',
                                                                  'CLAUDE_CODE_SUBAGENT_MODEL_FORCE',
                                                                  'HEAVY_MIN_FREE_GB', 'GIT_EDITOR',
                                                                  'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS')},
                         {'ANTHROPIC_DEFAULT_OPUS_MODEL': 'claude-opus-5-6', 'CLAUDE_CODE_SUBAGENT_MODEL_FORCE': '1',
                          'HEAVY_MIN_FREE_GB': '0', 'GIT_EDITOR': 'true', 'CLAUDE_CODE_DISABLE_BACKGROUND_TASKS': '1'})
        pnpm = self.pnpm_calls()
        self.assertEqual(pnpm.count('install --frozen-lockfile'), 1, 'setup runs once per sandbox')
        self.assertIn('check', pnpm)
        self.assertIn('test', pnpm)
        notice = (self.fixture.step / 'done.md').read_text()

        for expected in ('kept the old label', 'after merge: pnpm db:migrate on shop', 'a trap worth remembering',
                         'MEMORY.md: 2 lines'):
            self.assertIn(expected, notice)

        sha = git(self.fixture.origin, 'rev-parse', BRANCH)
        self.assertEqual(sha, self.ref())
        self.assertEqual(state['published_sha'], sha)
        self.assertEqual((self.fixture.step / 'plan.md').read_text(), '# Plan\n\nDigest.\n', 'plan.md copied out')
        pull = self.github.pull(5)
        self.assertEqual((pull['title'], pull['body'], pull['draft']), ('fix: Do the thing', 'Why it matters.\n\nNo migrations.', True))
        self.assertIn(core.EVIDENCE_MARKER, next(iter(self.github.comments.values())))
        self.assertEqual(self.sandbox_status(), 'stopped', 'the VM stops when the run ends')
        calls_before = len(self.github.calls)
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(len(self.claude_calls()), 4)
        self.assertNotIn(('POST', '/repos/acme/shop/pulls'), self.github.methods()[calls_before:],
                         'a done step must not publish again')

    def test_the_kit_memory_and_stage_settings_are_in_the_sandbox(self):
        kit = fixture_kit(self.fixture.base)
        personal = self.fixture.home / '.claude'
        write(personal / 'skills/pr-text/SKILL.md', '# my pr-text\n')
        write(personal / 'skills/pr-text/fixtures/a.md', 'a\n')
        write(personal / 'skills/pr-text/test_check.py', 'pass\n')
        write(personal / 'skills/pr-text/check.py', 'import sys\nsys.exit(0)\n')
        write(personal / 'skills/plan-harden/extra.md', '# extra\n')
        write(personal / 'skills/pipeline-feature/SKILL.md', '# mine\n')
        write(self.fixture.base / 'dotfiles/commit-message/SKILL.md', '# my commits\n')
        (personal / 'skills/commit-message').symlink_to(self.fixture.base / 'dotfiles/commit-message')
        write(personal / 'agents/mine.md', '# my agent\n')
        write(self.fixture.base / 'linked/linear/SKILL.md', '# linear\n')
        (personal / 'skills/linear').symlink_to(self.fixture.base / 'linked/linear')
        self.happy_path()

        with mock.patch.object(backend, 'KIT', kit):
            self.main(FEATURE, '--until', 'plan')

        home = self.fixture.sbx / SANDBOX / 'home'
        skills = home / '.claude/skills'
        self.assertEqual((home / '.claude/CLAUDE.md').read_text(), '# rules\n')
        kit_skills = {path.name for path in (REAL_KIT / 'skills').iterdir() if path.name != '__pycache__'}
        vm_skills = {path.name for path in skills.iterdir()}
        self.assertEqual(vm_skills, kit_skills - set(backend.HOST_ONLY) | {'linear'})
        self.assertNotIn('deferred-sweep', vm_skills)
        self.assertEqual(relative_files(skills / 'pr-text'),
                         {'SKILL.md', 'fixtures/a.md', 'test_check.py', 'check.py'}, 'your own pr-text reaches the VM whole')
        self.assertEqual((skills / 'pr-text/SKILL.md').read_text(), '# my pr-text\n')
        self.assertEqual(relative_files(skills / 'plan-harden'), relative_files(REAL_KIT / 'skills/plan-harden'),
                         'a contract skill replaces a personal one whole')
        self.assertEqual((skills / 'plan-harden/SKILL.md').read_text(),
                         (REAL_KIT / 'skills/plan-harden/SKILL.md').read_text())
        self.assertFalse((skills / 'commit-message').is_symlink())
        self.assertEqual(relative_files(skills / 'commit-message'), {'SKILL.md'})
        self.assertEqual((skills / 'commit-message/SKILL.md').read_text(), '# my commits\n')
        self.assertEqual([str(path) for path in skills.rglob('__pycache__')], [])
        self.assertFalse((skills / 'linear').is_symlink())
        self.assertFalse((skills / 'linear/SKILL.md').is_symlink())
        self.assertEqual((skills / 'linear/SKILL.md').read_text(), '# linear\n')
        agents = home / '.claude/agents'
        self.assertEqual({path.name for path in agents.iterdir()}, {'mine.md', 'web-researcher.md'})
        self.assertEqual((agents / 'web-researcher.md').read_text(), '# agent\n', 'your own convention agent wins')
        target = f'{SANDBOX}:{home}/.claude/'
        copied = sorted(Path(call[-2]).name for call in self.sbx_calls()
                        if call[:1] == ['cp'] and call[-1] == target
                        and Path(call[-2]).name in ('CLAUDE.md', 'skills', 'agents'))
        self.assertEqual(copied, ['CLAUDE.md', 'agents', 'skills'], 'one sbx cp per kit item')
        self.assertEqual((home / 'memory/MEMORY.md').read_text(), '- one\n- two\n')

        for script in backend.KIT_SCRIPTS:
            self.assertTrue((home / '.claude/pipeline' / script).exists(), script)

        settings = json.loads((home / '.claude/settings.json').read_text())
        self.assertEqual(settings, {'availableModels': ['opus', 'sonnet', 'haiku'], 'autoMemoryDirectory': str(home / 'memory'),
                                    'attribution': {'commit': '', 'pr': '', 'sessionUrl': False}})
        self.assertFalse((home / f'plans/{FEATURE}/.pipeline').exists(), 'runner state never enters the VM')
        self.assertTrue((home / f'plans/{FEATURE}/00-overview.md').exists())
        denied = [call for call in self.sbx_calls() if call[:2] == ['policy', 'deny']]
        self.assertEqual(denied, [['policy', 'deny', 'network', '--sandbox', SANDBOX, 'statsig.example.org']])
        setup_rules = [call[:2] for call in self.sbx_calls() if call[:1] == ['policy'] and 'registry.npmjs.org' in call]
        self.assertEqual(setup_rules, [['policy', 'allow'], ['policy', 'rm']], 'setup egress is removed after setup')

    def test_the_kit_reaches_the_sandbox_without_personal_claude_files(self):
        kit = fixture_kit(self.fixture.base)
        shutil.rmtree(self.fixture.home / '.claude')
        self.happy_path()

        with mock.patch.object(backend, 'KIT', kit):
            self.main(FEATURE, '--until', 'plan')

        claude = self.fixture.sbx / SANDBOX / 'home/.claude'
        kit_skills = {path.name for path in (REAL_KIT / 'skills').iterdir() if path.name != '__pycache__'}
        vm_skills = {path.name for path in (claude / 'skills').iterdir()}
        self.assertEqual(vm_skills, kit_skills - set(backend.HOST_ONLY))
        self.assertNotIn('deferred-sweep', vm_skills)
        self.assertEqual({path.name for path in (claude / 'agents').iterdir()}, {'web-researcher.md'})
        self.assertFalse((claude / 'CLAUDE.md').exists())

    def test_your_rules_reach_the_sandbox_fresh_each_run(self):
        kit = fixture_kit(self.fixture.base)
        rules_link = self.fixture.home / '.claude/rules'
        expected = write_rules(self.fixture.base, rules_link)
        self.happy_path()

        with mock.patch.object(backend, 'KIT', kit):
            self.main(FEATURE, '--until', 'plan')

        home = self.fixture.sbx / SANDBOX / 'home'
        rules = home / '.claude/rules'
        self.assertEqual(relative_files(rules), set(expected))

        for relative, content in expected.items():
            self.assertEqual((rules / relative).read_text(), content, relative)

        self.assertEqual([str(path) for path in rules.rglob('*') if path.is_symlink()], [])
        self.assertEqual([str(path) for path in rules.rglob('__pycache__')], [])
        self.assertFalse((rules / 'rules').exists(), 'the rules dir lands in .claude, not inside an old copy')
        target = f'{SANDBOX}:{home}/.claude/'
        copied = [call for call in self.sbx_calls() if call[:1] == ['cp'] and call[-1] == target
                  and Path(call[-2]).name == 'rules']
        self.assertEqual(len(copied), 1, 'one sbx cp of the rules dir')

        rules_link.unlink()
        core.KIT_COPIED.clear()  # a new tick is a new process

        with mock.patch.object(backend, 'KIT', kit):
            self.main(FEATURE, '--until', 'implement')

        self.assertFalse(rules.exists(), 'a rules dir the user deleted leaves the reused VM')

    def test_stage_vms_are_created_without_the_shared_skills_store(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        create = next(call for call in self.sbx_calls() if call[0] == 'create')
        self.assertEqual(create[create.index('--skills') + 1], 'off')

    def test_a_plan_with_questions_waits_for_the_answer(self):
        self.happy_path(**{'thing-01-plan': [PLAN_ASKS]})
        self.assertEqual(self.main(FEATURE), 0)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('plan', 'awaiting-approval'))
        self.assertIn('Q1? Rec: A', state['reason'])
        self.assertIn(f'plan asks 1:\n- Q1? Rec: A\n→ pipeline answer {FEATURE}', self.notifications)
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.assertEqual(self.main(FEATURE), 0)
        self.assertIn('awaiting your answer', self.output)
        self.assertEqual(self.main('approve', FEATURE), 0)
        self.assertTrue(core.approved_plan(self.state()).exists())
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-plan')), 1)
        self.assertFalse(self.state()['approved'])

    PLAN_WITH_QUESTIONS = {'run': ["printf '# Plan\\n\\n## Unresolved questions\\n\\n1. Q1? Rec: A\\n\\n## Steps\\n\\nx\\n' "
                                   "> {step}/plan.md"],
                           'result': {'questions': ['Q1? Rec: A'], 'owed': ['after merge: tell support']}}

    def answered(self, edit=None, **behaviors):
        """Runs the plan to its question, lets `edit` change plan.md, approves and runs the step to its draft PR; the
        PR comment."""
        self.happy_path(**dict({'thing-01-plan': [self.PLAN_WITH_QUESTIONS]}, **behaviors))
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'awaiting-approval')
        plan = self.fixture.step / 'plan.md'

        if edit:
            plan.write_text(edit(plan.read_text()))

        self.assertEqual(self.main('approve', FEATURE), 0)
        self.assertEqual(self.main(FEATURE), 0)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])

        return next(iter(self.github.comments.values()))

    def test_an_answered_plan_question_is_a_decision_with_your_answer(self):
        comment = self.answered(lambda text: text.replace('Rec: A\n', 'Rec: A\nA: B\n'))
        notice = (self.fixture.step / 'done.md').read_text()

        for text in (comment, notice):
            self.assertIn('## Decisions\n\n- Owner answered: Q1? Rec: A — A: B', text)
            self.assertNotIn('## Questions', text)
            self.assertIn('## Owed\n\n- after merge: tell support', text, 'a real owed item stays')

        state = self.state()
        self.assertEqual(state['results']['plan']['questions'], [])
        self.assertFalse(state['approved'])

    def test_an_edited_question_line_counts_as_the_answer(self):
        comment = self.answered(lambda text: text.replace('1. Q1? Rec: A', '1. Q1? Go with B instead'))
        self.assertIn('- Owner answered: Q1? Rec: A — 1. Q1? Go with B instead', comment)

    def test_approve_without_an_answer_keeps_the_recommendation(self):
        comment = self.answered()
        self.assertIn('- Owner answered: Q1? Rec: A — the recommendation stands', comment)
        self.assertNotIn('## Questions', comment)

    def test_an_approval_without_a_snapshot_says_so(self):
        comment = self.answered(lambda text: (core.asked_plan(self.state()).unlink(), text + 'A: B\n')[1])
        self.assertIn('- Owner answered: Q1? Rec: A — approved, answer not recorded', comment)
        self.assertNotIn('## Questions', comment)

    def test_open_questions_from_later_stages_stay_open(self):
        comment = self.answered(**{'thing-01-implement': [dict(IMPLEMENT, result={'questions': ['Q2? Rec: B']})]})
        self.assertIn('## Questions\n\n- Q2? Rec: B\n', comment)
        self.assertNotIn('- Q1? Rec: A\n', comment)

    def test_the_system_prompt_files_a_question_once(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        argv = self.claude_calls('thing-01-plan')[0]['argv']
        prompt = argv[argv.index('--append-system-prompt') + 1]
        self.assertNotIn('an owner answer', prompt)
        self.assertIn('never also in `owed`', prompt)

    def test_step_and_until_stop_where_asked(self):
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--step'), 0)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('implement', 'ready'))
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertEqual(self.state()['stage'], 'rebase')
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertIn('already past implement', self.output)
        self.assertEqual(self.main(FEATURE, '--until', 'review'), 0)
        self.assertEqual(self.state()['stage'], 'respond')
        self.assertEqual([call['name'] for call in self.claude_calls()],
                         ['thing-01-plan', 'thing-01-implement', 'thing-01-review-1'])

    # ------------------------------------------------------------------------------------------ gates

    def test_red_gate_resumes_the_same_session_with_the_failure(self):
        self.happy_path(**{'thing-01-implement': [IMPLEMENT, {}]})
        self.pnpm({'check': [{'code': 1, 'output': 'lint: no-unused-vars in thing.ts'}]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        first, fix = self.claude_calls('thing-01-implement')
        self.assertFalse(first['resume'])
        self.assertTrue(fix['resume'])
        self.assertEqual(fix['session'], first['session'])
        self.assertIn("runner's gates failed", fix['prompt'])
        self.assertIn('no-unused-vars', fix['prompt'])
        self.assertEqual(self.state()['stage'], 'rebase')
        log = (core.state_dir(REPO, FEATURE) / '01-gates.log').read_text()
        self.assertRegex(log, r'== \S+ check `pnpm check` → exit 1')
        self.assertIn('no-unused-vars', log)

    def test_gates_red_after_two_fixes_pause(self):
        self.happy_path(**{'thing-01-implement': [IMPLEMENT, {}, {}]})
        self.pnpm({'check': [{'code': 1, 'output': 'broken'}] * 3})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('implement', 'paused'))
        self.assertIn('after 2 fix attempts', state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-implement')), 3)
        self.assertIn('paused: implement gates red', self.notifications)

    def test_a_flaky_check_reruns_whole_and_is_noted(self):
        self.happy_path()
        self.pnpm({'test': [{'code': 1, 'output': 'timeout in thing.test.ts'}]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertEqual(self.pnpm_calls().count('test'), 2)
        self.assertIn('test failed, then passed on rerun 1 (flake?)', self.state()['notes'])
        self.assertEqual(len(self.claude_calls('thing-01-implement')), 1)

    def test_a_check_red_on_every_rerun_fails(self):
        self.happy_path(**{'thing-01-implement': [IMPLEMENT, {}]})
        self.pnpm({'test': [{'code': 1, 'output': 'real failure'}] * 2})
        self.main(FEATURE, '--until', 'implement')
        self.assertIn('`pnpm test` (test) failed (also on 1 rerun(s))', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_trailer_protected_files_and_merged_migration_edits_fail(self):
        bad = {'run': ['echo x >> packages/db/drizzle/0000_init.sql && echo y >> pnpm-lock.yaml && '
                       'python3 -c "import json; p=\'package.json\'; d=json.load(open(p)); '
                       'd[\'dependencies\']={\'left-pad\': \'1\'}; json.dump(d, open(p, \'w\'))" && git add -A && '
                       "git commit -qm 'fix: x' -m 'Co-Authored-By: Claude <noreply@anthropic.com>'"]}
        self.happy_path(**{'thing-01-implement': [bad, {}, {}]})
        self.main(FEATURE)
        prompt = self.claude_calls('thing-01-implement')[1]['prompt']

        for expected in ('attribution trailer', 'pnpm-lock.yaml changed', 'package.json: dependencies changed',
                         '0000_init.sql (M) exists on origin/main'):
            self.assertIn(expected, prompt)

    def test_a_commit_message_with_personal_text_fails(self):
        for message in ('see /home/someone/notes.txt', 'asked someone@example.com', 'noted in MEMORY.md',
                        'per ~/.claude/rules'):
            with self.subTest(message=message):
                self.assertTrue(core.PERSONAL_TEXT.search(message))

        for message in ('fix: Bump react@18.2.0', 'Co-authored-by: a <1+a@users.noreply.github.com>',
                        'docs: .claude/plans layout'):
            with self.subTest(message=message):
                self.assertFalse(core.PERSONAL_TEXT.search(message))

        bad = {'run': ["echo x > thing.txt && git add -A && git commit -qm 'fix: x' -m 'Seen in /home/someone/scratch.'"]}
        self.happy_path(**{'thing-01-implement': [bad, {}, {}]})
        self.main(FEATURE)
        self.assertIn('personal text', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_public_text_shortens_home_paths_and_hides_personal_emails(self):
        self.assertEqual(core.public_text('in /home/someone/a/b and /home/agent, ask x.y+z@example.org or '
                                          '1+b[bot]@users.noreply.github.com; react@18.2.0 @types/node'),
                         'in ~/a/b and ~, ask [email] or 1+b[bot]@users.noreply.github.com; react@18.2.0 @types/node')

    def test_a_renamed_workflow_counts_as_changed(self):
        moved = {'run': ["git mv .github/workflows/check.yml check.yml && git commit -qm 'chore: Move check'"]}
        self.happy_path(**{'thing-01-implement': [moved, {}, {}]})
        self.main(FEATURE)
        self.assertIn('.github/workflows/check.yml changed', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_gate_config_and_scripts_changes_are_flagged(self):
        scripts = {'run': ['python3 -c "import json; p=\'package.json\'; d=json.load(open(p)); '
                           'd[\'scripts\'][\'test\']=\'true\'; json.dump(d, open(p, \'w\'))" && echo {} > turbo.json && '
                           "git add -A && git commit -qm 'chore: Scripts'"]}
        self.happy_path(**{'thing-01-implement': [scripts]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        notes = ' '.join(self.state()['notes'])
        self.assertIn('⚑ gate-defining config changed', notes)
        self.assertIn('package.json scripts test', notes)
        self.assertIn('turbo.json', notes)

    def test_a_detached_head_fails_the_branch_gate(self):
        detach = {'run': IMPLEMENT['run'] + ['git checkout -q --detach']}
        back = {'run': [f'git checkout -q {BRANCH}']}
        self.happy_path(**{'thing-01-implement': [detach, back]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertIn(f'HEAD must be on {BRANCH} (it is on a detached HEAD)',
                      self.claude_calls('thing-01-implement')[1]['prompt'])
        self.assertEqual(self.state()['stage'], 'rebase')

    def test_uncommitted_work_fails_the_clean_gate(self):
        dirty = {'run': IMPLEMENT['run'] + ['echo probe > probe.txt']}
        self.happy_path(**{'thing-01-implement': [dirty, {'run': ['rm probe.txt']}]})
        self.main(FEATURE, '--until', 'implement')
        self.assertIn('?? probe.txt', self.claude_calls('thing-01-implement')[1]['prompt'])
        self.assertEqual(self.state()['stage'], 'rebase')

    def test_a_new_migration_is_flagged_for_data_loss(self):
        journal = ('python3 -c "import json; p=\'packages/db/drizzle/meta/_journal.json\'; d=json.load(open(p)); '
                   'd[\'entries\'].append({\'idx\': 1, \'when\': 2, \'tag\': \'0001_x\'}); json.dump(d, open(p, \'w\'))"')
        migration = {'run': ["printf 'ALTER TABLE \"t\" DROP COLUMN \"c\";\\n' > packages/db/drizzle/0001_x.sql && "
                             f"{journal} && git add -A && git commit -qm 'feat: Drop c'"]}
        self.happy_path(**{'thing-01-implement': [migration]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])
        self.assertIn('⚑ data loss in packages/db/drizzle/0001_x.sql: ALTER TABLE "t" DROP COLUMN "c";',
                      self.state()['notes'])

    def test_a_rewritten_journal_entry_fails(self):
        rewrite = ('python3 -c "import json; p=\'packages/db/drizzle/meta/_journal.json\'; d=json.load(open(p)); '
                   'd[\'entries\'][0][\'when\']=9; json.dump(d, open(p, \'w\'))" && git add -A && git commit -qm \'fix: j\'')
        self.happy_path(**{'thing-01-implement': [{'run': [rewrite]}, {}, {}]})
        self.main(FEATURE)
        self.assertIn('entries that exist on origin/main changed', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_a_stale_review_file_does_not_pass(self):
        write(self.fixture.step / 'review-1.md', 'old review\n')
        os.utime(self.fixture.step / 'review-1.md', (time.time() - 3600,) * 2)
        self.happy_path(**{'thing-01-review-1': [{}, REVIEW]})
        self.main(FEATURE)
        second = self.claude_calls('thing-01-review-1')[1]
        self.assertIn('was not updated by this stage', second['prompt'])
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        self.assertEqual((self.fixture.step / 'review-1.md').read_text(), 'findings\n')

    def test_only_the_stages_own_files_are_copied_out(self):
        greedy = {'run': PLAN['run'] + ['echo planted > {step}/pr.md', 'echo planted > {feature}/00-overview.md',
                                        'echo planted > {step}/review-1.md']}
        self.happy_path(**{'thing-01-plan': [greedy]})
        self.main(FEATURE, '--until', 'plan')
        self.assertTrue((self.fixture.step / 'plan.md').exists())
        self.assertFalse((self.fixture.step / 'pr.md').exists())
        self.assertFalse((self.fixture.step / 'review-1.md').exists())
        self.assertEqual((self.fixture.feature / '00-overview.md').read_text(), '# Thing\n')

    def test_leftover_detached_processes_end_with_the_vm(self):
        self.happy_path()
        self.pnpm({'check': [{'spawn': True}]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        pid = int((self.fixture.base / 'spawned.pid').read_text())
        deadline = time.monotonic() + 5

        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.1)

        self.assertFalse(alive(pid), 'the detached sleeper outlived its gate')

    def test_a_branch_moved_after_the_gates_is_refused(self):
        self.happy_path()
        quiesce = backend.quiesce
        raced = []

        def racing_quiesce(name):
            # a stray VM process commits after the checks ran, before the VM stops
            if 'test' in self.pnpm_calls() and not raced:
                raced.append(1)
                git(self.workspace(), 'commit', '-q', '--allow-empty', '-m', 'chore: stray')

            quiesce(name)

        with mock.patch.object(backend, 'quiesce', racing_quiesce):
            self.main(FEATURE, '--until', 'implement')

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('moved after the gates', state['reason'])
        self.assertIsNone(state['green_head'])

    # ------------------------------------------------------------------------------------------ tamper gate

    def test_a_new_only_always_fails(self):
        only = {'run': ["echo \"it.only('x', () => {})\" >> src/thing.test.ts && git add -A && git commit -qm 'test: x'"]}
        self.happy_path(**{'thing-01-implement': [only, {}, {}]})
        self.main(FEATURE)
        self.assertIn('`.only` added', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_a_skip_or_deleted_test_fails_unless_the_approved_plan_names_it(self):
        skip = {'run': ["echo \"it.skip('flaky', () => {})\" >> src/thing.test.ts && git add -A && "
                        "git commit -qm 'test: Skip flaky'"]}
        self.happy_path(**{'thing-01-implement': [skip, {}, {}]})
        self.main(FEATURE)
        self.assertIn('skipped/todo/fixme test was added', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_the_approved_plans_test_changes_section_allows_the_exact_path_and_flags_it(self):
        plan = {'run': ["printf '# Plan\\n\\n## Test changes\\n- skip `src/thing.test.ts` (flaky upstream)\\n' "
                        '> {step}/plan.md']}
        skip = {'run': ["echo \"it.skip('flaky', () => {})\" >> src/thing.test.ts && git rm -q --cached src/thing.test.ts"
                        " && git commit -qm 'test: Drop flaky' && git add -A && git commit -qm 'test: back'"]}
        self.happy_path(**{'thing-01-plan': [plan], 'thing-01-implement': [skip]})
        self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])
        self.assertTrue(any(note.startswith('⚑ test skipped (plan allows it): src/thing.test.ts')
                            for note in self.state()['notes']), self.state()['notes'])

    def test_the_agent_editing_the_plan_later_cannot_allow_a_skip(self):
        skip = {'run': ["printf '# Plan\\n\\n## Test changes\\n- src/thing.test.ts\\n' > {step}/plan.md && "
                        "echo \"it.skip('x', () => {})\" >> src/thing.test.ts && git add -A && git commit -qm 'test: x'"]}
        self.happy_path(**{'thing-01-implement': [skip, {}, {}]})
        self.main(FEATURE)
        self.assertIn('skipped/todo/fixme test was added', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_a_deleted_test_file_fails(self):
        delete = {'run': ["git rm -q src/thing.test.ts && git commit -qm 'test: Remove'"]}
        self.happy_path(**{'thing-01-implement': [delete, {}, {}]})
        self.main(FEATURE)
        self.assertIn('src/thing.test.ts: a test file was deleted', self.claude_calls('thing-01-implement')[1]['prompt'])

    def test_a_pattern_in_the_plans_test_changes_sends_the_plan_back(self):
        glob = {'run': ["printf '# Plan\\n\\n## Test changes\\n- moved: `src/old/**/*.test.ts`\\n' > {step}/plan.md"]}
        exact = {'run': ["printf '# Plan\\n\\n## Test changes\\n- moved: `src/old/a.test.ts` to `src/new/a.test.ts`\\n' "
                         '> {step}/plan.md']}
        self.happy_path(**{'thing-01-plan': [glob, exact]})
        self.main(FEATURE, '--until', 'plan')
        second = self.claude_calls('thing-01-plan')[1]
        self.assertTrue(second['resume'])
        self.assertIn('names a pattern (src/old/**/*.test.ts)', second['prompt'])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    # ------------------------------------------------------------------------------------------ pauses and resumes

    def test_blocked_pauses_and_the_rerun_resumes_with_the_answers(self):
        self.happy_path(**{'thing-01-plan': [BLOCKED, PLAN]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('Q1? Rec: A', state['reason'])
        self.assertIn('paused: plan blocked: needs a product call\n- Q1? Rec: A', self.notifications)
        self.main(FEATURE, '--until', 'plan')
        second = self.claude_calls('thing-01-plan')[1]
        self.assertTrue(second['resume'])
        self.assertIn('Unresolved questions', second['prompt'])
        self.assertIn(f'in {self.vm_step()}/', second['prompt'], 'the VM copy, not the host path')
        self.assertEqual(self.state()['stage'], 'implement')

    def test_a_blocked_plan_rerun_after_main_moved_plans_on_the_new_main(self):
        self.happy_path(**{'thing-01-plan': [BLOCKED, PLAN]})
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.move_main()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertTrue((self.workspace() / 'fresh.txt').exists(), 'the plan ran on the old main')
        self.assertOnTopOfRemoteMain()
        second = self.claude_calls('thing-01-plan')[1]
        self.assertTrue(second['resume'])
        self.assertIn('Unresolved questions', second['prompt'])
        self.assertIn('origin/main moved', second['prompt'])
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 2, 'setup runs again on the new main')

    def test_a_deleted_transcript_starts_fresh_with_the_pending_prompt_and_context(self):
        self.happy_path(**{'thing-01-plan': [BLOCKED, PLAN]})
        self.main(FEATURE)
        shutil.rmtree(self.fixture.sbx / SANDBOX / 'home/.claude/projects')
        self.main(FEATURE, '--until', 'plan')
        second = self.claude_calls('thing-01-plan')[1]
        self.assertFalse(second['resume'])
        self.assertTrue(second['prompt'].startswith('/plan-harden '))
        self.assertIn('Your earlier session of this stage is gone', second['prompt'])
        self.assertIn('Unresolved questions', second['prompt'])

    def test_a_lost_sandbox_is_recreated_from_the_host_ref(self):
        crash = {'run': IMPLEMENT['run'], 'no_result': True}
        self.happy_path(**{'thing-01-implement': [crash, {'no_result': True}, {}]})
        self.main(FEATURE, '--until', 'implement')
        self.assertIn('implement crash', self.state()['reason'])
        tip = self.ref()
        self.kill_leftovers()
        self.main(FEATURE, '--until', 'implement')
        self.assertEqual(git(self.workspace(), 'rev-parse', BRANCH), tip, 'the branch comes back from the host ref')
        self.assertIn(f'sandbox {SANDBOX} was gone: recreated from {REF}', self.state()['notes'])
        fresh = self.claude_calls('thing-01-implement')[-1]
        self.assertFalse(fresh['resume'])
        self.assertTrue(fresh['prompt'].startswith('/plan-implement '))
        self.assertIn('fix: Do the thing', fresh['prompt'], 'a fresh session gets the branch commits as context')
        self.assertIn(core.RESUME_INTERRUPTED, fresh['prompt'])
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])

    def test_a_vm_left_running_by_a_dead_run_is_stopped_before_the_stage_resumes(self):
        crash = {'run': IMPLEMENT['run'], 'no_result': True}
        self.happy_path(**{'thing-01-implement': [crash, {'no_result': True}, {}]})
        self.main(FEATURE, '--until', 'implement')
        self.assertIn('implement crash', self.state()['reason'])
        orphan = subprocess.Popen([str(self.fixture.bin / 'sbx'), 'exec', SANDBOX, '--', 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(orphan.kill)
        time.sleep(0.5)
        self.assertEqual(self.sandbox_status(), 'running')
        before = len(self.sbx_calls())
        self.main(FEATURE, '--until', 'implement')
        orphan.wait(timeout=10)  # the dead run's process is gone
        calls = self.sbx_calls()[before:]
        claude = next(index for index, call in enumerate(calls) if call[0] == 'exec' and 'claude' in call)
        self.assertIn(['stop', SANDBOX], calls[:claude], 'stopped before the stage resumes')
        self.assertTrue(self.claude_calls('thing-01-implement')[-1]['resume'], 'the same session resumes')
        self.assertIn(f'sandbox {SANDBOX} was left running by an earlier run: stopped it first', self.state()['notes'])

    def test_a_sandbox_remote_lost_to_a_vm_stop_is_healed_by_a_restart(self):
        real = backend.fetch_branch
        dropped = []

        def drop_once(name, source, *rest):
            if not dropped:
                # sbx's own 30 s auto-stop (or another run's stop) lands between ensure_running and the remote read.
                original = backend.ensure_running

                def stop_after(sandbox):
                    original(sandbox)
                    subprocess.run(['git', '-C', str(source), 'remote', 'remove', f'sandbox-{sandbox}'], check=True)
                    backend.ensure_running = original

                backend.ensure_running = stop_after
                self.addCleanup(setattr, backend, 'ensure_running', original)
                dropped.append(name)

            return real(name, source, *rest)

        with mock.patch.object(backend, 'fetch_branch', drop_once):
            self.published()

        self.assertEqual(dropped, [SANDBOX])

    def test_a_branch_fetched_out_of_a_sandbox_brings_no_tag(self):
        def tags(directory):
            return git(directory, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/tags')

        git(self.fixture.main, 'tag', 'v0.1')
        git(self.fixture.main, 'push', '-q', 'origin', 'v0.1')
        tagging = {'run': [IMPLEMENT['run'][0] + ' && git tag agent-made && git tag -f v0.1']}
        self.happy_path(**{'thing-01-implement': [tagging]})
        self.main(FEATURE, '--until', 'implement')
        self.assertTrue(self.ref())
        self.assertEqual(tags(self.fixture.clone), tags(self.fixture.origin),
                         'an agent-made or agent-moved tag never reaches the clean clone')

    def test_a_branch_fetched_out_of_a_sandbox_lands_in_the_runners_ref_only(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'implement')
        self.assertTrue(self.ref())
        self.assertIn(['upload-pack', SANDBOX, f'/sandbox/{SANDBOX}'], self.sbx_calls(),
                      "fetched through the remote's own uploadpack command")
        strays = git(self.fixture.clone, 'for-each-ref', '--format=%(refname)', f'refs/remotes/sandbox-{SANDBOX}',
                     'refs/sandboxes')
        self.assertEqual(strays, '', "the remote's own refspecs are not followed")

    def test_the_vm_fetches_from_the_host_clone_not_github(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        subprocess.run([str(self.fixture.bin / 'sbx'), 'exec', SANDBOX, '--', 'true'], check=True, capture_output=True)
        self.assertEqual(git(self.workspace(), 'remote', 'get-url', 'origin'), str(self.fixture.clone),
                         'still after a VM start, which resets origin')
        self.assertIn('refs/heads/main', git(self.workspace(), 'ls-remote', 'origin', 'refs/heads/main'))

    def test_a_failed_base_fetch_retries_then_pauses_and_never_branches_from_a_stale_base(self):
        self.happy_path()
        failed = subprocess.CompletedProcess([], 128, '', 'fatal: unable to access origin')

        with mock.patch.object(backend, 'refresh_base', return_value=failed):
            self.main(FEATURE, '--until', 'plan')
            state = self.state()
            self.assertEqual(state['status'], 'ready')
            self.assertTrue(state['reason'].startswith(f'retrying (1/3) after: fetching origin/main into {SANDBOX} '
                                                       'failed: fatal: unable to access origin'), state['reason'])
            self.assertGreater(state['not_before'], time.time() + 14 * 60)
            self.assertNotEqual(git_result(self.workspace(), 'rev-parse', '--verify', BRANCH).returncode, 0,
                                'no branch from a stale base')
            self.assertEqual(self.claude_calls(), [])

            for _ in range(3):
                self.main(FEATURE, '--until', 'plan')

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('fetching origin/main into', state['reason'])
        self.assertIn('unable to access origin', state['reason'].splitlines()[0])
        self.assertEqual(state['reason'].splitlines()[1],
                         f'fix: sbx exec -it {SANDBOX} bash; git fetch origin refs/heads/main')
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.notifications, ['base fetch failed, retrying in 15 min: fatal: unable to access origin',
                                              'paused: base fetch failed'])

    def test_a_vm_this_run_started_is_not_stopped(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        subprocess.run([str(self.fixture.bin / 'sbx'), 'exec', SANDBOX, '--', 'true'], check=True, capture_output=True)
        core.ACTIVE_SANDBOXES.add(SANDBOX)
        before = len(self.sbx_calls())
        core.ensure_sandbox(self.state())
        self.assertNotIn(['stop', SANDBOX], self.sbx_calls()[before:])
        self.assertEqual(self.sandbox_status(), 'running')

    def test_a_timed_out_stage_still_lands_its_commits_on_the_host(self):
        slow = {'run': IMPLEMENT['run'], 'sleep': 30}
        self.happy_path(**{'thing-01-implement': [slow]})
        stages = dict(core.STAGES, implement=dict(core.STAGES['implement'], hours=2 / 3600))

        with mock.patch.object(core, 'STAGES', stages):
            self.main(FEATURE, '--until', 'implement')

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('implement timeout', state['reason'])
        self.assertIn('fix: Do the thing', git(self.fixture.clone, 'log', '--format=%s', REF))
        self.assertEqual(self.sandbox_status(), 'stopped')

    def test_a_usage_limit_waits_for_the_reset_and_tick_resumes_the_same_session(self):
        self.happy_path(**{'thing-01-plan': [{'error': "You've hit your weekly limit", 'rate_limit_in': 3600}, PLAN]})
        self.assertEqual(self.main(FEATURE), 0)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('plan', 'ready'))
        self.assertIn('plan limit (seven_day) until', state['reason'])
        self.assertAlmostEqual(state['not_before'], time.time() + 3600 + core.LIMIT_MARGIN_SECONDS, delta=30)
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.assertTrue(any(message.startswith('plan limit until') for message in self.notifications))
        self.main('tick')
        self.assertEqual(self.spawned, [], 'tick waits for the reset')
        state['not_before'] = time.time() - 1
        self.save(state)
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.main(FEATURE, '--until', 'plan')
        first, second = self.claude_calls('thing-01-plan')
        self.assertTrue(second['resume'])
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(second['prompt'], core.RESUME_INTERRUPTED)
        self.assertEqual(self.state()['stage'], 'implement')
        self.assertIsNone(self.state()['not_before'])

    def test_a_limit_with_an_unknown_reset_waits_half_an_hour(self):
        self.script({'thing-01-plan': [{'error': "You've hit your session limit"}]})
        self.main(FEATURE)
        self.assertAlmostEqual(self.state()['not_before'], time.time() + core.LIMIT_UNKNOWN_WAIT_SECONDS, delta=30)

    def test_a_rejected_rate_limit_event_is_a_limit_whatever_the_wording(self):
        seen = {'mode': 'auto', 'result': {'is_error': True, 'result': 'Request refused'},
                'rate_limit': {'status': 'rejected', 'resetsAt': 5, 'rateLimitType': 'five_hour'}}
        outcome = core.classify(seen, False, 1, self.fixture.base / 'stage.log')
        self.assertEqual((outcome['kind'], outcome['resets_at'], outcome['window']), ('limit', 5, 'five_hour'))

    def test_a_crash_is_retried_once_by_resuming(self):
        self.happy_path(**{'thing-01-plan': [{'no_result': True}, PLAN]})
        self.main(FEATURE, '--until', 'plan')
        first, second = self.claude_calls('thing-01-plan')
        self.assertTrue(second['resume'])
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(second['prompt'], core.RESUME_INTERRUPTED)
        self.assertEqual(self.state()['stage'], 'implement')

    def test_an_ended_login_pauses_without_a_retry_and_names_the_fix(self):
        self.happy_path(**{'thing-01-plan': [{'login': 'Failed to authenticate.'}, PLAN]})
        self.main(FEATURE)
        state = self.state()
        fix = 'fix: pipeline login'
        self.assertEqual((state['stage'], state['status']), ('plan', 'paused'))
        self.assertEqual(state['reason'], f'Claude login ended\n{fix}')
        self.assertEqual(len(self.claude_calls('thing-01-plan')), 1)
        self.assertEqual(self.notifications, ['paused: Claude login ended'])
        self.main('status', '-v')
        self.assertIn(f'  {fix}\n', self.output)
        self.main(FEATURE, '--until', 'plan')
        first, second = self.claude_calls('thing-01-plan')
        self.assertTrue(second['resume'])
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(second['prompt'], core.RESUME_INTERRUPTED)
        self.assertEqual(self.state()['stage'], 'implement')

    def classify(self, **seen):
        log_path = self.fixture.base / 'stage.log'
        log_path.write_text('')
        return core.classify({'mode': 'auto', 'result': None, **seen}, False, 1, log_path)

    def test_each_login_wording_classifies_as_login_from_result_and_from_errors(self):
        forms = ['Failed to authenticate: this login reached its time limit and cannot be renewed',
                 'Failed to authenticate: OAuth session expired and could not be refreshed',
                 'Not logged in · Please run /login', 'Login expired · Please run /login',
                 'Failed to authenticate: OAuth token revoked']

        for form in forms:
            with self.subTest(form=form):
                in_result = {'subtype': 'success', 'is_error': True, 'result': form}
                in_errors = {'subtype': 'success', 'is_error': True, 'result': '', 'errors': [form]}
                self.assertEqual(self.classify(result=in_result)['kind'], 'login')
                self.assertEqual(self.classify(result=in_errors)['kind'], 'login')
                self.assertEqual(self.classify(mode=None, result=in_result)['kind'], 'login')

        refused = {'subtype': 'success', 'is_error': True, 'result': ''}
        self.assertEqual(self.classify(result=refused, login_refused=True)['kind'], 'login')
        rejected = {'status': 'rejected', 'resetsAt': 5, 'rateLimitType': 'five_hour'}
        self.assertEqual(self.classify(result=refused, login_refused=True, rate_limit=rejected)['kind'], 'login')

    def test_a_login_needs_an_errored_result(self):
        done = {'status': 'done', 'summary': 'ok', 'questions': [], 'flags': [], 'owed': [], 'deferred': []}
        recovered = {'subtype': 'success', 'is_error': False, 'result': 'ok', 'structured_output': done}
        self.assertEqual(self.classify(result=recovered, login_refused=True)['kind'], 'result')
        mentioned = dict(recovered, result='this login reached its time limit')
        self.assertEqual(self.classify(result=mentioned)['kind'], 'result')
        watch = {'subtype': 'success', 'is_error': True, 'result': 'the watch reached its time limit'}
        self.assertEqual(self.classify(result=watch)['kind'], 'crash')
        github = {'subtype': 'success', 'is_error': True, 'result': 'You are not logged into any GitHub hosts'}
        self.assertEqual(self.classify(result=github)['kind'], 'crash')
        self.assertEqual(self.classify(login_refused=True)['kind'], 'crash')

    def test_a_usage_limit_wins_over_a_login_wording(self):
        limit_text = {'subtype': 'success', 'is_error': True, 'result': "You've hit your weekly limit · Not logged in"}
        self.assertEqual(self.classify(result=limit_text)['kind'], 'limit')
        logged_out = {'subtype': 'success', 'is_error': True, 'result': 'Not logged in'}
        rejected = {'status': 'rejected', 'resetsAt': 5, 'rateLimitType': 'five_hour'}
        self.assertEqual(self.classify(result=logged_out, rate_limit=rejected)['kind'], 'limit')
        self.assertEqual(self.classify(result=dict(logged_out, api_error_status=429))['kind'], 'limit')

    def test_a_spent_budget_pauses_without_a_retry(self):
        self.happy_path(**{'thing-01-implement': [{'budget': True}, IMPLEMENT]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('implement', 'paused'))
        self.assertIn('spent its --max-budget-usd (total 61.5)', state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-implement')), 1)
        self.assertIn('paused: implement budget', self.notifications)

    def test_a_header_only_transcript_gets_a_new_session(self):
        self.happy_path(**{'thing-01-plan': [{'header_only': True, 'no_result': True}, PLAN]})
        self.main(FEATURE, '--until', 'plan')
        first, second = self.claude_calls('thing-01-plan')
        self.assertFalse(second['resume'])
        self.assertNotEqual(second['session'], first['session'])
        self.assertTrue(second['prompt'].startswith('/plan-harden '))
        self.assertEqual(self.state()['stage'], 'implement')

    def test_wrong_permission_mode_pauses(self):
        self.script({'thing-01-plan': [{'mode': 'default'}]})
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertIn("permission mode 'default'", self.state()['reason'])

    def test_a_session_on_another_model_pauses(self):
        self.script({'thing-01-plan': [{'model': 'claude-fable-5-1'}]})
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertIn("ran on 'claude-fable-5-1', not 'claude-opus-5-6'", self.state()['reason'])

    def test_revise_resumes_the_plan_session_with_the_feedback_prompt(self):
        self.happy_path(**{'thing-01-plan': [PLAN_ASKS, {'run': ["echo '# Plan v2' > {step}/plan.md"]}]})
        self.main(FEATURE)
        self.assertEqual(self.main('revise', FEATURE), 0)
        self.main(FEATURE, '--until', 'plan')
        second = self.claude_calls('thing-01-plan')[1]
        self.assertTrue(second['resume'])
        self.assertIn('## Feedback', second['prompt'])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_blocking_findings_in_the_last_review_round_wait_for_your_call(self):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Handle the edge'"] + RESPOND['run']}
        self.happy_path(**{'thing-01-respond-1': [fix],
                           'thing-01-review-2': [{'run': ['echo ok > {step}/review-2.md'], 'result': {'blocking': 2}}],
                           'thing-01-respond-2': [RESPOND]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('review', 'awaiting-approval'))
        self.assertIn('2 blocking finding(s)', state['reason'])
        self.assertIn(f'review round 2: 2 blocking finding(s) need your call\n→ pipeline approve {FEATURE}',
                      self.notifications)
        self.assertEqual(self.main('approve', FEATURE), 0)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['stage'], 'done', state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-review-2')), 1)
        flag = ('Owner approved: review round 2 still reported 2 blocking finding(s); the respond stage fixed them '
                'without another review')
        self.assertIn(flag, state['results']['review-2']['flags'])
        self.assertFalse(state['approved'])
        comment = next(iter(self.github.comments.values()))
        notice = (self.fixture.step / 'done.md').read_text()

        for text in (comment, notice):
            decisions = text.split('## Decisions\n\n', 1)[1].split('\n## ', 1)[0]
            self.assertIn(f'- {flag}', decisions.splitlines())

        self.assertFalse([note for note in self.notifications if 'Owner approved' in note])
        self.assertIn(f'- flags: {flag}', ' '.join(self.claude_calls('thing-01-respond-2')[0]['argv']))

    def test_interrupted_gates_do_not_reprompt_a_finished_stage(self):
        self.happy_path()
        checks = []

        original = core.gate_checks

        def gate_checks(state, context):
            checks.append(1)

            if len(checks) == 1:
                raise KeyboardInterrupt

            return original(state, context)

        gates = [gate_checks if gate is core.gate_checks else gate for gate in core.BRANCH_GATES]

        with mock.patch.object(core, 'BRANCH_GATES', gates):
            self.assertEqual(self.main(FEATURE, '--until', 'implement'), 130)
            self.assertEqual(self.state()['status'], 'paused')
            self.assertEqual(self.main(FEATURE, '--until', 'implement'), 0)

        self.assertEqual(len(self.claude_calls('thing-01-implement')), 1)
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])

    def test_sigterm_stops_the_stage_inside_the_vm_and_marks_it_resumable(self):
        self.happy_path(**{'thing-01-implement': [{'sleep': 30}]})
        timer = threading.Timer(4, os.kill, (os.getpid(), signal.SIGTERM))
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        self.assertEqual(self.main(FEATURE), 130)
        self.assertLess(time.monotonic() - started, 25)
        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertEqual(state['pending']['implement'], core.RESUME_INTERRUPTED)
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_DFL)
        self.assertIn(['exec', SANDBOX, '--', 'pkill', '-INT', '-x', 'claude'], self.sbx_calls())
        self.assertEqual(self.sandbox_status(), 'stopped')

    def test_a_runner_error_pauses_the_step(self):
        self.happy_path()

        with mock.patch.object(core, 'make_branch', side_effect=ValueError('boom')):
            self.assertEqual(self.main(FEATURE), 1, 'a runner error is a failed run')

        self.assertIn('runner error ValueError: boom', self.state()['reason'])
        self.assertIn('paused: runner error', self.notifications)

    # ------------------------------------------------------------------------------------------ provisioning

    def test_an_egress_leak_after_setup_pauses_before_any_stage(self):
        self.happy_path()

        with mock.patch.dict(os.environ, {'FAKE_EGRESS': 'open'}):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('egress canary: https://example.com is reachable', state['reason'])
        self.assertEqual(self.claude_calls(), [])

    def test_a_failed_egress_removal_pauses_at_once(self):
        self.happy_path()

        with mock.patch.dict(os.environ, {'FAKE_POLICY_RM_FAIL': '1'}):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('sbx policy rm registry.npmjs.org: error: rm failed', state['reason'])
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.notifications, ['paused: setup failed'])

    def test_a_failed_egress_removal_keeps_the_setup_error_in_the_pause(self):
        self.happy_path()
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}]})

        with mock.patch.dict(os.environ, {'FAKE_POLICY_RM_FAIL': '1'}):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('rm failed', state['reason'])
        self.assertIn('ERR_PNPM_OUTDATED_LOCKFILE', state['reason'])

    def test_a_failed_egress_allow_retries(self):
        self.happy_path()

        with mock.patch.dict(os.environ, {'FAKE_POLICY_ALLOW_FAIL': '1'}):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'ready', state['reason'])
        self.assertTrue(state['reason'].startswith('retrying (1/3) after: setup in the sandbox'), state['reason'])
        self.assertIn('allow failed', state['reason'])
        self.assertEqual(self.claude_calls(), [])

    def test_a_failed_setup_retries_three_times_then_pauses(self):
        self.happy_path()
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}] * 4})

        for attempt in (1, 2, 3):
            self.main(FEATURE, '--until', 'plan')
            state = self.state()
            self.assertEqual(state['status'], 'ready', state['reason'])
            self.assertTrue(state['reason'].startswith(f'retrying ({attempt}/3) after: setup in the sandbox (log: '
                                                       f".pipeline/{state['id']}-setup.log) failed: "), state['reason'])
            self.assertIn('ERR_PNPM_OUTDATED_LOCKFILE', state['reason'].splitlines()[0])
            self.assertGreater(state['not_before'], time.time() + 14 * 60)
            self.assertFalse(core.actionable(state), 'tick waits the 15 minutes')
            self.assertTrue(core.step_view(state, False, time.time())[1].startswith(
                f'retrying {attempt}/3: setup in the sandbox'))

        self.main(FEATURE, '--until', 'plan')
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('ERR_PNPM_OUTDATED_LOCKFILE', state['reason'].splitlines()[0])
        self.assertIn('(after 3 retries)', state['reason'])
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.notifications, ['setup failed, retrying in 15 min: ERR_PNPM_OUTDATED_LOCKFILE',
                                              'paused: setup failed'])

    def test_a_failed_setup_that_clears_on_the_retry_runs_the_stage(self):
        self.happy_path()
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}]})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.state()['status'], 'ready', self.state()['reason'])
        self.assertEqual(self.claude_calls(), [])
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 2)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_setup_prints_the_bytes_it_moved(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual([line for line in self.output.splitlines() if 'traffic' in line],
                         [f'  traffic {SANDBOX} setup: 540.0 MB down, 3.0 MB up'])

    def fake_vm(self, pid, name=None, written_bytes=None):
        """A VM shim in the fake /proc: its bundle's hostname is `name`, its io file has `written_bytes`."""
        entry = self.fixture.base / 'proc' / str(pid)
        entry.mkdir(parents=True)
        (entry / 'cmdline').write_bytes(b'/usr/libexec/docker-docklet\0-id\0x')
        (entry / 'cgroup').write_text('0::/user.slice/sbx.service\n')
        (entry / 'status').write_text('Name:\tshim\nVmHWM:\t1048576 kB\nVmSwap:\t2048 kB\n')
        bundle = self.fixture.base / 'bundles' / str(pid)
        bundle.mkdir(parents=True)

        if name:
            (bundle / 'config.json').write_text(json.dumps({'hostname': name}))

        (entry / 'cwd').symlink_to(bundle)

        if written_bytes is not None:
            (entry / 'io').write_text(f'rchar: 1\nwchar: 1\nread_bytes: 0\nwrite_bytes: {written_bytes}\n'
                                      'cancelled_write_bytes: 0\n')

    def three_vms(self):
        """This VM wrote 1000 MiB; another VM and an unnamed shim wrote other figures."""
        self.fake_vm(101, None, 5 * 2**20)
        self.fake_vm(102, 'pl-shop-other-01', 7 * 2**20)
        self.fake_vm(103, SANDBOX, 1000 * 2**20)

    def disk_lines(self):
        return [line for line in self.output.splitlines() if line.startswith('  disk ')]

    def test_the_disk_figure_is_this_vms_line_in_decimal_mb(self):
        lines = [{'name': None, 'written_mib': 5}, {'name': 'pl-shop-other-01', 'written_mib': 7}, {'name': SANDBOX},
                 {'name': SANDBOX, 'written_mib': 1000}]
        self.assertEqual(core.disk_written(lines, SANDBOX), '1049 MB written')
        self.assertEqual(core.disk_written([], SANDBOX), 'not read')
        self.assertEqual(core.disk_written(lines[1:2], SANDBOX), 'not read')
        self.assertEqual(core.disk_written(lines[:3], SANDBOX), 'not read')

    def test_a_stage_prints_what_its_vm_wrote_to_disk(self):
        self.happy_path()
        self.three_vms()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.disk_lines(), [f'  disk {SANDBOX} setup: 1049 MB written',
                                             f'  disk {SANDBOX} plan: 1049 MB written'])
        self.assertIn(f'  traffic {SANDBOX} setup: 540.0 MB down, 3.0 MB up\n  disk {SANDBOX} setup: 1049 MB written\n',
                      self.output)

    def test_a_gate_run_prints_its_own_disk_line(self):
        self.happy_path()
        self.three_vms()
        self.main(FEATURE, '--until', 'implement')
        lines = self.disk_lines()
        implement = lines.index(f'  disk {SANDBOX} implement: 1049 MB written')
        self.assertIn(f'  disk {SANDBOX} gates: 1049 MB written', lines[implement + 1:])

    def test_a_gate_run_whose_disk_sample_fails_prints_not_read_and_goes_on(self):
        self.happy_path()
        self.three_vms()

        with mock.patch.object(core.sbx_host, 'sample', side_effect=OSError('disk full')):
            self.main(FEATURE, '--until', 'implement')

        self.assertIn(f'  disk {SANDBOX} gates: not read\n', self.output)
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])

    def test_a_failed_disk_sample_prints_not_read_and_the_stage_goes_on(self):
        self.happy_path()
        self.three_vms()

        with mock.patch.object(core.sbx_host, 'sample', side_effect=OSError('disk full')):
            self.main(FEATURE, '--until', 'plan')

        self.assertIn(f'  disk {SANDBOX} plan: not read\n', self.output)
        self.assertIn('sampling VM peaks failed: disk full', self.errors)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_vm_without_a_disk_counter_prints_not_read(self):
        self.happy_path()
        self.fake_vm(103, SANDBOX)
        self.main(FEATURE, '--until', 'plan')
        self.assertIn(f'  disk {SANDBOX} plan: not read\n', self.output)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_vm_with_no_sampled_disk_line_prints_not_read(self):
        self.happy_path()
        self.fake_vm(102, 'pl-shop-other-01', 7 * 2**20)
        self.main(FEATURE, '--until', 'plan')
        self.assertIn(f'  disk {SANDBOX} plan: not read\n', self.output)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_setup_whose_bytes_cannot_be_read_still_runs_the_stage(self):
        self.happy_path()

        with mock.patch.dict(os.environ, {'FAKE_SBX_TRAFFIC_FAIL': '1'}):
            self.main(FEATURE, '--until', 'plan')

        self.assertIn(f'  traffic {SANDBOX} setup: not read\n', self.output)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def box_cache(self, mode=0o755, current=None):
        """The box's download cache for REPO: one fill behind `current` (or `current` pointing elsewhere), holding
        two files and a link that leaves it."""
        root = self.fixture.base / 'box-cache'
        fill = root / REPO / '20261208T170000'
        fill.mkdir(parents=True)
        (fill / 'deps.tar').write_text('deps')
        (fill / 'images.tar').write_text('images')
        (self.fixture.base / 'secret').write_text('secret')
        (fill / 'linked').symlink_to(self.fixture.base / 'secret')
        fill.chmod(mode)
        (fill.parent / 'current').symlink_to(current or fill.name)
        patcher = mock.patch.object(backend, 'REPO_CACHE', root)
        patcher.start()
        self.addCleanup(patcher.stop)

        return fill

    def cache_copies(self):
        target = f'{SANDBOX}:{backend.cache_dir(SANDBOX)}/'

        return sorted(Path(call[-2]).name for call in self.sbx_calls() if call[:1] == ['cp'] and call[-1] == target)

    def setup_environments(self):
        return [call[call.index('-e') + 1] if '-e' in call else None for call in self.sbx_calls()
                if call[:1] == ['exec'] and call[-1] == 'pnpm install --frozen-lockfile']

    def test_a_new_sandbox_gets_the_box_cache_and_setup_sees_where_it_is(self):
        self.happy_path()
        self.box_cache()

        with mock.patch.object(backend, 'copy_in', wraps=backend.copy_in) as copy_in:
            self.main(FEATURE, '--until', 'plan')

        vm_cache = Path(backend.cache_dir(SANDBOX))
        self.assertEqual(self.cache_copies(), ['deps.tar', 'images.tar'], 'each regular file once; never the link')
        self.assertEqual([call.kwargs for call in copy_in.call_args_list if call.args[2] == str(vm_cache)],
                         [{'timeout': core.CACHE_COPY_TIMEOUT_SECONDS}] * 2)
        self.assertEqual({path.name: path.read_text() for path in vm_cache.iterdir()},
                         {'deps.tar': 'deps', 'images.tar': 'images'})
        self.assertEqual(self.setup_environments(), [f'PIPELINE_CACHE={vm_cache}'])
        self.assertEqual(self.state()['notes'], [])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_setup_retry_does_not_copy_the_box_cache_again(self):
        self.happy_path()
        self.box_cache()
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}]})
        self.main(FEATURE, '--until', 'plan')
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertEqual(self.cache_copies(), ['deps.tar', 'images.tar'])
        self.assertEqual(self.setup_environments(), [f'PIPELINE_CACHE={backend.cache_dir(SANDBOX)}'] * 2)

    def test_without_a_box_cache_setup_runs_as_before(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        plain = [call for call in self.sbx_calls() if call != ['exec', SANDBOX, '--', 'cat', '/proc/net/dev']]
        self.assertEqual(self.cache_copies(), [])
        self.assertEqual(self.setup_environments(), [None])
        self.assertEqual(self.state()['notes'], [])
        named = ('PIPELINE_CACHE', backend.cache_dir(SANDBOX), str(backend.REPO_CACHE))
        self.assertFalse(any(name in ' '.join(call) for call in plain for name in named), 'no sbx call names the cache')

    def test_a_box_cache_link_that_leaves_its_folder_is_not_copied(self):
        self.happy_path()
        elsewhere = self.fixture.base / 'elsewhere'
        elsewhere.mkdir(mode=0o755)
        (elsewhere / 'deps.tar').write_text('not the cache')
        self.box_cache(current=elsewhere)
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.cache_copies(), [])
        self.assertEqual(self.setup_environments(), [None])
        self.assertEqual(len(self.state()['notes']), 1, self.state()['notes'])
        self.assertIn(f'the download cache was not handed to {SANDBOX}, setup downloads instead: ',
                      self.state()['notes'][0])
        self.assertIn('does not point at a folder inside', self.state()['notes'][0])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_box_cache_others_can_write_is_not_copied(self):
        self.happy_path()
        self.box_cache(mode=0o775)
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.cache_copies(), [])
        self.assertEqual(self.setup_environments(), [None])
        self.assertIn('must be yours and writable by you only', self.state()['notes'][0])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_failed_box_cache_copy_still_runs_setup(self):
        self.happy_path()
        self.box_cache()

        with mock.patch.dict(os.environ, {'FAKE_SBX_CP_FAIL': 'images.tar'}):
            self.main(FEATURE, '--until', 'plan')

        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 1)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertEqual(len(self.state()['notes']), 1, self.state()['notes'])
        self.assertIn(f'the download cache was not handed to {SANDBOX}, setup downloads instead: ',
                      self.state()['notes'][0])
        self.assertIn('connection reset by peer', self.state()['notes'][0])

    def cache_key(self, commands):
        git(self.fixture.other, 'pull', '-q')
        write(self.fixture.other / '.claude/pipeline.json', json.dumps(dict(PIPELINE_JSON, cache=commands), indent=2))
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'chore: name the box cache files')
        git(self.fixture.other, 'push', '-q', 'origin', 'main')

    def streams(self):
        return [call for call in self.sbx_calls() if call[:2] == ['exec', '-i']]

    def setup_log(self):
        return (core.state_dir(REPO, FEATURE) / f"{self.state()['id']}-setup.log").read_text()

    def test_a_named_box_cache_file_reaches_its_command_once(self):
        self.happy_path()
        fill = self.box_cache()
        content = bytes(range(256)) * 64
        (fill / 'deps.tar').write_bytes(content)
        self.cache_key({'deps.tar': 'mkdir -p node_modules && cat > node_modules/got.tar'})
        self.main(FEATURE, '--until', 'plan')
        workspace = Path(backend.WORKSPACE_TEMPLATE.format(name=SANDBOX))
        self.assertEqual((workspace / 'node_modules/got.tar').read_bytes(), content)
        self.assertEqual(len(self.streams()), 1)
        self.assertEqual(self.cache_copies(), [])
        self.assertEqual(self.setup_environments(), [None])
        self.assertEqual(self.state()['notes'], [])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_a_box_cache_command_runs_in_the_clone_before_setup_and_is_logged(self):
        self.happy_path()
        self.box_cache()
        command = 'echo "received $(wc -c)"'
        self.cache_key({'deps.tar': command})
        self.main(FEATURE, '--until', 'plan')
        calls = self.sbx_calls()
        stream = self.streams()[0]
        self.assertEqual(stream[stream.index('-w') + 1], backend.WORKSPACE_TEMPLATE.format(name=SANDBOX))
        prefixes = [call[:2] for call in calls]
        self.assertLess(len(prefixes) - 1 - prefixes[::-1].index(['policy', 'deny']), calls.index(stream),
                        'a cache command runs only after the egress lock')
        self.assertLess(calls.index(stream), prefixes.index(['policy', 'allow']))
        self.assertIn(f'cache deps.tar: {command} → exit 0\nreceived 4\n', self.setup_log())

    def test_a_failed_box_cache_command_leaves_a_note_and_the_next_file_still_goes(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'images.tar': 'echo broken >&2; exit 3', 'deps.tar': 'cat >/dev/null'})
        self.main(FEATURE, '--until', 'plan')
        notes = self.state()['notes']
        self.assertEqual(len(notes), 1, notes)
        self.assertIn(f'the download cache was not handed to {SANDBOX}, setup downloads instead: ', notes[0])
        self.assertIn('the command for images.tar exited 3: broken', notes[0])
        self.assertEqual([call[-1] for call in self.streams()], [backend.cache_command('echo broken >&2; exit 3'),
                                                                 backend.cache_command('cat >/dev/null')])
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 1)
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_box_cache_files_go_in_the_key_s_order_not_the_folder_s(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'images.tar': 'echo images', 'deps.tar': 'echo deps'})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual([call[-1] for call in self.streams()],
                         [backend.cache_command('echo images'), backend.cache_command('echo deps')])

    def test_a_box_cache_command_that_reads_nothing_ends_with_its_own_code(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'deps.tar': 'exit 3 # reads nothing'})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.streams()[0][-1], '(\nexit 3 # reads nothing\n)\ncode=$?; cat >/dev/null; exit $code')
        self.assertIn('the command for deps.tar exited 3', self.state()['notes'][0])

    def test_a_box_cache_file_that_cannot_be_opened_leaves_a_note(self):
        self.happy_path()
        gone = self.fixture.base / 'gone.tar'
        self.cache_key({'gone.tar': 'cat >/dev/null'})

        with mock.patch.object(backend, 'cache_files', return_value=([gone], None)):
            self.main(FEATURE, '--until', 'plan')

        notes = self.state()['notes']
        self.assertEqual(self.streams(), [])
        self.assertEqual(len(notes), 1, notes)
        self.assertIn(f'the download cache was not handed to {SANDBOX}, setup downloads instead: gone.tar: ', notes[0])
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 1)

    def test_a_name_the_box_cache_does_not_hold_does_nothing(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'missing.tar': 'cat >/dev/null'})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.streams(), [])
        self.assertEqual(self.state()['notes'], [])
        self.assertEqual(self.setup_environments(), [None])

    def test_a_box_cache_file_the_key_does_not_name_is_not_handed_over(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'deps.tar': 'cat >/dev/null'})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(len(self.streams()), 1)
        self.assertEqual(self.cache_copies(), [])
        self.assertFalse(any('images.tar' in ' '.join(call) or 'linked' in ' '.join(call) for call in self.sbx_calls()))

    def test_a_setup_retry_does_not_stream_the_box_cache_again(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({'deps.tar': 'cat >/dev/null'})
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}]})
        self.main(FEATURE, '--until', 'plan')
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertEqual(len(self.streams()), 1)
        self.assertEqual(self.setup_environments(), [None, None])

    def test_a_refused_box_cache_is_not_streamed(self):
        self.happy_path()
        self.box_cache(mode=0o775)
        self.cache_key({'deps.tar': 'cat >/dev/null'})
        self.main(FEATURE, '--until', 'plan')
        notes = self.state()['notes']
        self.assertEqual(self.streams(), [])
        self.assertEqual(len(notes), 1, notes)
        self.assertIn(f'the download cache was not handed to {SANDBOX}, setup downloads instead: ', notes[0])
        self.assertIn('must be yours', notes[0])

    def test_the_cache_key_without_a_box_cache_makes_no_stream(self):
        self.happy_path()
        self.cache_key({'deps.tar': 'cat >/dev/null'})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.streams(), [])
        self.assertEqual(self.state()['notes'], [])
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 1)

    def test_an_empty_cache_key_copies_the_box_cache_as_before(self):
        self.happy_path()
        self.box_cache()
        self.cache_key({})
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.cache_copies(), ['deps.tar', 'images.tar'])
        self.assertEqual(self.setup_environments(), [f'PIPELINE_CACHE={backend.cache_dir(SANDBOX)}'])
        self.assertFalse(any(call[:1] == ['exec'] and '-i' in call for call in self.sbx_calls()))
        self.assertEqual(self.state()['notes'], [])

    def test_a_failed_sandbox_create_retries_three_times_then_pauses(self):
        with mock.patch.dict(os.environ, {'FAKE_SBX_CREATE_FAIL': '1'}):
            for attempt in (1, 2, 3):
                self.main(FEATURE)
                state = self.state()
                self.assertEqual(state['status'], 'ready', state['reason'])
                self.assertTrue(state['reason'].startswith(f'retrying ({attempt}/3) after: sbx create {SANDBOX} '
                                                           'failed: error: create failed: no kvm'), state['reason'])
                self.assertGreater(state['not_before'], time.time() + 14 * 60)
                self.assertFalse(core.actionable(state), 'tick waits the 15 minutes')

            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('no kvm', state['reason'].splitlines()[0])
        self.assertIn('fix: sbx ls; sbx diagnose; pipeline template', state['reason'])
        self.assertEqual(self.notifications, ['sandbox create failed, retrying in 15 min: error: create failed: no kvm',
                                              'paused: sandbox create failed'])
        self.assertIsNone(self.sandbox_status())

    def test_a_queued_run_between_retries_does_not_reset_the_count(self):
        with mock.patch.dict(os.environ, {'FAKE_SBX_CREATE_FAIL': '1'}):
            self.main(FEATURE)
            self.usage(0.9)
            self.main(FEATURE)
            self.assertTrue(self.state()['reason'].startswith('queued: weekly usage 90%'), self.state()['reason'])
            self.usage(0.2)
            self.main(FEATURE)

        self.assertTrue(self.state()['reason'].startswith('retrying (2/3) after: sbx create'), self.state()['reason'])

    def test_an_existing_branch_on_github_is_never_silently_reused(self):
        git(self.fixture.other, 'checkout', '-q', '-b', BRANCH)
        git(self.fixture.other, 'commit', '-q', '--allow-empty', '-m', 'work of its own')
        git(self.fixture.other, 'push', '-q', 'origin', BRANCH)
        self.happy_path()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('plan', 'paused'))
        self.assertIn(f'branch {BRANCH} already exists on GitHub', state['reason'])
        self.assertEqual(self.claude_calls(), [])

    def test_a_leftover_github_branch_holding_nothing_of_its_own_is_replaced_from_fresh_main(self):
        git(self.fixture.other, 'push', '-q', 'origin', f'main:{BRANCH}')
        git(self.fixture.other, 'pull', '-q')
        write(self.fixture.other / 'fresh.txt', 'fresh\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'chore: fresh main')
        git(self.fixture.other, 'push', '-q', 'origin', 'main')
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        state = self.state()
        self.assertEqual(state['stage'], 'implement', state['reason'])
        self.assertTrue((self.workspace() / 'fresh.txt').exists(), 'the branch was reused instead of branched fresh')
        self.assertTrue(any(note.startswith(f'leftover GitHub branch {BRANCH}') for note in state['notes']))

    def test_a_feature_without_steps_or_with_duplicate_numbers_is_refused(self):
        write(self.fixture.plans / 'empty/00-overview.md', '# Empty\n')
        self.assertEqual(self.main('empty'), 1)
        write(self.fixture.feature / '01-twin/brief.md', '# twin\n')
        self.assertEqual(self.main(FEATURE), 1)

        with self.assertRaises(SystemExit) as refused:
            self.main('Bad_Name')

        self.assertEqual(refused.exception.code, 2)

    def test_a_missing_or_open_app_key_fails_before_anything_runs(self):
        self.fixture.key.chmod(0o644)
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('chmod 600', self.errors)
        self.fixture.key.unlink()
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('is missing', self.errors)
        self.assertEqual(self.sbx_calls(), [])
        self.assertFalse(core.state_file(REPO, FEATURE, '01').exists())

    # ------------------------------------------------------------------------------------------ rebase and rounds

    def test_main_moving_rebases_with_a_pre_rebase_host_ref(self):
        self.happy_path(**{'thing-01-implement': [{'run': IMPLEMENT['run'] + [move_main('more', 'other.txt')]}]})
        self.main(FEATURE)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        self.assertOnTopOfRemoteMain()
        backup = f"{REF}-pre-rebase-{time.strftime('%m%d')}"
        self.assertTrue(git(self.fixture.clone, 'rev-parse', '--verify', backup))
        self.assertIn(f'rebased onto origin/main (backup {backup})', self.state()['notes'])
        self.assertEqual(self.pnpm_calls().count('install --frozen-lockfile'), 2, 'setup runs again after a rebase')

    def test_a_clean_rebase_prints_its_own_disk_line(self):
        self.happy_path(**{'thing-01-implement': [{'run': IMPLEMENT['run'] + [move_main('more', 'other.txt')]}]})
        self.main(FEATURE)
        rebase = self.output.index(f'  disk {SANDBOX} rebase: not read\n')
        self.assertIn(f'  disk {SANDBOX} setup: not read\n', self.output[rebase:])

    def test_a_tag_named_like_the_base_does_not_stall_the_rebase(self):
        git(self.fixture.main, 'tag', 'main')
        git(self.fixture.main, 'push', '-q', 'origin', 'refs/tags/main')
        moving = move_main('more', 'other.txt').replace('push -q origin main', 'push -q origin HEAD:refs/heads/main')
        self.happy_path(**{'thing-01-implement': [{'run': IMPLEMENT['run'] + [moving]}]})
        self.main(FEATURE)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        self.assertOnTopOfRemoteMain()

    def test_rebase_conflict_resumes_implement_to_resolve_it(self):
        self.happy_path(**{'thing-01-implement': [{'run': IMPLEMENT['run'] + [move_main('main', 'thing.txt')]}, RESOLVE]})
        self.main(FEATURE)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        prompt = self.claude_calls('thing-01-implement')[1]['prompt']
        self.assertIn('conflicts', prompt)
        self.assertIn(f'{REF}-pre-rebase-', prompt)

    def test_a_blocked_rebase_resolver_gets_the_answers_on_rerun(self):
        self.happy_path(**{'thing-01-implement': [{'run': IMPLEMENT['run'] + [move_main('main', 'thing.txt')]},
                                                  BLOCKED, RESOLVE]})
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.main(FEATURE)
        third = self.claude_calls('thing-01-implement')[2]
        self.assertIn('Unresolved questions', third['prompt'])
        self.assertNotIn('conflicts', third['prompt'])
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        backups = git(self.fixture.clone, 'for-each-ref', '--format=%(refname)', f'{REF}-pre-rebase-*')
        self.assertEqual(len(backups.splitlines()), 1)

    def test_main_moving_during_respond_is_rebased_before_the_final_gates(self):
        respond = {'run': RESPOND['run'] + [move_main('late', 'late.txt')], 'result': RESPOND['result']}
        self.happy_path(**{'thing-01-respond-1': [respond]})
        self.main(FEATURE)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        self.assertOnTopOfRemoteMain()
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), self.ref())

    def test_respond_changing_source_triggers_a_scoped_rereview(self):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Handle the edge'"] + RESPOND['run']}
        self.happy_path(**{'thing-01-respond-1': [fix], 'thing-01-review-2': [{'run': ['echo ok > {step}/review-2.md']}],
                           'thing-01-respond-2': [RESPOND]})
        self.main(FEATURE)
        names = [call['name'] for call in self.claude_calls()]
        self.assertEqual(names, ['thing-01-plan', 'thing-01-implement', 'thing-01-review-1', 'thing-01-respond-1',
                                 'thing-01-review-2', 'thing-01-respond-2'])
        self.assertTrue(self.claude_calls('thing-01-review-2')[0]['prompt'].endswith(' 2 scoped'))
        self.assertEqual(self.state()['stage'], 'done')

    # ------------------------------------------------------------------------------------------ commands

    def test_approve_requires_a_step_awaiting_your_answer(self):
        self.assertEqual(self.main('approve', FEATURE), 1)

    def test_approve_revise_and_respond_fail_while_a_run_holds_the_feature(self):
        self.happy_path(**{'thing-01-plan': [PLAN_ASKS]})
        self.main(FEATURE)
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / f'logs/run-shop-{FEATURE}.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)

        for command in ('approve', 'revise', 'respond'):
            self.assertEqual(self.main(command, FEATURE), 1, command)
            self.assertIn('another pipeline process (pid ', self.errors)

        self.assertEqual(self.state()['status'], 'awaiting-approval')

    def test_status_shows_usage_slots_sandbox_and_the_next_command(self):
        write(self.fixture.plans / 'later/01-x/brief.md', '# x\n')
        self.happy_path(**{'thing-01-plan': [PLAN_ASKS]})
        self.main(FEATURE)
        self.main('status', '-v')
        self.assertIn('claude usage: weekly 20% · 5h 10%', self.output)
        self.assertIn('stages: 0 running of 2 (parallel 2, ceiling 2: config admission.slots) · kill switch off · drain off',
                      self.output)
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [awaiting-approval]', self.output)
        self.assertIn('sandbox stopped', self.output)
        self.assertIn(f'next: pipeline approve {FEATURE}', self.output)
        self.assertIn('shop/later 01-x: not started', self.output)
        state = self.state()
        state['status'] = 'closed'
        self.save(state)
        self.main('status', '-v')
        self.assertNotIn(f'shop/{FEATURE}', self.output)
        self.main('status', '-v', '--all')
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [closed]', self.output)

    def test_tick_starts_features_with_work_and_skips_running_or_waiting_ones(self):
        write(self.fixture.plans / 'waiting/01-x/brief.md', '# x\n')
        write(self.fixture.plans / 'busy/01-y/brief.md', '# y\n')
        waiting = core.new_state(REPO, 'waiting', '01')
        core.mark(waiting, 'awaiting-approval', 'answer me')
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / 'logs/run-shop-busy.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.assertEqual(self.main('tick'), 0)
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.assertIn(f'tick: started {FEATURE}', self.output)

    def test_tick_starts_the_oldest_queued_first(self):
        write(self.fixture.plans / 'newer/01-x/brief.md', '# x\n')
        newer = core.new_state(REPO, 'newer', '01')
        newer['history'] = [{'at': '2026-09-30T10:00:00', 'stage': 'plan', 'status': 'ready', 'reason': 'x'}]
        self.save(newer)
        older = self.state()
        older['history'] = [{'at': '2026-09-29T10:00:00', 'stage': 'plan', 'status': 'ready', 'reason': 'x'},
                            {'at': '2026-09-30T11:00:00', 'stage': 'plan', 'status': 'ready', 'reason': 'queued: y'}]
        self.save(older)
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE), (REPO, 'newer')])

    def test_a_running_step_whose_run_died_is_marked_and_resumed_by_tick(self):
        state = self.state()
        core.mark(state, 'running', 'implement running')
        self.main('status', '-v')
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [running?] no run holds the lock', self.output)
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / f'logs/run-shop-{FEATURE}.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.spawned.clear()
        self.main('status', '-v')
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [running] implement running', self.output)
        self.main('tick')
        self.assertEqual(self.spawned, [])

    def test_the_run_spawn_is_a_transient_systemd_unit(self):
        calls = []

        with mock.patch.object(core.subprocess, 'run', side_effect=lambda argv, **kwargs: calls.append(argv)):
            SPAWN(REPO, FEATURE)

        argv = calls[0]
        self.assertEqual(argv[:5], ['systemd-run', '--user', '--collect', '--quiet', '--unit'])
        self.assertRegex(argv[5], rf'^pipeline-run-shop-{FEATURE}-\d+$')
        self.assertIn('TimeoutStopSec=300', argv)
        self.assertIn('Wants=sbx.service', argv, 'a run at boot starts the capped daemon')
        self.assertIn('After=sbx.service', argv, 'and waits until it answers')
        self.assertEqual(argv[-5:], [core.PYTHON, str(core.PIPELINE_DIR / 'pipeline'), FEATURE, '--repo', REPO])

    def test_permission_denials_are_counted_on_the_pr_and_listed_in_done_md(self):
        self.happy_path(**{'thing-01-implement': [dict(IMPLEMENT, denials=[{'tool_name': 'Bash', 'tool_input': {
            'command': 'curl evil'}}])]})
        self.main(FEATURE)
        comment = next(iter(self.github.comments.values()))
        self.assertIn('Permission denials: 1 (details in done.md)', comment)
        self.assertNotIn('curl evil', comment)
        notice = (self.fixture.step / 'done.md').read_text()
        self.assertIn('implement: {"tool_name": "Bash"', notice)
        self.assertIn('## Usage', notice)

    def test_the_pr_comment_carries_project_facts_only_and_done_md_keeps_everything(self):
        respond = dict(RESPOND, result=dict(RESPOND['result'], flags=[
            '⚑ kept the old label', 'two lines\n## Learnings for memory\n- injected',
            'see /home/agent/code/x.ts, ask someone@example.com']))
        self.published(**{'thing-01-respond-1': [respond]})
        comment = next(iter(self.github.comments.values()))

        for expected in (core.EVIDENCE_MARKER, f'## Pipeline report: {FEATURE} {STEP}', '1 commit over', '1 review round,',
                         '## Decisions', '- kept the old label', '## Owed', 'after merge: pnpm db:migrate on shop',
                         '## Tests', '0 test cases added, 0 removed', '## CI', '0 CI fixes',
                         '- two lines ## Learnings for memory - injected', 'see ~/code/x.ts, ask [email]'):
            self.assertIn(expected, comment)

        for absent in ('⚑', '## Questions', '## Deferred', '- none', 'Permission denials', '(s)', '1 commits'):
            self.assertNotIn(absent, comment)

        for private in ('a trap worth remembering', 'Learnings for memory\n', 'Runner notes', 'MEMORY.md', '## Usage',
                        'weekly', '/home/', '@gmail'):
            self.assertNotIn(private, comment)

        notice = (self.fixture.step / 'done.md').read_text()

        for expected in ('- kept the old label', 'a trap worth remembering', '## Runner notes', 'MEMORY.md: 2 lines',
                         '## Usage', '## Permission denials'):
            self.assertIn(expected, notice)

        self.assertNotIn('## Decisions\n\n- ⚑', notice)

    def test_an_attribution_line_in_pr_md_never_reaches_the_pr(self):
        respond = dict(RESPOND, run=[
            "printf 'fix: Do the thing\\n\\nWhy it matters.\\nCo-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>\\n"
            "Keep this, Claude Code wrote nothing here.\\n\\n🤖 Generated with [Claude Code](https://claude.com/claude-code)"
            "\\n\\nNo migrations.\\n' > {step}/pr.md"])
        self.published(**{'thing-01-respond-1': [respond]})
        pull = self.github.pull(5)
        self.assertEqual((pull['title'], pull['body']),
                         ('fix: Do the thing', 'Why it matters.\nKeep this, Claude Code wrote nothing here.\n\n\nNo migrations.'))

    def test_later_stages_see_the_items_already_recorded_and_a_rerun_never_sees_its_own(self):
        owes = {'owed': ['before merge: reseed staging'], 'deferred': ['a wider rename']}
        self.happy_path(**{'thing-01-implement': [dict(IMPLEMENT, result=owes), {'result': owes}]})
        self.pnpm({'check': [{'code': 1, 'output': 'broken'}]})
        self.main(FEATURE)

        def prompts(name):
            return [' '.join(call['argv']) for call in self.claude_calls(name)]

        self.assertEqual(len(prompts('thing-01-implement')), 2, 'the red gate reruns implement')

        for prompt in prompts('thing-01-plan') + prompts('thing-01-implement'):
            self.assertNotIn('## Already recorded', prompt)

        review = prompts('thing-01-review-1')[0]

        for expected in ('## Already recorded for this step', '- owed: before merge: reseed staging',
                         '- deferred: a wider rename'):
            self.assertIn(expected, review)

        self.assertNotIn('- flags:', review)

    def test_agent_commits_are_authored_and_committed_by_the_app_bot(self):
        self.published()
        identities = git(self.fixture.origin, 'log', '--format=%an %ae%n%cn %ce', f'main..{BRANCH}').splitlines()
        self.assertTrue(identities)
        self.assertEqual(set(identities), {BOT})
        workspace_config = git(self.workspace(), 'config', '--local', '--list')
        self.assertIn('.insteadof=', workspace_config, 'origin still points at the host clone')

    def test_gc_drops_old_snapshots_refs_logs_and_orphan_sandboxes_of_merged_steps(self):
        old = int((time.time() - 20 * 86400) * 1000)
        new = int(time.time() * 1000)
        commit = git(self.fixture.main, 'rev-parse', 'HEAD')
        git(self.fixture.main, 'update-ref', f'refs/snapshots/shop/{old}-reset', commit)
        git(self.fixture.main, 'update-ref', f'refs/snapshots/shop/{new}-reset', commit)
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        subprocess.run(['sbx', 'create', '--name', 'pl-shop-gone-01', '--clone', 'claude', str(self.fixture.clone)],
                       check=True, capture_output=True)
        state = self.state()
        state['status'] = 'closed'
        self.save(state)
        old_log = core.state_dir(REPO, FEATURE) / '01-plan.log'
        os.utime(old_log, (time.time() - 20 * 86400,) * 2)
        old_bytes = old_log.read_bytes()
        write(core.state_dir(REPO, FEATURE) / '01-review-1.log', 'new\n')
        self.assertEqual(self.main('gc'), 0)
        refs = git(self.fixture.main, 'for-each-ref', '--format=%(refname)', 'refs/snapshots/')
        self.assertEqual(refs, f'refs/snapshots/shop/{new}-reset')
        self.assertFalse(old_log.exists())
        self.assertEqual(lzma.decompress((core.state_dir(REPO, FEATURE) / '01-plan.log.xz').read_bytes()), old_bytes)
        self.assertIn('compressed 1 logs', self.output)
        self.assertTrue((core.state_dir(REPO, FEATURE) / '01-review-1.log').exists())
        self.assertFalse((core.state_dir(REPO, FEATURE) / '01-review-1.log.xz').exists())
        self.assertTrue(core.state_file(REPO, FEATURE, '01').exists())
        self.assertEqual(git(self.fixture.clone, 'for-each-ref', 'refs/pipeline/'), '')
        self.assertIsNone(self.sandbox_status('pl-shop-gone-01'))
        self.assertIsNone(self.sandbox_status(), 'a closed step keeps no sandbox')

    def test_gc_leaves_a_private_key_log_raw_and_fails_on_a_different_xz(self):
        logs = self.archive_closed() / '.pipeline'
        key_log = logs / '01-plan.log'
        write(key_log, '-----BEGIN ' + 'RSA PRIVATE KEY-----\n')
        other = logs / '01-implement.log'
        write(other, 'mine\n')
        (logs / '01-implement.log.xz').write_bytes(lzma.compress(b'other\n'))

        for path in (key_log, other):
            os.utime(path, (time.time() - 20 * 86400,) * 2)

        self.assertEqual(self.main('gc'), 1)
        self.assertEqual(key_log.read_text(), '-----BEGIN ' + 'RSA PRIVATE KEY-----\n')
        self.assertEqual(other.read_text(), 'mine\n')
        self.assertEqual(lzma.decompress((logs / '01-implement.log.xz').read_bytes()), b'other\n')
        self.assertFalse((logs / '01-plan.log.xz').exists())
        self.assertIn(str(logs / '01-implement.log.xz'), self.errors)
        summary = next(line for line in self.output.splitlines() if line.startswith('dropped '))
        self.assertTrue(summary.endswith(f'; left raw (a private key inside): {key_log}'), summary)

    def archive_closed(self):
        """Closes step 01 and moves the feature into _archive/; returns that feature folder."""
        core.mark(self.state(), 'closed', 'merged as PR #5')
        archived = self.fixture.plans / '_archive' / FEATURE
        archived.parent.mkdir(exist_ok=True)
        os.rename(self.fixture.feature, archived)

        return archived

    def test_gc_ages_the_logs_of_archived_merged_steps(self):
        logs = self.archive_closed() / '.pipeline'
        write(logs / '01-plan.log', 'old\n')
        os.utime(logs / '01-plan.log', (time.time() - 20 * 86400,) * 2)
        write(logs / '01-review-1.log', 'new\n')
        self.assertEqual(self.main('gc'), 0, self.errors)
        self.assertFalse((logs / '01-plan.log').exists())
        self.assertEqual(lzma.decompress((logs / '01-plan.log.xz').read_bytes()), b'old\n')
        self.assertTrue((logs / '01-review-1.log').exists())
        self.assertTrue((logs / '01.json').exists())
        self.assertFalse(self.fixture.feature.exists(), 'gc wrote a ghost live folder')

    def test_gc_keeps_the_ref_and_sandbox_of_a_live_namesake_of_an_archived_feature(self):
        self.archive_closed()
        write(self.fixture.step / 'brief.md', '# 01 Thing again (brief)\n')
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertTrue(self.ref())
        self.assertEqual(self.main('gc'), 0, self.errors)
        self.assertTrue(self.ref(), 'gc dropped the live step ref')
        self.assertIsNotNone(self.sandbox_status(), 'gc removed the live step sandbox')

    def test_gc_names_a_broken_archived_feature_and_still_removes_orphans(self):
        state_path = self.archive_closed() / '.pipeline/01.json'
        state_path.write_text('{"broken')
        subprocess.run(['sbx', 'create', '--name', 'pl-shop-gone-01', '--clone', 'claude', str(self.fixture.main)],
                       check=True, capture_output=True)
        self.assertEqual(self.main('gc'), 1)
        self.assertIn(str(state_path), self.errors)
        self.assertIsNone(self.sandbox_status('pl-shop-gone-01'))
        self.assertIn('template prune:', self.output)

    def create_sandbox(self, name):
        subprocess.run(['sbx', 'create', '--name', name, '--clone', 'claude', str(self.fixture.main)],
                       check=True, capture_output=True)

    def test_gc_keeps_every_sandbox_of_a_repo_without_a_plans_folder(self):
        os.rename(self.fixture.plans, self.fixture.base / 'plans-aside')
        self.create_sandbox('pl-shop-gone-01')
        self.assertEqual(self.main('gc'), 1)
        self.assertIsNotNone(self.sandbox_status('pl-shop-gone-01'))
        self.assertIn(REPO, self.errors)
        self.assertIn('plans folder', self.errors)

    def test_gc_keeps_the_sandboxes_of_parked_and_reserved_name_features(self):
        write(self.fixture.plans / '_backlog/later/01-x/brief.md', '# x\n')
        write(self.fixture.plans / 'deferred/01-x/brief.md', '# x\n')

        for name in ('pl-shop-later-01', 'pl-shop-deferred-01', 'pl-shop-gone-01'):
            self.create_sandbox(name)

        self.assertEqual(self.main('gc'), 0, self.errors)
        self.assertIsNotNone(self.sandbox_status('pl-shop-later-01'))
        self.assertIsNotNone(self.sandbox_status('pl-shop-deferred-01'))
        self.assertIsNone(self.sandbox_status('pl-shop-gone-01'))

    def test_gc_holds_the_sandboxes_of_a_broken_parked_feature(self):
        write(self.fixture.plans / '_backlog/later/01-a/brief.md', '# a\n')
        write(self.fixture.plans / '_backlog/later/01-b/brief.md', '# b\n')

        for name in ('pl-shop-later-01', 'pl-shop-gone-01'):
            self.create_sandbox(name)

        self.assertEqual(self.main('gc'), 1)
        self.assertIn('step numbers used twice', self.errors)
        self.assertIsNotNone(self.sandbox_status('pl-shop-later-01'))
        self.assertIsNone(self.sandbox_status('pl-shop-gone-01'))

    def test_gc_holds_the_repo_when_the_backlog_is_unreadable(self):
        write(self.fixture.plans / '_backlog/later/01-x/brief.md', '# x\n')
        self.create_sandbox('pl-shop-later-01')
        folders = adapter.feature_folders

        def unreadable_backlog(repo, root=None):
            if root is not None and root.name == '_backlog':
                raise PermissionError(13, 'Permission denied', str(root))

            return folders(repo, root)

        with mock.patch.object(adapter, 'feature_folders', side_effect=unreadable_backlog):
            self.assertEqual(self.main('gc'), 1)

        self.assertIn('Permission denied', self.errors)
        self.assertIsNotNone(self.sandbox_status('pl-shop-later-01'))

    def test_gc_keeps_a_sandbox_created_during_its_scan(self):
        listed = core.steps
        created = []

        def creating_steps(*arguments, **keywords):
            if not created:
                created.append(True)
                self.create_sandbox('pl-shop-late-01')

            return listed(*arguments, **keywords)

        with mock.patch.object(core, 'steps', side_effect=creating_steps):
            self.assertEqual(self.main('gc'), 0, self.errors)

        self.assertTrue(created)
        self.assertIsNotNone(self.sandbox_status('pl-shop-late-01'))

    def test_gc_stops_before_any_change_when_sbx_ls_fails(self):
        old = int((time.time() - 20 * 86400) * 1000)
        commit = git(self.fixture.main, 'rev-parse', 'HEAD')
        git(self.fixture.main, 'update-ref', f'refs/snapshots/shop/{old}-reset', commit)

        with mock.patch.object(backend, 'statuses', side_effect=backend.BackendError('sbx ls failed')):
            self.assertEqual(self.main('gc'), 1)

        self.assertIn('sbx ls failed', self.errors)
        self.assertEqual(git(self.fixture.main, 'for-each-ref', '--format=%(refname)', 'refs/snapshots/'),
                         f'refs/snapshots/shop/{old}-reset')

    def test_gc_and_template_refuse_while_the_capped_sbx_daemon_is_down(self):
        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.assertEqual(self.main('gc'), 1)
            self.assertEqual(self.main('template'), 1)
            self.assertEqual(self.main('template', 'prune'), 1)

        self.assertIn('sbx.service not active', self.errors)
        self.assertEqual(self.sbx_calls(), [], 'no sbx call autostarts an uncapped daemon')



class LogCompressionTest(unittest.TestCase):
    """core.compress_old_logs on a temp .pipeline/ folder."""

    def setUp(self):
        self.directory = Path(tempfile.mkdtemp(prefix='compress-test-')) / '.pipeline'
        self.directory.mkdir()
        self.addCleanup(shutil.rmtree, self.directory.parent)
        self.cutoff = time.time() - 14 * 86400

    def old(self, name, content):
        path = self.directory / name
        path.write_bytes(content)
        os.utime(path, (time.time() - 20 * 86400,) * 2)

        return path

    def compress(self):
        with mock.patch('sys.stderr', io.StringIO()) as errors:
            result = core.compress_old_logs(self.directory, '01', self.cutoff)

        self.errors = errors.getvalue()

        return result

    def test_an_old_log_becomes_an_xz_with_the_same_bytes(self):
        log = self.old('01-plan.log', b'line one\nline two\n')
        self.assertEqual(self.compress(), (1, 0, []))
        self.assertFalse(log.exists())
        self.assertEqual(lzma.decompress((self.directory / '01-plan.log.xz').read_bytes()), b'line one\nline two\n')

    def test_a_fresh_log_stays_raw(self):
        log = self.directory / '01-plan.log'
        log.write_bytes(b'fresh\n')
        self.assertEqual(self.compress(), (0, 0, []))
        self.assertEqual(log.read_bytes(), b'fresh\n')
        self.assertFalse((self.directory / '01-plan.log.xz').exists())

    def test_plan_copies_and_json_files_survive(self):
        kept = [self.old(name, b'keep\n') for name in ('01-plan.approved.md', '01-plan.asked.md', '01-x.json',
                                                         '01.json')]
        self.compress()

        for path in kept:
            self.assertEqual(path.read_bytes(), b'keep\n', path.name)

        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), sorted(path.name for path in kept))

    def test_token_shaped_strings_are_redacted(self):
        tokens = [prefix + 'A1b2C3d4E5f6G7h8I9j0K1l2' for prefix in ('ghp_', 'gho_', 'ghu_', 'ghs_', 'ghr_',
                                                                    'github_pat_', 'sk-' + 'ant-')]
        tokens += ['AK' + 'IA0123456789ABCDEF', 'AS' + 'IA0123456789ABCDEF']
        self.old('01-implement.log', ''.join(f'env {token} end\n' for token in tokens).encode())
        self.assertEqual(self.compress(), (1, 0, []))
        text = lzma.decompress((self.directory / '01-implement.log.xz').read_bytes()).decode()
        self.assertEqual(text, 'env … end\n' * len(tokens))

    def test_a_log_with_a_private_key_stays_raw(self):
        log = self.old('01-plan.log', ('x\n' + '-----BEGIN ' + 'OPENSSH PRIVATE KEY-----\n').encode())
        self.assertEqual(self.compress(), (0, 0, [log]))
        self.assertTrue(log.exists())
        self.assertFalse((self.directory / '01-plan.log.xz').exists())

    def test_an_existing_xz_with_other_content_keeps_both_and_fails(self):
        for existing in (lzma.compress(b'other\n'), b'not xz at all'):
            with self.subTest(existing=existing):
                log = self.old('01-plan.log', b'mine\n')
                target = self.directory / '01-plan.log.xz'
                target.write_bytes(existing)
                self.assertEqual(self.compress(), (0, 1, []))
                self.assertEqual(log.read_bytes(), b'mine\n')
                self.assertEqual(target.read_bytes(), existing)
                self.assertIn(str(target), self.errors)
                self.assertIn(f'compare them with xzcat {target} | diff - {log}, then delete the one you do not want',
                              self.errors)

    def test_an_existing_xz_with_the_same_content_finishes_the_job(self):
        log = self.old('01-plan.log', b'mine\n')
        (self.directory / '01-plan.log.xz').write_bytes(lzma.compress(b'mine\n'))
        self.assertEqual(self.compress(), (1, 0, []))
        self.assertFalse(log.exists())

    def test_an_xz_that_does_not_read_back_keeps_the_raw_log(self):
        log = self.old('01-plan.log', b'mine\n')

        with mock.patch.object(core.lzma, 'compress', return_value=b'not xz'):
            self.assertEqual(self.compress(), (0, 1, []))

        self.assertEqual(log.read_bytes(), b'mine\n')
        self.assertIn('does not read back', self.errors)

    def test_another_steps_log_is_untouched(self):
        other = self.old('02-plan.log', b'two\n')
        self.assertEqual(self.compress(), (0, 0, []))
        self.assertEqual(other.read_bytes(), b'two\n')
        self.assertFalse((self.directory / '02-plan.log.xz').exists())

    def test_a_failed_write_keeps_the_log_and_goes_on(self):
        first = self.old('01-plan.log', b'first\n')
        second = self.old('01-review-1.log', b'second\n')
        replace = os.replace

        def failing_once(source, destination):
            if str(destination).endswith('01-plan.log.xz'):
                raise OSError(28, 'No space left on device', str(destination))

            return replace(source, destination)

        with mock.patch.object(core.os, 'replace', side_effect=failing_once):
            self.assertEqual(self.compress(), (1, 1, []))

        self.assertEqual(first.read_bytes(), b'first\n')
        self.assertFalse(second.exists())
        self.assertTrue((self.directory / '01-review-1.log.xz').exists())
        self.assertEqual(sorted(path.name for path in self.directory.iterdir()), ['01-plan.log', '01-review-1.log.xz'])
        self.assertIn('No space left on device', self.errors)


class RulesStagingTest(unittest.TestCase):
    """backend.stage_rules and the rules part of backend.copy_kit, without a sandbox."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='rules-test-'))
        self.addCleanup(shutil.rmtree, self.base)
        self.home = self.base / 'home'
        (self.home / '.claude').mkdir(parents=True)
        patcher = mock.patch.object(backend, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_copy_in_gives_sbx_cp_its_timeout(self):
        done = subprocess.CompletedProcess([], 0, '', '')

        with mock.patch.object(backend, 'sh', return_value=done), mock.patch.object(backend, 'sbx') as sbx:
            backend.copy_in('vm', self.base / 'deps.tar', '/home/agent/.cache/pipeline', timeout=300)
            backend.copy_in('vm', self.base / 'CLAUDE.md', '/home/agent/.claude')

        self.assertEqual([call.kwargs['timeout'] for call in sbx.call_args_list], [300, 600])

    def test_stage_rules_follows_links_and_leaves_out_pycache(self):
        expected = write_rules(self.base, self.home / '.claude/rules')
        staging = self.base / 'staging'
        staging.mkdir()
        staged = backend.stage_rules(staging)
        self.assertEqual(staged, staging / 'rules')
        self.assertEqual([str(path) for path in staged.rglob('*') if path.is_symlink()], [])
        self.assertEqual([str(path) for path in staged.rglob('__pycache__')], [])
        self.assertEqual(relative_files(staged), set(expected))

        for relative, content in expected.items():
            self.assertEqual((staged / relative).read_text(), content, relative)

        (self.home / '.claude/rules').unlink()
        self.assertIsNone(backend.stage_rules(self.base / 'none'), 'no rules dir')
        write(self.home / '.claude/rules', 'not a dir\n')
        self.assertIsNone(backend.stage_rules(self.base / 'file'), 'a file named rules counts as none')

    def test_a_failed_rules_removal_stops_the_kit_copy(self):
        def fake_sh(name, script, **kwargs):
            if '.claude/rules' in script:
                return subprocess.CompletedProcess(['bash'], 1, '', 'rm: cannot remove: Permission denied\n')

            return subprocess.CompletedProcess(['bash'], 0, '', '')

        with mock.patch.multiple(backend, copy_in=mock.DEFAULT, write_file=mock.DEFAULT, sh=fake_sh,
                                 KIT=fixture_kit(self.base)):
            with self.assertRaises(backend.BackendError) as raised:
                backend.copy_kit('pl-x')

        self.assertIn('rules', str(raised.exception))
        self.assertIn('Permission denied', str(raised.exception))


class KitSourceTest(unittest.TestCase):
    """backend.kit_source and backend.stage_kit_tree: your own convention entries win, contract entries stay the kit's."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='kit-source-test-'))
        self.addCleanup(shutil.rmtree, self.base)
        self.home = self.base / 'home'
        (self.home / '.claude/skills').mkdir(parents=True)
        (self.home / '.claude/agents').mkdir(parents=True)
        self.kit = fixture_kit(self.base)
        patcher = mock.patch.multiple(backend, HOME=self.home, KIT=self.kit)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.skills = self.home / '.claude/skills'

    def test_a_contract_skill_is_always_the_kits(self):
        write(self.skills / 'plan-harden/SKILL.md', '# mine\n')
        self.assertEqual(backend.kit_source('skills', 'plan-harden'), self.kit / 'skills/plan-harden')
        write(self.skills / 'pipeline-feature/SKILL.md', '# mine\n')
        self.assertEqual(backend.kit_source('skills', 'pipeline-feature'), self.kit / 'skills/pipeline-feature')
        write(self.skills / 'deferred-sweep/SKILL.md', '# mine\n')
        self.assertEqual(backend.kit_source('skills', 'deferred-sweep'), self.kit / 'skills/deferred-sweep')

    def test_your_own_convention_copy_wins(self):
        write(self.skills / 'commit-message/SKILL.md', '# mine\n')
        self.assertEqual(backend.kit_source('skills', 'commit-message'), self.skills / 'commit-message')
        write(self.home / '.claude/agents/web-researcher.md', '# mine\n')
        self.assertEqual(backend.kit_source('agents', 'web-researcher.md'), self.home / '.claude/agents/web-researcher.md')

    def test_a_link_into_the_kit_is_the_kits(self):
        (self.skills / 'wrap-up').symlink_to(self.kit / 'skills/wrap-up')
        self.assertEqual(backend.kit_source('skills', 'wrap-up'), self.kit / 'skills/wrap-up')
        (self.skills / 'pr-text').symlink_to(self.kit / 'skills/commit-message')
        self.assertEqual(backend.kit_source('skills', 'pr-text'), self.kit / 'skills/pr-text', 'any link into the kit')

    def test_a_link_to_a_dotfiles_dir_is_yours(self):
        write(self.base / 'dotfiles/commit-message/SKILL.md', '# dotfiles\n')
        (self.skills / 'commit-message').symlink_to(self.base / 'dotfiles/commit-message')
        self.assertEqual(backend.kit_source('skills', 'commit-message'), self.skills / 'commit-message')

    def test_a_dangling_link_a_loop_or_nothing_is_the_kits(self):
        (self.skills / 'wrap-up').symlink_to(self.base / 'nowhere')
        self.assertEqual(backend.kit_source('skills', 'wrap-up'), self.kit / 'skills/wrap-up')
        (self.skills / 'pr-text').symlink_to(self.skills / 'pr-text')
        self.assertEqual(backend.kit_source('skills', 'pr-text'), self.kit / 'skills/pr-text')
        self.assertEqual(backend.kit_source('skills', 'commit-message'), self.kit / 'skills/commit-message')

    def test_an_override_of_another_kind_and_a_dangling_link_stage_without_raising(self):
        write(self.skills / 'commit-message', '# a file, not a dir\n')
        (self.skills / 'wrap-up').symlink_to(self.base / 'nowhere')
        staging = self.base / 'staging'
        staging.mkdir()
        staged = backend.stage_kit_tree('skills', staging)
        self.assertTrue((staged / 'commit-message').is_file())
        self.assertEqual((staged / 'commit-message').read_text(), '# a file, not a dir\n')
        self.assertEqual(relative_files(staged / 'wrap-up'), relative_files(REAL_KIT / 'skills/wrap-up'))
        self.assertFalse((staged / 'wrap-up').is_symlink())


class PrTextCheckerTest(unittest.TestCase):
    """core.check_pr_text runs the pr-text check.py the VM got, as a command with a timeout."""

    GOOD = 'fix: Do the thing\n\nWhy it matters.\n\nNo migrations.\n'

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='pr-text-test-'))
        self.addCleanup(shutil.rmtree, self.base)
        self.home = self.base / 'home'
        self.own = self.home / '.claude/skills/pr-text'
        (self.home / '.claude/skills').mkdir(parents=True)
        patcher = mock.patch.object(backend, 'HOME', self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def own_checker(self, body):
        write(self.own / 'SKILL.md', '# my pr-text\n')
        write(self.own / 'check.py', 'import sys\n' + body)

    def test_the_kits_checker_passes_good_text_and_lists_problems(self):
        self.assertEqual(core.pr_text_checker(), backend.KIT / 'skills/pr-text/check.py')
        self.assertEqual(core.check_pr_text(self.GOOD), [])
        found = core.check_pr_text('no title')
        self.assertEqual(len(found), 1)
        self.assertTrue(found[0].startswith('pr.md breaks the pr-text format'), found)
        self.assertIn('line 1: the title is not', found[0])

    def test_non_ascii_text_reaches_the_checker_whole(self):
        self.assertEqual(core.check_pr_text('fix: Do the thing \u2014 caf\u00e9\n\nWhy it matters \u2014 caf\u00e9.\n\n'
                                            'No migrations.\n'), [])

    def test_your_own_checker_problems_are_listed(self):
        self.own_checker("print('line 1: house style')\nsys.exit(1)\n")
        self.assertEqual(core.pr_text_checker(), self.own / 'check.py')
        found = core.check_pr_text(self.GOOD)
        self.assertTrue(found[0].startswith('pr.md breaks the pr-text format'), found)
        self.assertTrue(found[0].endswith('\nline 1: house style'), found)

    def test_your_own_checker_can_pass_text_the_kit_rejects(self):
        self.own_checker("sys.exit(0)\n")
        self.assertEqual(core.check_pr_text('no title'), [])

    def test_your_own_checker_can_import_a_sibling_module(self):
        write(self.own / 'rules.py', "PROBLEMS = ['line 2: from rules']\n")
        self.own_checker("import rules\nprint('\\n'.join(rules.PROBLEMS))\nsys.exit(1)\n")
        self.assertIn('\nline 2: from rules', core.check_pr_text(self.GOOD)[0])

    def test_a_missing_own_checker_could_not_run(self):
        write(self.own / 'SKILL.md', '# my pr-text\n')
        found = core.check_pr_text(self.GOOD)
        self.assertIn(f'The PR text checker {self.own / "check.py"} could not run (exit 2', found[0])
        self.assertIn('It is your own pr-text skill', found[0])
        self.assertIn(f'move {self.own} aside, then ln -s {backend.KIT / "skills/pr-text"} {self.own.parent}/', found[0])

    def test_a_missing_checker_in_your_own_linked_skill_could_not_run(self):
        mine = self.base / 'dotfiles/pr-text'
        write(mine / 'SKILL.md', '# my pr-text\n')
        self.own.symlink_to(mine)
        found = core.check_pr_text(self.GOOD)
        self.assertIn('It is your own pr-text skill', found[0])
        self.assertIn(f'ln -sfn {backend.KIT / "skills/pr-text"} {self.own}', found[0])

    def test_a_crashing_checker_could_not_run(self):
        self.own_checker("1 / 0\n")
        found = core.check_pr_text(self.GOOD)
        self.assertIn('could not run (exit 1', found[0])
        self.assertIn('ZeroDivisionError', found[0])

    def test_a_crash_after_a_problem_keeps_the_problem_and_the_stderr(self):
        self.own_checker("print('line 1: house style', flush=True)\n1 / 0\n")
        found = core.check_pr_text(self.GOOD)
        self.assertTrue(found[0].startswith('pr.md breaks the pr-text format'), found)
        lines = found[0].splitlines()
        self.assertIn('line 1: house style', lines)
        self.assertTrue(lines[-1].startswith('check.py stderr: '), lines)
        self.assertIn('ZeroDivisionError', lines[-1])

    def test_a_hanging_checker_times_out(self):
        self.own_checker("import time\ntime.sleep(5)\n")
        started = time.monotonic()

        with mock.patch.object(core, 'PR_TEXT_TIMEOUT_SECONDS', 1):
            found = core.check_pr_text(self.GOOD)

        self.assertLess(time.monotonic() - started, 4)
        self.assertIn(f'The PR text checker {self.own / "check.py"} could not run (timed out after 1s)', found[0])


class SbxCallTest(RunnerCase):
    """What every sbx call gets from the runner."""

    def test_an_sbx_call_gets_the_clone_size_and_nothing_else_on_top_of_the_environment(self):
        with mock.patch.dict(os.environ, {'PATH': '/usr/bin', 'KEPT': 'yes'}, clear=True):
            self.assertEqual(backend.sbx_env(), {'PATH': '/usr/bin', 'KEPT': 'yes',
                                                 'DOCKER_SANDBOXES_CLONED_WORKSPACE_SIZE': '40g'})


    def test_a_daemon_older_than_the_client_names_the_unit_restart_in_a_checked_call(self):
        with mock.patch.dict(os.environ, {'FAKE_SBX_FAIL': STALE_DAEMON}):
            self.assertEqual(self.main('template'), 1)

        shown = self.output + self.errors
        self.assertIn(f'target: ? (host, auto): sbx template ls --json… exited 1: {RESTART_THE_UNIT}', shown)
        self.assertNotIn('sbx daemon restart', shown)
        self.assertNotIn('cannot prompt', shown)

    def test_a_daemon_older_than_the_client_names_the_unit_restart_in_an_unchecked_call(self):
        with mock.patch.dict(os.environ, {'FAKE_SBX_FAIL': STALE_DAEMON}):
            result = backend.sbx('stop', SANDBOX)

        self.assertEqual((result.returncode, result.stderr), (1, RESTART_THE_UNIT))

    def test_a_failure_that_only_warns_of_a_restart_keeps_sbxs_own_text(self):
        forced = f'{STALE_DAEMON.splitlines()[2]}\nerror: sandbox is busy'

        with mock.patch.dict(os.environ, {'FAKE_SBX_FAIL': forced}):
            result = backend.sbx('rm', '--force', SANDBOX)

        self.assertEqual((result.returncode, result.stderr.strip()), (1, forced))


class TemplateTest(RunnerCase):
    """The sandbox template: built when the host's Claude Code moved (auto), or waited for (manual, failed builds),
    pinned, and pruned."""

    def marker(self):
        return json.loads((self.fixture.base / 'logs/template-failed.json').read_text())

    def age_marker(self):
        path = self.fixture.base / 'logs/template-failed.json'
        marker = json.loads(path.read_text())
        marker['at'] -= core.TRANSIENT_WAIT_SECONDS + 60
        path.write_text(json.dumps(marker))

    def test_a_host_upgrade_builds_the_template_once_then_creates_from_it(self):
        self.templates(tag_of('2.1.284'))
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.builds(), [[]], 'one build, of the host version')
        self.assertEqual(self.created_from(), [TAG])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertIn('built template claude-2.1.285-node-24.21.0', ' '.join(self.state()['notes']))
        self.assertEqual(self.notifications, [], 'a successful build pings nobody')

    def test_a_run_waits_for_another_runs_build_instead_of_building_again(self):
        self.templates(tag_of('2.1.284'))
        self.happy_path()
        holding, waiting = threading.Event(), threading.Event()
        real = adapter.exclusive

        @contextlib.contextmanager
        def exclusive(name):
            if name == 'template' and threading.current_thread() is threading.main_thread():
                waiting.set()

            with real(name):
                yield

        def other_run():
            with real('template'):
                holding.set()
                waiting.wait(60)
                self.templates(tag_of('2.1.284'), TAG)  # the other run's build lands

        thread = threading.Thread(target=other_run)
        thread.start()
        self.assertTrue(holding.wait(10))

        with mock.patch.object(adapter, 'exclusive', exclusive):
            self.main(FEATURE, '--until', 'plan')

        thread.join(10)
        self.assertEqual(self.builds(), [], 'the check runs under the lock')
        self.assertEqual(self.created_from(), [TAG])

    def test_a_failed_build_holds_every_step_in_one_global_wait_and_heals(self):
        write(self.fixture.plans / 'other/01-x/brief.md', '# x\n')
        self.templates(tag_of('2.1.284'))
        self.happy_path()
        other = 'pl-shop-other-01'
        name = 'claude-2.1.285-node-24.21.0'
        self.addCleanup(subprocess.run, [str(self.fixture.bin / 'sbx'), 'rm', '--force', other],
                        env=dict(os.environ, FAKE_SBX_ROOT=str(self.fixture.sbx)), capture_output=True)

        with mock.patch.dict(os.environ, {'FAKE_BUILD_FAIL': '1'}):
            self.main(FEATURE, '--until', 'plan')
            self.main('other', '--until', 'plan')
            states = [self.state(), core.load_state(REPO, 'other', '01')]

            for state in states:
                self.assertEqual(state['status'], 'ready', state['reason'])
                self.assertTrue(state['reason'].startswith(
                    f'waiting for template {name}: build failed (1): ERROR: failed to solve'), state['reason'])
                self.assertFalse(core.actionable(state))

            self.assertEqual(len(self.builds()), 1, 'one build for both steps')
            self.assertEqual(self.notifications, [f'template {name} build failed (1): ERROR: failed to solve: process '
                                                  'did not complete successfully: exit code: 22; fix: pipeline '
                                                  'template build'])
            self.main(FEATURE, '--until', 'plan')
            self.assertEqual(len(self.builds()), 1, 'a fresh failure is not rebuilt')
            self.age_marker()
            self.main(FEATURE, '--until', 'plan')
            self.assertEqual((len(self.builds()), len(self.notifications)), (2, 1), 'the 2nd failure is quiet')
            self.age_marker()
            self.main('other', '--until', 'plan')
            self.assertEqual((len(self.builds()), len(self.notifications)), (3, 2), 'the 3rd failure pings again')
            self.assertIn('build failed (3)', self.notifications[-1])

        self.assertEqual([entry['status'] for entry in self.state()['history']
                          + core.load_state(REPO, 'other', '01')['history'] if entry['status'] == 'paused'], [])
        self.age_marker()
        self.main(FEATURE, '--until', 'plan')
        self.main('other', '--until', 'plan')
        self.assertEqual(len(self.builds()), 4)
        self.assertFalse((self.fixture.base / 'logs/template-failed.json').exists())
        self.assertEqual(self.created_from(), [TAG])
        self.assertEqual(self.created_from(other), [TAG])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])
        self.assertTrue(self.claude_calls('other-01-plan'), 'the other step runs too')

    def test_a_pinned_version_is_used_whatever_the_host_runs(self):
        self.configure(claude='2.1.284', build='auto')
        self.templates(tag_of('2.1.284'))
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.builds(), [])
        self.assertEqual(self.created_from(), [tag_of('2.1.284')])
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def test_manual_never_builds_and_waits_with_one_ping(self):
        self.configure(claude='2.1.283', build='manual')
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.main(FEATURE, '--until', 'plan')
        state = self.state()
        self.assertEqual(state['status'], 'ready')
        self.assertEqual(state['reason'], 'template claude-2.1.283-node-24.21.0 missing\nfix: pipeline template build')
        self.assertGreater(state['not_before'], time.time())
        self.assertEqual(self.builds(), [])
        self.assertEqual(self.notifications, ['template claude-2.1.283-node-24.21.0 missing: pipeline template build'])
        self.assertEqual(len(state['history']), 1, 'the repeated wait is not recorded again')

    def test_template_build_builds_the_given_version_and_lets_waiting_steps_resume(self):
        write(self.fixture.plans / 'other/01-x/brief.md', '# x\n')
        name = 'claude-2.1.286-node-24.21.0'
        waiting = self.state()
        waiting['not_before'] = time.time() + 900
        core.mark(waiting, 'ready', f'template {name} missing\nfix: pipeline template build')
        limited = core.load_state(REPO, 'other', '01')
        limited['not_before'] = time.time() + 900
        core.mark(limited, 'ready', 'plan limit (weekly) until Fri 10:00: x. Tick resumes it then.')
        core.write_template_marker({'tag': tag_of('2.1.286'), 'failures': 0, 'at': time.time(), 'error': ''})
        self.assertEqual(self.main('template', 'build', '2.1.286'), 0, self.errors)
        self.assertEqual(self.builds(), [['2.1.286']])
        self.assertIn(tag_of('2.1.286'), self.templates())
        self.assertIsNone(self.state()['not_before'])
        self.assertIsNotNone(core.load_state(REPO, 'other', '01')['not_before'], 'other waits stay')
        self.assertFalse((self.fixture.base / 'logs/template-failed.json').exists())
        self.assertIn(f'tick resumes: shop/{FEATURE} 01', self.output)
        self.assertEqual(self.main('template', 'build', 'latest'), 2)

        with mock.patch.dict(os.environ, {'FAKE_BUILD_FAIL': '1'}):
            self.assertEqual(self.main('template', 'build'), 1)

        self.assertIn('build failed (exit 1): ERROR: failed to solve', self.errors)

    def test_prune_keeps_the_target_and_every_sandboxs_image(self):
        old, older, scratch = tag_of('2.1.284'), tag_of('2.1.283'), tag_of('2.1.282')
        self.templates(old, TAG, older, scratch)
        write(self.fixture.sbx / 'docker-images.json', json.dumps(
            [tag.removeprefix('docker.io/library/') for tag in (old, TAG, scratch, tag_of('2.1.280'))]))

        for name, tag in ((SANDBOX, TAG), ('scratch', scratch)):
            subprocess.run(['sbx', 'create', '--name', name, '-t', tag, 'claude', str(self.fixture.main)], check=True,
                           capture_output=True)

        self.addCleanup(subprocess.run, ['sbx', 'rm', '--force', 'scratch'], capture_output=True)
        stale, fresh = (self.fixture.base / 'cache/pipeline-sandbox_claude-2.1.284-node-24.21.0.tar',
                        self.fixture.base / 'cache/pipeline-sandbox_claude-2.1.286-node-24.21.0.tar')
        write(stale, 'x' * 1000)
        write(fresh, 'y')
        os.utime(stale, (time.time() - 7200,) * 2)

        with mock.patch.dict(os.environ, {'FAKE_SBX_INSPECT_FAIL': 'scratch'}):
            self.assertEqual(self.main('template', 'prune'), 1)

        self.assertIn('removed nothing', self.errors)
        self.assertEqual(self.templates(), [old, TAG, older, scratch])
        self.assertTrue(stale.exists())
        self.assertEqual(self.main('template', 'prune'), 0, self.errors)
        self.assertEqual(self.templates(), [TAG, scratch], 'a non-pl- sandbox keeps its template too')
        self.assertEqual(sorted(call[2] for call in self.docker_calls() if call[:2] == ['image', 'rm']),
                         [tag.removeprefix('docker.io/library/') for tag in (tag_of('2.1.280'), older, old)])
        self.assertEqual(json.loads((self.fixture.sbx / 'docker-images.json').read_text()),
                         [tag.removeprefix('docker.io/library/') for tag in (TAG, scratch)])
        self.assertFalse(stale.exists())
        self.assertTrue(fresh.exists(), 'a tar a build may still be writing stays')
        self.assertIn('removed claude-2.1.280-node-24.21.0, claude-2.1.283-node-24.21.0, claude-2.1.284-node-24.21.0 '
                      'and 1 tar', self.output)

    def test_template_shows_host_policy_target_and_users(self):
        self.templates(tag_of('2.1.284'), TAG)
        subprocess.run(['sbx', 'create', '--name', SANDBOX, '-t', TAG, 'claude', str(self.fixture.main)], check=True,
                       capture_output=True)
        self.assertEqual(self.main('template'), 0, self.errors)
        self.assertIn('host: claude 2.1.285 · node 24.21.0', self.output)
        self.assertIn('policy: claude host · build auto', self.output)
        self.assertIn('target: claude 2.1.285 (host, auto) · loaded', self.output)
        self.assertIn('  claude-2.1.284-node-24.21.0  000000000000  1.1 GB  unused', self.output)
        self.assertIn(f'  claude-2.1.285-node-24.21.0  000000000001  1.1 GB  target · used by {SANDBOX}', self.output)


class HeadlessTest(RunnerCase):
    """What you see and do when a step stops: status, tick, ntfy and `--detach`."""

    def test_status_shows_the_cause_the_fix_the_detach_and_the_template(self):
        state = self.state()
        core.mark(state, 'paused', f'sbx create {SANDBOX} failed:\n✓ Git repository detected: /x\nerror: image '
                                   f'"{tag_of("2.1.287")}" is not cached locally and pull_policy=never')
        self.main('status', '-v')
        self.assertIn('template: claude 2.1.285 (host, auto) · loaded', self.output)
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [paused] sbx create {SANDBOX} failed: error: image '
                      f'"{tag_of("2.1.287")}" is not cached locally', self.output)
        self.assertIn(f'  next: pipeline {FEATURE} --detach\n', self.output)
        self.assertNotIn('  sandbox', self.output, 'no `sandbox none` for a step that never had one')
        state['not_before'] = time.time() + 900
        state['sandbox_ready'] = True
        core.mark(state, 'ready', 'retrying (1/3) after: base fetch failed: fatal: x\nfix: sbx exec -it x bash\n\ntail')
        self.templates(tag_of('2.1.284'))
        self.main('status', '-v')
        self.assertIn('template: claude 2.1.285 (host, auto) · MISSING (the next sandbox create builds it)', self.output)
        self.assertIn('  sandbox gone · not before', self.output)
        self.assertIn('  fix: sbx exec -it x bash\n', self.output)
        self.assertIn(f'  next: pipeline {FEATURE} --detach  (or wait for tick)', self.output)
        core.mark(state, 'running', 'plan running')
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / f'logs/run-shop-{FEATURE}.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.main('status', '-v')
        self.assertIn(f"  next: nothing (log: {self.fixture.base / 'logs'}/shop-{FEATURE}.out)", self.output)

    def test_detach_spawns_the_run_unless_it_would_do_nothing(self):
        held = []

        def spawn(repo, feature):
            held.append(core.locked(core.run_lock(repo, feature)))
            self.spawned.append((repo, feature))

        with mock.patch.object(core, 'spawn_feature_run', spawn):
            self.assertEqual(self.main(FEATURE, '--detach'), 0, self.errors)
            self.assertEqual(self.spawned, [(REPO, FEATURE)])
            self.assertEqual(held, [False], 'the child must be able to take the run lock')
            self.assertIn(f'run started in the background; log: {self.fixture.base}/logs/shop-{FEATURE}.out',
                          self.output)
            self.assertEqual(self.main(FEATURE, '--detach', '--until', 'plan'), 2)
            self.assertIn('drop --until/--step', self.errors)
            state = self.state()
            core.mark(state, 'awaiting-approval', 'The plan asks you')
            self.assertEqual(self.main(FEATURE, '--detach'), 1)
            self.assertIn(f'pipeline approve {FEATURE}', self.errors)
            core.mark(state, 'paused', 'x')
            (self.fixture.base / 'logs').mkdir(exist_ok=True)
            holder = subprocess.Popen(['flock', str(self.fixture.base / f'logs/run-shop-{FEATURE}.lock'), 'sleep',
                                       '60'], start_new_session=True)
            self.addCleanup(holder.kill)
            time.sleep(0.5)
            self.assertEqual(self.main(FEATURE, '--detach'), 1)
            self.assertIn('a run already holds', self.errors)
            holder.kill()
            holder.wait()
            write(self.fixture.base / 'logs/STOP', 'x\n')
            self.assertEqual(self.main(FEATURE, '--detach'), 1)
            self.assertIn('kill switch on', self.errors)

        self.assertEqual(self.spawned, [(REPO, FEATURE)])

    def test_tick_names_the_steps_waiting_on_you(self):
        write(self.fixture.plans / 'waiting/01-x/brief.md', '# x\n')
        core.mark(core.new_state(REPO, 'waiting', '01'), 'awaiting-approval', 'answer me')
        core.mark(self.state(), 'paused', 'x')
        self.main('tick')
        self.assertIn(f'tick: started nothing\ntick: waiting on you: shop/{FEATURE} 01 [paused], shop/waiting 01 '
                      '[awaiting-approval]', self.output)

    def test_a_runner_error_pings_its_first_line(self):
        self.happy_path()

        with mock.patch.object(core, 'make_branch', side_effect=core.PipelineError('git push failed:\nfatal: denied')):
            self.main(FEATURE)

        self.assertEqual(self.notifications, ['paused: error: git push failed: fatal: denied'])


class PublishTest(RunnerCase):
    """Publishing through the App: push the gate-green commit from the host clone, then the draft PR."""

    def test_a_green_step_is_pushed_from_the_host_and_opens_a_draft_pr(self):
        state = self.published()
        sha = self.ref()
        self.assertEqual((state['published_sha'], state['green_head']), (sha, sha))
        self.assertEqual(state['pr'], {'number': 5, 'url': 'https://example/pull/5', 'node_id': 'PR_5'})
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), sha)
        methods = [call for call in self.github.methods() if not call[1].endswith(('/installation', '/access_tokens'))]
        self.assertEqual(methods, [('GET', '/users/test-pipeline[bot]'), ('GET', '/repos/acme/shop/rules/branches/main'),
                                   ('GET', '/repos/acme/shop/pulls'), ('POST', '/repos/acme/shop/pulls'),
                                   ('POST', '/repos/acme/shop/issues/5/comments'),
                                   ('GET', '/repos/acme/shop/pulls/5'),
                                   ('GET', f'/repos/acme/shop/commits/{sha}/check-runs')])
        created = [body for method, path, _, body in self.github.calls if method == 'POST' and path.endswith('/pulls')][0]
        self.assertEqual(created, {'title': 'fix: Do the thing', 'head': BRANCH, 'base': 'main', 'body': 'Why it matters.\n\nNo migrations.',
                                   'draft': True})
        self.assertEqual({token for _, path, token, _ in self.github.calls
                          if not path.endswith(('/installation', '/access_tokens'))}, {'ghs_test'})
        token_request = [body for _, path, _, body in self.github.calls if path.endswith('/access_tokens')][0]
        self.assertEqual(token_request, {'repositories': ['shop']}, 'the token is scoped to the one repo')
        self.assertFalse(any(path.endswith('/requested_reviewers') for _, path in self.github.methods()),
                         'your review is requested only once CI is green')

    def test_a_symlinked_pr_text_is_never_read(self):
        secret = self.fixture.base / 'private.txt'
        write(secret, 'ssh private key\n')
        respond = {'run': [f"ln -s {secret} {{step}}/pr.md"]}
        self.happy_path(**{'thing-01-respond-1': [respond, respond, respond]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('respond', 'paused'), state['reason'])
        self.assertIn('not a regular file', state['reason'])
        self.assertFalse((self.fixture.step / 'pr.md').exists())
        self.assertFalse(any(method == 'POST' for method, _ in self.github.methods() if _ != '/app/installations/7/access_tokens'))
        self.assertEqual(self.origin_branch(), '')

    def test_a_token_in_the_pr_text_stops_the_publish(self):
        respond = {'run': [f"printf 'fix: Do the thing\\n\\n{FAKE_TOKEN}\\n\\nNo migrations.\\n' > {{step}}/pr.md"]}
        self.happy_path(**{'thing-01-respond-1': [respond]})
        self.main(FEATURE)
        self.assertIn('token-shaped string', self.state()['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_pr_text_that_breaks_the_format_resumes_respond_with_the_problems(self):
        malformed = {'run': ["printf 'fix: Do the thing\\n\\nCalls the `helper` now.\\n' > {step}/pr.md"]}
        self.published(**{'thing-01-respond-1': [malformed, RESPOND]})
        first, fix = self.claude_calls('thing-01-respond-1')
        self.assertEqual(fix['session'], first['session'])
        self.assertIn('pr.md breaks the pr-text format', fix['prompt'])
        self.assertIn('line 3: a backtick', fix['prompt'])
        self.assertIn('line 3: the last paragraph is not the migrations line', fix['prompt'])
        self.assertEqual(self.github.pull(5)['body'], 'Why it matters.\n\nNo migrations.', 'the fixed pr.md passes')

    def test_a_missing_pr_text_checker_fails_the_respond_gate(self):
        kit = fixture_kit(self.fixture.base)
        (kit / 'skills/pr-text/check.py').unlink()

        with mock.patch.object(backend, 'KIT', kit):
            self.happy_path(**{'thing-01-respond-1': [RESPOND] * 3})
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('respond', 'paused'), state['reason'])
        self.assertIn(f'The PR text checker {kit}/skills/pr-text/check.py could not run', state['reason'])
        self.assertIn('in the kit dir', state['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_your_own_pr_text_checker_runs_in_the_respond_gate(self):
        own = self.fixture.home / '.claude/skills/pr-text'
        write(own / 'SKILL.md', '# my pr-text\n')
        write(own / 'check.py', "import sys\nprint('line 1: house style')\nsys.exit(1)\n")
        self.happy_path(**{'thing-01-respond-1': [RESPOND] * 3})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('respond', 'paused'), state['reason'])
        _, fix, *_ = self.claude_calls('thing-01-respond-1')
        self.assertIn('pr.md breaks the pr-text format', fix['prompt'])
        self.assertIn('line 1: house style', fix['prompt'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_hanging_pr_text_checker_fails_the_respond_gate(self):
        own = self.fixture.home / '.claude/skills/pr-text'
        write(own / 'SKILL.md', '# my pr-text\n')
        write(own / 'check.py', 'import time\ntime.sleep(5)\n')

        with mock.patch.object(core, 'PR_TEXT_TIMEOUT_SECONDS', 1):
            self.happy_path(**{'thing-01-respond-1': [RESPOND] * 3})
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('respond', 'paused'), state['reason'])
        self.assertIn('timed out after 1s', state['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_the_pr_text_checker_ships_in_the_kit(self):
        self.assertEqual(core.pr_text_checker(), backend.KIT / 'skills/pr-text/check.py')
        self.assertTrue(core.pr_text_checker().is_file())
        self.assertIn('line 1: the title is not', core.check_pr_text('no title')[0])

    def test_a_planted_done_notice_symlink_is_replaced_not_written_through(self):
        victim = self.fixture.base / 'victim.txt'
        write(victim, 'yours\n')
        os.symlink(victim, self.fixture.step / 'done.md')
        self.published()
        self.assertEqual(victim.read_text(), 'yours\n')
        done = self.fixture.step / 'done.md'
        self.assertFalse(done.is_symlink())
        self.assertIn('## Decisions', done.read_text())

    def test_the_pr_title_and_body_are_redacted(self):
        respond = dict(RESPOND, run=["printf 'fix: Move /home/someone/x\\n\\nAsk someone@example.com.\\n\\nNo migrations.\\n' > {step}/pr.md"])
        self.published(**{'thing-01-respond-1': [respond]})
        pull = self.github.pull(5)
        self.assertEqual((pull['title'], pull['body']), ('fix: Move ~/x', 'Ask [email].\n\nNo migrations.'))

    def test_a_pr_that_already_exists_is_reused_and_its_text_resynced(self):
        self.github.pulls[9] = {'number': 9, 'html_url': 'https://example/pull/9', 'node_id': 'PR_9', 'state': 'open',
                                'draft': True, 'merged': False, 'mergeable': True, 'mergeable_state': 'clean',
                                'head': BRANCH, 'title': 'old', 'body': 'old'}
        state = self.published()
        self.assertEqual(state['pr']['number'], 9)
        self.assertEqual((self.github.pull(9)['title'], self.github.pull(9)['body']), ('fix: Do the thing', 'Why it matters.\n\nNo migrations.'))
        self.assertNotIn(('POST', '/repos/acme/shop/pulls'), self.github.methods())

    def test_an_env_file_in_the_diff_fails_the_branch_gate(self):
        leak = {'run': ["mkdir -p deploy && echo SECRET=1 > deploy/prod.env && git add -f deploy/prod.env && "
                        "echo code > thing.txt && git add -A && git commit -qm 'fix: Do the thing'"]}
        self.happy_path(**{'thing-01-implement': [leak]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('implement', 'paused'), state['reason'])
        self.assertIn('Env files in the diff: deploy/prod.env', self.claude_calls('thing-01-implement')[1]['prompt'])
        self.assertEqual(self.origin_branch(), '')

    def test_an_env_file_the_gates_missed_stops_the_publish(self):
        leak = {'run': ["mkdir -p deploy && echo SECRET=1 > deploy/prod.env && git add -f deploy/prod.env && "
                        "echo code > thing.txt && git add -A && git commit -qm 'fix: Do the thing'"]}
        self.happy_path(**{'thing-01-implement': [leak]})

        with mock.patch.object(core, 'BRANCH_GATES', [gate for gate in core.BRANCH_GATES if gate is not core.gate_secrets]):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('publish', 'paused'), state['reason'])
        self.assertIn('env files in the diff: deploy/prod.env', state['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_token_shaped_string_in_the_diff_resumes_the_stage_without_repeating_it(self):
        leak = {'run': [f"printf 'one\\ntoken = {FAKE_TOKEN}\\n' > thing.txt && git add -A && "
                        "git commit -qm 'fix: Do the thing'"]}
        fix = {'run': ["echo code > thing.txt && git commit -qam 'fix: Drop the token'"]}
        self.published(**{'thing-01-implement': [leak, fix]})
        first, resumed = self.claude_calls('thing-01-implement')
        self.assertTrue(resumed['resume'])
        self.assertIn('token-shaped string (a GitHub token or a private key) is on thing.txt:2', resumed['prompt'])
        self.assertNotIn(FAKE_TOKEN, resumed['prompt'])
        self.assertNotIn(FAKE_TOKEN, (core.state_dir(REPO, FEATURE) / '01-gates.log').read_text())

    def test_a_token_shaped_string_the_gates_missed_stops_the_publish(self):
        leak = {'run': [f"echo 'token = \"{FAKE_TOKEN}\"' > thing.txt && git add -A && "
                        "git commit -qm 'fix: Do the thing'"]}
        self.happy_path(**{'thing-01-implement': [leak]})

        with mock.patch.object(core, 'BRANCH_GATES', [gate for gate in core.BRANCH_GATES if gate is not core.gate_secrets]):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('publish', 'paused'), state['reason'])
        self.assertIn('token-shaped string (a GitHub token or a private key) on thing.txt:1', state['reason'])
        self.assertNotIn(FAKE_TOKEN, state['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_token_already_on_main_next_to_a_change_publishes(self):
        git(self.fixture.other, 'pull', '-q')
        write(self.fixture.other / 'keys.txt', f'token = {FAKE_TOKEN}\nold\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'chore: A fixture')
        git(self.fixture.other, 'push', '-q', 'origin', 'main')
        edit = {'run': ["sed -i 's/^old$/new/' keys.txt && git commit -qam 'fix: Do the thing'"]}
        self.published(**{'thing-01-implement': [edit]})

    def test_missing_review_rules_stop_the_publish_before_any_push(self):
        self.github.rules['main'] = [{'type': 'deletion'}]
        self.happy_path()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('publish', 'paused'))
        self.assertIn('no active rule requiring a code-owner-approved pull request', state['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_branch_that_moved_on_github_is_not_overwritten(self):
        self.published()
        git(self.fixture.other, 'fetch', '-q', 'origin')
        git(self.fixture.other, 'checkout', '-q', '-b', BRANCH, f'origin/{BRANCH}')
        write(self.fixture.other / 'by-hand.txt', 'hand\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'fix: By hand')
        git(self.fixture.other, 'push', '-q', 'origin', BRANCH)
        moved = git(self.fixture.other, 'rev-parse', 'HEAD')
        git(self.workspace(), 'commit', '-q', '--allow-empty', '-m', 'fix: Again')
        git(self.fixture.clone, 'fetch', '-q', str(self.workspace()), f'+{BRANCH}:{REF}')
        state = self.state()
        state['stage'], state['status'], state['green_head'] = 'publish', 'ready', self.ref()
        self.save(state)
        self.main(FEATURE)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), moved)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertIn(f'push of {BRANCH} refused', self.state()['reason'])

    def test_a_host_ref_that_is_not_the_gate_green_commit_is_never_published(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'respond')
        state = self.state()
        state['stage'], state['status'] = 'publish', 'ready'
        self.save(state)
        git(self.fixture.clone, 'update-ref', REF, f'{REF}~1')
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertIn('not at the gate-green', self.state()['reason'])
        self.assertEqual(self.origin_branch(), '')

    def test_a_workflow_change_on_main_after_the_last_rebase_is_rebased_in_before_the_push(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'respond')
        self.assertEqual(self.state()['stage'], 'publish')
        self.move_main('.github/workflows/ci.yml')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertOnTopOfRemoteMain()
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1, 'a clean rebase needs no fixer')
        self.assertTrue(any('rebased onto origin/main' in note for note in state['notes']), state['notes'])

    def test_a_move_on_main_without_a_workflow_change_publishes_without_a_rebase(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'respond')
        green = self.state()['green_head']
        self.move_main()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['published_sha'], green)

    def test_the_app_jwt_is_signed_by_the_key(self):
        app = adapter.load_config()['app']
        token = core.app_jwt(app)
        header, payload, signature = token.split('.')
        decode = lambda part: json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))  # noqa: E731
        self.assertEqual(decode(header), {'alg': 'RS256', 'typ': 'JWT'})
        self.assertEqual(decode(payload)['iss'], '42')
        self.assertLess(decode(payload)['exp'] - decode(payload)['iat'], 601)
        public = self.fixture.base / 'app.pub'
        subprocess.run(['openssl', 'rsa', '-in', str(self.fixture.key), '-pubout', '-out', str(public)],
                       capture_output=True, check=True)
        signature_file = self.fixture.base / 'sig.bin'
        signature_file.write_bytes(base64.urlsafe_b64decode(signature + '=' * (-len(signature) % 4)))
        verified = subprocess.run(['openssl', 'dgst', '-sha256', '-verify', str(public), '-signature', str(signature_file)],
                                  input=f'{header}.{payload}'.encode(), capture_output=True)
        self.assertEqual(verified.returncode, 0, verified.stderr)


class PullRequestLoopTest(RunnerCase):
    """After the publish: merge, close, conflicts, CI and your PR comments."""

    def test_a_merged_pr_closes_the_step_and_starts_the_next(self):
        write(self.fixture.feature / '02-other/brief.md', '# 02 Other\n')
        self.published(**{'thing-02-plan': [{'run': ["printf '# Plan 2\\n' > $HOME/plans/thing/02-other/plan.md"]}]})
        git(self.fixture.clone, 'update-ref', f"{REF}-pre-rebase-0101", REF)
        self.github.pull(5)['merged'] = True
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0)
        state = self.state()
        self.assertEqual(state['status'], 'closed', state['reason'])
        self.assertEqual(state['merged'], {'number': 5, 'url': 'https://example/pull/5'})
        self.assertIsNone(self.sandbox_status())
        self.assertEqual(git(self.fixture.clone, 'for-each-ref', 'refs/pipeline/thing/01*'), '')
        self.assertIn('closed: PR #5 merged', self.notifications)
        self.assertEqual(self.clicks[self.notifications.index('closed: PR #5 merged')], 'https://example/pull/5')
        self.assertEqual(self.state('02')['stage'], 'implement', self.state('02')['reason'])
        self.assertEqual(self.state('02')['branch'], 'agent/thing-02-other')

    def test_tick_resumes_a_step_paused_on_its_pr_only_once_you_merge_it(self):
        state = self.published()
        core.mark(state, 'paused', 'PR #5 now points at abc: someone else pushed')
        self.spawned.clear()
        self.main('tick')
        self.assertEqual(self.spawned, [], 'paused and unmerged: still yours')
        self.github.pull(5)['merged'] = True
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['status'], 'closed', self.state()['reason'])

    def test_a_merged_pr_waits_to_close_while_the_capped_sbx_daemon_is_down(self):
        self.published()
        self.github.pull(5)['merged'] = True
        calls = len(self.sbx_calls())

        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.assertEqual(self.main(FEATURE), 0)

        self.assertEqual(self.state()['status'], 'done', self.state()['reason'])
        self.assertEqual(self.sbx_calls()[calls:], [], 'removing the sandbox would autostart an uncapped daemon')
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['status'], 'closed', self.state()['reason'])
        self.assertIsNone(self.sandbox_status())

    def test_a_sandbox_left_by_a_failed_removal_on_merge_goes_on_the_next_tick(self):
        self.published()
        self.github.pull(5)['merged'] = True

        with mock.patch.dict(os.environ, {'FAKE_SBX_RM_FAIL': '1'}):
            self.assertEqual(self.main(FEATURE), 0)

        state = self.state()
        self.assertEqual(state['status'], 'closed', state['reason'])
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.assertTrue(any(f'sbx rm {SANDBOX} failed' in note and 'tick retries' in note for note in state['notes']),
                        state['notes'])
        calls = len(self.sbx_calls())

        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.main('tick')

        self.assertEqual(self.sbx_calls()[calls:], [], 'removing it now would autostart an uncapped daemon')
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.main('tick')
        self.assertIsNone(self.sandbox_status())
        self.assertIn(f'tick: removed leftover sandboxes of closed steps: {SANDBOX}', self.output)

    def test_tick_leaves_the_sandboxes_of_open_steps(self):
        self.published()
        self.main('tick')
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.assertNotIn('leftover', self.output)

    def test_an_open_pr_keeps_the_step_waiting(self):
        self.published()
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['status'], 'done')
        self.assertEqual(self.sandbox_status(), 'stopped')

    def test_a_pr_closed_unmerged_pauses_and_removes_the_sandbox(self):
        self.published()
        self.github.pull(5)['state'] = 'closed'
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'paused'))
        self.assertIn('closed unmerged: reopen it and re-run, or delete the feature', state['reason'])
        self.assertIsNone(self.sandbox_status())

    def test_a_failed_removal_on_an_unmerged_close_is_noted(self):
        self.published()
        self.github.pull(5)['state'] = 'closed'

        with mock.patch.dict(os.environ, {'FAKE_SBX_RM_FAIL': '1'}):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'paused'))
        self.assertTrue(any(f'sbx rm --force {SANDBOX}' in note for note in state['notes']), state['notes'])

    def test_ci_green_marks_the_pr_ready_and_requests_your_review_once(self):
        state = self.published()
        self.ci(state['published_sha'], 'success', 'success')
        self.main(FEATURE)
        self.assertFalse(self.github.pull(5)['draft'])
        requests = [body for method, path, _, body in self.github.calls if path.endswith('/requested_reviewers')]
        self.assertEqual(requests, [{'reviewers': ['reviewer1']}])
        self.assertTrue(any(message.startswith('✅ PR #5 · CI green · confidence') for message in self.notifications))
        self.assertEqual(self.clicks[-1], 'https://example/pull/5', 'tapping the ping opens the PR')
        self.assertIn('- green on', self.github.comments[1000])
        self.main(FEATURE)
        self.assertEqual(len([path for _, path in self.github.methods() if path.endswith('/requested_reviewers')]), 1)
        self.assertEqual(len([message for message in self.notifications if message.startswith('✅')]), 1)

    def test_a_refused_review_request_you_already_have_does_not_pause(self):
        state = self.published()
        self.github.refuse_review_request = True
        self.ci(state['published_sha'], 'success', 'success')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['ci']['reviewed'], state['published_sha'])
        self.assertTrue(any(message.startswith('✅ PR #5') for message in self.notifications))
        self.assertEqual(state['notes'], [], 'you are requested (by CODEOWNERS): nothing to note')

    def test_a_review_request_that_fails_outright_is_noted_not_paused(self):
        state = self.published()
        self.github.refuse_review_request = 'lost'
        self.ci(state['published_sha'], 'success', 'success')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertTrue(any('review request for reviewer1 failed' in note for note in state['notes']), state['notes'])

    def test_ci_still_running_waits(self):
        state = self.published()
        self.ci(state['published_sha'], 'success', None)
        self.main(FEATURE)
        self.assertTrue(self.github.pull(5)['draft'])
        self.assertEqual(self.state()['stage'], 'done')

    def test_ci_red_resumes_the_fixer_with_the_job_log_then_publishes_again(self):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix]})
        self.main(FEATURE)
        first = self.state()['published_sha']
        self.ci(first, 'success', 'failure')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        resumed = self.claude_calls('thing-01-respond-1')[1]
        self.assertTrue(resumed['resume'])
        self.assertIn('CI failed on the pull request', resumed['prompt'])
        self.assertIn('Error: expected 1 to be 2', resumed['prompt'])
        self.assertIn('trace each later step and assertion of every failing test against the source', resumed['prompt'])
        self.assertIn(('RAW', '/repos/acme/shop/actions/jobs/101/logs'), [call[:2] for call in self.github.calls])
        self.assertNotEqual(state['published_sha'], first)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertEqual(state['ci'], {'sha': state['published_sha'], 'fixes': 1, 'reviewed': None,
                                       'silent_pinged': False, 'reruns': 0, 'seen': []})
        self.ci(state['published_sha'], 'success', 'success')
        self.main(FEATURE)
        self.assertEqual(self.state()['ci']['reviewed'], state['published_sha'])

    def test_the_fixer_gets_the_failing_step_not_the_job_teardown(self):
        stamp = '2026-09-30T14:16:08.8128093Z '
        log = (f'{stamp}##[group]Run pnpm test:e2e\n{stamp}\x1b[31m  ✘ 73 route-smoke.spec.ts › staff admin\x1b[39m\n'
               f'{stamp}    Error: expect(page).toHaveTitle(expected) failed\n'
               f'{stamp}##[error]Process completed with exit code 1.\n'
               + ''.join(f'{stamp}Post job cleanup: container log line {index}\n' for index in range(2000)))
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = log
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix]})
        self.main(FEATURE)
        self.ci(self.state()['published_sha'], 'success', 'failure')
        self.main(FEATURE)
        prompt = self.claude_calls('thing-01-respond-1')[1]['prompt']
        self.assertIn('✘ 73 route-smoke.spec.ts › staff admin', prompt)
        self.assertIn('Error: expect(page).toHaveTitle(expected) failed', prompt)
        self.assertNotIn('Post job cleanup', prompt)
        self.assertNotIn('\x1b[', prompt)
        self.assertNotIn(stamp, prompt)

    def test_a_rerun_after_a_blocked_ci_fix_checks_ci_again(self):
        stuck = {'result': {'status': 'blocked', 'summary': 'the log shows no cause', 'questions': []}}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, stuck]})
        self.main(FEATURE)
        sha = self.state()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused', self.state()['reason'])
        self.ci(sha, 'success', 'success')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['ci']['reviewed'], sha, 'the rerun job is green: ready for review')
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 2, 'the fixer is not resumed with the old log')

    def test_a_rerun_after_a_blocked_ci_fix_that_is_still_red_resumes_the_fixer_with_the_new_log(self):
        stuck = {'result': {'status': 'blocked', 'summary': 'the log shows no cause', 'questions': []}}
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, stuck, fix]})
        self.main(FEATURE)
        sha = self.state()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.main(FEATURE)
        self.github.logs['/repos/acme/shop/actions/jobs/111/logs'] = 'FAIL e2e/route-smoke.spec.ts\n'
        self.ci(sha, 'success', 'failure')
        self.main(FEATURE)
        calls = self.claude_calls('thing-01-respond-1')
        self.assertEqual(len(calls), 3, self.state()['reason'])
        self.assertIn('FAIL e2e/route-smoke.spec.ts', calls[2]['prompt'])
        self.assertEqual(self.state()['ci']['fixes'], 2)

    def test_ci_red_after_main_moved_is_rebased_and_pushed_before_any_fix(self):
        before = self.published()['published_sha']
        self.move_main()
        self.ci(before, 'success', 'failure')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1, 'no fixer: CI judges the rebased branch')
        self.assertNotIn(('RAW', '/repos/acme/shop/actions/jobs/101/logs'), [call[:2] for call in self.github.calls])
        self.assertOnTopOfRemoteMain()
        self.assertNotEqual(state['published_sha'], before)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertEqual(state['ci']['fixes'], 0)
        self.assertTrue(any('rebased onto origin/main' in note for note in state['notes']), state['notes'])

    def test_a_rerun_after_a_blocked_ci_fix_rebases_onto_a_moved_main(self):
        stuck = {'result': {'status': 'blocked', 'summary': 'the log shows no cause', 'questions': ['Q1? Rec: A']}}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, stuck]})
        self.main(FEATURE)
        before = self.state()['published_sha']
        self.ci(before, 'success', 'failure')
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused', self.state()['reason'])
        self.move_main()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 2, 'the fixer is not resumed on the old base')
        self.assertOnTopOfRemoteMain()
        self.assertNotEqual(state['published_sha'], before)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertNotIn('respond-1', state['results'])
        self.assertNotIn('respond-1', state['pending'])
        self.assertNotIn('Q1?', self.github.comments[1000])
        self.assertNotIn('Q1?', (self.fixture.step / 'done.md').read_text())

    def test_a_ci_rebase_failed_in_setup_resumes_without_the_fixer(self):
        before = self.published()['published_sha']
        self.move_main()
        self.ci(before, 'success', 'failure')
        self.pnpm({'install --frozen-lockfile': [{'code': 1, 'output': 'ERR_PNPM_OUTDATED_LOCKFILE'}]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'ready', state['reason'])
        self.assertTrue(state['reason'].startswith('retrying (1/3) after: setup in the sandbox'), state['reason'])
        self.assertIn('ERR_PNPM_OUTDATED_LOCKFILE', state['reason'])
        self.assertTrue(state['post_rebase'], 'waits in the setup after the rebase')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)
        self.assertOnTopOfRemoteMain()
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertNotEqual(state['published_sha'], before)
        self.assertEqual(state['ci']['fixes'], 0)

    def test_a_stale_green_on_the_old_commit_is_ignored(self):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix]})
        self.main(FEATURE)
        first = self.state()['published_sha']
        self.ci(first, 'success', 'failure')
        self.main(FEATURE)
        self.github.check_runs[first] = [dict(run, conclusion='success') for run in self.github.check_runs[first]]
        self.main(FEATURE)
        self.assertTrue(self.github.pull(5)['draft'], 'green on the old commit says nothing about the new one')
        self.assertIsNone(self.state()['ci']['reviewed'])

    def test_ci_red_three_times_pauses(self):
        fix = {'run': ["echo again >> thing.txt && git add -A && git commit -qm 'fix: Try again'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix, fix]})
        self.main(FEATURE)

        for _ in range(3):
            self.ci(self.state()['published_sha'], 'failure', 'success')
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('CI is red on PR #5 after 2 fixes', state['reason'])
        self.assertNotIn('did not move', state['reason'], 'a log without a code frame says nothing about moving')
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 3)

    def red(self, log):
        """CI red on the published commit by `check`, this text its job log; then a run."""
        sha = self.state()['published_sha']
        self.ci(sha, 'failure', 'success')
        failed = next(run for run in self.github.check_runs[sha] if run['conclusion'] == 'failure')
        self.github.logs[f"/repos/acme/shop/actions/jobs/{failed['id']}/logs"] = log
        self.main(FEATURE)

    def test_a_failure_that_moves_on_every_fix_gets_up_to_five_fixes(self):
        fix = {'run': ["echo again >> thing.txt && git add -A && git commit -qm 'fix: Try again'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND] + [fix] * 5})
        self.main(FEATURE)

        for index in range(6):
            self.red(playwright_log(f'expect(step{index}).toBe(true);'))

        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertEqual(state['reason'], 'CI is red on PR #5 after 5 fixes (check).')
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 6)
        reasons = [entry['reason'] for entry in state['history']]
        self.assertIn('PR #5: CI red (check): fixing (2/2)', reasons)
        self.assertIn('PR #5: CI red (check): fixing (3/5, failure moved)', reasons)
        self.assertIn('PR #5: CI red (check): fixing (5/5, failure moved)', reasons)
        self.assertEqual(state['ci']['seen'], [[f'expect(step{index}).toBe(true);'] for index in range(5)])
        self.main('show', FEATURE)
        self.assertIn('(5/5 fixes)', self.output)

    def test_a_failure_back_after_two_fixes_pauses_though_its_line_number_and_neighbours_changed(self):
        fix = {'run': ["echo again >> thing.txt && git add -A && git commit -qm 'fix: Try again'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix, fix]})
        self.main(FEATURE)
        stuck = "expect(produced.status).toBe('in_production');"
        self.red(playwright_log(stuck, line=168, passing=3))
        self.red(playwright_log(stuck, line=168, passing=3))
        self.red(playwright_log(stuck, line=173, passing=7))
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertEqual(state['reason'], 'CI is red on PR #5 after 2 fixes (check): the failure did not move.')
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 3)

    def test_a_flaky_sibling_buys_one_more_fix_not_more(self):
        fix = {'run': ["echo again >> thing.txt && git add -A && git commit -qm 'fix: Try again'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix, fix, fix]})
        self.main(FEATURE)
        real, flaky = 'expect(order.status).toBe(1);', 'await expect(page.getByLabel(/existing rtu/i)).toBeAttached();'
        self.red(playwright_log('expect(first).toBe(1);'))
        self.red(playwright_log(real))
        self.red(playwright_log(real, flaky))
        self.assertEqual(self.state()['status'], 'done', self.state()['reason'])
        self.red(playwright_log(real))
        state = self.state()
        self.assertEqual(state['reason'], 'CI is red on PR #5 after 3 fixes (check): the failure did not move.')
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 4)

    def test_a_step_paused_before_failures_were_tracked_gets_a_third_fix_for_its_failure(self):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        state = self.published(**{'thing-01-respond-1': [RESPOND, fix]})
        state['ci'] = {key: value for key, value in state['ci'].items() if key != 'seen'} | {'fixes': 2}
        state['status'], state['reason'] = 'paused', 'CI is red on PR #5 after 2 fixes (check).'
        self.save(state)
        failing = "expect(produced.status).toBe('in_production');"
        self.red(playwright_log(failing))
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertIn('PR #5: CI red (check): fixing (3/5, failure moved)',
                      [entry['reason'] for entry in state['history']])
        self.assertEqual((state['ci']['fixes'], state['ci']['seen']), (3, [[failing]]))
        self.main('status', '-v')
        self.assertIn('PR #5 CI waiting (3/5 fixes)', self.output)

    def test_a_rerun_after_a_blocked_third_fix_resumes_the_fixer_for_the_same_failure(self):
        fix = {'run': ["echo again >> thing.txt && git add -A && git commit -qm 'fix: Try again'"]}
        stuck = {'result': {'status': 'blocked', 'summary': 'the log shows no cause', 'questions': []}}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, fix, fix, stuck, fix]})
        self.main(FEATURE)
        self.red(playwright_log('expect(first).toBe(1);'))
        self.red(playwright_log('expect(second).toBe(1);'))
        self.red(playwright_log('expect(third).toBe(1);'))
        self.assertEqual(self.state()['status'], 'paused', self.state()['reason'])
        self.assertEqual(self.state()['ci']['seen'], [['expect(first).toBe(1);'], ['expect(second).toBe(1);']],
                         'the blocked fix pushed nothing')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        calls = self.claude_calls('thing-01-respond-1')
        self.assertEqual(len(calls), 5)
        self.assertIn('expect(third).toBe(1);', calls[4]['prompt'])
        self.assertEqual(state['ci']['fixes'], 4)

    def test_no_ci_half_an_hour_after_the_push_pings_once(self):
        state = self.published()
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)
        self.main(FEATURE)
        self.main(FEATURE)
        self.assertEqual(len([message for message in self.notifications if 'no required check' in message]), 1)

    def test_a_required_check_that_never_starts_pings_once(self):
        state = self.published()
        self.ci(state['published_sha'], 'success')
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)
        self.main(FEATURE)
        self.main(FEATURE)
        pings = [message for message in self.notifications if 'no required check' in message]
        self.assertEqual(pings, ['PR #5: no required check (test) started in 30 min'])
        self.assertTrue(self.github.pull(5)['draft'])

    def queued(self, sha):
        """check and test waiting for a runner: a workflow run whose jobs no runner took yet."""
        jobs = [{'id': 100 + index, 'name': name, 'status': 'queued', 'conclusion': None, 'completed_at': None,
                 'steps': []} for index, name in enumerate(('check', 'test'))]
        self.actions(sha, {'id': 900, 'workflow_id': 1, 'status': 'queued', 'run_attempt': 1, 'check_suite_id': 9000},
                     jobs)

    @contextlib.contextmanager
    def runner_units(self, active, listed=True):
        """systemctl's answer for the ci-runner@ units, read by the real ci_units too: `--state=active` lists the unit
        when `active`, `--all` lists it when `listed`. Every other command runs."""
        real = subprocess.run

        def run(argv, *arguments, **options):
            if argv[:3] == ['systemctl', '--user', 'list-units']:
                if '--all' in argv:
                    text = f"ci-runner@1.service loaded {'active running' if active else 'inactive dead'} CI\n"

                    return subprocess.CompletedProcess(argv, 0, text if listed else '', '')

                return subprocess.CompletedProcess(argv, 0, 'ci-runner@1.service loaded active running CI\n'
                                                   if active else '', '')

            return real(argv, *arguments, **options)

        with mock.patch.object(core.subprocess, 'run', side_effect=run), mock.patch.object(core, 'ci_units', CI_UNITS):
            yield

    def test_checks_queued_with_no_ci_runner_unit_active_ping_once(self):
        state = self.published()
        self.queued(state['published_sha'])
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)

        with self.runner_units(active=False):
            self.main(FEATURE)
            self.main(FEATURE)

        self.assertEqual([message for message in self.notifications if 'PR #5' in message],
                         ['PR #5: required checks (check, test) queued for 30 min; no ci-runner unit is active '
                          '(`ci-runner status`)'])

    def test_checks_queued_with_no_ci_runner_installed_ping_once(self):
        state = self.published()
        self.queued(state['published_sha'])
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)

        with self.runner_units(active=False, listed=False):
            self.main(FEATURE)
            self.main(FEATURE)

        self.assertEqual([message for message in self.notifications if 'PR #5' in message],
                         ['PR #5: required checks (check, test) queued for 30 min'])

    def test_checks_queued_behind_a_busy_ci_runner_never_ping(self):
        state = self.published()
        self.queued(state['published_sha'])
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)

        with self.runner_units(active=True):
            self.main(FEATURE)

        self.assertEqual([message for message in self.notifications if 'PR #5' in message], [])
        self.assertEqual(self.state()['status'], 'done', self.state()['reason'])

    def test_a_pr_branch_pushed_by_someone_else_pauses_instead_of_trusting_the_old_ci(self):
        state = self.published()
        self.ci(state['published_sha'], 'success', 'success')
        git(self.fixture.other, 'fetch', '-q', 'origin')
        git(self.fixture.other, 'checkout', '-q', '-b', BRANCH, f'origin/{BRANCH}')
        write(self.fixture.other / 'by-hand.txt', 'hand\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'fix: By hand')
        git(self.fixture.other, 'push', '-q', 'origin', BRANCH)
        moved = git(self.fixture.other, 'rev-parse', 'HEAD')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn(f'PR #5 now points at {moved[:12]}', state['reason'])
        self.assertTrue(self.github.pull(5)['draft'], 'green on the old commit says nothing about the pushed one')
        self.assertFalse([path for _, path in self.github.methods() if path.endswith('/requested_reviewers')])
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), moved, 'never overwritten')
        git(self.fixture.other, 'push', '-q', '--force', 'origin', f"{state['published_sha']}:refs/heads/{BRANCH}")
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), 'handed back: a re-run polls again')
        self.assertEqual(state['ci']['reviewed'], state['published_sha'])

    def test_a_conflicting_pr_is_rebased_and_pushed_with_a_lease(self):
        self.published()
        before = self.state()['published_sha']
        git(self.fixture.other, 'pull', '-q')
        write(self.fixture.other / 'thing.txt', 'main\n')
        git(self.fixture.other, 'add', '-A')
        git(self.fixture.other, 'commit', '-qm', 'chore: main moved')
        git(self.fixture.other, 'push', '-q', 'origin', 'main')
        self.github.pull(5)['mergeable_state'] = 'dirty'
        self.script({'thing-01-respond-1': [RESPOND, RESOLVE]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertIn('conflicts', self.claude_calls('thing-01-respond-1')[1]['prompt'])
        self.assertOnTopOfRemoteMain()
        self.assertNotEqual(state['published_sha'], before)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])
        self.assertEqual(state['ci']['fixes'], 0)

    def test_a_null_mergeable_is_asked_again(self):
        self.published()
        pull = self.github.pull(5)
        pull['mergeable'] = None
        self.main(FEATURE)
        gets = [path for method, path in self.github.methods() if method == 'GET' and path == '/repos/acme/shop/pulls/5']
        self.assertEqual(len(gets), 3, 'one poll after the publish, then one plus a retry for the null')

    def comment(self, kind, body, login='reviewer1', stamp='2026-09-30T12:00:00Z', **extra):
        target = {'reviews': self.github.reviews, 'inline': self.github.inline,
                  'conversation': self.github.conversation}[kind]
        key = 'submitted_at' if kind == 'reviews' else 'created_at'
        target.setdefault(5, []).append(dict({'user': {'login': login}, 'body': body, key: stamp,
                                              'html_url': 'https://example/c'}, **extra))

    def test_respond_turns_your_pr_comments_into_the_next_round(self):
        self.published()
        self.comment('reviews', 'Rename the helper.', state='CHANGES_REQUESTED')
        self.comment('inline', 'Off by one here.', path='src/thing.ts', line=3)
        self.comment('conversation', 'Also update the docs.')
        self.comment('conversation', 'Bot noise', login='someone-else')
        self.assertEqual(self.main('respond', FEATURE), 0)
        review = (self.fixture.step / 'review-2.md').read_text()
        self.assertIn('Rename the helper.', review)
        self.assertIn('`src/thing.ts:3` Off by one here.', review)
        self.assertIn('Also update the docs.', review)
        self.assertNotIn('Bot noise', review)
        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['round']), ('respond', 'ready', 2))
        self.assertEqual(state['finals'], {'1': True, '2': True})
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.assertEqual(self.main('respond', FEATURE), 1, 'nothing new until the round ran')
        self.script({'thing-01-respond-2': [{'run': [
            "echo renamed >> thing.txt && git add -A && git commit -qm 'fix: Rename the helper'",
            "printf 'fix: Do the thing better\\n\\nNew body.\\n\\nNo migrations.\\n' > {step}/pr.md"]}]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        prompt = self.claude_calls('thing-01-respond-2')[0]['prompt']
        self.assertTrue(prompt.startswith(f"/review-respond {self.vm_step() / 'plan.md'} 2"))
        self.assertIn("holds the user's own comments on the pull request (PR #5)", prompt)
        self.assertEqual((self.github.pull(5)['title'], self.github.pull(5)['body']),
                         ('fix: Do the thing better', 'New body.\n\nNo migrations.'), 'the PR text is re-synced from pr.md')
        self.assertEqual(len(self.github.comments), 1, 'the evidence comment is edited in place')
        self.assertEqual(self.main('respond', FEATURE), 1)
        self.assertIn('no new comments from reviewer1', self.errors)
        self.comment('conversation', 'One more thing.', stamp='2026-09-30T13:00:00Z')
        self.assertEqual(self.main('respond', FEATURE), 0)
        self.assertEqual(self.state()['round'], 3)
        self.assertNotIn('Rename the helper.', (self.fixture.step / 'review-3.md').read_text())

    def test_respond_needs_a_done_step_with_an_open_pr(self):
        self.assertEqual(self.main('respond', FEATURE), 1)
        self.published()
        self.github.pull(5)['state'] = 'closed'
        self.assertEqual(self.main('respond', FEATURE), 1)


class StatePathTest(unittest.TestCase):
    """Config and state live outside the code dir (no fixture: the module defaults)."""

    def test_config_and_state_live_in_the_users_config_and_state_dirs(self):
        self.assertEqual(adapter.CONFIG, Path.home() / '.config/pipeline/config.json')
        self.assertEqual(adapter.LOGS, Path.home() / '.local/state/pipeline')
        self.assertIs(core.LOGS, adapter.LOGS)

        for path in (core.STOP_FLAG, core.USAGE, core.CLAUDE_LOGIN, core.CONTROL, core.TEMPLATE_FAILED,
                     core.UPKEEP_RESULT):
            self.assertEqual(path.parent, adapter.LOGS, path)


class ClassifyRunTest(unittest.TestCase):
    """Whether a red workflow run is the code's fault, from documented fields: the red job that ended first decides."""

    def kind(self, jobs, run=TIMEOUT_RUN, *others):
        return core.classify_run(jobs, run, [run, *others])[0]

    def test_a_check_outside_actions_or_without_jobs_is_code(self):
        self.assertEqual(core.classify_run(TIMEOUT_JOBS, None, []), ('code', None))
        self.assertEqual(self.kind([]), 'code')
        self.assertEqual(self.kind(None), 'code')

    def test_a_failed_step_is_code(self):
        kind, decider = core.classify_run(CODE_JOBS, CODE_RUN, [CODE_RUN])
        self.assertEqual((kind, decider['id']), ('code', 111824748686))

    def test_a_failed_step_is_fixed_while_its_run_still_runs(self):
        self.assertEqual(self.kind(CODE_JOBS, dict(CODE_RUN, status='in_progress')), 'code')

    def test_a_run_still_running_waits(self):
        self.assertEqual(self.kind(TIMEOUT_JOBS, dict(TIMEOUT_RUN, status='queued')), 'pending')
        self.assertEqual(self.kind([], dict(TIMEOUT_RUN, status='queued')), 'pending', 'a rerun before its jobs exist')
        self.assertEqual(self.kind(TIMEOUT_JOBS[1:], dict(TIMEOUT_RUN, status='in_progress')), 'pending')

    def test_a_run_with_no_red_job_left_is_code(self):
        self.assertEqual(self.kind(TIMEOUT_JOBS[1:]), 'code')
        self.assertEqual(self.kind([dict(TIMEOUT_JOBS[0], conclusion='action_required')]), 'code')

    def test_a_run_superseded_by_a_newer_one_still_running_on_the_commit_waits(self):
        newer = dict(SUPERSEDED_RUN, id=SUPERSEDED_RUN['id'] + 5, status='queued', check_suite_id=1)
        self.assertEqual(self.kind(SUPERSEDED_JOBS, SUPERSEDED_RUN, newer), 'superseded')
        self.assertEqual(self.kind(SUPERSEDED_JOBS, SUPERSEDED_RUN, dict(newer, status='completed')), 'infra',
                         'a newer run that finished already gave its own check runs')
        self.assertEqual(self.kind(SUPERSEDED_JOBS, SUPERSEDED_RUN, dict(newer, workflow_id=1)), 'infra')
        self.assertEqual(self.kind(SUPERSEDED_JOBS, SUPERSEDED_RUN, dict(newer, id=SUPERSEDED_RUN['id'] - 5)), 'infra')

    def test_a_job_that_ended_without_a_failed_step_is_infra(self):
        self.assertEqual(self.kind(TIMEOUT_JOBS), 'infra')
        self.assertEqual(self.kind(SUPERSEDED_JOBS, SUPERSEDED_RUN), 'infra')
        self.assertEqual(self.kind(NOT_ACQUIRED_JOBS, NOT_ACQUIRED_RUN), 'infra')
        self.assertEqual(self.kind(RUNNER_LOST_JOBS), 'infra')
        self.assertEqual(self.kind([dict(TIMEOUT_JOBS[0], conclusion='timed_out'), *TIMEOUT_JOBS[1:]]), 'infra')

    def test_the_red_job_that_ended_first_decides(self):
        kind, decider = core.classify_run(FAIL_FAST_JOBS, TIMEOUT_RUN, [TIMEOUT_RUN])
        self.assertEqual((kind, decider['name']), ('code', 'test (2)'), 'fail-fast cancelled its sibling after')
        kind, decider = core.classify_run(GATE_JOBS, TIMEOUT_RUN, [TIMEOUT_RUN])
        self.assertEqual((kind, decider['name']), ('infra', 'test'), 'the gate failed because test timed out')

    def test_why_is_the_failure_annotations_without_the_noise(self):
        self.assertEqual(core.ci_why(TIMEOUT_ANNOTATIONS, TIMEOUT_JOBS[0]),
                         'The job has exceeded the maximum execution time of 20m0s')
        self.assertEqual(core.ci_why(SUPERSEDED_ANNOTATIONS, SUPERSEDED_JOBS[0]),
                         'Canceling since a higher priority waiting request for check-refs/pull/238/merge exists')
        self.assertEqual(core.ci_why(CODE_ANNOTATIONS[:1], RUNNER_LOST_JOBS[0]), 'failure')
        self.assertEqual(core.ci_why([], NOT_ACQUIRED_JOBS[0]), 'cancelled')
        self.assertEqual(core.ci_why([{'annotation_level': 'failure', 'message': 'a'}, NOISE,
                                      {'annotation_level': 'failure', 'message': 'b'}], GATE_JOBS[0]), 'a; b')
        self.assertEqual(len(core.ci_why([{'annotation_level': 'failure', 'message': 'x' * 500}], GATE_JOBS[0])), 300)


class ChangelogTest(unittest.TestCase):
    """CHANGELOG.md's `## ` sections and the Rerun the gate line in each."""

    def test_each_heading_keys_its_own_body(self):
        text = ('# Changelog\n\nPreamble.\n\n## Unreleased\n\n## v0.8.1 - 2026-11-07\n\n'
                '**Rerun the gate:** no (text only).\n\n### Fixed\n\n- A fix.\n\n'
                '## v0.8 - 2026-11-05\n\n**Rerun the gate:** yes.\n')

        self.assertEqual(core.changelog_sections(text), {
            'Unreleased': '',
            'v0.8.1': '**Rerun the gate:** no (text only).\n\n### Fixed\n\n- A fix.',
            'v0.8': '**Rerun the gate:** yes.',
        })

    def test_gate_line_is_one_yes_or_no_line(self):
        cases = {
            '**Rerun the gate:** yes (the kit changed).': ['yes (the kit changed).'],
            '**Rerun the gate:** yes\n- next bullet': ['yes'],
            '**Rerun the gate:** no.\n**Rerun the gate:** no.': ['no.', 'no.'],
            '**Rerun the gate:** no': ['no'],
            '**Rerun the gate:** no-op': [],
            '**Rerun the gate:** yes-ish': [],
            '**Rerun the gate:** maybe': [],
            '**Rerun the gate:** yesterday': [],
            '**Run the gate:** yes': [],
            'Then **Rerun the gate:** yes': [],
        }

        for body, answers in cases.items():
            with self.subTest(body):
                self.assertEqual(core.GATE_LINE.findall(body), answers)


class PathPatternTest(unittest.TestCase):
    """A path in the plan's `## Test changes` that the tamper gate's exact-path check could never match."""

    def test_a_glob_or_brace_list_is_a_pattern(self):
        for text in ['`src/old/**/*.test.ts`', 'src/{a,b}/x.test.ts', '`apps/web/x/*.test.ts(x)`', 'apps/x.test.ts(x)']:
            self.assertTrue(core.path_patterns(text), text)

    def test_an_exact_path_url_route_file_bold_or_line_number_is_not(self):
        for text in ['`apps/web/x.test.ts`', '`/x?productCode=KD`', '`routes/[id].test.tsx`', '**apps/x.test.ts**',
                     'apps/x.test.ts(12)', '- **Moved:** `a/b.test.ts` → `c/b.test.ts`', 'x.test.ts', '*']:
            self.assertEqual(core.path_patterns(text), [], text)

    def test_a_missing_or_uncopied_plan_has_nothing_to_refuse(self):
        with tempfile.TemporaryDirectory() as directory:
            plan = Path(directory) / 'plan.md'

            with mock.patch.object(core, 'step_of', return_value=mock.Mock(plan=plan)):
                self.assertEqual(core.gate_test_changes({'copy_errors': {}}, {}), [])
                plan.write_text('## Test changes\n- `src/**/*.test.ts`\n')
                self.assertIn('names a pattern', core.gate_test_changes({'copy_errors': {}}, {})[0])
                self.assertEqual(core.gate_test_changes({'copy_errors': {'plan.md': 'a symlink'}}, {}), [])


class TestPatternTest(unittest.TestCase):
    """The tamper gate and the done notice read JS/TS and Python tests alike."""

    def test_python_test_files_count_as_tests(self):
        for path in ['test_core.py', 'tests/test_core.py', 'pkg/test_x.py', 'pkg/x_test.py']:
            self.assertTrue(core.TEST_FILE.search(path), path)
            self.assertTrue(core.TEST_OR_DOC.search(path), path)

        for path in ['core.py', 'pkg/contest.py', 'pkg/test_x.pyc', 'latest_x.py']:
            self.assertFalse(core.TEST_FILE.search(path), path)

    def test_python_skips_and_cases_are_seen(self):
        for line in ['@unittest.skip("flaky")', "@unittest.skipIf(True, 'x')", '@pytest.mark.skip', 'self.skipTest("x")']:
            self.assertTrue(core.SKIP_LINE.search(line), line)

        for line in ['+    def test_x(self):', '-    async def test_y(self):', "+  it('x', () => {})"]:
            self.assertTrue(core.TEST_CASE_LINE.match(line), line)

        self.assertFalse(core.TEST_CASE_LINE.match('+    def helper(self):'))


class FailureSignatureTest(unittest.TestCase):
    """The failing source lines of a CI log: what tells a failure that moved from one that did not."""

    def test_a_playwright_frame_gives_its_failing_line_once_across_attempts(self):
        log = playwright_log("expect(produced.status).toBe('in_production');")
        self.assertEqual(core.failure_signature(log), ["expect(produced.status).toBe('in_production');"])

    def test_a_vitest_frame_gives_its_failing_line(self):
        log = (' FAIL  test/thing.test.ts > thing > works\nAssertionError: expected 1 to be 2\n'
               ' ❯ test/thing.test.ts:4:13\n      2| \n      3| it(\'works\', () => {\n'
               '      4|   expect(1).toBe(2);\n       |             ^\n      5| });\n')
        self.assertEqual(core.failure_signature(log), ['expect(1).toBe(2);'])

    def test_lines_are_sorted_and_passing_test_ids_ignored(self):
        log = playwright_log('expect(b).toBe(1);', 'expect(a).toBe(1);', passing=40)
        self.assertEqual(core.failure_signature(log), ['expect(a).toBe(1);', 'expect(b).toBe(1);'])
        self.assertEqual(core.failure_signature(playwright_log('expect(a).toBe(1);', line=9, passing=0)),
                         ['expect(a).toBe(1);'], 'its line number and neighbours do not count')

    def test_a_log_without_a_frame_has_no_signature(self):
        self.assertEqual(core.failure_signature('src/thing.ts(3,1): error TS2322: Type string is not number.\n'), [])
        self.assertEqual(core.failure_signature('      4|   expect(1).toBe(2);\n      5| });\n'), [])
        self.assertEqual(core.failure_signature(''), [])
        self.assertEqual(core.failure_signature(None), [])


DNS_FAILURE = urllib.error.URLError(socket.gaierror(-3, 'Temporary failure in name resolution'))
FETCH_500 = ("git fetch --quiet --prune --no-tags in /clone: fatal: unable to access 'https://github.com/acme/shop/': "
             'The requested URL returned error: 500')
# git's own lines (git 2.53.0, LC_ALL=C), as templates on the remote URL.
RESET = "fatal: unable to access '{url}/': Recv failure: Connection reset by peer\n"
# A push's real output: git prints the RPC line, then two lines of its own.
RPC_RESET = ('error: RPC failed; curl 56 Recv failure: Connection reset by peer\n'
             'send-pack: unexpected disconnect while reading sideband packet\n'
             'fatal: the remote end hung up unexpectedly\n')
ACCESS_403 = "fatal: unable to access '{url}/': The requested URL returned error: 403\n"


def http_error(code, text=b'oops'):
    return urllib.error.HTTPError('https://api.github.com/x', code, 'status', {}, io.BytesIO(text))


class GitHubApiTest(unittest.TestCase):
    """A network failure, or a 5xx on a GET, is tried twice more; any other GitHub status never is."""

    def setUp(self):
        patch = mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0))
        patch.start()
        self.addCleanup(patch.stop)

    def call(self, *answers, method='GET', repeatable=False):
        with mock.patch.object(core.urllib.request, 'urlopen', side_effect=answers) as urlopen:
            try:
                return core.github_api(method, '/x', 'ghs_test', {} if method == 'POST' else None, repeatable=repeatable)
            finally:
                self.calls = urlopen.call_count

    def test_a_failed_lookup_is_tried_again(self):
        self.assertEqual(self.call(DNS_FAILURE, io.BytesIO(b'{"ok": true}')), {'ok': True})
        self.assertEqual(self.calls, 2)

    def test_a_get_whose_answer_breaks_off_is_tried_again(self):
        self.assertEqual(self.call(http.client.IncompleteRead(b''), io.BytesIO(b'{"ok": true}')), {'ok': True})

    def test_a_post_whose_answer_times_out_is_not_sent_again(self):
        with self.assertRaisesRegex(core.PipelineError, 'GitHub POST /x: timed out'):
            self.call(TimeoutError('timed out'), io.BytesIO(b'{}'), method='POST')

        self.assertEqual(self.calls, 1)

    def test_an_http_status_is_not_tried_again(self):
        with self.assertRaisesRegex(core.PipelineError, 'GitHub GET /x: 404 oops') as caught:
            self.call(http_error(404), io.BytesIO(b'{}'))

        self.assertNotIsInstance(caught.exception, core.GitHubUnavailable)
        self.assertEqual(self.calls, 1)

    def test_a_5xx_get_is_tried_again(self):
        self.assertEqual(self.call(http_error(502), io.BytesIO(b'{"ok": true}')), {'ok': True})
        self.assertEqual(self.calls, 2)

    def test_three_5xx_gets_are_github_unavailable(self):
        with self.assertRaisesRegex(core.GitHubUnavailable, 'GitHub GET /x: 502 oops'):
            self.call(http_error(502), http_error(502), http_error(502))

        self.assertEqual(self.calls, 3)

    def test_a_5xx_post_is_not_sent_again(self):
        with self.assertRaisesRegex(core.GitHubUnavailable, 'GitHub POST /x: 502 oops'):
            self.call(http_error(502), io.BytesIO(b'{}'), method='POST')

        self.assertEqual(self.calls, 1)

    def test_a_body_that_is_not_json_is_github_unavailable(self):
        for body in (b'<html>Unicorn</html>', b'\xff'):
            with self.assertRaisesRegex(core.GitHubUnavailable, 'not JSON'):
                self.call(io.BytesIO(body))

    def test_three_failed_lookups_are_github_unavailable(self):
        with self.assertRaisesRegex(core.GitHubUnavailable, 'GitHub GET /x: .*Temporary failure in name resolution'):
            self.call(DNS_FAILURE, DNS_FAILURE, DNS_FAILURE)

        self.assertEqual(self.calls, 3)

    def test_a_repeatable_post_whose_answer_is_lost_is_sent_again(self):
        lost = http.client.RemoteDisconnected('Remote end closed connection without response')
        self.assertEqual(self.call(lost, io.BytesIO(b'{"ok": true}'), method='POST', repeatable=True), {'ok': True})
        self.assertEqual(self.calls, 2)

    def test_a_repeatable_post_with_a_5xx_is_sent_again(self):
        self.assertEqual(self.call(http_error(502), io.BytesIO(b'{"ok": true}'), method='POST', repeatable=True),
                         {'ok': True})
        self.assertEqual(self.calls, 2)

    def test_a_repeatable_post_failing_three_times_is_github_unavailable(self):
        lost = http.client.RemoteDisconnected('Remote end closed connection without response')

        with self.assertRaisesRegex(core.GitHubUnavailable, 'GitHub POST /x: 502 oops'):
            self.call(lost, http_error(502), http_error(502), method='POST', repeatable=True)

        self.assertEqual(self.calls, 3)

    def test_a_repeatable_post_with_a_401_is_not_sent_again(self):
        with self.assertRaisesRegex(core.PipelineError, 'GitHub POST /x: 401 oops') as caught:
            self.call(http_error(401), io.BytesIO(b'{}'), method='POST', repeatable=True)

        self.assertNotIsInstance(caught.exception, core.GitHubUnavailable)
        self.assertEqual(self.calls, 1)


class GitHubRawTest(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0))
        patch.start()
        self.addCleanup(patch.stop)

    def test_a_network_error_on_the_first_request_is_a_pipeline_error(self):
        opener = mock.Mock()
        opener.open.side_effect = urllib.error.URLError('timed out')

        with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaisesRegex(core.PipelineError, 'GitHub GET /x: .*timed out'):
                core.github_raw('/x', 'ghs_test')

    def test_a_failed_lookup_on_either_request_is_tried_again(self):
        opener = mock.Mock()
        redirect = urllib.error.HTTPError('https://api.github.com/x', 302, 'Found', {'Location': 'https://logs/x'}, None)
        opener.open.side_effect = [DNS_FAILURE, redirect]

        with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(core.urllib.request, 'urlopen', side_effect=[DNS_FAILURE, io.BytesIO(b'the log')]):
            self.assertEqual(core.github_raw('/x', 'ghs_test'), 'the log')

        self.assertEqual(opener.open.call_count, 2)

    def test_a_5xx_on_either_request_is_tried_again_then_github_unavailable(self):
        opener = mock.Mock()
        redirect = urllib.error.HTTPError('https://api.github.com/x', 302, 'Found', {'Location': 'https://logs/x'}, None)
        opener.open.side_effect = [http_error(502), redirect]

        with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener), \
                mock.patch.object(core.urllib.request, 'urlopen', side_effect=[http_error(503), io.BytesIO(b'the log')]):
            self.assertEqual(core.github_raw('/x', 'ghs_test'), 'the log')

        opener.open.side_effect = [http_error(502), http_error(502), http_error(502)]

        with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaisesRegex(core.GitHubUnavailable, 'GitHub GET /x: 502'):
                core.github_raw('/x', 'ghs_test')

    def test_a_404_is_asked_once_and_is_no_outage(self):
        opener = mock.Mock()
        opener.open.side_effect = [http_error(404)]

        with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener):
            with self.assertRaisesRegex(core.PipelineError, 'GitHub GET /x: 404') as caught:
                core.github_raw('/x', 'ghs_test')

        self.assertNotIsInstance(caught.exception, core.GitHubUnavailable)
        self.assertEqual(opener.open.call_count, 1)


# The failed step of shop job 113602765777 (2026-10-09), when the runner host's DNS stalled, then the job's teardown.
DNS_LOG = '\n'.join(f'2026-10-09T00:10:{second:02}.1234567Z {line}' for second, line in enumerate([
    'Running 214 tests using 4 workers',
    '  1) [chromium] › e2e/adapter-design-files.spec.ts:18:3 › adapter design files › lists a drawing',
    '    Error: apiRequestContext.put: getaddrinfo ENOTFOUND ***.***.r2.cloudflarestorage.com',
    '    Call log:',
    '      - → PUT https://***.***.r2.cloudflarestorage.com/shop-e2e/fixtures/drawing.pdf',
    '      at uploadFile (/home/runner/work/shop/shop/apps/web/e2e/fixtures/catalog-file-fixtures.ts:35:3)',
    '  1 failed',
    '  213 passed (4.1m)',
    '\x1b[31m ELIFECYCLE \x1b[39m Command failed with exit code 1.',
    '##[error]Process completed with exit code 1.',
    'Post job cleanup.',
    'Stop and remove container: 1b2c3d_postgres',
    'Cleaning up orphan processes',
]))


def timestamped(lines):
    """Job log lines as GitHub serves them, each behind its timestamp."""
    return '\n'.join(f'2026-11-30T08:41:{second % 60:02}.1234567Z {line}' for second, line in enumerate(lines))


APT_NETWORK = ('E: Failed to fetch http://archive.ubuntu.com/ubuntu/pool/main/m/mesa/'
               'libgbm1_26.2.4-1ubuntu1%7e26.04.1_amd64.deb  502')
APT_FAILED = f'{APT_NETWORK}  Bad Gateway [IP: 2001:db8::6 3128]'
PULL_NETWORK = ('unexpected status from HEAD request to '
                'https://registry-1.docker.io/v2/library/postgres/manifests/17-alpine: 502')
PULL_FAILED = ('Error: (HTTP code 500) server error - unknown: failed to resolve reference '
               f'"docker.io/library/postgres:17-alpine": {PULL_NETWORK} Bad Gateway')
EARLIER_STEP = [
    "Current runner version: '2.330.0'",
    '##[group]Run actions/checkout@v4',
    '##[endgroup]',
    'Syncing repository: acme/shop',
    '##[group]Run pnpm install --frozen-lockfile',
    'pnpm install --frozen-lockfile',
    'shell: /usr/bin/bash -e {0}',
    '##[endgroup]',
    'Lockfile is up to date, resolution step is skipped',
    'Done in 4.2s',
]
TEARDOWN = ['Post job cleanup.', 'Stop and remove container: 1b2c3d_postgres', 'Cleaning up orphan processes']
# The failed step of an apt fetch through a proxy that answered 502 (2026-11-30), after an earlier step.
APT_LOG = timestamped(EARLIER_STEP + [
    '##[group]Run pnpm -F @repo/web exec playwright install --with-deps --only-shell chromium',
    '##[endgroup]',
    'Ign:11 http://archive.ubuntu.com/ubuntu resolute-updates/main amd64 libgbm1 amd64 26.2.4-1ubuntu1~26.04.1',
    'Err:11 http://archive.ubuntu.com/ubuntu resolute-updates/main amd64 libgbm1 amd64 26.2.4-1ubuntu1~26.04.1',
    '  502  Bad Gateway [IP: 2001:db8::6 3128]',
    APT_FAILED,
    'E: Unable to fetch some archives, maybe run apt update or try with --fix-missing?',
    'Failed to install browsers',
    'Error: Installation process exited with code: 100',
    '##[error]Process completed with exit code 1.',
] + TEARDOWN)
# The test step of an image pull from a registry that answered 502 (2026-12-01), about 30 lines above its error marker.
PULL_LOG = timestamped(EARLIER_STEP + [
    '##[group]Run pnpm test',
    'pnpm test',
    '##[endgroup]',
    ' RUN  v3.2.4 /home/runner/work/shop/shop/apps/api',
    PULL_FAILED,
    '    at /home/runner/work/shop/shop/node_modules/docker-modem/lib/modem.js:383:17',
    '    at getCause (/home/runner/work/shop/shop/node_modules/docker-modem/lib/modem.js:418:7)',
    '    at Modem.buildPayload (/home/runner/work/shop/shop/node_modules/docker-modem/lib/modem.js:379:5)',
    '    at IncomingMessage.<anonymous> (/home/runner/work/shop/shop/node_modules/docker-modem/lib/modem.js:347:16)',
    '    at IncomingMessage.emit (node:events:531:35)',
    '    at endReadableNT (node:internal/streams/readable:1698:12)',
    '    at process.processTicksAndRejections (node:internal/process/task_queues:90:21)',
    '',
    '⎯⎯⎯⎯⎯⎯ Failed Suites 3 ⎯⎯⎯⎯⎯⎯⎯',
    '',
    ' FAIL  test/orders.test.ts [ test/orders.test.ts ]',
    ' FAIL  test/catalog.test.ts [ test/catalog.test.ts ]',
    ' FAIL  test/users.test.ts [ test/users.test.ts ]',
    'Error: Hook timed out in 60000ms.',
    ' ❯ test/setup.ts:12:1',
    '     10| ',
    '     11| let database',
    '     12| beforeAll(async () => {',
    '       | ^',
    '     13|   database = await new PostgreSqlContainer("postgres:17-alpine").start()',
    '     14| }, 60_000)',
    '',
    '⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/3]⎯',
    '',
    ' Test Files  3 failed (3)',
    '      Tests  no tests',
    '   Start at  09:12:03',
    '   Duration  61.42s (transform 212ms, setup 0ms, collect 1.10s, tests 0ms, environment 0ms, prepare 310ms)',
    '',
    '\x1b[31m ELIFECYCLE \x1b[39m Test failed. See more info in the output above.',
    '##[error]Process completed with exit code 1.',
] + TEARDOWN)
# The app under test prints socket words and a 502 of its own: a code failure.
APP_SOCKET_LINES = ['Error: read ECONNRESET', 'FetchError: request to http://localhost:3000/api/orders failed, reason: '
                    'socket hang up', 'Error: expected 200, got 502 Bad Gateway']
APP_SOCKET_LOG = timestamped(EARLIER_STEP + ['##[group]Run pnpm test', '##[endgroup]', *APP_SOCKET_LINES,
                                             '##[error]Process completed with exit code 1.'] + TEARDOWN)


def earlier_step_log(line):
    """An earlier, passing step prints `line`; the failed step after it is a real test failure."""
    return timestamped(EARLIER_STEP + [line, '##[group]Run pnpm test', '##[endgroup]',
                                       'FAIL src/thing.test.ts > thing > works', 'Error: expected 1 to be 2',
                                       '##[error]Process completed with exit code 1.'] + TEARDOWN)


class CiNetworkTest(unittest.TestCase):
    """Which job log shows a network failure in its failed step: a rerun, not a fix."""

    def network(self, log):
        match = core.ci_network(core.CI_LINE_NOISE.sub('', log))

        return match and match.group(0)

    def test_a_fetch_with_a_5xx_in_the_failed_step_is_network(self):
        self.assertEqual(self.network(APT_LOG), APT_NETWORK)
        self.assertEqual(self.network(PULL_LOG), PULL_NETWORK)

    def test_an_action_that_fails_without_an_exit_code_is_read_up_to_its_error(self):
        always_after = timestamped(EARLIER_STEP + [
            '##[group]Run actions/setup-node@v4', '##[endgroup]', 'Attempting to download 22.x...',
            '##[error]getaddrinfo EAI_AGAIN nodejs.org', '##[group]Run actions/upload-artifact@v4', '##[endgroup]',
            '##[error]No files were found with the provided path: playwright-report.'] + TEARDOWN)
        self.assertEqual(self.network(always_after), 'getaddrinfo EAI_AGAIN nodejs.org')

    def test_a_log_without_a_step_header_is_read_whole(self):
        self.assertEqual(self.network(DNS_LOG), 'getaddrinfo ENOTFOUND ***.***.r2.cloudflarestorage.com')
        before_any_step = timestamped(['##[group]Initialize containers', PULL_FAILED, '##[endgroup]',
                                       '##[error]Docker pull failed with exit code 1'])
        self.assertEqual(self.network(before_any_step), PULL_NETWORK)

    def test_what_is_not_a_network_failure(self):
        registry = 'unexpected status from HEAD request to https://{}/v2/library/postgres/manifests/17-alpine: 502'
        logs = {
            'apt 404': 'E: Failed to fetch http://archive.ubuntu.com/ubuntu/pool/main/m/mesa/libgbm1_26.2.4_amd64.deb  '
                       '404  Not Found [IP: 2001:db8::6 3128]',
            'registry 429': 'Error response from daemon: unknown: failed to resolve reference '
                            '"docker.io/library/postgres:17-alpine": unexpected status from HEAD request to '
                            'https://registry-1.docker.io/v2/library/postgres/manifests/17-alpine: 429 Too Many '
                            'Requests',
            'localhost registry': registry.format('localhost:5000'),
            'loopback registry': registry.format('127.0.0.1:5000'),
            'IPv6 loopback registry': registry.format('[::1]:5000'),
            'browser fetch': 'TypeError: Failed to fetch',
            'app socket words': APP_SOCKET_LOG,
            'apt in an earlier step': earlier_step_log(APT_FAILED),
            'DNS in an earlier step': earlier_step_log('    Error: getaddrinfo ENOTFOUND registry.example.com'),
            'empty': '',
        }
        logs.update({f'app line {index}': line for index, line in enumerate(APP_SOCKET_LINES)})

        for name, log in logs.items():
            with self.subTest(name):
                self.assertIsNone(self.network(log))

        self.assertIsNone(core.ci_network(None))


class CiInfraTest(RunnerCase):
    """Red CI that is not the code's fault (a timeout, a missing or lost runner, a cancel): rerun it, never a fix."""

    def timed_out(self, sha, attempt=1):
        """PR #245's `test` timeout, as attempt `attempt` of its run (a rerun gives the jobs new ids)."""
        jobs = [dict(job, id=job['id'] + (attempt - 1) * 100_000) for job in TIMEOUT_JOBS]
        self.actions(sha, dict(TIMEOUT_RUN, run_attempt=attempt), jobs, {jobs[0]['id']: TIMEOUT_ANNOTATIONS},
                     keep=attempt > 1)
        self.github.missing_logs.add(f"/repos/acme/shop/actions/jobs/{jobs[0]['id']}/logs")

    def reruns(self):
        return [path for method, path, _, _ in self.github.calls if method == 'POST' and path.endswith('/rerun-failed-jobs')]

    def fixed(self, *more):
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Make CI pass'"]}
        self.happy_path(**{'thing-01-respond-1': [RESPOND, *(more or [fix])]})
        self.main(FEATURE)

        return self.state()['published_sha']

    def test_a_timed_out_job_is_rerun_not_fixed_and_its_green_rerun_is_ready_for_review(self):
        sha = self.published()['published_sha']
        self.timed_out(sha)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['reason'], 'PR #5 https://example/pull/5: CI test not a code failure (The job has exceeded '
                                          'the maximum execution time of 20m0s): rerun 1/2')
        self.assertEqual(self.reruns(), ['/repos/acme/shop/actions/runs/37615714066/rerun-failed-jobs'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 1))
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1, 'no fix round')
        self.assertNotIn('RAW', [call[0] for call in self.github.calls], 'a rerun reads no log')
        history = len(state['history'])
        self.main(FEATURE)
        self.assertEqual(len(self.reruns()), 1, 'a rerun in flight is waited for')
        self.assertEqual(len(self.state()['history']), history, 'waiting records nothing')
        green = [dict(job, id=job['id'] + 100_000, conclusion='success', steps=[step('Set up job')]) for job in TIMEOUT_JOBS]
        self.actions(sha, dict(TIMEOUT_RUN, run_attempt=2), green, keep=True)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['ci']['reviewed'], sha, state['reason'])
        self.assertFalse(self.github.pull(5)['draft'])
        self.assertIn('0 CI fixes, 1 CI rerun', self.github.comments[1000])
        self.main('show', FEATURE)
        self.assertIn('(0/2 fixes, 1 CI rerun)', self.output)
        self.main('status', '-v')
        self.assertIn('PR #5 CI green (0/2 fixes, 1 CI rerun)', self.output)

    def test_a_job_that_keeps_ending_without_a_code_failure_pauses_after_two_reruns(self):
        sha = self.published()['published_sha']

        for attempt in (1, 2, 3):
            self.timed_out(sha, attempt)
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertEqual(state['reason'], 'PR #5: CI test ended without a code failure 3 times (The job has exceeded the '
                                          'maximum execution time of 20m0s). Could be a slow or hung test, or the runner; '
                                          "no fix was tried: check the job's timeout-minutes or the runner, re-run it on "
                                          f'GitHub, then `pipeline {FEATURE}`.')
        self.assertEqual(self.notifications[-1], 'paused: PR #5 CI not code')
        self.assertEqual(len(self.reruns()), 2)
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 2))
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)

    def test_a_refused_rerun_pauses_at_once_without_a_fix(self):
        sha = self.published()['published_sha']
        self.github.refuse_rerun = '403 {"message":"Resource not accessible by integration"}'
        self.timed_out(sha)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('PR #5: CI test ended without a code failure (The job has exceeded the maximum execution time of '
                      '20m0s) and GitHub refused the rerun (GitHub POST /repos/acme/shop/actions/runs/37615714066/'
                      'rerun-failed-jobs: 403', state['reason'])
        self.assertIn(f'the App needs Actions: write; re-run it on GitHub, then `pipeline {FEATURE}`.', state['reason'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 0))
        self.github.refuse_rerun = '422 oops'
        self.main(FEATURE)
        self.assertNotIn('Actions: write', self.state()['reason'])

    def test_without_actions_write_it_pauses_for_a_rerun_by_hand_then_picks_it_up(self):
        self.github.actions_permission = 'read'
        sha = self.published()['published_sha']
        self.timed_out(sha)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertEqual(state['reason'], 'PR #5: CI test ended without a code failure (The job has exceeded the maximum '
                                          'execution time of 20m0s). No fix was tried, and auto-rerun is off (the App has '
                                          f'Actions: read): re-run it on GitHub, then `pipeline {FEATURE}`.')
        self.assertEqual(self.notifications[-1], 'paused: PR #5 CI not code')
        self.assertEqual(self.reruns(), [])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 0))
        green = [dict(job, id=job['id'] + 100_000, conclusion='success', steps=[step('Set up job')]) for job in TIMEOUT_JOBS]
        self.actions(sha, dict(TIMEOUT_RUN, run_attempt=2), green, keep=True)
        self.main(FEATURE)
        self.assertEqual(self.state()['ci']['reviewed'], sha, self.state()['reason'])

    def test_actions_billing_pauses_at_once_without_a_rerun(self):
        sha = self.published()['published_sha']
        run = dict(TIMEOUT_RUN, conclusion='failure')
        self.actions(sha, run, BILLING_JOBS + [dict(job(112867740807, 'test', 'failure', '2026-10-07T15:22:41Z', None))],
                     {112867740806: BILLING_ANNOTATIONS})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('PR #5: CI check, test did not run: GitHub Actions billing (The job was not started because recent '
                      'account payments have failed', state['reason'])
        self.assertIn(f"fix the org's Actions billing or spending limit, re-run it on GitHub, then `pipeline {FEATURE}`.",
                      state['reason'])
        self.assertEqual(self.notifications[-1], 'paused: PR #5 CI billing')
        self.assertEqual(self.reruns(), [])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 0))

    def test_a_code_failure_without_a_job_log_is_fixed_from_the_check_output(self):
        sha = self.fixed()
        self.ci(sha, 'success', 'failure')
        self.github.missing_logs.add('/repos/acme/shop/actions/jobs/101/logs')
        self.main(FEATURE)
        self.assertIn('test output', self.claude_calls('thing-01-respond-1')[1]['prompt'])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def test_a_run_superseded_on_the_same_commit_waits_for_the_newer_one(self):
        state = self.published()
        sha = state['published_sha']
        newer = dict(SUPERSEDED_RUN, id=SUPERSEDED_RUN['id'] + 1, status='queued', check_suite_id=1)
        self.actions(sha, SUPERSEDED_RUN, SUPERSEDED_JOBS, {112712622693: SUPERSEDED_ANNOTATIONS})
        self.github.workflow_runs[sha].append(newer)
        state['published_at'] = time.time() - core.CI_SILENT_SECONDS - 5
        self.save(state)
        self.main(FEATURE)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(self.reruns(), [])
        self.assertEqual((state['stage'], state['status'], state['ci']['fixes']), ('done', 'done', 0), state['reason'])
        self.assertIn('waiting for CI', state['reason'])
        self.assertEqual([message for message in self.notifications if 'no required check' in message],
                         ['PR #5: no required check (test) started in 30 min'])
        green = [dict(job, id=job['id'] + 1000, conclusion='success', steps=[step('Set up job')]) for job in SUPERSEDED_JOBS]
        self.actions(sha, dict(newer, status='completed'), green, keep=True)
        self.main(FEATURE)
        self.assertEqual(self.state()['ci']['reviewed'], sha)

    def test_a_code_failure_is_fixed_while_its_sibling_still_runs(self):
        sha = self.fixed()
        self.ci(sha, None, 'failure')
        self.main(FEATURE)
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 2, self.state()['reason'])
        self.assertEqual(self.state()['ci']['fixes'], 1)
        self.assertEqual(self.reruns(), [])

    def test_code_and_infra_red_in_two_runs_fix_the_code_and_name_only_it(self):
        sha = self.fixed()
        self.ci(sha, 'failure', 'success')
        self.actions(sha, dict(TIMEOUT_RUN, workflow_id=2), TIMEOUT_JOBS[:1], {112773421896: TIMEOUT_ANNOTATIONS},
                     keep=True)
        self.main(FEATURE)
        prompt = self.claude_calls('thing-01-respond-1')[1]['prompt']
        self.assertIn(f'for {sha[:12]} (check).', prompt)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def test_a_code_failure_without_any_log_is_rerun(self):
        sha = self.published()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.github.check_runs[sha][1]['output'] = {}
        self.github.missing_logs.add('/repos/acme/shop/actions/jobs/101/logs')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(self.reruns(), ['/repos/acme/shop/actions/runs/900/rerun-failed-jobs'], state['reason'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 1))
        self.assertIn('rerun 1/2', state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)

    def test_a_failed_step_whose_log_shows_a_dns_failure_is_rerun_not_fixed(self):
        sha = self.published()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = DNS_LOG
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(self.reruns(), ['/repos/acme/shop/actions/runs/900/rerun-failed-jobs'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 1))
        self.assertIn('CI test not a code failure (network: getaddrinfo ENOTFOUND ***.***.r2.cloudflarestorage.com): '
                      'rerun 1/2', state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1, 'no fix round')

    def test_after_two_reruns_a_dns_failure_goes_to_the_fixer(self):
        sha = self.fixed()
        state = self.state()
        state['ci']['reruns'] = core.CI_RERUNS
        self.save(state)
        self.ci(sha, 'success', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = DNS_LOG
        self.main(FEATURE)
        self.assertIn('getaddrinfo ENOTFOUND', self.claude_calls('thing-01-respond-1')[1]['prompt'])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def test_a_dns_flake_in_one_check_does_not_hide_a_real_failure_in_another(self):
        sha = self.fixed()
        self.ci(sha, 'failure', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/100/logs'] = DNS_LOG
        self.main(FEATURE)
        prompt = self.claude_calls('thing-01-respond-1')[1]['prompt']
        self.assertIn(f'for {sha[:12]} (test).', prompt)
        self.assertIn('expected 1 to be 2', prompt)
        self.assertNotIn('ENOTFOUND', prompt)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def fetch_failure(self, log, actions):
        """The state after a failed `test` job whose log is `log`, with the App's Actions permission `actions`."""
        self.github.actions_permission = actions
        sha = self.published()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = log
        self.main(FEATURE)
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1, 'no fix round')

        return self.state()

    def rerun_without_a_fix(self, log, network):
        state = self.fetch_failure(log, 'write')
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['reason'], f'PR #5 https://example/pull/5: CI test not a code failure (network: '
                                          f'{network}): rerun 1/2')
        self.assertEqual(self.reruns(), ['/repos/acme/shop/actions/runs/900/rerun-failed-jobs'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 1))

    def pauses_without_a_fix(self, log, network):
        state = self.fetch_failure(log, 'read')
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertEqual(state['reason'], f'PR #5: CI test ended without a code failure (network: {network}). '
                                          f'No fix was tried, and auto-rerun is off (the App has Actions: read): '
                                          f're-run it on GitHub, then `pipeline {FEATURE}`.')
        self.assertEqual(self.reruns(), [])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 0))

    def test_a_failed_apt_fetch_with_a_5xx_is_rerun_not_fixed(self):
        self.rerun_without_a_fix(APT_LOG, APT_NETWORK)

    def test_a_failed_image_pull_with_a_5xx_is_rerun_not_fixed(self):
        self.rerun_without_a_fix(PULL_LOG, PULL_NETWORK)

    def test_a_failed_apt_fetch_without_actions_write_pauses_without_a_fix(self):
        self.pauses_without_a_fix(APT_LOG, APT_NETWORK)

    def test_a_failed_image_pull_without_actions_write_pauses_without_a_fix(self):
        self.pauses_without_a_fix(PULL_LOG, PULL_NETWORK)

    def test_after_two_reruns_a_fetch_failure_goes_to_the_fixer(self):
        sha = self.fixed()
        state = self.state()
        state['ci']['reruns'] = core.CI_RERUNS
        self.save(state)
        self.ci(sha, 'success', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = APT_LOG
        self.main(FEATURE)
        self.assertIn('Failed to fetch', self.claude_calls('thing-01-respond-1')[1]['prompt'])
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def test_a_fetch_failure_in_one_check_does_not_hide_a_real_failure_in_another(self):
        sha = self.fixed()
        self.ci(sha, 'failure', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/100/logs'] = APT_LOG
        self.main(FEATURE)
        prompt = self.claude_calls('thing-01-respond-1')[1]['prompt']
        self.assertIn(f'for {sha[:12]} (test).', prompt)
        self.assertIn('expected 1 to be 2', prompt)
        self.assertNotIn('Failed to fetch', prompt)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

    def goes_to_the_fixer(self, log):
        """A failed `test` job whose log is `log` is fixed, with the failed step's failure in the prompt."""
        sha = self.fixed()
        self.ci(sha, 'success', 'failure')
        self.github.logs['/repos/acme/shop/actions/jobs/101/logs'] = log
        self.main(FEATURE)
        self.assertEqual(self.reruns(), [])
        self.assertEqual(self.state()['ci']['fixes'], 1)

        return self.claude_calls('thing-01-respond-1')[1]['prompt']

    def test_a_dns_failure_in_an_earlier_step_is_not_the_failed_steps(self):
        prompt = self.goes_to_the_fixer(earlier_step_log('    Error: getaddrinfo ENOTFOUND registry.example.com'))
        self.assertIn('expected 1 to be 2', prompt)

    def test_a_fetch_failure_in_an_earlier_step_is_not_the_failed_steps(self):
        self.assertIn('expected 1 to be 2', self.goes_to_the_fixer(earlier_step_log(APT_FAILED)))

    def test_socket_words_the_app_prints_go_to_the_fixer(self):
        self.assertIn('socket hang up', self.goes_to_the_fixer(APP_SOCKET_LOG))

    def test_a_cancelled_job_after_a_blocked_ci_fix_is_rerun_without_a_second_fix(self):
        stuck = {'result': {'status': 'blocked', 'summary': 'the log shows no cause', 'questions': []}}
        sha = self.fixed(stuck)
        self.ci(sha, 'success', 'failure')
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused', self.state()['reason'])
        self.ci(sha, 'success', 'cancelled')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 2)
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (1, 1))
        self.assertEqual(len(self.reruns()), 1)

    def test_a_new_commit_gets_its_own_reruns(self):
        sha = self.fixed()
        self.timed_out(sha)
        self.main(FEATURE)
        self.assertEqual(self.state()['ci']['reruns'], 1)
        self.ci(sha, 'success', 'failure')
        self.main(FEATURE)
        state = self.state()
        self.assertNotEqual(state['published_sha'], sha, state['reason'])
        self.assertEqual(state['ci'], {'sha': state['published_sha'], 'fixes': 1, 'reviewed': None,
                                       'silent_pinged': False, 'reruns': 0, 'seen': []})

    def test_infra_red_after_main_moved_is_rebased_not_rerun(self):
        before = self.published()['published_sha']
        self.move_main()
        self.timed_out(before)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertNotEqual(state['published_sha'], before)
        self.assertEqual(self.reruns(), [])
        self.assertEqual((state['ci']['fixes'], state['ci'].get('reruns', 0)), (0, 0))

    def test_red_ci_waits_when_github_cannot_list_the_runs(self):
        sha = self.fixed()
        self.ci(sha, 'success', 'failure')
        self.github.runs_error = True
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['ci']['fixes']), ('done', 'done', 0), state['reason'])
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)
        self.assertEqual(self.reruns(), [])


class GitHubDownTest(RunnerCase):
    """GitHub not answering heals by itself: a polling step waits unpinged up to 45 min, a stage step retries. Real
    refusals behave as before. Through the real github_api and github_raw, with only the network mocked."""

    timed_out = CiInfraTest.timed_out
    reruns = CiInfraTest.reruns

    def setUp(self):
        super().setUp()
        self.pings = []

        def notify(state, message, click=None, priority='default'):
            self.pings.append((message, priority))
            self.notifications.append(message)

        for patch in (mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0)), mock.patch.object(core, 'notify', notify)):
            patch.start()
            self.addCleanup(patch.stop)

    @staticmethod
    def answer(what):
        if isinstance(what, int):
            raise http_error(what)

        if isinstance(what, Exception):
            raise what

        return io.BytesIO(what)

    def down(self, path, answer, method=None):
        """Calls to a path holding `path` (with this method) reach the real github_api, whose network answers `answer`
        (a status, an exception or a body; a list: one per network call, in order); the rest stay with FakeGitHub."""
        answers = iter(answer) if isinstance(answer, list) else None
        self.network_calls = 0

        def network(*_, **__):
            self.network_calls += 1
            return self.answer(next(answers) if answers else answer)

        def route(verb, target, token, body=None, repeatable=False):
            if path not in target or method not in (None, verb):
                return self.github(verb, target, token, body, repeatable)

            self.github.calls.append((verb, target, token, body))

            with mock.patch.object(core.urllib.request, 'urlopen', side_effect=network):
                return GITHUB_API(verb, target, token, body, repeatable)

        core.github_api = route

    def log_down(self, answer):
        opener = mock.Mock()
        opener.open.side_effect = lambda *_, **__: self.answer(answer)

        def raw(path, token):
            with mock.patch.object(core.urllib.request, 'build_opener', return_value=opener):
                return GITHUB_RAW(path, token)

        core.github_raw = raw

    def up(self):
        core.github_api = self.github

    def since(self, minutes):
        """The last history entry (the first failure) happened `minutes` ago."""
        state = self.state()
        state['history'][-1]['at'] = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - minutes * 60))
        self.save(state)

    def assertWaiting(self):
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertTrue(state['reason'].startswith(core.GITHUB_DOWN), state['reason'])

        return state

    def assertRetrying(self, tries, stage='publish'):
        state = self.state()
        self.assertEqual((state['stage'], state['status']), (stage, 'ready'), state['reason'])
        self.assertTrue(state['reason'].startswith(f'retrying ({tries}/3) after: '), state['reason'])

        return state

    def green_pings(self):
        return [message for message, _ in self.pings if message.startswith('✅')]

    def posts(self, ending):
        return [path for method, path, _, _ in self.github.calls if method == 'POST' and path.endswith(ending)]

    # ------------------------------------------------------------------------------------------ polling steps

    def test_a_poll_without_an_answer_waits_unpinged_and_heals(self):
        self.published()

        for answer in (500, TimeoutError('timed out'), DNS_FAILURE, b'<html>Unicorn</html>', b'\xff'):
            with self.subTest(answer=answer):
                before, pings = len(self.state()['history']), len(self.pings)
                self.down('/check-runs', answer)
                self.main(FEATURE)
                self.assertWaiting()
                self.main(FEATURE)
                self.assertWaiting()
                self.assertEqual(len(self.state()['history']), before + 1, 'only the first failure marks: the clock runs')
                self.spawned.clear()
                self.main('tick')
                self.assertEqual(self.spawned, [(REPO, FEATURE)], 'tick keeps polling it')
                self.up()
                self.main(FEATURE)
                state = self.state()
                self.assertEqual(state['status'], 'done')
                self.assertIn('GitHub answers again', state['reason'])
                self.assertEqual(len(self.pings), pings, 'a blip pings nobody')

    def test_still_failing_after_45_min_pauses_loudly_and_a_resume_starts_over(self):
        self.published()
        self.down('/check-runs', 503)
        self.main(FEATURE)
        self.since(44)
        self.main(FEATURE)
        self.assertWaiting()
        self.since(46)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'paused', state['reason'])
        self.assertIn('503', state['reason'])
        self.assertIn(f'pipeline {FEATURE} --detach', state['reason'])
        self.assertEqual(self.pings[-1], ('paused: GitHub unavailable', 'high'))
        self.main(FEATURE)
        self.assertWaiting()
        self.since(44)
        self.main(FEATURE)
        self.assertWaiting()
        self.up()
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'done')

    def test_a_setup_failure_counts_for_a_poller(self):
        self.published()
        core.TOKEN_CACHE.clear()
        self.down('/installation', 500)
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('/installation: 500', self.errors)
        history = len(self.assertWaiting()['history'])
        self.assertEqual(self.main(FEATURE), 1)
        self.assertEqual(len(self.assertWaiting()['history']), history)
        self.since(46)
        self.assertEqual(self.main(FEATURE), 1)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(self.pings[-1], ('paused: GitHub unavailable', 'high'))

    def test_a_setup_failure_changes_nothing_on_a_stage_step(self):
        before = self.state()
        self.down('/installation', 500)
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('/installation: 500', self.errors)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.pings, [])

    def test_a_setup_failure_changes_nothing_on_a_paused_or_waiting_poller(self):
        self.published()
        core.TOKEN_CACHE.clear()
        self.down('/installation', 500)

        for status in ('paused', 'awaiting-approval'):
            with self.subTest(status=status):
                state = self.state()
                state['status'], state['reason'] = status, 'yours'
                self.save(state)
                self.assertEqual(self.main(FEATURE), 1)
                self.assertEqual(self.state(), state)

    # ------------------------------------------------------------------------------------------ stage steps

    def test_a_failed_publish_retries_three_times_then_pauses(self):
        self.happy_path()
        self.down('/pulls', 503, method='POST')
        self.main(FEATURE)
        state = self.assertRetrying(1)
        self.assertAlmostEqual(state['not_before'], time.time() + core.TRANSIENT_WAIT_SECONDS, delta=30)
        self.assertEqual(self.pings[-1][1], 'low')
        self.assertTrue(self.pings[-1][0].startswith('GitHub unavailable, retrying in 15 min: '), self.pings[-1])
        pings = len(self.pings)

        for tries in (2, 3):
            self.main(FEATURE)
            self.assertRetrying(tries)

        self.assertEqual(len(self.pings), pings, 'pings on the first retry and the pause')
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(self.pings[-1], ('paused: GitHub unavailable', 'high'))
        self.up()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(len(self.github.pulls), 1)
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)

    def test_a_publish_that_heals_opens_one_pull_request(self):
        self.happy_path()
        self.down('/pulls', 503, method='POST')
        self.main(FEATURE)
        self.assertRetrying(1)
        self.github('POST', f'/repos/{REPO}/pulls', 'ghs_test', {'title': 't', 'head': BRANCH, 'base': 'main', 'body': 'b',
                                                                 'draft': True})  # the failed one landed after all
        self.up()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(state['pr']['number'], 5)
        self.assertEqual(len(self.github.pulls), 1)

    def test_a_failed_read_of_the_branch_rules_retries_and_a_404_still_pauses(self):
        self.happy_path()
        self.down('/rules/branches/', 503)
        self.main(FEATURE)
        state = self.assertRetrying(1)
        self.assertNotIn('rules unknown', self.notifications)
        self.assertNotIn('cannot read the rules', state['reason'])
        self.down('/rules/branches/', 404)
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(self.notifications[-1], 'paused: rules unknown')

    def test_a_lost_token_answer_is_asked_again(self):
        self.happy_path()
        core.TOKEN_CACHE.clear()
        token = json.dumps({'token': 'ghs_test', 'expires_at': time.strftime(
            '%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() + 3600))}).encode()
        self.down('/access_tokens', [http.client.RemoteDisconnected('Remote end closed connection without response'),
                                     token], method='POST')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertFalse([entry for entry in state['history'] if entry['reason'].startswith('retrying')])
        self.assertFalse([message for message, _ in self.pings if 'GitHub unavailable' in message])
        self.assertEqual(self.network_calls, 2)

    def test_a_token_mint_failing_three_times_is_a_setup_failure(self):
        before = self.state()
        self.down('/access_tokens', http.client.RemoteDisconnected('Remote end closed connection without response'),
                  method='POST')
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('/access_tokens: Remote end closed connection without response', self.errors)
        self.assertEqual(self.state(), before)
        self.assertEqual(self.pings, [])
        self.assertEqual(self.network_calls, 3)

    def test_a_failed_bot_identity_retries(self):
        self.happy_path()
        self.down('/users/', 500)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'ready', state['reason'])
        self.assertTrue(state['reason'].startswith('retrying (1/3) after: '), state['reason'])

    def test_a_sync_failing_four_times_after_a_stage_ran_pauses(self):
        self.happy_path()
        real = adapter.clean_clone
        calls = []

        def clean_clone(repo, environment):
            calls.append(repo)

            if len(calls) > 1:  # setup's passes, the sync's fails
                raise adapter.GitUnavailable(FETCH_500)

            return real(repo, environment)

        with mock.patch.object(adapter, 'clean_clone', clean_clone):
            for tries in (1, 2, 3):
                calls.clear()
                self.main(FEATURE)
                self.assertRetrying(tries, 'rebase')
                self.assertEqual(len(calls), 4, 'setup, then the sync tried 3 times')

            calls.clear()
            self.main(FEATURE)

        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(len(self.claude_calls('thing-01-plan')), 1)

    def second_fetch_fails(self, error):
        """Setup's fetch passes, every later one (the stage's) raises `error`."""
        real = adapter.clean_clone
        calls = []

        def clean_clone(repo, environment):
            calls.append(repo)

            if len(calls) >= 2:
                raise error

            return real(repo, environment)

        return mock.patch.object(adapter, 'clean_clone', clean_clone)

    COMMANDS = {'fetch': '+refs/heads/*:refs/remotes/origin/*', 'set-head': 'set-head', 'clone': '--no-checkout',
                'push': 'push'}

    @contextlib.contextmanager
    def git_fails(self, command, failures=1, stderr=RESET, exception=None, skip=0, landed=False):
        """Every process runs for real, except the runner's own `command` (fetch, set-head, clone or push of the clone):
        after `skip` passing calls, the next `failures` ones exit 128 with `stderr` (a template on the origin URL) or
        raise `exception`; landed=True runs the real push before it fails. self.git_calls counts that command."""
        real, origin, clone = subprocess.run, str(self.fixture.origin), str(self.fixture.clone)
        self.git_calls = 0

        def run(argv, *arguments, **options):
            ours = (argv[:1] == ['git'] and self.COMMANDS[command] in argv
                    and (command == 'clone' or argv[1:3] == ['-C', clone]) and (command != 'push' or origin in argv))

            if not ours:
                return real(argv, *arguments, **options)

            self.git_calls += 1

            if not skip < self.git_calls <= skip + failures:
                return real(argv, *arguments, **options)

            if exception:
                raise exception

            if landed:
                real(argv, *arguments, **options)

            return subprocess.CompletedProcess(argv, 128, '', stderr.format(url=origin))

        with mock.patch.object(subprocess, 'run', run):
            yield

    def retry_lines(self):
        return [line for line in self.output.splitlines() if line.startswith('git could not reach GitHub')]

    def heals(self, command, failures=1, stderr=RESET):
        self.happy_path()

        with self.git_fails(command, failures, stderr):
            self.assertEqual(self.main(FEATURE), 0, self.errors)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual([entry['reason'] for entry in state['history']
                          if 'retrying' in entry['reason'] or 'GitHub' in entry['reason']], [])
        self.assertEqual([message for message, _ in self.pings if 'GitHub' in message], [])
        lines = self.retry_lines()
        self.assertEqual(len(lines), failures, self.output)
        self.assertTrue(lines[0].startswith('git could not reach GitHub (attempt 1/3), trying again in 0s: '), lines)

    def test_a_single_git_failure_heals_unrecorded_fetch(self):
        self.heals('fetch')

    def test_a_single_git_failure_heals_unrecorded_set_head(self):
        self.heals('set-head')

    def test_a_single_git_failure_heals_unrecorded_clone(self):
        self.heals('clone')
        self.assertEqual(self.git_calls, 2)

    def test_two_git_failures_heal_unrecorded_on_the_third_attempt(self):
        self.heals('clone', failures=2)
        self.assertEqual(self.git_calls, 3)

    def test_a_single_git_failure_heals_unrecorded_push(self):
        self.heals('push', stderr=RPC_RESET)
        self.assertEqual(self.git_calls, 2)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), self.state()['published_sha'])

    def test_three_git_failures_in_a_stage_retry_in_15_minutes(self):
        for command, stderr, label in (('fetch', RESET, 'git fetch --quiet --prune --no-tags in '),
                                       ('push', RPC_RESET, 'git push --quiet --force-with-lease=')):
            with self.subTest(command=command):
                self.to_publish()
                before, pings = self.state(), len(self.pings)

                with self.git_fails(command, failures=99, stderr=stderr, skip=1 if command == 'fetch' else 0):
                    self.main(FEATURE)

                state = self.assertRetrying(1)
                self.assertTrue(state['reason'].startswith('retrying (1/3) after: asking GitHub failed: '),
                                state['reason'])
                self.assertIn('Connection reset by peer', state['reason'].splitlines()[0])
                self.assertIn(label, state['reason'])
                self.assertEqual(self.git_calls, 4 if command == 'fetch' else 3, 'run start, then 3 attempts')
                self.assertEqual(len(self.retry_lines()), 2)
                self.assertEqual(len(self.pings), pings + 1)
                message, priority = self.pings[-1]
                self.assertEqual(priority, 'low')
                self.assertTrue(message.startswith('GitHub unavailable, retrying in 15 min: '), message)
                self.assertIn('Connection reset by peer', message)
                self.assertTrue(all(line.endswith('Connection reset by peer') for line in self.retry_lines()),
                                self.retry_lines())
                self.save(before)

    def test_a_push_that_landed_before_the_reset_publishes(self):
        self.happy_path()

        with self.git_fails('push', stderr=RPC_RESET, landed=True):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(self.git_calls, 2)
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])

    def test_a_push_on_a_previous_commit_that_landed_before_the_reset_publishes(self):
        state = self.published()
        first = state['published_sha']
        clone = self.fixture.clone
        second = git(clone, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit-tree', f'{first}^{{tree}}', '-p', first, '-m', 'second')

        output = io.StringIO()

        with self.git_fails('push', stderr=RPC_RESET, landed=True), redirect_stdout(output):
            core.push_branch(state, {'clone': clone}, second)

        self.assertEqual(self.git_calls, 2)
        self.assertEqual(output.getvalue().splitlines(),
                         [f'git could not reach GitHub (attempt 1/3), trying again in {core.GITHUB_RETRY_SECONDS[0]}s: '
                          'error: RPC failed; curl 56 Recv failure: Connection reset by peer'])
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), second)

    def test_a_git_command_killed_by_its_timeout_is_unavailable(self):
        expired = subprocess.TimeoutExpired('git', adapter.GIT_TIMEOUT_SECONDS)
        self.to_publish()
        before = self.state()

        for command in ('fetch', 'set-head', 'push'):
            with self.subTest(command=command):
                with self.git_fails(command, exception=expired, skip=0 if command == 'push' else 1):
                    self.main(FEATURE)

                self.assertIn('timed out', self.assertRetrying(1)['reason'].splitlines()[0])
                self.assertEqual(self.git_calls, 1 if command == 'push' else 2, 'no attempt after a timeout')
                self.assertEqual(self.retry_lines(), [])
                self.save(before)

        shutil.rmtree(self.fixture.clone)

        with self.git_fails('clone', exception=expired):
            self.assertEqual(self.main(FEATURE), 1)

        self.assertIn('timed out', self.errors)
        self.assertEqual(self.git_calls, 1)
        self.assertEqual(self.state(), before, 'at run start it changes nothing on a stage step')
        self.assertFalse((self.fixture.clone / '.git').exists())

    def test_a_refusal_or_a_bad_object_pauses_after_one_attempt(self):
        self.to_publish()
        before = self.state()

        for stderr in (ACCESS_403, 'fatal: bad object 0123456789abcdef0123456789abcdef01234567\n'):
            with self.subTest(stderr=stderr):
                with self.git_fails('fetch', stderr=stderr, skip=1):
                    self.main(FEATURE)

                state = self.state()
                self.assertEqual(state['status'], 'paused', state['reason'])
                self.assertEqual(self.git_calls, 2, 'run start, then one attempt')
                self.assertEqual(self.retry_lines(), [])
                self.save(before)

    def to_publish(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'respond')
        self.assertEqual(self.state()['stage'], 'publish')

    def test_a_failed_fetch_in_publish_retries_and_another_git_error_pauses(self):
        self.to_publish()

        with self.second_fetch_fails(adapter.GitUnavailable(FETCH_500)):
            self.main(FEATURE)

        self.assertRetrying(1)

        with self.second_fetch_fails(adapter.AdapterError('git fetch --quiet: fatal: bad object')):
            self.main(FEATURE)

        state = self.state()
        self.assertEqual(state['status'], 'paused')
        self.assertIn('bad object', state['reason'])

    def test_a_failed_fetch_in_setup_counts_for_a_poller_and_another_git_error_changes_nothing(self):
        self.published()
        state = self.state()

        with mock.patch.object(adapter, 'clean_clone', side_effect=adapter.AdapterError('git fetch: fatal: bad object')):
            self.assertEqual(self.main(FEATURE), 1)

        self.assertEqual(self.state(), state)

        with mock.patch.object(adapter, 'clean_clone', side_effect=adapter.GitUnavailable(FETCH_500)):
            self.assertEqual(self.main(FEATURE), 1)

        self.assertWaiting()

    def hook(self, text):
        write(self.fixture.origin / 'hooks/pre-receive', f"#!/bin/sh\necho '{text}' >&2\nexit 1\n", 0o755)

    def test_a_push_github_failed_retries_and_heals(self):
        self.happy_path()
        self.hook('Internal Server Error')
        self.main(FEATURE)
        self.assertIn('remote: Internal Server Error', self.assertRetrying(1)['reason'])
        (self.fixture.origin / 'hooks/pre-receive').unlink()
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        self.assertEqual(git(self.fixture.origin, 'rev-parse', BRANCH), state['published_sha'])

    def test_a_push_the_remote_rejects_still_pauses(self):
        self.happy_path()
        self.hook('pre-receive hook timed out')

        with self.git_fails('push', failures=0):
            self.main(FEATURE)

        self.assertEqual(self.state()['status'], 'paused')
        self.assertEqual(self.notifications[-1], 'paused: push refused')
        self.assertEqual(self.git_calls, 1)

    def test_a_hook_saying_failed_to_connect_is_a_refusal(self):
        self.happy_path()
        self.main(FEATURE, '--until', 'respond')
        before = self.state()

        for text in ('Failed to connect to github.com port 443', 'Connection reset by peer'):
            with self.subTest(text=text):
                self.hook(text)

                with self.git_fails('push', failures=0):
                    self.main(FEATURE)

                state = self.state()
                self.assertEqual(state['status'], 'paused', state['reason'])
                self.assertIn(f'push of {BRANCH} refused', state['reason'])
                self.assertEqual(self.notifications[-1], 'paused: push refused')
                self.assertEqual(self.git_calls, 1)
                self.save(before)

    # ------------------------------------------------------------------------------------------ wrong verdicts

    def test_failed_jobs_read_spends_no_ci_fix(self):
        sha = self.published()['published_sha']
        self.ci(sha, 'success', 'failure')
        self.down('/jobs', 502)
        self.main(FEATURE)
        self.assertEqual(self.assertWaiting()['ci']['fixes'], 0)
        self.assertEqual(len(self.claude_calls('thing-01-respond-1')), 1)

    def test_failed_log_read_spends_no_rerun_and_a_404_is_still_a_gone_log(self):
        sha = self.published()['published_sha']
        self.ci(sha, 'success', 'failure')

        for run in self.github.check_runs[sha]:
            run['output'] = {}  # no check output to fall back on: a lost log would read as a gone one

        self.log_down(500)
        self.main(FEATURE)
        state = self.assertWaiting()
        self.assertEqual((state['ci']['fixes'], state['ci'].get('reruns', 0)), (0, 0))
        self.assertEqual(self.reruns(), [])
        self.log_down(404)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['status'], 'done')
        self.assertIn('its log is gone', state['reason'])
        self.assertEqual((state['ci']['fixes'], state['ci']['reruns']), (0, 1))

    def test_failed_rerun_post_waits_and_counts_nothing(self):
        sha = self.published()['published_sha']
        self.timed_out(sha)
        self.down('/rerun-failed-jobs', 500, method='POST')
        self.main(FEATURE)
        self.assertEqual(self.assertWaiting()['ci'].get('reruns', 0), 0)
        self.assertEqual(len(self.reruns()), 1, 'one try per poll')
        self.main(FEATURE)
        self.assertEqual(self.assertWaiting()['ci'].get('reruns', 0), 0)
        self.assertEqual(len(self.reruns()), 2)

    # ------------------------------------------------------------------------------------------ the green block

    def green(self, comment=True):
        state = self.published()

        if not comment:
            state['evidence_comment'] = None
            self.save(state)

        self.ci(state['published_sha'], 'success', 'success')

        return state['published_sha']

    def test_failed_evidence_keeps_the_green_ping_for_the_next_poll(self):
        sha = self.green(comment=False)
        self.down('/issues/5/comments', 500, method='POST')
        self.main(FEATURE)
        self.assertEqual(self.assertWaiting()['ci']['reviewed'], None)
        self.assertEqual(self.green_pings(), [])
        self.up()
        self.main(FEATURE)
        self.assertEqual(self.state()['ci']['reviewed'], sha)
        self.assertEqual(len(self.green_pings()), 1)
        self.assertIn('- green on', self.github.comments[1001])
        self.main(FEATURE)
        self.assertEqual(len(self.green_pings()), 1)

    def test_refused_evidence_pauses_and_its_resume_sends_the_ping(self):
        self.green(comment=False)
        self.down('/issues/5/comments', 403, method='POST')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['status'], state['ci']['reviewed']), ('paused', None), state['reason'])
        self.assertEqual(self.green_pings(), [])
        self.up()
        self.main(FEATURE)
        self.assertEqual(len(self.green_pings()), 1)

    def test_a_failed_evidence_edit_posts_no_second_comment(self):
        self.green()
        posts = len(self.posts('/issues/5/comments'))
        self.down('/issues/comments/', 500, method='PATCH')
        self.main(FEATURE)
        self.assertWaiting()
        self.assertEqual(len(self.posts('/issues/5/comments')), posts)
        self.assertEqual(self.green_pings(), [])

    def test_a_refused_evidence_edit_still_posts_a_new_comment(self):
        self.green()
        posts = len(self.posts('/issues/5/comments'))
        self.down('/issues/comments/', 404, method='PATCH')
        self.main(FEATURE)
        self.assertEqual(len(self.posts('/issues/5/comments')), posts + 1)
        self.assertEqual(len(self.green_pings()), 1)

    def test_a_failed_review_request_is_tried_again_on_the_next_poll(self):
        self.green()
        self.down('/requested_reviewers', 500, method='POST')
        self.main(FEATURE)
        state = self.assertWaiting()
        self.assertEqual((state['ci']['reviewed'], state['notes']), (None, []))
        self.assertEqual(self.green_pings(), [])
        self.up()
        self.main(FEATURE)
        self.assertEqual(len(self.posts('/requested_reviewers')), 2)
        self.assertEqual(len(self.green_pings()), 1)

    def test_a_refused_review_request_is_still_noted(self):
        sha = self.green()
        self.down('/requested_reviewers', 422, method='POST')
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['ci']['reviewed'], sha)
        self.assertTrue(any('review request for reviewer1 failed' in note for note in state['notes']), state['notes'])
        self.assertEqual(len(self.green_pings()), 1)


WINDOWS_EVENT = {'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'unifiedWindows': {
    'seven_day': {'utilization': 0.42, 'resetsAt': 2e9}, 'five_hour': {'utilization': 0.1, 'resetsAt': 2e9}}}}
# Hand-built from the fields of the result event a host with many MCP servers got: nothing else of that stream.
PROMPT_TOO_LONG = {'type': 'result', 'subtype': 'success', 'is_error': True, 'terminal_reason': 'prompt_too_long',
                   'api_error_status': 400,
                   'result': 'Prompt is too long · the request is ~213675 tokens (limit 200000)'}


def probe_stream(*events):
    return '\n'.join(json.dumps(event) for event in events) + '\n'


class AdmissionTest(RunnerCase):
    """Admission before every stage, the kill switch, and tick."""

    def test_a_third_run_is_queued_not_waiting(self):
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holders = [subprocess.Popen(['flock', str(self.fixture.base / f'logs/slot-{index}.lock'), 'sleep', '60'],
                                    start_new_session=True) for index in (0, 1)]

        for holder in holders:
            self.addCleanup(holder.kill)

        time.sleep(0.5)
        self.happy_path()
        started = time.monotonic()
        self.assertEqual(self.main(FEATURE), 0)
        self.assertLess(time.monotonic() - started, 10)
        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['reason']), ('plan', 'ready', 'queued: all 2 stage slots busy'))
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.sbx_calls(), [], 'a queued step costs no sandbox')
        self.assertNotIn('queued: all 2 stage slots busy', self.notifications, 'routine: status shows it')
        self.main('status', '-v')
        self.assertIn('stages: 2 running of 2', self.output)

    def test_a_stage_queues_while_the_capped_sbx_daemon_is_down(self):
        self.happy_path()

        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.assertEqual(self.main(FEATURE), 0)
            state = self.state()
            self.assertEqual((state['stage'], state['status'], state['reason']),
                             ('plan', 'ready', 'queued: sbx.service not active (systemctl --user start sbx.service)'))
            self.assertEqual(self.claude_calls(), [])
            self.main('status', '-v')

        self.assertEqual(self.sbx_calls(), [], 'no sbx call (run or status) autostarts an uncapped daemon')
        self.assertIn('template: ? (sbx.service not active)', self.output)
        self.assertIn('stages: 0 running of 2', self.output, 'no slot held')
        self.assertIn('sbx.service: not active — stages queue', self.output)

    def test_status_shows_the_vm_memory_against_the_caps_and_the_shims_inside(self):
        cgroup = self.fixture.base / 'cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/sbx.service'
        write(cgroup / 'memory.current', str(15 * 2**30 + 2**29) + '\n')
        write(cgroup / 'memory.max', str(20 * 2**30) + '\n')
        write(cgroup / 'memory.peak', str(18 * 2**30) + '\n')
        write(cgroup / 'memory.stat', f'anon {12 * 2**30}\nfile {3 * 2**30}\nanon_thp 0\n')
        write(cgroup / 'memory.events', 'low 0\nhigh 42\nmax 0\noom 1\noom_kill 1\noom_group_kill 0\n')
        write(cgroup / 'memory.pressure', 'some avg10=1.00 avg60=2.50 avg300=0.00 total=1\n'
                                          'full avg10=0.50 avg60=1.25 avg300=0.00 total=1\n')
        relative = '/' + str(cgroup.relative_to(self.fixture.base / 'cgroup'))
        proc = self.fixture.base / 'proc'

        for pid, cmdline, group in (('11', b'/usr/bin/containerd-shim-nerdbox-v1\0-id\0a', relative),
                                    ('12', b'/usr/bin/containerd-shim-nerdbox-v1\0-id\0b', relative),
                                    ('13', b'/usr/bin/containerd-shim-nerdbox-v1\0-id\0c', '/user.slice/tmux.scope'),
                                    ('14', b'/usr/bin/sbx\0daemon\0start', relative)):
            write(proc / pid / 'cmdline', cmdline.decode())
            write(proc / pid / 'cgroup', f'0::{group}\n')

        with mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup):
            self.main('status', '-v')

        self.assertIn('sbx.service: VMs use 15.5 GiB (anon 12.0, peak 18.0) of ? soft / 20.0 hard · swap ? of ? · '
                      'oom 1 · pressure full avg60 1.25% · shims 2/3', self.output)

    def test_the_header_shows_reserved_against_the_soft_cap(self):
        cgroup = self.fixture.base / 'cgroup/sbx.service'
        write(cgroup / 'memory.current', str(10 * 2**30) + '\n')
        write(cgroup / 'memory.max', str(19 * 2**30 + 2**29) + '\n')
        write(cgroup / 'memory.high', str(16 * 2**30 + 2**29) + '\n')
        write(self.fixture.sbx / 'meta.json', json.dumps({
            'ci-1-1': {'status': 'running', 'memory_mib': 8192},
            'ci-2-1': {'status': 'running', 'memory_mib': 7168},
            'pl-shop-thing-01': {'status': 'stopped', 'memory_mib': 8192},
        }))

        with mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup), \
                mock.patch.object(core.sbx_host, 'mem_available_gib', return_value=12.34):
            self.main('status')
            memory = self.output.splitlines()[1]
            self.assertEqual(memory, 'memory   VMs 10.0/16.5 · reserved 15.0/16.5 · host free 12.3 GiB',
                             'stopped VMs hold nothing')
            self.assertTrue(self.output.splitlines()[0].endswith(
                '   [stages queue: reserved 15.0 + 8.5 GiB > 16.5 (high)]'), "the queued step's VM would not fit")
            write(self.fixture.sbx / 'meta.json', json.dumps({
                'ci-1-1': {'status': 'running', 'memory_mib': 8192},
                'pl-shop-thing-01': {'status': 'running', 'memory_mib': 8192},
                'pl-shop-thing-02': {'status': 'running', 'memory_mib': 8192},
            }))
            self.main('status')
            memory = self.output.splitlines()[1]
            self.assertEqual(memory, 'memory   VMs 10.0/16.5 · reserved 24.5 > 16.5 · host free 12.3 GiB')
            self.assertEqual(self.output.splitlines()[0].count('['), 1, 'reserved over the budget is no badge of its own')
            write(cgroup / 'memory.high', 'max\n')
            self.main('status')
            memory = self.output.splitlines()[1]
            self.assertEqual(memory, 'memory   VMs 10.0/19.5 hard · reserved 24.5 · host free 12.3 GiB',
                             'no MemoryHigh: no budget to be over')

            write(self.fixture.sbx / 'meta.json', json.dumps({'pl-shop-thing-01': {'status': 'stopped'}}))
            self.main('status')
            self.assertEqual(self.output.splitlines()[1], 'memory   VMs 10.0/19.5 hard · reserved 0.0 · host free 12.3 GiB')

    def test_the_memory_line_fits_80_columns_and_marks_each_alarm(self):
        def line(**values):
            return core.render(view_model([], memory=memory_reading(**values)), width=80)[1]

        self.assertEqual(line(), 'memory   VMs 10.0/16.5 · reserved 24.5/26.5 · host free 13.5 GiB')
        self.assertEqual(line(high=float('inf')), 'memory   VMs 10.0/19.5 hard · reserved 24.5/26.5 · host free 13.5 GiB')
        self.assertEqual(line(high=float('inf'), max=float('inf')),
                         'memory   VMs 10.0 · reserved 24.5/26.5 · host free 13.5 GiB')
        self.assertEqual(line(high=None, max=None, budget=None), 'memory   VMs 10.0 · reserved 24.5 · host free 13.5 GiB')
        self.assertEqual(line(reservations=None, floor=None, free=3.0), 'memory   VMs 10.0/16.5 · host free 3.0 GiB')
        alarms = {'budget': 23 * 1024, 'free': 9.99}
        self.assertEqual(line(**alarms), 'memory   VMs 10.0/16.5 · reserved 24.5 > 23.0 · host free 9.9 < 10 GiB')
        self.assertEqual(core.render(view_model([], memory=memory_reading(**alarms)), color=True, width=80)[1],
                         'memory   VMs 10.0/16.5 · \x1b[33mreserved 24.5 > 23.0\x1b[0m · '
                         '\x1b[33mhost free 9.9 < 10 GiB\x1b[0m')
        self.assertEqual(line(free=10.0), 'memory   VMs 10.0/16.5 · reserved 24.5/26.5 · host free 10.0 GiB',
                         'at the floor still fits, as sbx-host decides')
        widest = memory_reading(current=99.9 * 2**30, high=float('inf'), max=99.9 * 2**30, budget=88.8 * 1024,
                                reservations=[('x', 'pl', 99.9 * 1024)], free=88.88, floor=99)
        self.assertEqual(core.memory_line(widest)[0],
                         'memory   VMs 99.9/99.9 hard · reserved 99.9 > 88.8 · host free 88.8 < 99 GiB')
        self.assertLessEqual(core.text_width(core.memory_line(widest)[0]), 80, 'every part at its widest below 100 GiB')

    def test_status_verbose_splits_the_reservations_and_shows_the_floor(self):
        cgroup = self.fixture.base / 'cgroup/sbx.service'
        write(cgroup / 'memory.current', str(10 * 2**30) + '\n')
        write(cgroup / 'memory.high', str(16 * 2**30 + 2**29) + '\n')
        write(self.fixture.sbx / 'meta.json', json.dumps({
            'ci-1-1': {'status': 'running', 'memory_mib': 8192},
            'pl-shop-thing-01': {'status': 'running', 'memory_mib': 8192},
            'pl-shop-thing-02': {'status': 'running', 'memory_mib': 8192},
        }))

        with mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup), \
                mock.patch.object(core.sbx_host, 'mem_available_gib', return_value=12.34):
            self.main('status', '-v')
            self.assertIn('\nreserved: 24.5 GiB of 16.5 (high) · stages 17.0 + CI 7.5 · ', self.output)
            self.assertIn('\nhost free 12.3 GiB (floor 0)\n', self.output)
            write(self.fixture.sbx_host_config, '{broken')
            self.main('status', '-v')
            self.assertIn('\nhost free 12.3 GiB (floor ?)\n', self.output)
            self.main('status')
            self.assertEqual(self.output.splitlines()[1], 'memory   VMs 10.0/16.5 · host free 12.3 GiB',
                             'no reservations and no floor to be under')
            write(self.fixture.sbx / 'meta.json', json.dumps({}))
            write(self.fixture.sbx_host_config, json.dumps({'floorGib': 0}))
            self.main('status', '-v')
            self.assertIn('\nreserved: 0.0 GiB of 16.5 (high)\n', self.output)

    def test_low_memory_queues(self):
        self.happy_path()

        with mock.patch.object(core.sbx_host, 'mem_available_gib', return_value=3.5):
            write(self.fixture.sbx_host_config, json.dumps({'floorGib': 10}))
            self.main(FEATURE)

        self.assertEqual(self.state()['reason'], 'queued: 3.5 GiB free < 10 GiB')

    def test_high_weekly_usage_queues_and_the_run_ends(self):
        self.usage(0.82)
        self.happy_path()
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['reason'], 'queued: weekly usage 82% ≥ 80%')
        self.assertEqual(self.claude_calls(), [])

    def test_usage_is_checked_before_every_stage(self):
        self.happy_path(**{'thing-01-plan': [dict(PLAN, weekly=0.85)]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['reason']), ('implement', 'queued: weekly usage 85% ≥ 80%'))
        self.assertEqual(self.sandbox_status(), 'stopped')

    def test_stale_usage_is_refreshed_by_a_probe(self):
        self.usage(0.1, age=core.USAGE_STALE_SECONDS + 60)
        probes = []

        def probe():
            probes.append(1)
            core.write_usage({'seven_day': {'utilization': 0.9, 'resetsAt': time.time() + 3600},
                              'five_hour': {'utilization': 0.1, 'resetsAt': time.time() + 3600}})

        with mock.patch.object(core, 'usage_probe', probe):
            self.main(FEATURE)

        self.assertEqual(probes, [1])
        self.assertEqual(self.state()['reason'], 'queued: weekly usage 90% ≥ 80%')

    def test_a_reading_past_its_reset_is_ignored(self):
        self.usage(0.95, resets_in=-60)
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.state()['stage'], 'implement', self.state()['reason'])

    def carried_usage(self):
        """A reading 90 min old whose five_hour window then goes missing from a fresh event."""
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time() - 5400,
            'five_hour': {'utilization': 0.75, 'resetsAt': time.time() + 3600},
            'seven_day': {'utilization': 0.1, 'resetsAt': time.time() + 86400}}))
        core.write_usage({'seven_day': {'utilization': 0.2, 'resetsAt': time.time() + 86400}})

    def test_a_window_the_event_omits_is_kept_with_its_reading_time(self):
        self.carried_usage()
        usage = core.read_usage()
        self.assertEqual(usage['five_hour']['utilization'], 0.75)
        self.assertAlmostEqual(usage['five_hour']['at'], time.time() - 5400, delta=60)
        self.assertEqual(usage['seven_day']['utilization'], 0.2)
        self.assertAlmostEqual(usage['seven_day']['at'], usage['at'], delta=1)
        self.happy_path()
        self.main(FEATURE)
        self.assertEqual(self.state()['reason'], 'queued: 5-hour usage 75% ≥ 70%')
        self.assertEqual(self.claude_calls(), [])

    def test_an_expired_window_is_not_carried(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time() - 5400,
            'five_hour': {'utilization': 0.75, 'resetsAt': time.time() - 60}}))
        core.write_usage({'seven_day': {'utilization': 0.2, 'resetsAt': time.time() + 86400}})
        self.assertNotIn('five_hour', core.read_usage())

    def test_a_reading_written_before_windows_had_their_own_time_still_carries(self):
        self.usage(0.2, age=600)
        old = core.read_usage()['at']
        self.main('status')
        self.assertNotIn('min old', self.output)
        core.write_usage({'seven_day': {'utilization': 0.3, 'resetsAt': time.time() + 86400}})
        usage = core.read_usage()
        self.assertEqual(usage['five_hour']['utilization'], 0.1)
        self.assertEqual(usage['five_hour']['at'], old)
        self.main('status')
        self.assertIn('5h 10% (10 min old)', self.output.splitlines()[0])

    def test_status_shows_a_carried_window_age_and_hides_a_missing_one(self):
        self.carried_usage()
        self.main('status')
        self.assertIn('claude weekly 20% · 5h 75% (90 min old) · stages', self.output.splitlines()[0])
        self.main('status', '-v')
        self.assertIn('claude usage: weekly 20% · 5h 75% (90 min old) (0 min ago;', self.output)
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'seven_day': {'utilization': 0.2, 'resetsAt': time.time() + 86400}}))
        self.main('status')
        header = self.output.splitlines()[0]
        self.assertIn('claude weekly 20% · stages', header)
        self.assertNotIn('5h', header)
        self.main('status', '-v')
        usage_line = next(line for line in self.output.splitlines() if line.startswith('claude usage:'))
        self.assertIn('claude usage: weekly 20% (0 min ago;', usage_line)
        self.assertNotIn('5h', usage_line)

    def test_status_hides_a_null_window(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'five_hour': None,
            'seven_day': {'utilization': 0.2, 'resetsAt': time.time() + 86400}}))
        self.main('status')
        self.assertIn('claude weekly 20% · stages', self.output.splitlines()[0])

    def test_status_shows_a_five_hour_window_alone(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'five_hour': {'utilization': 0.1, 'resetsAt': time.time() + 3600}}))
        self.main('status')
        self.assertIn('claude 5h 10% · stages', self.output.splitlines()[0])

    def test_status_with_no_reported_window_says_usage_unknown(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'seven_day_opus': {'utilization': 0.3, 'resetsAt': time.time() + 86400}}))
        self.main('status')
        self.assertIn('claude usage ? · stages', self.output.splitlines()[0])
        self.main('status', '-v')
        self.assertIn('claude usage: none reported (0 min ago;', self.output)

    def test_a_weekly_window_alone_under_its_limit_admits(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'seven_day': {'utilization': 0.2, 'resetsAt': time.time() + 86400}}))
        self.assertIsNone(core.usage_problem(adapter.DEFAULT_ADMISSION, probe=False))

    def test_status_shows_an_expired_or_unreadable_window_as_unknown(self):
        self.usage(0.95, resets_in=-60)
        self.main('status')
        self.assertIn('claude weekly ? · 5h 10% · stages', self.output.splitlines()[0])
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time(), 'seven_day': {'utilization': None, 'resetsAt': time.time() + 86400},
            'five_hour': {'utilization': 0.1, 'resetsAt': time.time() + 3600}}))
        self.main('status')
        self.assertIn('claude weekly ? · 5h 10% · stages', self.output.splitlines()[0])

    def test_the_usage_probe_reads_the_haiku_stream(self):
        stream = '\n'.join(json.dumps(event) for event in (
            {'type': 'system', 'subtype': 'init', 'model': core.USAGE_PROBE_MODEL},
            {'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'unifiedWindows': {
                'seven_day': {'utilization': 0.42, 'resetsAt': 2e9}, 'five_hour': {'utilization': 0.1, 'resetsAt': 2e9}}}},
            {'type': 'result', 'subtype': 'success'}))

        with mock.patch.object(core.subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, stream, '')) as run:
            self.assertIsNone(core.usage_probe())

        argv = run.call_args.args[0]
        self.assertEqual(argv[argv.index('--model') + 1], 'claude-haiku-5-5')
        self.assertIn('--no-session-persistence', argv)
        self.assertEqual(core.read_usage()['seven_day']['utilization'], 0.42)

    def test_the_usage_probe_creates_the_state_dir_it_runs_in(self):
        stream = '\n'.join(json.dumps(event) for event in (
            {'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed', 'unifiedWindows': {
                'seven_day': {'utilization': 0.42, 'resetsAt': 2e9}, 'five_hour': {'utilization': 0.1, 'resetsAt': 2e9}}}},
            {'type': 'result', 'subtype': 'success'}))
        state = self.fixture.base / 'fresh-state'

        def run(argv, **kwargs):
            self.assertTrue(Path(kwargs['cwd']).is_dir())

            return subprocess.CompletedProcess(argv, 0, stream, '')

        with mock.patch.object(core, 'LOGS', state), mock.patch.object(core.subprocess, 'run', side_effect=run):
            self.assertIsNone(core.usage_probe())

    def probe_answers(self, *answers):
        """`subprocess.run` answers the host's `claude` calls from `answers`, in turn (the last one repeats): a
        (exit code, stdout, stderr) or an exception to raise. Every other command runs for real. Returns the list the
        `claude` calls are recorded in, as (argv, keyword arguments)."""
        real, calls = subprocess.run, []

        def run(argv, *arguments, **keywords):
            if list(argv[:2]) != [core.CLAUDE, '-p']:
                return real(argv, *arguments, **keywords)

            calls.append((argv, keywords))
            answer = answers[min(len(calls), len(answers)) - 1]

            if isinstance(answer, BaseException):
                raise answer

            return subprocess.CompletedProcess(argv, *answer)

        patch = mock.patch.object(core.subprocess, 'run', side_effect=run)
        patch.start()
        self.addCleanup(patch.stop)

        return calls

    def stored_problem(self):
        return json.loads((self.fixture.base / 'logs/usage.json').read_text()).get('probe_problem')

    def test_the_usage_probe_loads_nothing_of_the_host(self):
        calls = self.probe_answers((0, probe_stream(WINDOWS_EVENT), ''))
        self.assertIsNone(core.usage_probe())
        argv, keywords = calls[0]
        self.assertEqual(argv, ['claude', '-p', 'Reply with OK only.', '--model', 'claude-haiku-5-5',
                                '--safe-mode', '--tools', '', '--strict-mcp-config', '--disallowedTools', 'mcp__*',
                                '--no-session-persistence', '--output-format', 'stream-json', '--verbose'])
        self.assertEqual(argv, core.usage_probe_argv())
        self.assertEqual(keywords['cwd'], str(self.fixture.base / 'logs'))
        self.assertIs(keywords['stdin'], subprocess.DEVNULL)
        self.assertEqual(keywords['timeout'], 180)

    def test_the_sweep_and_the_probe_share_their_isolation_flags(self):
        flags = list(core.HOST_CALL_ISOLATION)
        self.assertEqual(flags, ['--safe-mode', '--tools', '', '--strict-mcp-config', '--disallowedTools', 'mcp__*'])

        for argv in (core.usage_probe_argv(), core.judge_argv()):
            start = argv.index('--safe-mode')
            self.assertEqual(argv[start:start + len(flags)], flags)
            self.assertTrue(argv[start + len(flags)].startswith('--'), 'a flag ends the variadic --disallowedTools')

    def test_a_failed_probe_names_the_result_event_s_cause(self):
        self.probe_answers((1, probe_stream({'type': 'system', 'subtype': 'init'}, PROMPT_TOO_LONG), ''))
        self.assertEqual(core.usage_probe(), 'usage probe failed: prompt_too_long: Prompt is too long · the request is '
                                             '~213675 tokens (limit 200000) (exit 1)')

    def test_a_failed_probe_falls_back_to_the_subtype_the_errors_and_stderr(self):
        for answer, expected in (
                ((1, probe_stream({'type': 'result', 'subtype': 'error_during_execution', 'is_error': True,
                                   'errors': ['Not logged in · Please run /login']}), 'ignored'),
                 'error_during_execution: Not logged in · Please run /login (exit 1)'),
                ((1, probe_stream({'type': 'result', 'subtype': 'success', 'is_error': True, 'result': ''}),
                  'warning\nfirst\nError: no credentials\n'), 'first Error: no credentials (exit 1)'),
                ((2, '', 'error: unknown option --safe-mode\n'), 'error: unknown option --safe-mode (exit 2)'),
                ((0, probe_stream({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'OK'}), ''),
                 'no rate_limit_event in the stream (exit 0)'),
                ((0, probe_stream({'type': 'rate_limit_event', 'rate_limit_info': {'status': 'allowed'}}), ''),
                 'the rate_limit_event has no unifiedWindows (exit 0)'),
                ((1, 'not json\n', ''), 'no rate_limit_event in the stream (exit 1)')):
            with self.subTest(expected=expected), mock.patch.object(
                    core.subprocess, 'run', return_value=subprocess.CompletedProcess([], *answer)):
                self.assertEqual(core.usage_probe(), f'usage probe failed: {expected}')

    def test_a_failed_probe_s_cause_is_one_printable_capped_line(self):
        hostile = dict(PROMPT_TOO_LONG, result='too\x1b[31m long\rhidden\u202egnol\nsecond line')
        self.probe_answers((1, probe_stream(hostile), ''), (1, probe_stream(dict(PROMPT_TOO_LONG, result='x' * 400)), ''))
        self.assertEqual(core.usage_probe(),
                         'usage probe failed: prompt_too_long: too [31m long hidden gnol second line (exit 1)')
        self.assertEqual(core.usage_probe(), f"usage probe failed: {'prompt_too_long: ' + 'x' * 143}… (exit 1)")

    def test_a_probe_that_cannot_run_or_never_answers_says_so_without_python_s_error(self):
        self.probe_answers(FileNotFoundError(2, 'No such file or directory', 'claude'),
                           subprocess.TimeoutExpired(['claude', '-p', 'secret argv'], 180))
        self.assertEqual(core.usage_probe(), 'usage probe failed: cannot run claude: No such file or directory')
        self.assertEqual(self.stored_problem()['text'],
                         'usage probe failed: cannot run claude: No such file or directory')
        self.assertEqual(core.usage_probe(), 'usage probe failed: no answer in 180 s')
        self.assertEqual(self.stored_problem()['text'], 'usage probe failed: no answer in 180 s')

    def test_a_failed_probe_stores_its_problem_and_keeps_the_last_reading(self):
        self.usage(0.3, age=core.USAGE_STALE_SECONDS + 60)
        before = core.read_usage()
        self.probe_answers((1, probe_stream(PROMPT_TOO_LONG), ''), (0, probe_stream(WINDOWS_EVENT), ''))
        failure = core.usage_probe()
        stored = self.stored_problem()
        self.assertEqual(stored['text'], failure)
        self.assertAlmostEqual(stored['at'], time.time(), delta=5)
        self.assertEqual(core.usage_probe_problem(), stored)
        self.assertEqual({key: value for key, value in core.read_usage().items() if key != 'probe_problem'}, before,
                         'the reading and its `at` are untouched: it still reads as stale')
        self.assertIsNone(core.usage_probe(), 'a later probe with windows')
        self.assertIsNone(self.stored_problem())
        self.assertIsNone(core.usage_probe_problem())
        self.assertEqual(core.read_usage()['seven_day']['utilization'], 0.42)

    def test_a_fresh_reading_clears_the_stored_problem(self):
        core.record_usage_probe_problem('usage probe failed: x (exit 1)')
        self.assertEqual(self.stored_problem()['text'], 'usage probe failed: x (exit 1)')
        core.write_usage({'seven_day': {'utilization': 0.3, 'resetsAt': time.time() + 86400}})
        self.assertIsNone(self.stored_problem())
        self.assertEqual(sorted(core.read_usage()), ['at', 'five_hour', 'seven_day'])

    def test_a_stored_problem_alone_is_no_reading(self):
        (self.fixture.base / 'logs/usage.json').unlink()
        self.probe_answers((1, probe_stream(PROMPT_TOO_LONG), ''))
        failure = core.usage_probe()
        self.assertEqual(sorted(json.loads((self.fixture.base / 'logs/usage.json').read_text())), ['probe_problem'])
        self.assertIsNone(core.read_usage(), 'no top-level `at`: the next tick probes again')
        self.assertEqual(core.usage_probe_problem()['text'], failure)
        self.assertEqual(core.usage_problem(adapter.DEFAULT_ADMISSION, probe=False), failure)

    def test_a_reached_limit_without_windows_is_stored_as_the_limit(self):
        self.usage(0.3, age=core.USAGE_STALE_SECONDS + 60)
        self.probe_answers((1, probe_stream({'type': 'rate_limit_event', 'rate_limit_info': {
            'status': 'rejected', 'rateLimitType': 'five_hour'}}), ''))
        self.assertEqual(core.usage_probe(), 'usage limit (five_hour) reached')
        self.assertEqual(self.stored_problem()['text'], 'usage limit (five_hour) reached')
        self.assertEqual(core.usage_probe_reading(), (
            'usage probe failed: the rate_limit_event has no unifiedWindows (exit 1)', 'usage limit (five_hour) reached'))

    def test_a_failing_probe_queues_at_every_tick_and_the_status_names_its_cause(self):
        failure = ('usage probe failed: prompt_too_long: Prompt is too long · the request is ~213675 tokens '
                   '(limit 200000) (exit 1)')
        self.usage(0.2, age=core.USAGE_STALE_SECONDS + 60)
        core.mark(self.state(), 'ready', 'queued: x')
        calls = self.probe_answers((1, probe_stream(PROMPT_TOO_LONG), ''), (1, probe_stream(PROMPT_TOO_LONG), ''),
                                   (0, probe_stream(WINDOWS_EVENT), ''))
        self.main('tick')
        self.assertIn(f'tick: 1 queued ({failure})', self.output)
        self.main('tick')
        self.assertIn(f'tick: 1 queued ({failure})', self.output)
        self.assertEqual(len(calls), 2, 'the stored problem never counts as a reading: every tick probes')
        self.assertEqual(self.spawned, [], 'under both limits, and still nothing starts')
        self.main('status')
        self.assertEqual(len(calls), 2, 'the status never probes')
        header = self.output.splitlines()[0]
        self.assertIn('(stale)', header)
        self.assertTrue(header.endswith(f'[stages queue: {failure}]'), header)
        self.main('status', '-v')
        self.assertIn(f'usage probe: 0 min ago: {failure}\n', self.output)
        self.assertEqual(len(calls), 2)
        self.main('tick')
        self.assertEqual((len(calls), self.spawned), (3, [(REPO, FEATURE)]), self.output)
        self.main('status')
        self.assertNotIn('usage probe', self.output)
        self.main('status', '-v')
        self.assertNotIn('usage probe', self.output)

    def test_a_fresh_reading_beside_a_stored_problem_shows_no_badge(self):
        core.mark(self.state(), 'ready', 'queued: x')
        core.record_usage_probe_problem('usage probe failed: x (exit 1)')
        self.assertIsNotNone(core.usage_probe_problem(), 'a probe that lost its race with a stage left it')
        self.assertIsNone(core.usage_problem(adapter.DEFAULT_ADMISSION, probe=False))
        self.main('status')
        self.assertNotIn('usage probe', self.output)
        self.main('status', '-v')
        self.assertNotIn('usage probe', self.output)

    def test_a_stale_reading_over_its_limit_still_shows_the_probe_s_problem_first(self):
        self.usage(0.95, age=core.USAGE_STALE_SECONDS + 60)
        core.record_usage_probe_problem('usage probe failed: x (exit 1)')
        self.assertEqual(core.usage_problem(adapter.DEFAULT_ADMISSION, probe=False), 'usage probe failed: x (exit 1)')

    def test_the_header_keeps_the_probe_s_cause_at_120_columns(self):
        write(self.fixture.base / 'logs/usage.json', json.dumps({
            'at': time.time() - core.USAGE_STALE_SECONDS - 60,
            'seven_day': {'utilization': 0.54, 'resetsAt': time.time() + 86400}}))
        core.mark(self.state(), 'ready', 'queued: x')
        self.probe_answers((1, probe_stream(PROMPT_TOO_LONG), ''))
        core.usage_probe()
        header = core.render(core.status_model(), width=120)[0]
        self.assertEqual(core.text_width(header), 120)
        self.assertIn('claude weekly 54% (stale)', header)
        self.assertTrue(header.endswith('[stages queue: usage probe failed: prompt_too_long:…'), header)

    def test_a_repeated_queue_reason_does_not_grow_the_history(self):
        self.usage(0.82)
        self.happy_path()
        self.main(FEATURE)
        self.main(FEATURE)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(sum(1 for entry in state['history'] if entry['reason'].startswith('queued:')), 1)
        self.assertEqual(self.notifications.count('queued: weekly usage 82% ≥ 80%'), 1)

    def test_the_kill_switch_blocks_tick_and_runs(self):
        self.happy_path()
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        core.STOP_FLAG.write_text('now\n')
        self.assertEqual(self.main('tick'), 0)
        self.assertIn('kill switch on', self.output)
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.main(FEATURE), 1)
        self.assertEqual(self.claude_calls(), [])

    def test_stop_all_then_clear_resumes_the_same_session_through_tick(self):
        self.happy_path(**{'thing-01-implement': [{'sleep': 30}, IMPLEMENT]})

        def kill_switch():
            core.STOP_FLAG.write_text('now\n')
            os.kill(os.getpid(), signal.SIGTERM)

        timer = threading.Timer(5, kill_switch)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(self.main(FEATURE), 130)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('implement', 'ready'))
        self.assertIn('stopped by the kill switch', state['reason'])
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.main('tick')
        self.assertEqual(self.spawned, [])
        self.assertEqual(self.main('stop', '--clear'), 0)
        self.assertFalse(core.STOP_FLAG.exists())
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.main(FEATURE, '--until', 'implement')
        first, second = self.claude_calls('thing-01-implement')
        self.assertTrue(second['resume'])
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(self.state()['stage'], 'rebase', self.state()['reason'])

    def test_stop_all_signals_only_held_pipeline_locks_and_stops_sandboxes(self):
        logs = self.fixture.base / 'logs'
        logs.mkdir(exist_ok=True)
        holder = subprocess.Popen([sys.executable, '-c', (
            'import fcntl, os, sys, time\n'
            f"handle = open({str(logs / 'run-shop-other.lock')!r}, 'a+')\n"
            'fcntl.flock(handle, fcntl.LOCK_EX)\n'
            'handle.write(str(os.getpid())); handle.flush()\n'
            'time.sleep(60)  # pipeline run stand-in\n')])
        self.addCleanup(holder.kill)
        bystander = subprocess.Popen(['sleep', '60'])
        self.addCleanup(bystander.kill)
        (logs / 'run-shop-stale.lock').write_text(str(bystander.pid))
        time.sleep(0.8)
        subprocess.run(['sbx', 'create', '--name', 'pl-shop-other-01', '--clone', 'claude', str(self.fixture.origin)],
                       check=True, capture_output=True)
        subprocess.run(['sbx', 'create', '--name', 'unrelated', '--clone', 'claude', str(self.fixture.origin)],
                       check=True, capture_output=True)
        units = []

        with mock.patch.object(core, 'stop_units', lambda: units.append(1)):
            self.assertEqual(self.main('stop', '--all'), 0)

        self.assertTrue(core.STOP_FLAG.exists())
        self.assertEqual(units, [1])
        self.assertEqual(holder.wait(10), -signal.SIGTERM)
        self.assertIsNone(bystander.poll(), 'a pid in an unheld lock file is never signalled')
        self.assertEqual(self.sandbox_status('pl-shop-other-01'), 'stopped')
        self.assertEqual(self.sandbox_status('unrelated'), 'running')
        subprocess.run(['sbx', 'rm', '--force', 'pl-shop-other-01'], capture_output=True)
        subprocess.run(['sbx', 'rm', '--force', 'unrelated'], capture_output=True)

    def test_stop_all_makes_no_sbx_call_while_the_capped_daemon_is_down(self):
        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.assertEqual(self.main('stop', '--all'), 0)

        self.assertTrue(core.STOP_FLAG.exists())
        self.assertIn('no sandbox runs (sbx.service not active)', self.output)
        self.assertEqual(self.sbx_calls(), [], 'the cutover must not autostart the daemon that blocks the unit')


class ReservationTest(RunnerCase):
    """Stage admission by sbx-host's reservations: each stage's VM must fit the budget beside every other VM's reserve,
    and the run claims its reserve until it ends."""

    REFUSED = 'queued: reserved 24.3 + 8.0 GiB > 26.5 (max+swap-1G)'

    def test_a_stage_queues_when_reserved_would_pass_the_budget(self):
        self.budget('pl-shop-other-01', 'pl-shop-another-01', 'ci-1-1')
        self.happy_path()
        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['reason'], self.REFUSED)
        self.assertIn(self.REFUSED, self.notifications)
        self.assertEqual(self.claude_calls(), [])
        self.assertIsNone(self.sandbox_status(), 'no VM is made')
        self.assertEqual(self.claims(), [])

    def test_the_ci_lane_is_kept_free(self):
        self.budget('pl-shop-other-01', 'pl-shop-another-01')
        self.happy_path()

        with mock.patch.object(core.sbx_host, 'ci_lane', return_value=True):
            self.main(FEATURE)

        self.assertEqual(self.state()['reason'], self.REFUSED, 'CI slot 1 waits for a job with no VM: its reserve holds')
        self.published()

    def test_restarting_a_stopped_vm_takes_a_reservation(self):
        self.budget()
        self.happy_path()
        self.main(FEATURE, '--until', 'plan')
        self.assertEqual(self.sandbox_status(), 'stopped')
        self.assertEqual(self.claims(), [], 'the run ended: its claim went with it')
        self.others('pl-shop-other-01', 'pl-shop-another-01', 'ci-1-1')
        self.main(FEATURE)
        self.assertEqual(self.state()['reason'], self.REFUSED)
        self.assertEqual(self.sandbox_status(), 'stopped', 'a stopped VM reserves nothing: it starts once admitted')
        self.others('pl-shop-other-01')
        self.happy_path(**{'thing-01-implement': [self.seeing(IMPLEMENT)]})
        self.main(FEATURE)
        self.assertEqual(self.seen(), [SANDBOX])
        self.assertEqual((self.state()['stage'], self.state()['status']), ('done', 'done'), self.state()['reason'])

    def test_a_runs_next_stage_does_not_count_its_own_claim(self):
        self.budget('pl-shop-other-01', 'pl-shop-another-01')  # 16.0 + 8.0 of 26.5: room for this one stage
        self.published()

    def test_the_claim_lives_until_the_run_ends(self):
        self.budget()
        between = []
        quiesce = core.backend.quiesce

        def recorded(name):
            quiesce(name)
            between.append([name for name, _, _ in core.sbx_host.reservations()])

        with mock.patch.object(core.backend, 'quiesce', recorded):
            self.published()

        self.assertGreaterEqual(len(between), 3)
        self.assertEqual({tuple(names) for names in between}, {(SANDBOX,)},
                         'stopped between stages, the VM still reserves its memory')
        self.assertEqual(self.claims(), [])

    def test_moving_to_the_next_step_moves_the_claim(self):
        write(self.fixture.feature / '02-other/brief.md', '# 02 Other\n')
        self.published(**{'thing-02-plan': [self.seeing(
            {'run': ["printf '# Plan 2\\n' > $HOME/plans/thing/02-other/plan.md"]})]})
        self.github.pull(5)['merged'] = True
        self.budget('pl-shop-other-01', 'pl-shop-another-01')
        self.assertTrue(core.claim_memory(SANDBOX)[0], "step 01's claim, as its last stage left it")
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0)
        self.assertEqual(self.state('02')['stage'], 'implement', self.state('02')['reason'])
        self.assertEqual(self.seen(), ['pl-shop-thing-02'])
        self.assertEqual(self.claims(), [])


class FakeTerminal(io.StringIO):
    def isatty(self):
        return True


class FakeKeyboard:
    """A terminal's input side: a pipe the test writes keys into."""

    def __init__(self, test):
        self.read_end, self.write_end = os.pipe()
        test.addCleanup(os.close, self.read_end)
        test.addCleanup(os.close, self.write_end)

    def isatty(self):
        return True

    def fileno(self):
        return self.read_end

    def press(self, keys):
        os.write(self.write_end, keys)


def view_row(feature, group, position, text, repo=REPO, action=None, link=None, hold=None, queue=(0, '')):
    return {'repo': repo, 'feature': feature, 'group': group, 'position': position, 'text': text, 'action': action,
            'link': link, 'hold': hold, 'queue': queue}


def view_model(rows, **extra):
    """A compact status model without any repo state behind it."""
    return {'now': time.time(), 'usage': None, 'slots': (1, 2), 'memory': None, 'ci': [], 'badges': [],
            'show_all': False, 'rows': rows, 'order': [], 'repos': len({row['repo'] for row in rows}), 'skipped': [],
            'backlog': [], **extra}


def memory_reading(**values):
    """The memory fields the compact line reads: 10 GiB used of a 16.5 soft and 19.5 hard cap, 24.5 GiB reserved of a
    26.5 budget, 13.5 GiB free above a 10 GiB floor."""
    return {'current': 10 * 2**30, 'high': 16.5 * 2**30, 'max': 19.5 * 2**30,
            'reservations': [('pl-shop-a-01', 'pl', 17 * 1024), ('ci-1-1', 'ci', 7.5 * 1024)], 'budget': 26.5 * 1024,
            'free': 13.5, 'floor': 10, **values}


MOCKUP_ROWS = [
    view_row('tags', 'needs', '1/4', 'plan asks 2 questions', action='pipeline answer tags'),
    view_row('billing', 'needs', '2/2 auto', 'review 2: 3 blocking', action='pipeline approve billing'),
    view_row('search', 'needs', '1/3', 'implement paused: gates failed 3×: test', action='pipeline show search'),
    view_row('csv-export', 'review', '3/5', 'PR #701 green', link='https://github.com/acme/shop/pull/701'),
    view_row('follow-ups', 'running', '2/7 auto', 'implement  12m  14:02 Edit src/app/thing.ts'),
    view_row('reports', 'queued', '1/3', 'plan · all 2 stage slots busy'),
    view_row('follow-ups-web', 'waiting', '6/7 auto', 'PR #707 CI running', link='https://github.com/acme/shop/pull/707'),
    view_row('limits', 'waiting', '2/3', 'limit until 15:00'),
    view_row('exports', 'held', '1/2', 'after csv-export', hold='csv-export'),
    view_row('old', 'held', '2/2', 'by you', action='pipeline start old', hold='you'),
    view_row('upkeep-automation', 'deferred', '4/4', '1 open item', repo='acme/tools',
             action='/deferred-sweep upkeep-automation'),
]


def plain(line):
    return re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', re.sub(r'\x1b\]8;;[^\x1b]*\x1b\\', '', line))


def sections(lines, titles):
    """{title: its row lines} of rendered status lines."""
    found, current = {}, None

    for line in lines:
        if line in titles:
            current = found.setdefault(line, [])
        elif line == '':
            current = None
        elif current is not None:
            current.append(line)

    return found


class ViewTest(RunnerCase):
    """The CLI's face: help, the compact status, --watch and show."""

    def hold_run_lock(self, feature=FEATURE):
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / f'logs/run-shop-{feature}.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)

        return holder

    def feature(self, name, *step_names):
        for step_name in step_names or ('01-x',):
            write(self.fixture.plans / name / step_name / 'brief.md', '# x\n')

    def test_help_groups_the_commands_and_each_command_answers_dash_h(self):
        for argv in ((), ('-h',), ('help',)):
            self.assertEqual(self.main(*argv), 0)
            self.assertIn('DAILY\n', self.output)
            self.assertIn('  e.g. pipeline status --watch', self.output)
            self.assertIn('pipeline <feature> [--repo <o>/<r>]', self.output)
            self.assertIn('docs/how-it-works.md', self.output)

        for command in core.COMMANDS:
            self.assertEqual(self.main(command, '--help'), 0, command)
            self.assertTrue(self.output.startswith(f'usage: pipeline {command}'), self.output)

        self.assertNotIn('slots', self.output, '`status --help` prints help, never the status')
        self.assertEqual(self.main('stop', '--bogus'), 2)
        self.assertEqual(self.errors, 'usage: pipeline stop --all | --clear\n')

    def test_a_typo_gets_a_suggestion_but_never_hides_a_feature(self):
        self.assertEqual(self.main('stauts'), 2)
        self.assertEqual(self.errors, "no feature or command 'stauts'; did you mean: status, start?\n")
        self.assertEqual(self.main('help', 'stauts'), 2, 'the same exit as help')
        self.assertEqual(self.main('zzz'), 2)
        self.assertIn('pipeline help lists the commands', self.errors)
        self.feature('stat')
        self.assertEqual(self.main('stat', '--detach'), 0, self.errors)
        self.assertEqual(self.spawned, [(REPO, 'stat')])

    def test_a_queued_run_exits_0(self):
        self.happy_path(**{'thing-01-plan': [dict(PLAN, weekly=0.85)]})
        self.assertEqual(self.main(FEATURE), 0, 'queued is a handled outcome')
        self.assertEqual(self.state()['reason'], 'queued: weekly usage 85% ≥ 80%')

    def test_approve_and_revise_say_so_and_kick_tick(self):
        write(self.fixture.step / 'plan.md', '# plan\n')
        core.mark(self.state(), 'awaiting-approval', 'The plan asks you')
        self.assertEqual(self.main('approve', FEATURE), 0, self.errors)
        self.assertEqual(self.output, f'{FEATURE} {STEP}: approved; tick continues it now\n')
        self.assertEqual(self.kicks, [1])
        core.mark(self.state(), 'awaiting-approval', 'The plan asks you')
        self.assertEqual(self.main('revise', FEATURE), 0, self.errors)
        self.assertEqual(self.output, f'{FEATURE} {STEP}: sent back; tick resumes the plan\n')
        self.assertEqual(self.kicks, [1, 1])
        self.assertEqual(self.main('approve', FEATURE), 1)
        self.assertEqual(self.kicks, [1, 1], 'nothing to approve: no kick')

    def test_extra_arguments_are_refused(self):
        for argv in (('approve', FEATURE, 'x'), ('revise', FEATURE, 'x'), ('respond', FEATURE, 'x'), ('tick', 'x'),
                     ('gc', 'now'), ('archive', 'x'), ('prove-app', 'x'), ('prove-gate', 'x')):
            self.assertEqual(self.main(*argv), 2, argv)
            self.assertIn('usage: pipeline', self.errors)

        self.assertEqual(self.spawned, [])

    def close(self, name):
        for found in core.steps(REPO, name):
            core.mark(core.load_state(REPO, name, found.id), 'closed', 'merged as PR #5')

    def archived(self, name=FEATURE):
        return self.fixture.plans / '_archive' / name

    def test_archive_moves_merged_features_and_leaves_unfinished_ones(self):
        self.close(FEATURE)
        self.feature('open')
        self.feature('next')
        core.update_feature_control(REPO, 'next', after=FEATURE)
        self.main('status', '--all')
        self.assertRegex(self.output, rf'MERGED\n · {FEATURE} +1/1 +merged\n')
        self.assertEqual(self.main('archive'), 0, self.errors)
        self.assertEqual(self.output, f'{FEATURE}: moved to {self.archived()}\n'
                                      'moved 1, left 2 unfinished, skipped 0, failed 0\n')
        self.assertFalse(self.fixture.feature.exists())
        self.assertTrue((self.archived() / '.pipeline/01.json').exists())
        self.assertTrue((self.archived() / STEP / 'brief.md').exists())
        self.assertTrue((self.fixture.plans / 'open').is_dir())
        self.main('status', '--all')
        self.assertNotIn('MERGED', self.output)
        self.assertNotRegex(self.output, rf' · {FEATURE} +1/1 +merged')
        self.assertIsNone(core.hold_reason(REPO, 'next'), 'a wait on an archived merged feature is met')

    def test_archive_passes_over_a_repo_without_plans(self):
        config = json.loads(self.fixture.config.read_text())
        config['repos']['acme/other'] = str(self.fixture.other)
        write(self.fixture.config, json.dumps(config))
        self.close(FEATURE)
        self.assertEqual(self.main('archive'), 0, self.errors)
        self.assertIn('moved 1, left 0 unfinished, skipped 0, failed 0\n', self.output)
        self.assertFalse((self.fixture.other / '.claude/plans').exists())

    def test_archive_skips_a_running_feature_and_a_taken_name(self):
        for name in ('busy', 'taken'):
            self.feature(name)
            self.close(name)

        self.archived('taken').mkdir(parents=True)
        self.hold_run_lock('busy')
        self.assertEqual(self.main('archive'), 0, self.errors)
        self.assertIn('busy: skipped, because a run holds it. Run pipeline archive again once it ends.\n', self.output)
        self.assertIn(f'taken: skipped, because {self.archived("taken")} already exists. An archived name is taken: '
                      'rename this folder, then run pipeline archive again.\n', self.output)
        self.assertIn('moved 0, left 1 unfinished, skipped 2, failed 0\n', self.output)
        self.assertTrue((self.fixture.plans / 'busy/01-x').is_dir())
        self.assertTrue((self.fixture.plans / 'taken/01-x').is_dir())
        self.assertEqual(list(self.archived('taken').iterdir()), [])

    def test_archive_refuses_while_tick_runs(self):
        self.close(FEATURE)
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(self.fixture.base / 'logs/tick.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.assertEqual(self.main('archive'), 1)
        self.assertIn('holds tick', self.errors)
        self.assertTrue(self.fixture.feature.is_dir())

    def test_archive_reports_a_broken_feature_and_handles_the_rest(self):
        self.feature('done')
        self.close('done')
        path = core.state_file(REPO, FEATURE, '01')
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('{"broken')
        self.assertEqual(self.main('archive'), 1)
        self.assertIn(f'{FEATURE}: {path}: unreadable', self.errors)
        self.assertIn('moved 1, left 0 unfinished, skipped 0, failed 1\n', self.output)
        self.assertTrue(self.archived('done').is_dir())
        self.assertTrue(self.fixture.feature.is_dir())

    def test_archive_reports_an_archive_path_that_is_a_file(self):
        self.close(FEATURE)
        write(self.fixture.plans / '_archive', 'not a folder\n')
        self.assertEqual(self.main('archive'), 1)
        self.assertEqual(len(self.errors.splitlines()), 1, self.errors)
        self.assertIn(str(self.fixture.plans / '_archive'), self.errors)
        self.assertIn('moved 0, left 0 unfinished, skipped 0, failed 1\n', self.output)
        self.assertTrue(self.fixture.feature.is_dir())

    def test_an_archived_name_says_where_it_went(self):
        self.close(FEATURE)
        self.main('archive')
        message = f'{FEATURE} is archived: {self.archived()}'

        for argv in ((FEATURE,), (FEATURE, '--detach'), ('show', FEATURE), ('log', FEATURE), ('answer', FEATURE),
                     ('approve', FEATURE), ('revise', FEATURE), ('respond', FEATURE), ('start', FEATURE),
                     ('pause', FEATURE), ('autonomy', FEATURE, 'auto'), ('order', FEATURE),
                     (FEATURE, '--repo', REPO), ('show', FEATURE, '--repo', REPO)):
            with self.subTest(argv=argv):
                self.assertEqual(self.main(*argv), 1, self.output + self.errors)
                self.assertIn(message, self.errors)

        self.assertEqual(self.spawned, [])
        self.assertFalse(self.fixture.feature.exists(), 'a command wrote a ghost live folder')

    def test_a_missing_name_that_is_not_archived_is_still_a_typo(self):
        self.close(FEATURE)
        self.main('archive')
        self.assertEqual(self.main('thingg'), 2)
        self.assertEqual(self.errors, "no feature or command 'thingg'; pipeline help lists the commands\n")
        self.assertEqual(self.main('show', 'thingg'), 1)
        self.assertIn('no feature thingg in any registered checkout', self.errors)

    def test_order_takes_repo(self):
        self.feature('other')
        self.assertEqual(self.main('order', 'other', '--repo', REPO), 0, self.errors)
        self.assertEqual(core.global_control()['order'], [f'{REPO}/other'])
        self.assertEqual(self.main('order', 'other', '--repo'), 2)

    def test_a_corrupt_state_file_is_one_error_line(self):
        state = self.state()
        core.mark(state, 'ready', 'queued: x')
        path = core.state_file(REPO, FEATURE, '01')
        path.write_text('{"broken')

        for argv in (('tick',), ('status', '-v'), ('show', FEATURE), ('gc',)):
            self.assertEqual(self.main(*argv), 1, argv)
            self.assertRegex(self.errors, rf'^{re.escape(str(path))}: unreadable \(.+\); fix or delete it\n$', argv)

        self.assertEqual(self.main('status'), 0, 'the compact status lists it as unreadable')
        self.assertIn('unreadable', self.output)

    def test_log_follow_ends_when_the_step_merges(self):
        write(core.state_dir(REPO, FEATURE) / '01-gates.log', '== 2026-10-02T20:00:00 check → exit 0\n')
        core.mark(self.state(), 'running', 'implement running')

        def merge_soon():
            time.sleep(1.5)
            core.mark(self.state(), 'closed', 'merged as PR #5')

        threading.Thread(target=merge_soon, daemon=True).start()
        self.assertEqual(self.main('log', FEATURE, '-f'), 0)
        self.assertTrue(self.output.endswith(f'{FEATURE} {STEP}: merged\n'), self.output)

    def test_stop_clear_kicks_tick_and_a_held_lock_names_its_pid(self):
        write(self.fixture.base / 'logs/STOP', 'x\n')
        self.assertEqual(self.main('stop', '--clear'), 0)
        self.assertEqual(self.kicks, [1])
        holder = subprocess.Popen(['flock', str(self.fixture.base / 'logs/tick.lock'), 'sh', '-c',
                                   f"echo 4242 > {self.fixture.base / 'logs/tick.lock'}; sleep 60"],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.assertEqual(self.main('tick'), 1)
        self.assertEqual(self.errors, 'another pipeline process (pid 4242) holds tick; pipeline status shows what runs\n')

    def test_a_folder_named_like_a_command_is_never_a_feature(self):
        self.feature('show')
        self.assertEqual(adapter.all_features(), [(REPO, FEATURE)])
        warning = f"! {self.fixture.plans / 'show'}: named like a pipeline command, so never run; rename it"
        self.main('status')
        self.assertIn(warning, self.output)
        self.main('status', '-v')
        self.assertIn(warning, self.output)
        self.main('tick')
        self.assertIn(f'tick: {warning}', self.output)
        self.assertEqual(self.spawned, [(REPO, FEATURE)])

    def test_the_compact_status_groups_features_by_what_they_need(self):
        self.feature('asks', '01-a', '02-b')
        self.feature('green')
        self.feature('busy')
        self.feature('limited')
        self.feature('older')
        self.feature('merged')
        asks = core.new_state(REPO, 'asks', '02')
        asks['results']['plan'] = {'questions': ['Q1?', 'Q2?']}
        core.mark(asks, 'awaiting-approval', 'The plan asks you')
        closed = core.new_state(REPO, 'asks', '01')
        core.mark(closed, 'closed', 'merged as PR #3')
        green = core.new_state(REPO, 'green', '01')
        green.update(stage='done', pr={'number': 9, 'url': 'https://example/pull/9'}, published_sha='abc',
                     ci={'reviewed': 'abc', 'fixes': 0})
        core.mark(green, 'done', 'PR #9: CI green')
        busy = core.new_state(REPO, 'busy', '01')
        busy['stage'] = 'implement'
        core.mark(busy, 'running', 'implement running')
        workspace = str(adapter.clone_path(REPO))
        write(core.state_dir(REPO, 'busy') / '01-implement.log', '\n'.join(json.dumps(event) for event in (
            {'type': 'assistant', 'timestamp': '2026-10-02T18:51:34.442Z', 'message': {'content': [
                {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': f'{workspace}/apps/web/src/card.tsx'}}]}},
            {'type': 'user', 'message': {'content': [{'type': 'tool_result', 'content': 'ok'}]}})) + '\n')
        self.hold_run_lock('busy')
        limited = core.new_state(REPO, 'limited', '01')
        limited['not_before'] = time.time() + 3600
        core.mark(limited, 'ready', 'implement limit (seven_day) until Fri 14:00: x. Tick resumes it then.')
        older = core.new_state(REPO, 'older', '01')
        older['reason'] = 'queued: all 2 stage slots busy'
        older['history'] = [{'at': '2026-09-29T10:00:00', 'stage': 'plan', 'status': 'ready', 'reason': older['reason']}]
        self.save(older)
        merged = core.new_state(REPO, 'merged', '01')
        core.mark(merged, 'closed', 'merged as PR #4')
        merged['merged'] = {'number': 4}
        self.save(merged)
        core.mark(self.state(), 'ready', 'queued: weekly usage 82% ≥ 80%')
        self.assertEqual(self.main('status'), 0)
        lines = self.output.splitlines()
        self.assertRegex(lines[0], r'^pipeline \d\d:\d\d  claude weekly 20% · 5h 10% · stages 0 running of 2$')
        at = time.strftime('%H:%M', time.localtime(core.parse_iso('2026-10-02T18:51:34Z')))
        self.assertEqual(lines[1:], [
            '',
            'NEEDS YOU',
            ' ! asks     2/2  plan asks 2 questions → pipeline answer asks',
            '',
            'REVIEW & MERGE',
            ' ✓ green    1/1  PR #9 green  https://example/pull/9',
            '',
            'RUNNING',
            f' ▶ busy     1/1  implement  0m  {at} Edit apps/web/src/card.tsx',
            '',
            'QUEUED',
            ' 1 older    1/1  plan · all 2 stage slots busy',
            f' 2 {FEATURE}    1/1  plan · weekly usage 82% ≥ 80%',
            '',
            'WAITING',
            ' · limited  1/1  limit until Fri 14:00',
        ])
        self.main('status', '--all')
        self.assertTrue(self.output.endswith('\n\nMERGED\n · merged   1/1  PR #4\n'), self.output)

    def test_the_status_header_badges_only_what_is_abnormal(self):
        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.main('status')

        self.assertIn('[sbx down: systemctl --user start sbx.service]', self.output.splitlines()[0])
        self.assertEqual(self.sbx_calls(), [], 'status never autostarts an uncapped daemon')
        write(self.fixture.base / 'logs/STOP', 'x\n')
        self.templates(tag_of('2.1.284'))
        self.main('status')
        self.assertTrue(self.output.splitlines()[0].endswith('[KILL SWITCH ON: pipeline stop --clear]'),
                        'build auto: the next create builds it')
        self.configure(build='manual')
        self.main('status')
        self.assertIn('[KILL SWITCH ON: pipeline stop --clear] [template missing]', self.output.splitlines()[0])
        self.configure()
        core.write_template_marker({'tag': TAG, 'failures': 2, 'at': time.time(), 'error': 'x'})
        self.templates(tag_of('2.1.284'))
        self.main('status')
        self.assertIn('[template failed 2×]', self.output.splitlines()[0])
        core.STOP_FLAG.unlink()
        self.templates(TAG)
        self.main('status')
        self.assertNotIn('[', self.output.splitlines()[0])

    def test_a_dead_run_waits_for_tick_and_colour_follows_the_terminal(self):
        core.mark(self.state(), 'running', 'plan running')
        model = core.status_model()
        self.assertEqual([line for line in core.render(model) if 'run died' in line],
                         [f' · {FEATURE}  1/1  plan: run died, tick resumes it'])
        link = core.render({**model, 'rows': [dict(model['rows'][0], group='review', text='PR #9 green',
                                                   link='https://example/pull/9')]}, color=True, width=40)[3]
        self.assertIn('\x1b]8;;https://example/pull/9\x1b\\PR #9\x1b]8;;\x1b\\ green', link)
        self.assertNotIn('  https://', link, 'the URL is left out when it does not fit; the link carries it')
        coloured = core.render(model, color=True, width=30)
        self.assertIn('\x1b[33m', coloured[-1])
        self.assertTrue(all(core.text_width(re.sub(r'\x1b\[[0-9;]*m', '', line)) <= 30 for line in coloured))
        terminal = FakeTerminal()

        with mock.patch.dict(os.environ, {'NO_COLOR': '', 'TERM': 'xterm'}):
            self.assertTrue(core.use_color(terminal))

        with mock.patch.dict(os.environ, {'NO_COLOR': '1'}):
            self.assertFalse(core.use_color(terminal))

        with mock.patch.dict(os.environ, {'NO_COLOR': '', 'TERM': 'dumb'}):
            self.assertFalse(core.use_color(terminal))

        self.assertFalse(core.use_color(io.StringIO()))
        self.main('status')
        self.assertNotIn('\x1b[', self.output, 'no colour into a pipe')

    def test_clip_counts_wide_characters(self):
        self.assertEqual(core.clip(' ✋ abcdef', 6), ' ✋ a…')
        self.assertEqual(core.clip('short', 10), 'short')
        self.assertEqual(core.clip('x' * 50, None), 'x' * 50)

    def test_the_status_matches_the_mockup_at_150_and_80_columns(self):
        memory = memory_reading(current=15.7 * 2**30, reservations=[('pl-shop-a-01', 'pl', 24.9 * 1024)])
        model = view_model(MOCKUP_ROWS, ci=[(1, 'busy'), (2, 'busy')], memory=memory)
        self.assertEqual(core.render(model, width=150)[1:], [
            'memory   VMs 15.7/16.5 · reserved 24.9/26.5 · host free 13.5 GiB',
            'CI       ci-1 busy · ci-2 busy   (ci-runner status)',
            '',
            'NEEDS YOU',
            ' ! shop/tags                1/4       plan asks 2 questions → pipeline answer tags',
            ' ! shop/billing             2/2 auto  review 2: 3 blocking → pipeline approve billing',
            ' ! shop/search              1/3       implement paused: gates failed 3×: test → pipeline show search',
            '',
            'REVIEW & MERGE',
            ' ✓ shop/csv-export          3/5       PR #701 green  https://github.com/acme/shop/pull/701',
            '',
            'RUNNING',
            ' ▶ shop/follow-ups          2/7 auto  implement  12m  14:02 Edit src/app/thing.ts',
            '',
            'QUEUED',
            ' 1 shop/reports             1/3       plan · all 2 stage slots busy',
            '',
            'WAITING',
            ' · shop/follow-ups-web      6/7 auto  PR #707 CI running  https://github.com/acme/shop/pull/707',
            ' · shop/limits              2/3       limit until 15:00',
            '',
            'HELD',
            ' · shop/exports             1/2       after csv-export',
            ' · shop/old                 2/2       by you → pipeline start old',
            '',
            'DEFERRED',
            ' · tools/upkeep-automation  4/4       1 open item → /deferred-sweep upkeep-automation',
        ])
        command_indent = ' ' * 38
        self.assertEqual(core.render(model, width=80)[1:], [
            'memory   VMs 15.7/16.5 · reserved 24.9/26.5 · host free 13.5 GiB',
            'CI       ci-1 busy · ci-2 busy   (ci-runner status)',
            '',
            'NEEDS YOU',
            ' ! shop/tags                1/4       plan asks 2 questions',
            command_indent + '→ pipeline answer tags',
            ' ! shop/billing             2/2 auto  review 2: 3 blocking',
            command_indent + '→ pipeline approve billing',
            ' ! shop/search              1/3       implement paused: gates failed 3×: test',
            command_indent + '→ pipeline show search',
            '',
            'REVIEW & MERGE',
            ' ✓ shop/csv-export          3/5       PR #701 green',
            '',
            'RUNNING',
            ' ▶ shop/follow-ups          2/7 auto  implement  12m  14:02 Edit src/app/thing.…',
            '',
            'QUEUED',
            ' 1 shop/reports             1/3       plan · all 2 stage slots busy',
            '',
            'WAITING',
            ' · shop/follow-ups-web      6/7 auto  PR #707 CI running',
            ' · shop/limits              2/3       limit until 15:00',
            '',
            'HELD',
            ' · shop/exports             1/2       after csv-export',
            ' · shop/old                 2/2       by you → pipeline start old',
            '',
            'DEFERRED',
            ' · tools/upkeep-automation  4/4       1 open item',
            command_indent + '→ /deferred-sweep upkeep-automation',
        ])

    def test_a_long_command_starts_further_left_to_stay_whole(self):
        name = 'a-feature-named-28-chars-xyz'
        action = f'pipeline answer {name}'
        lines = core.render(view_model([view_row(name, 'needs', '1/4', 'plan asks 2 questions', action=action)]),
                            width=80)
        self.assertEqual(lines[-2], f' ! {name}  1/4  plan asks 2 questions')
        self.assertEqual(lines[-1], ' ' * (80 - core.text_width('→ ' + action)) + '→ ' + action)
        self.assertEqual(core.text_width(lines[-1]), 80)

    def test_every_section_is_rows_with_the_step(self):
        long_name = 'a-feature-whose-name-is-30-chr'
        self.assertEqual(len(long_name), 30)
        queued = [view_row(f'q{number:02}', 'queued', '1/1', 'plan', queue=(number, '')) for number in range(1, 11)]
        rows = [
            view_row('asks', 'needs', '1/4', 'plan asks 2 questions', action='pipeline answer asks'),
            view_row('search', 'needs', '1/3', 'implement paused: gates failed 3×: test', action='pipeline show search'),
            view_row('green', 'review', '2/2 auto', 'PR #9 green', link='https://example/pull/9'),
            view_row('busy', 'running', '1/2', 'implement  3m'),
            *reversed(queued),
            view_row('ci', 'waiting', '1/1', 'PR #7 CI running', link='https://example/pull/7'),
            view_row(long_name, 'waiting', '2/3', 'limit until 15:00'),
            view_row('parked', 'held', '1/2', 'by you', action='pipeline start parked', hold='you'),
            view_row('swept', 'deferred', '3/3', '1 open item', action='/deferred-sweep swept'),
            view_row('done', 'closed', '1/1', 'PR #4', link='https://example/pull/4'),
        ]
        model = view_model(rows, show_all=True, backlog=['later'])
        titles = [title for _, title in core.GROUPS]
        lines = core.render(model)
        self.assertEqual([line for line in lines if line in titles], titles)
        self.assertTrue(all(lines[index - 1] == '' for index, line in enumerate(lines) if line in titles))
        found = sections(lines, titles)
        self.assertEqual([line.split()[1] for line in found['NEEDS YOU']], ['asks', 'search'])
        self.assertEqual(found['REVIEW & MERGE'], ['  ✓ ' + 'green'.ljust(28) + '  2/2 auto  PR #9 green  '
                                                   'https://example/pull/9'])
        self.assertEqual(found['DEFERRED'], ['  · ' + 'swept'.ljust(28) + '  3/3       1 open item → /deferred-sweep '
                                             'swept'])
        self.assertRegex(found['WAITING'][0], r'^  · ci +1/1 +PR #7 CI running  https://example/pull/7$')
        self.assertRegex(found['HELD'][0], r'^  · parked +1/2 +by you → pipeline start parked$')
        self.assertRegex(found['MERGED'][0], r'^  · done +1/1 +PR #4  https://example/pull/4$')
        self.assertEqual(found['NEEDS YOU'][0].index('plan asks'), found['REVIEW & MERGE'][0].index('PR #9'),
                         'the step and auto share one padded column')
        self.assertIn(f'  · {long_name}  2/3       limit until 15:00', found['WAITING'])
        self.assertEqual([line[:5] for line in found['QUEUED']][8:], ['  9 q', ' 10 q'])
        self.assertEqual([line.split()[1] for line in found['QUEUED']], [f'q{number:02}' for number in range(1, 11)])
        queue_titles = [title for _, title in core.QUEUE_GROUPS]
        queue_lines = core.render(model, groups=core.QUEUE_GROUPS)
        self.assertEqual([line.split('  ')[0] for line in queue_lines if line.split('  ')[0] in queue_titles],
                         queue_titles)
        self.assertEqual(queue_lines[-2:], ['', 'BACKLOG  later'])
        narrow = core.render(model, width=80)
        paused = narrow.index(next(line for line in narrow if 'implement paused' in line))
        self.assertEqual(narrow[paused + 1], ' ' * 44 + '→ pipeline show search')

        for width in (30, 80, None):
            for color in (False, True):
                with self.subTest(width=width, color=color):
                    drawn = core.render(model, color=color, width=width)
                    self.assertEqual([line for line in drawn if width and core.text_width(plain(line)) > width], [])
                    self.assertEqual([plain(line) for line in drawn], core.render(model, width=width))

        coloured = core.render(model, color=True)
        self.assertEqual(sum(line.count('\x1b]8;;https') for line in coloured), 3, 'one link per row that names a PR')
        self.assertTrue(any('\x1b]8;;https://example/pull/7\x1b\\PR #7\x1b]8;;\x1b\\ CI running' in line
                            for line in coloured), 'WAITING links its PR')
        self.assertTrue(any('\x1b]8;;https://example/pull/4\x1b\\PR #4\x1b]8;;\x1b\\' in line for line in coloured),
                        'MERGED links its PR')
        self.assertTrue(any(line.startswith('\x1b[36m') and 'busy' in line for line in coloured), 'RUNNING is cyan')
        self.assertTrue(any(line.startswith('\x1b[32m') and 'green' in line for line in coloured))
        self.assertTrue(any(line.startswith('  · swept') for line in coloured), 'DEFERRED is plain')

    def test_watch_drops_blank_lines_when_the_frame_does_not_fit(self):
        lines = ['head', '', 'NEEDS YOU', ' ! a', '', 'RUNNING', ' ▶ b']

        for rows, kept in ((20, True), (6, False)):
            with self.subTest(rows=rows):
                keyboard, terminal = FakeKeyboard(self), FakeTerminal()
                self.quit_after(keyboard, terminal, 2)
                self.assertEqual(self.watch(keyboard, terminal, size=(60, rows), render=lambda *arguments: lines), 0)
                output = terminal.getvalue()
                self.assertNotIn('more lines', output)
                self.assertIn(' ▶ b', output)
                self.assertEqual('head\x1b[K\n\x1b[K\nNEEDS YOU' in output, kept)
                self.assertEqual('head\x1b[K\nNEEDS YOU' in output, not kept)

    def watch(self, keyboard, terminal, size=(60, 20), verbose=False, **patches):
        """command_watch on a fake terminal; self.restored collects the terminal modes written back. `size` is a
        (columns, rows) tuple, or a list of them whose last one repeats."""
        self.restored = []
        sizes = [size] if isinstance(size, tuple) else list(size)

        def terminal_size(*arguments):
            return os.terminal_size(sizes.pop(0) if len(sizes) > 1 else sizes[0])

        with mock.patch.multiple(core.termios, tcgetattr=lambda fd: ['saved'],
                                 tcsetattr=lambda fd, when, attributes: self.restored.append(attributes)), \
                mock.patch.object(core.tty, 'setcbreak', lambda fd: None), \
                mock.patch.object(core.shutil, 'get_terminal_size', terminal_size), \
                mock.patch.multiple(core, **patches) if patches else contextlib.nullcontext():
            return core.command_watch(False, 0.1, verbose, stdin=keyboard, stdout=terminal)

    def until(self, condition):
        deadline = time.monotonic() + 30

        while not condition() and time.monotonic() < deadline:
            time.sleep(0.05)

    def quit_after(self, keyboard, terminal, frames, then=None):
        """Presses q once `frames` frames are drawn (after `then`, if given), or after 30 s."""
        def drive():
            try:
                self.until(lambda: terminal.getvalue().count('\x1b[H') >= frames)

                if then:
                    then()
            finally:
                keyboard.press(b'q')

        threading.Thread(target=drive, daemon=True).start()

    def footer_tail(self, terminal, footer='every 0.1s · p pauses · q quits'):
        return core.paint(footer, '2', core.use_color(terminal)) + '\x1b[K\x1b[J' + core.WATCH_LEAVE

    def test_watch_redraws_in_place_until_q_and_restores_the_terminal(self):
        keyboard, terminal = FakeKeyboard(self), FakeTerminal()

        def quit_after_two_frames():
            deadline = time.monotonic() + 30

            while terminal.getvalue().count('\x1b[H') < 2 and time.monotonic() < deadline:
                time.sleep(0.05)

            keyboard.press(b'xq')

        threading.Thread(target=quit_after_two_frames, daemon=True).start()
        self.assertEqual(self.watch(keyboard, terminal), 0)
        output = terminal.getvalue()
        self.assertEqual(self.restored, [['saved']])
        self.assertTrue(output.startswith(core.WATCH_ENTER + '\n' * 19 + '\x1b[H'))
        self.assertTrue(output.endswith(core.WATCH_LEAVE))
        self.assertGreaterEqual(output.count('\x1b[H'), 2, 'redrawn more than once')
        self.assertIn('every 0.1s · p pauses · q quits', output)
        self.assertNotIn('\x1b[?1049', output, 'the normal screen, so the mouse selects text')
        self.assertEqual(core.WATCH_LEAVE, '\r\x1b[K\x1b[?25h')
        self.assertTrue(output.endswith(self.footer_tail(terminal)), 'the cursor ends on the footer, then erases it')
        last = output.rsplit('\x1b[H', 1)[1]
        self.assertEqual(last.count('\n'), last.count('\x1b[K') - 2, 'no newline after the footer')

    def test_watch_restores_the_terminal_when_a_frame_fails_or_on_ctrl_c(self):
        def interrupted(*arguments):
            raise KeyboardInterrupt  # Ctrl+C, and SIGTERM/SIGHUP through with_stop_signals

        def broken(*arguments):
            raise RuntimeError('boom')

        terminal = FakeTerminal()
        self.assertEqual(self.watch(FakeKeyboard(self), terminal, status_model=interrupted), 0)
        self.assertTrue(terminal.getvalue().endswith(core.WATCH_LEAVE))
        self.assertEqual(self.restored, [['saved']])
        terminal = FakeTerminal()

        with self.assertRaises(RuntimeError):
            self.watch(FakeKeyboard(self), terminal, status_model=broken)

        self.assertTrue(terminal.getvalue().endswith(core.WATCH_LEAVE))
        self.assertEqual(self.restored, [['saved']])

    def test_watch_failing_after_a_resize_leaves_the_cursor_on_the_footer(self):
        status_model, calls = core.status_model, []

        def fails_second(*arguments):
            calls.append(1)

            if len(calls) > 1:
                raise RuntimeError('boom')

            return status_model(*arguments)

        terminal = FakeTerminal()

        with self.assertRaises(RuntimeError):
            self.watch(FakeKeyboard(self), terminal, size=[(60, 20), (60, 10)], status_model=fails_second)

        self.assertTrue(terminal.getvalue().endswith(self.footer_tail(terminal)), 'nothing written by the failed frame')
        self.assertEqual(self.restored, [['saved']])

    def test_watch_p_pauses_without_writing_and_p_resumes(self):
        keyboard, terminal = FakeKeyboard(self), FakeTerminal()
        paused = '\r' + core.paint('paused · p resumes · q quits', '33', core.use_color(terminal)) + '\x1b[K'
        lengths = []

        def pause_and_resume():
            keyboard.press(b'p')
            self.until(lambda: paused in terminal.getvalue())
            lengths.append(len(terminal.getvalue()))
            time.sleep(0.6)
            lengths.append(len(terminal.getvalue()))
            frames = terminal.getvalue().count('\x1b[H')
            keyboard.press(b'p')
            self.until(lambda: terminal.getvalue().count('\x1b[H') > frames)

        self.quit_after(keyboard, terminal, 1, pause_and_resume)
        self.assertEqual(self.watch(keyboard, terminal), 0)
        output = terminal.getvalue()
        self.assertEqual(len(lengths), 2)
        self.assertEqual(lengths[0], lengths[1], 'nothing is written while paused')
        self.assertEqual(output.count(paused), 1, 'the footer is rewritten in place, once')
        self.assertIn('\x1b[H', output[output.index(paused):], 'p again draws a frame')

    def test_watch_says_how_many_lines_a_short_window_hides(self):
        for count, notice in ((10, '… 6 more lines (make the window taller)'), (6, '… 2 more lines (make the'),
                              (5, None)):
            with self.subTest(count=count):
                keyboard, terminal = FakeKeyboard(self), FakeTerminal()
                self.quit_after(keyboard, terminal, 2)
                lines = [f'line {index}' for index in range(count)]
                self.assertEqual(self.watch(keyboard, terminal, size=(60, 6),
                                            render=lambda *arguments: lines), 0)
                output = terminal.getvalue()
                self.assertTrue(all(frame.count('\n') <= 5 for frame in output.split('\x1b[H')))

                if notice:
                    self.assertIn(notice, output)
                    self.assertIn('line 3', output)
                    self.assertNotIn('line 4', output)
                else:
                    self.assertNotIn('more lines', output)
                    self.assertIn('line 4', output)

    def test_watch_lines_stop_one_column_short_of_the_edge(self):
        overflowing = {'size': (20, 6), 'render': lambda *arguments: [f'line {index}' for index in range(10)]}

        for name, options, expected in (('status', {}, 'paused · p resumes…'), ('verbose', {'verbose': True}, 'paused · p resumes…'),
                                        ('overflow', overflowing, '… 6 more lines (ma…')):
            with self.subTest(name):
                keyboard, terminal = FakeKeyboard(self), FakeTerminal()

                def pause():
                    keyboard.press(b'p')
                    self.until(lambda: 'paused' in terminal.getvalue())

                self.quit_after(keyboard, terminal, 2, pause)
                self.assertEqual(self.watch(keyboard, terminal, **{'size': (20, 20), **options}), 0)
                pieces = [re.sub(r'\x1b\[[0-9;?]*[A-Za-z]', '', re.sub(r'\x1b\]8;;[^\x1b]*\x1b\\', '', piece))
                          for piece in re.split(r'\n|\r|\x1b\[H', terminal.getvalue())]
                self.assertIn(expected, pieces)
                self.assertEqual([piece for piece in pieces if core.text_width(piece) > 19], [])

    def test_watch_scrolls_the_screen_away_again_after_a_resize(self):
        keyboard, terminal = FakeKeyboard(self), FakeTerminal()
        self.quit_after(keyboard, terminal, 3)
        self.assertEqual(self.watch(keyboard, terminal, size=[(60, 20), (60, 10)]), 0)
        self.assertEqual([len(run) for run in re.findall(r'(\n+)\x1b\[H', terminal.getvalue())], [19, 9])

    def test_watch_ends_when_the_keyboard_closes(self):
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        os.close(write_end)
        keyboard = mock.Mock(isatty=lambda: True, fileno=lambda: read_end)
        results = []
        thread = threading.Thread(target=lambda: results.append(self.watch(keyboard, FakeTerminal())), daemon=True)
        thread.start()
        thread.join(30)
        self.assertEqual(results, [0], 'an end of file quits like q')

    def test_watch_needs_a_terminal(self):
        self.assertEqual(self.main('status', '--watch'), 2)
        self.assertIn('needs a terminal', self.errors)

    def test_watch_verbose_reuses_probes(self):
        keyboard, terminal = FakeKeyboard(self), FakeTerminal()
        readings = []
        reading = core.sbx_host.reading

        def counted():
            readings.append(1)
            return reading()

        def quit_after_three_frames():
            deadline = time.monotonic() + 30

            while terminal.getvalue().count('\x1b[H') < 3 and time.monotonic() < deadline:
                time.sleep(0.05)

            keyboard.press(b'q')

        threading.Thread(target=quit_after_three_frames, daemon=True).start()

        with mock.patch.object(core.sbx_host, 'reading', counted), \
                mock.patch.object(core.shutil, 'get_terminal_size', return_value=os.terminal_size((200, 20))), \
                mock.patch.multiple(core.termios, tcgetattr=lambda fd: ['saved'], tcsetattr=lambda *arguments: None), \
                mock.patch.object(core.tty, 'setcbreak', lambda fd: None):
            self.assertEqual(core.command_watch(False, 0.1, True, stdin=keyboard, stdout=terminal), 0)

        self.assertGreaterEqual(terminal.getvalue().count('\x1b[H'), 3)
        self.assertIn('stages: 0 running of 2', terminal.getvalue())
        self.assertEqual(readings, [1], 'the host is read once per PROBE_SECONDS, not every frame')

    def test_ci_vms_show_in_their_own_line(self):
        self.main('status')
        self.assertNotIn('CI ', self.output, 'no ci-runner unit and no CI VM: no line')
        write(self.fixture.sbx / 'meta.json', json.dumps({
            'ci-1-1': {'status': 'running', 'memory_mib': 7168}, 'ci-2-1': {'status': 'running', 'memory_mib': 7168}}))
        write(self.fixture.base / 'ci-runner/slot-1.json', json.dumps({'state': 'busy'}))

        with mock.patch.object(core, 'ci_units', return_value={1: True, 2: True, 3: False}):
            self.main('status')

        self.assertIn('CI       ci-1 busy · ci-2 VM up · ci-3 unit inactive   (ci-runner status)', self.output)
        self.assertEqual(self.output.splitlines()[1], 'CI       ci-1 busy · ci-2 VM up · ci-3 unit inactive   '
                                                       '(ci-runner status)', 'right under the header')
        cgroup = self.fixture.base / 'cgroup/sbx.service'
        write(cgroup / 'memory.current', str(10 * 2**30) + '\n')

        with mock.patch.object(core, 'ci_units', return_value={1: True, 2: True, 3: False}), \
                mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup):
            self.main('status')

        self.assertTrue(self.output.splitlines()[1].startswith('memory   VMs 10.0'), self.output)
        self.assertTrue(self.output.splitlines()[2].startswith('CI       ci-1 busy'), 'right under memory')
        self.main('status')
        self.assertIn('CI       ci-1 unit inactive (VM left) · ci-2 unit inactive (VM left)', self.output)

    def test_pressure_badge_names_the_fix(self):
        cgroup = self.fixture.base / 'cgroup/sbx.service'
        write(cgroup / 'memory.current', str(10 * 2**30) + '\n')
        write(cgroup / 'memory.pressure', 'some avg10=0 avg60=3.00 avg300=0 total=1\nfull avg10=0 avg60=0.99 avg300=0 '
                                          'total=1\n')

        with mock.patch.multiple(core.sbx_host, CGROUP_ROOT=self.fixture.base / 'cgroup', cgroup=lambda: cgroup):
            self.main('status')
            self.assertNotIn('[', self.output.splitlines()[0], 'below 1%: no badge')
            write(cgroup / 'memory.pressure', 'full avg10=0 avg60=2.50 avg300=0 total=1\n')
            self.main('status')

        self.assertTrue(self.output.splitlines()[0].endswith('[memory pressure 2.5%: pipeline parallel 1]'),
                        self.output)

    def test_stages_queue_badge_only_with_queued_rows_and_no_duplicate(self):
        with mock.patch.object(core.sbx_host, 'mem_available_gib', return_value=9.99):
            write(self.fixture.sbx_host_config, json.dumps({'floorGib': 10}))
            core.mark(self.state(), 'paused', 'x')
            self.main('status')
            self.assertNotIn('stages queue', self.output, 'nothing queued')
            core.mark(self.state(), 'ready', 'queued: 9.9 GiB free < 10 GiB')
            self.main('status')
            self.assertTrue(self.output.splitlines()[0].endswith('[stages queue: 9.9 GiB free < 10 GiB]'), self.output)
            write(self.fixture.base / 'logs/STOP', 'x\n')
            self.main('status')

        self.assertTrue(self.output.splitlines()[0].endswith('[KILL SWITCH ON: pipeline stop --clear]'), self.output)

    def test_status_never_probes_usage(self):
        self.usage(0.95, age=core.USAGE_STALE_SECONDS + 60)
        core.mark(self.state(), 'ready', 'queued: weekly usage 95% ≥ 80%')

        with mock.patch.object(core, 'usage_probe', side_effect=AssertionError('probed')):
            self.assertEqual(self.main('status', '-v'), 0)
            self.assertEqual(self.main('status'), 0)

        self.assertIn('(stale)', self.output.splitlines()[0])
        self.assertTrue(self.output.splitlines()[0].endswith('[stages queue: weekly usage 95% ≥ 80%]'), self.output)

    def test_show_gives_one_feature_in_full(self):
        state = self.state()
        core.mark(state, 'paused', 'sbx create failed: x\nfix: sbx ls\n\nlong tail')
        write(self.fixture.step / 'plan.md', '# plan\n')
        self.assertEqual(self.main('show', FEATURE), 0, self.errors)
        self.assertIn(f' → {STEP}  plan [paused]  sbx create failed: x', self.output)
        self.assertIn('  fix: sbx ls\n', self.output)
        self.assertIn('  long tail\n', self.output)
        self.assertIn(f'next: pipeline {FEATURE} --detach', self.output)
        self.assertIn('files: brief.md, plan.md (', self.output)
        self.assertIn('history:\n', self.output)
        self.assertEqual(self.main('show'), 2)
        self.assertEqual(self.main('show', 'nope'), 1)


class QueueTest(RunnerCase):
    """Your queue controls: pause/start (per feature and drain), order, parallel, and tick's free-slot starts."""

    def feature(self, name, *step_names):
        for step_name in step_names or ('01-x',):
            write(self.fixture.plans / name / step_name / 'brief.md', '# x\n')

    def queued(self, name, at):
        state = core.new_state(REPO, name, '01')
        state['reason'] = 'queued: x'
        state['history'] = [{'at': at, 'stage': 'plan', 'status': 'ready', 'reason': 'queued: x'}]
        self.save(state)

    def hold(self, path):
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        holder = subprocess.Popen(['flock', str(path), 'sleep', '60'], start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)

        return holder

    def slots(self, *indexes):
        for index in indexes:
            self.hold(self.fixture.base / f'logs/slot-{index}.lock')

    def three_queued(self):
        for name, at in (('a', '2026-09-29T10:00:00'), ('b', '2026-09-29T11:00:00'), ('c', '2026-09-29T12:00:00')):
            self.feature(name)
            self.queued(name, at)

        self.queued(FEATURE, '2026-09-29T13:00:00')

    def test_tick_starts_only_as_many_as_slots_are_free_in_order(self):
        self.three_queued()
        self.slots(0)
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, 'a')], 'two slots, one held: one start')
        self.assertIn('tick: 3 queued (1 free slots, room for any)', self.output)
        self.spawned.clear()
        self.assertEqual(self.main('order', 'c', FEATURE), 0, self.errors)
        self.assertEqual(core.global_control()['order'], [f'{REPO}/c', f'{REPO}/{FEATURE}'])
        self.assertRegex(self.output, rf'QUEUED\n 1 c +1/1  plan · x\n 2 {FEATURE} +1/1  plan · x\n 3 a ')
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, 'c')])

    def test_tick_starts_only_what_fits(self):
        self.three_queued()
        self.budget('pl-shop-other-01')

        with mock.patch.object(core.sbx_host, 'ci_lane', return_value=True):
            self.main('tick')
            self.assertEqual(self.spawned, [(REPO, 'a')], '8.0 + the CI lane 8.3 leave room for one stage of 8.0')
            self.assertIn('tick: 3 queued (2 free slots, room for 1)', self.output)
            self.spawned.clear()
            self.hold(self.fixture.base / 'logs/run-shop-a.lock')
            self.main('tick')

        self.assertEqual(self.spawned, [], "a's run, about to claim, takes that room")
        self.assertIn('tick: 3 queued (1 free slots, room for 0)', self.output)

    def test_a_run_still_fetching_counts_as_busy_and_pollers_always_start(self):
        self.three_queued()
        self.hold(self.fixture.base / 'logs/run-shop-a.lock')
        self.hold(self.fixture.base / 'logs/run-shop-b.lock')
        polling = core.new_state(REPO, FEATURE, '01')
        polling.update(stage='done', pr={'number': 5, 'url': 'u'}, published_sha='x')
        core.mark(polling, 'done', 'PR #5: waiting for CI')
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)], 'a and b hold their run locks (no slot yet): c waits')

    def test_nothing_starts_while_the_host_would_refuse_or_parallel_is_lowered(self):
        self.three_queued()

        with mock.patch.object(core, 'sbx_service_active', return_value=False):
            self.main('tick')

        self.assertEqual(self.spawned, [])
        self.assertIn('tick: 4 queued (sbx.service not active', self.output)
        self.slots(0)
        self.assertEqual(self.main('parallel', '1'), 0)
        self.assertEqual(self.kicks, [1])
        self.assertIn('parallel 1; 1 run holds a stage slot: no new stage starts until fewer than 1 do', self.output)
        self.main('tick')
        self.assertEqual(self.spawned, [])
        self.main('status')
        self.assertIn('stages 1 running of 1', self.output.splitlines()[0])
        self.assertEqual(self.main('parallel', '3'), 2, 'above the config ceiling')
        self.assertEqual(self.main('parallel', '0'), 2)
        self.main('parallel')
        self.assertEqual(self.output, 'parallel 1 (ceiling 2: config.json admission.slots) · 1 stage slot held\n')

    def test_slots_count_every_slot_file_under_the_lowered_parallel(self):
        config = json.loads(self.fixture.config.read_text())
        config['admission']['slots'] = 3
        self.fixture.config.write_text(json.dumps(config))
        core.update_global_control(parallel=2)
        self.slots(0, 2)
        self.assertFalse(core.take_slot(2, 3), 'slot-1 is free, but two are held already')
        self.assertEqual(core.SLOT_HANDLES, [])
        self.happy_path()
        self.main(FEATURE)
        self.assertEqual(self.state()['reason'], 'queued: all 2 stage slots busy')
        self.main('status', '-v')
        self.assertIn('stages: 2 running of 2', self.output)

    def test_a_held_feature_starts_no_stage_until_start_and_explicit_runs_refuse(self):
        self.happy_path()
        self.assertEqual(self.main('pause', FEATURE), 0)
        self.assertEqual(self.output, f'{FEATURE}: held (pipeline start {FEATURE})\n')
        self.assertEqual(core.feature_control(REPO, FEATURE)['hold'], True)
        self.assertTrue((self.fixture.feature / '.pipeline/feature.json').exists())
        self.assertEqual(self.main(FEATURE), 1)
        self.assertEqual(self.errors, f'{FEATURE}: held (pipeline start {FEATURE})\n')
        self.assertEqual(self.main(FEATURE, '--detach'), 1)
        self.main('tick')
        self.assertEqual(self.spawned, [])
        self.assertIn(f'tick: held: shop/{FEATURE} (by you)', self.output)
        self.main('status')
        self.assertRegex(self.output, rf'HELD\n · {FEATURE} +1/1  by you → pipeline start {FEATURE}\n')
        self.assertEqual(self.claude_calls(), [])
        self.assertEqual(self.main('start', FEATURE), 0)
        self.assertEqual(self.kicks, [1])
        self.assertFalse(core.feature_control(REPO, FEATURE)['hold'])
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])

    def test_a_hold_stops_the_next_stage_and_the_next_step_after_a_merge(self):
        self.happy_path(**{'thing-01-plan': [dict(PLAN, run=PLAN['run'] + [
            f"python3 -c \"import json, pathlib; p = pathlib.Path('{self.fixture.feature}/.pipeline/feature.json'); "
            "p.write_text(json.dumps({'hold': True}))\""])]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['reason']),
                         ('implement', 'ready', f'queued: held (pipeline start {FEATURE})'))
        self.assertEqual([call['name'] for call in self.claude_calls()], ['thing-01-plan'])
        self.assertEqual(self.kicks, [1], 'the run held a slot: tick is kicked')
        self.assertEqual(self.main('start', FEATURE), 0)
        self.main(FEATURE)
        state = self.state()
        self.assertEqual((state['stage'], state['status']), ('done', 'done'), state['reason'])
        write(self.fixture.plans / FEATURE / '02-next/brief.md', '# next\n')
        self.main('pause', FEATURE)
        self.github.pull(state['pr']['number'])['merged'] = True
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'closed', 'a PR poll still runs while held')
        second = self.state('02')
        self.assertEqual((second['stage'], second['status'], second['reason']),
                         ('plan', 'ready', f'queued: held (pipeline start {FEATURE})'))

    def test_pause_now_interrupts_the_run_and_it_stays_held(self):
        self.happy_path(**{'thing-01-implement': [{'sleep': 30}, IMPLEMENT]})

        def pause_now():
            deadline = time.monotonic() + 60

            while not self.claude_calls('thing-01-implement') and time.monotonic() < deadline:
                time.sleep(0.2)

            time.sleep(1)
            core.update_feature_control(REPO, FEATURE, hold=True)
            os.kill(os.getpid(), signal.SIGTERM)  # what `pause --now` sends the run (the run is this process here)

        threading.Thread(target=pause_now, daemon=True).start()

        self.assertEqual(self.main(FEATURE), 130)

        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['reason']),
                         ('implement', 'ready', f'queued: held (pipeline start {FEATURE})'))
        self.assertEqual(self.sandbox_status(), 'stopped')

    def test_pause_now_signals_only_that_features_run(self):
        logs = self.fixture.base / 'logs'
        logs.mkdir(exist_ok=True)
        holders = {}

        for name in (FEATURE, f'{FEATURE}-v2'):
            holders[name] = subprocess.Popen([sys.executable, '-c', (
                'import fcntl, os, time\n'
                f"handle = open({str(logs / f'run-shop-{name}.lock')!r}, 'a+')\n"
                'fcntl.flock(handle, fcntl.LOCK_EX)\n'
                'handle.write(str(os.getpid())); handle.flush()\n'
                'time.sleep(60)  # pipeline run stand-in\n')])
            self.addCleanup(holders[name].kill)

        time.sleep(0.8)
        self.assertEqual(self.main('pause', FEATURE, '--now'), 0)
        self.assertIn('its run was interrupted', self.output)
        self.assertEqual(holders[FEATURE].wait(10), -signal.SIGTERM)
        self.assertIsNone(holders[f'{FEATURE}-v2'].poll())

    def test_drain_holds_everything_and_start_ends_it(self):
        self.three_queued()
        self.assertEqual(self.main('pause'), 0)
        self.assertIn('drained: no new stage starts; running stages finish', self.output)
        self.main('tick')
        self.assertEqual(self.spawned, [])
        self.main('status')
        self.assertIn('[DRAINED: pipeline start]', self.output.splitlines()[0])
        self.happy_path()
        self.assertEqual(self.main(FEATURE), 1)
        self.assertIn('drained (pipeline start)', self.errors)
        self.assertEqual(self.main('start'), 0)
        self.assertFalse(core.global_control()['drain'])
        self.main('tick')
        self.assertEqual([feature for _, feature in self.spawned], ['a', 'b'])

    def test_start_unparks_a_backlog_feature_and_restarts_a_paused_one(self):
        write(self.fixture.plans / '_backlog/later/01-x/brief.md', '# x\n')
        self.main('queue')
        self.assertIn('BACKLOG  later', self.output)
        self.assertEqual(self.main('start', 'later'), 0, self.errors)
        self.assertTrue((self.fixture.plans / 'later/01-x/brief.md').exists())
        self.assertFalse((self.fixture.plans / '_backlog/later').exists())
        self.assertIn('later 01-x: released', self.output)
        core.mark(self.state(), 'paused', 'x')
        self.assertEqual(self.main('start', FEATURE), 0, self.errors)
        self.assertEqual(self.spawned, [(REPO, FEATURE)], 'a paused step starts at once, like --detach')
        self.assertEqual(self.main('start', 'nope'), 1)

    def test_respond_refuses_a_held_feature(self):
        state = self.published()
        self.main('pause', FEATURE)
        self.github.reviews[state['pr']['number']] = [{'user': {'login': 'reviewer1'}, 'body': 'fix x',
                                                        'submitted_at': '2099-01-01T00:00:00Z', 'state': 'COMMENTED'}]
        self.assertEqual(self.main('respond', FEATURE), 1)
        self.assertIn('held (pipeline start', self.errors)


    def test_only_a_parked_row_names_pipeline_start(self):
        core.update_feature_control(REPO, FEATURE, hold=True)
        core.mark(self.state(), 'running', 'plan running')

        with mock.patch.object(core, 'locked', return_value=True):
            self.main('status')

        self.assertRegex(self.output, rf'RUNNING\n ▶ {FEATURE} +1/1 +plan.* · then held\n')
        self.assertNotIn('pipeline start', self.output)
        state = self.state()
        state.update(stage='done', pr={'number': 5, 'url': 'https://example/pull/5'}, published_sha='abc', ci={})
        core.mark(state, 'done', 'PR #5: CI running')
        self.main('status')
        self.assertRegex(self.output, rf'WAITING\n · {FEATURE} +1/1 +PR #5 CI running · held  https://example/pull/5\n')
        self.assertNotIn('pipeline start', self.output)
        core.mark(state, 'ready', 'queued: x')
        self.main('status')
        self.assertRegex(self.output, rf'HELD\n · {FEATURE} +1/1 +by you → pipeline start {FEATURE}\n')


class AutonomyTest(RunnerCase):
    """`autonomy auto`: the plan's recommendations answer its questions, a last review round's blocking findings go to
    respond, and every such decision is a ⚑ in the PR and the ping; blocked and failed still stop."""

    PLAN_WITH_QUESTIONS = {'run': ["printf '# Plan\\n\\n## Unresolved questions\\n\\n1. Q1? Rec: A\\n\\n## Steps\\n\\nx\\n' "
                                   "> {step}/plan.md"], 'result': {'questions': ['Q1? Rec: A']}}

    def test_the_verb_shows_and_sets_it(self):
        self.assertEqual(self.main('autonomy', FEATURE), 0)
        self.assertEqual(self.output, f'{FEATURE}: autonomy ask\n')
        self.assertEqual(self.main('autonomy', FEATURE, 'auto'), 0)
        self.assertEqual(core.feature_control(REPO, FEATURE)['autonomy'], 'auto')
        self.assertEqual(self.main('autonomy', FEATURE, 'bogus'), 2)
        self.main('status')
        self.assertIn('1/1 auto', self.output)

    def test_auto_takes_the_plans_recommendations_and_flags_each(self):
        self.main('autonomy', FEATURE, 'auto')
        self.published(**{'thing-01-plan': [self.PLAN_WITH_QUESTIONS]})
        self.assertEqual(len(self.claude_calls('thing-01-plan')), 1)
        prompt = self.claude_calls('thing-01-plan')[0]['argv']
        self.assertIn('- Autonomy: auto — your questions will be answered with your recommendation',
                      prompt[prompt.index('--append-system-prompt') + 1])
        plan = (self.fixture.step / 'plan.md').read_text()
        self.assertIn(f'## Unresolved questions\n\n{core.AUTO_ANSWERED}\n\n1. Q1? Rec: A', plan)
        self.assertIn(core.AUTO_ANSWERED, core.approved_plan(self.state()).read_text())
        self.assertIn('plan auto-decided 1:\n- Q1? Rec: A', self.notifications)
        notice = (self.fixture.step / 'done.md').read_text()
        self.assertIn('## Decisions\n\n- auto-decided: Q1? Rec: A', notice)
        self.assertNotIn('## Questions', notice)
        comment = next(iter(self.github.comments.values()))
        self.assertIn('- auto-decided: Q1? Rec: A', comment)
        self.assertNotIn('## Questions', comment)
        state = self.state()
        self.assertEqual(state['results']['plan']['questions'], [])
        core.auto_decide(state, 'plan', ['Q1? Rec: A'])
        core.answer_in_plan(core.step_of(state))
        self.assertEqual(state['results']['plan']['flags'].count('⚑ auto-decided: Q1? Rec: A'), 1)
        self.assertEqual((self.fixture.step / 'plan.md').read_text().count(core.AUTO_ANSWERED), 1)
        self.ci(state['published_sha'], 'success', 'success')
        self.main(FEATURE)
        self.assertIn('\n⚑ auto-decided: Q1? Rec: A', self.notifications[-1])

    def test_a_plan_without_the_section_gets_one(self):
        self.main('autonomy', FEATURE, 'auto')
        self.happy_path(**{'thing-01-plan': [PLAN_ASKS]})
        self.main(FEATURE, '--until', 'plan')
        self.assertTrue((self.fixture.step / 'plan.md').read_text().endswith(
            f'## Unresolved questions\n\n{core.AUTO_ANSWERED}\n'))
        self.assertEqual(self.state()['stage'], 'implement')

    def test_auto_sends_a_last_rounds_blocking_findings_to_respond(self):
        self.main('autonomy', FEATURE, 'auto')
        fix = {'run': ["echo fixed >> thing.txt && git add -A && git commit -qm 'fix: Handle the edge'"] + RESPOND['run']}
        self.happy_path(**{'thing-01-respond-1': [fix],
                           'thing-01-review-2': [{'run': ['echo ok > {step}/review-2.md'], 'result': {'blocking': 2}}],
                           'thing-01-respond-2': [RESPOND]})
        self.main(FEATURE)
        state = self.state()
        self.assertEqual(state['stage'], 'done', state['reason'])
        self.assertIn('⚑ auto-decided: review round 2 still reported 2 blocking finding(s); the respond stage fixed them '
                      'without another review', state['results']['review-2']['flags'])
        self.assertIn('review round 2: 2 blocking finding(s) auto-approved to respond', self.notifications)

    def test_blocked_still_stops_for_you(self):
        self.main('autonomy', FEATURE, 'auto')
        self.happy_path(**{'thing-01-plan': [BLOCKED]})
        self.main(FEATURE)
        self.assertEqual(self.state()['status'], 'paused')


class ProveGateTest(unittest.TestCase):
    """prove-gate: GitHub refusing is a PASS; GitHub not answering is not."""

    def test_a_refusal_passes_and_no_answer_fails(self):
        def refused():
            raise core.PipelineError('GitHub PUT /x: 403 nope')

        def down():
            raise core.GitHubUnavailable('GitHub PUT /x: 502 oops')

        with redirect_stdout(io.StringIO()) as output:
            self.assertTrue(core.expect_refusal('merging', refused))
            self.assertFalse(core.expect_refusal('merging', down))
            self.assertFalse(core.expect_refusal('merging', lambda: {}))

        passed, unanswered, allowed = output.getvalue().splitlines()
        self.assertEqual(passed, 'PASS  merging: refused (GitHub PUT /x: 403 nope)')
        self.assertEqual(unanswered, 'FAIL  merging: GitHub did not answer (GitHub PUT /x: 502 oops); run prove-gate again')
        self.assertEqual(allowed, 'FAIL  merging: allowed')

    def prove(self, merge):
        """command_prove_gate with a recording github_api whose merge PUT does `merge`; (exit code, output)."""
        def api(method, path, token, body=None, repeatable=False):
            if path.endswith('/merge'):
                return merge()

            if method == 'GET':
                return {'object': {'sha': 'abc'}}

            if path.endswith('/pulls'):
                return {'number': 7, 'node_id': 'PR_7'}

            if path.endswith('/comments'):
                return {'id': 3}

            if path.endswith('/requested_reviewers'):
                return {'number': 7}

            if path.endswith('/git/refs') and body['ref'].startswith('refs/heads/prove-'):
                raise core.PipelineError('GitHub POST: 403 not an agent branch')

            if '/contents/.github/' in path:
                raise core.PipelineError('GitHub PUT: 403 workflows are refused')

            return {}

        rules = [{'type': 'pull_request', 'parameters': {'require_code_owner_review': True}}, {'type': 'update'}]

        with mock.patch.multiple(core, refresh_clone=lambda repo: None, branch_rules=lambda repo, branch: rules,
                                 installation_token=lambda repo: 'ghs_test', github_api=api,
                                 app_settings=lambda: {'reviewer': 'someone'}), \
                mock.patch.object(adapter, 'repo_config', lambda repo: {'base': 'main', 'github': {'protected': ['main']}}), \
                redirect_stdout(io.StringIO()) as output:
            return core.command_prove_gate('acme/shop'), output.getvalue()

    def test_a_merge_probe_without_an_answer_fails_the_command(self):
        def down():
            raise core.GitHubUnavailable('GitHub PUT /merge: 502 oops')

        code, output = self.prove(down)
        self.assertEqual(code, 1, output)
        self.assertIn('FAIL  merging the PR without your approval: GitHub did not answer', output)
        self.assertNotIn('PASS  merging', output)
        self.assertIn('PASS  closed PR #7 and deleted agent/prove-', output)

    def test_a_merge_probe_the_gate_refuses_passes_the_command(self):
        def refused():
            raise core.PipelineError('GitHub PUT /merge: 403 needs review')

        code, output = self.prove(refused)
        self.assertEqual(code, 0, output)
        self.assertIn('PASS  merging the PR without your approval: refused', output)


class ExtrasTest(RunnerCase):
    """`start --after`, `answer` and `log`."""

    def test_notify_sends_title_priority_and_click(self):
        state = self.state()
        sent = []

        with mock.patch.object(core.urllib.request, 'urlopen', lambda request, timeout: sent.append(request) or
                               io.BytesIO(b'')), redirect_stdout(io.StringIO()) as output:
            NOTIFY(state, 'no topic yet')
            self.assertEqual(sent, [])
            self.assertIn(f'ntfy: no topic at {core.NTFY_TOPIC}', output.getvalue())
            write(core.NTFY_TOPIC, 'topic-x\n')
            NOTIFY(state, 'paused: x', click='https://example/pull/9', priority='high')

        request, = sent
        self.assertEqual(request.full_url, 'https://ntfy.sh/topic-x')
        self.assertEqual((request.get_header('Title'), request.get_header('Priority'), request.get_header('Click')),
                         (f'shop {FEATURE} 01', 'high', 'https://example/pull/9'))
        self.assertEqual(request.data, b'paused: x')

    def ping(self, *answers, topic='topic-x'):
        """The real ping with ntfy answering `answers` in order (an exception or a body); (requests sent, output)."""
        write(core.NTFY_TOPIC, f'{topic}\n')
        sent = []
        answers = iter(answers)

        def urlopen(request, timeout):
            sent.append(request)
            answer = next(answers)

            if isinstance(answer, BaseException):
                raise answer

            return io.BytesIO(answer)

        with mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0)), \
                mock.patch.object(core.urllib.request, 'urlopen', urlopen), redirect_stdout(io.StringIO()) as output:
            core.ping('title', 'message')

        return sent, output.getvalue()

    def test_a_ping_that_fails_once_is_sent_again(self):
        sent, output = self.ping(DNS_FAILURE, b'')
        self.assertEqual(len(sent), 2)
        self.assertNotIn('ntfy failed', output)

    def test_a_lost_or_broken_ntfy_answer_is_sent_again(self):
        for failure in (http.client.RemoteDisconnected('Remote end closed connection without response'),
                        http.client.BadStatusLine('')):
            with self.subTest(failure=failure):
                sent, output = self.ping(failure, b'')
                self.assertEqual(len(sent), 2)
                self.assertNotIn('ntfy failed', output)

    def test_a_ping_failing_three_times_logs_and_never_raises(self):
        sent, output = self.ping(*[http.client.BadStatusLine('')] * 3)
        self.assertEqual(len(sent), 3)
        self.assertEqual(output.count('ntfy failed'), 1, output)

    def test_a_topic_file_that_makes_a_bad_url_never_raises(self):
        def connect(*_, **__):
            raise AssertionError('the bad URL reached the network')

        for topic in ('topic x', 'topicé'):
            with self.subTest(topic=topic):
                write(core.NTFY_TOPIC, f'{topic}\n')

                with mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0)), \
                        mock.patch.object(socket, 'create_connection', connect), \
                        redirect_stdout(io.StringIO()) as output:
                    core.ping('title', 'message')

                self.assertEqual(output.getvalue().count('ntfy failed'), 1, output.getvalue())

    def test_an_ntfy_status_is_sent_once(self):
        sent, output = self.ping(urllib.error.HTTPError('https://ntfy.sh/topic-x', 403, 'Forbidden', {}, io.BytesIO()),
                                 b'')
        self.assertEqual(len(sent), 1)
        self.assertEqual(output.count('ntfy failed'), 1, output)

    def test_a_pause_keeps_its_reason_when_the_ping_fails(self):
        write(core.NTFY_TOPIC, 'topic-x\n')
        state = self.state()

        with mock.patch.object(core, 'notify', NOTIFY), mock.patch.object(core, 'GITHUB_RETRY_SECONDS', (0, 0)), \
                mock.patch.object(core.urllib.request, 'urlopen', side_effect=http.client.BadStatusLine('')), \
                redirect_stdout(io.StringIO()):
            with self.assertRaises(core.Stop):
                core.pause(state, 'needs you: x', 'x')

        state = self.state()
        self.assertEqual((state['status'], state['reason']), ('paused', 'needs you: x'))

    def test_slot_busy_queue_is_not_pinged(self):
        (self.fixture.base / 'logs').mkdir(exist_ok=True)
        core.update_global_control(parallel=1)
        holder = subprocess.Popen(['flock', str(self.fixture.base / 'logs/slot-0.lock'), 'sleep', '60'],
                                  start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        self.happy_path()
        self.main(FEATURE)
        self.assertEqual(self.state()['reason'], 'queued: all 1 stage slots busy')
        self.assertEqual(self.notifications, [])
        self.usage(0.95)
        os.killpg(holder.pid, signal.SIGKILL)  # flock's sleep holds the lock too
        holder.wait()
        self.main(FEATURE)
        self.assertEqual(self.notifications, ['queued: weekly usage 95% ≥ 80%'], 'other queue reasons still ping')

    def feature(self, name, *step_names):
        for step_name in step_names or ('01-x',):
            write(self.fixture.plans / name / step_name / 'brief.md', '# x\n')

    def test_after_holds_a_feature_until_the_other_merges(self):
        self.feature('next')
        self.assertEqual(self.main('start', 'next', '--after', FEATURE), 0, self.errors)
        self.assertEqual(self.output, f'next: starts after {FEATURE} merges (tick releases it; pipeline start next drops '
                                      'the wait)\n')
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, FEATURE)])
        self.assertIn(f'tick: held: shop/next (after {FEATURE})', self.output)
        self.main('status')
        self.assertRegex(self.output, rf'HELD\n · next +1/1  after {FEATURE}\n')
        self.assertEqual(self.main('next'), 1)
        self.assertIn(f'next: after {FEATURE} (pipeline start next drops it)', self.errors)
        core.mark(self.state(), 'closed', 'merged as PR #5')
        self.spawned.clear()
        self.main('tick')
        self.assertEqual(self.spawned, [(REPO, 'next')], 'merged: tick releases it')

    def held_rows(self):
        """HELD's rows as (name, text) pairs."""
        rows = sections(self.output.splitlines(), ['HELD'])['HELD']
        return [re.match(r'^ +· (\S+) +\d+/\d+(?: auto)? +(.*)$', row).groups() for row in rows]

    def test_held_lists_chains_in_merge_order(self):
        for name, after in (('c', 'b'), ('a', FEATURE), ('b', 'a'), ('x', 'y'), ('y', None)):
            self.feature(name)

            if after:
                core.update_feature_control(REPO, name, after=after)

        chain = [('a', f'after {FEATURE}'), ('b', 'after a'), ('c', 'after b')]
        self.main('status')
        self.assertEqual(self.held_rows(), chain + [('x', 'after y')])
        core.update_global_control(order=[f'{REPO}/y'])
        self.main('status')
        self.assertEqual(self.held_rows(), [('x', 'after y')] + chain)
        core.update_feature_control(REPO, 'y', hold=True)
        self.main('queue')
        self.assertEqual(self.held_rows(), [('x', 'after y')] + chain + [('y', 'by you → pipeline start y')])

    def test_render_clips_held_chains_and_the_empty_notes(self):
        model = core.status_model()
        merged = {**model, 'rows': [dict(row, group='closed') for row in model['rows']], 'show_all': False}
        self.assertEqual(core.render(merged, width=19)[-1], 'every feature is m…')
        self.assertEqual(core.render({**model, 'rows': []}, width=10)[-1], 'no featur…')

        for name, after in (('c', 'b'), ('a', FEATURE), ('b', 'a')):
            self.feature(name)
            core.update_feature_control(REPO, name, after=after)

        lines = core.render(core.status_model(), color=True, width=19)
        self.assertTrue(any('HELD' in line for line in lines))
        self.assertEqual([line for line in lines if core.text_width(re.sub(r'\x1b\[[0-9;]*m', '', line)) > 19], [])

    def test_held_siblings_and_cycles(self):
        for name, after in (('a', FEATURE), ('b', 'a'), ('c', 'a'), ('p', 'q'), ('q', 'p')):
            self.feature(name)
            core.update_feature_control(REPO, name, after=after)

        self.main('status')
        self.assertEqual(self.held_rows(), [('a', f'after {FEATURE}'), ('b', 'after a'), ('c', 'after a'),
                                            ('p', 'after q'), ('q', 'after p')])

    def test_held_rows_render_once_each_across_repos_and_cycles(self):
        rows = [
            view_row('next', 'held', '1/1', 'after base', hold='base'),
            view_row('next', 'held', '1/1', 'after base', repo='acme/other', hold='base'),
            view_row('mine', 'held', '1/1', 'by you', action='pipeline start mine', hold='you'),
            view_row('p', 'held', '1/1', 'after q', hold='q'),
            view_row('q', 'held', '1/1', 'after p', hold='p'),
            view_row('then', 'held', '1/1', 'after next', hold='next'),
        ]

        def held(order):
            found = sections(core.render(view_model(rows, order=order)), ['HELD'])['HELD']
            return [line.split()[1] for line in found]

        self.assertEqual(held([]), ['shop/next', 'shop/then', 'other/next', 'shop/p', 'shop/q', 'shop/mine'])
        self.assertEqual(held(['acme/other/base']), ['other/next', 'shop/next', 'shop/then', 'shop/p', 'shop/q',
                                                     'shop/mine'])

    def test_next_for_a_held_step_names_start_not_detach(self):
        core.mark(self.state(), 'ready', f'queued: held (pipeline start {FEATURE})')
        core.update_feature_control(REPO, FEATURE, hold=True)
        self.main('status', '-v')
        self.assertIn(f'shop/{FEATURE} {STEP}: plan [ready] queued: held (pipeline start {FEATURE}) held: by you',
                      self.output)
        self.assertIn(f'  next: pipeline start {FEATURE}\n', self.output)
        self.assertIn('autonomy ask', self.output)
        self.feature('other')
        core.update_feature_control(REPO, FEATURE, hold=False, after='other')
        self.main('show', FEATURE)
        self.assertIn('autonomy ask · held: after other', self.output)
        self.assertIn(f'next: waits for other to merge (pipeline start {FEATURE} runs it now)', self.output)
        core.update_feature_control(REPO, FEATURE, after=None)
        core.update_global_control(drain=True)
        self.main('status', '-v')
        self.assertIn('  next: pipeline start\n', self.output)
        core.update_global_control(drain=False)
        self.main('status', '-v')
        self.assertIn(f'  next: pipeline {FEATURE} --detach  (or wait for tick)', self.output)

    def test_held_feature_keeps_its_pr_row(self):
        state = self.state()
        state.update(stage='done', pr={'number': 5, 'url': 'https://example/pull/5'}, published_sha='abc', ci={})
        core.mark(state, 'done', 'PR #5: CI running')
        core.update_feature_control(REPO, FEATURE, hold=True)
        self.main('status')
        self.assertIn(f'WAITING\n · {FEATURE}  1/1  PR #5 CI running · held  https://example/pull/5\n', self.output)
        self.assertNotIn('HELD', self.output)

    def test_after_a_single_step_and_bad_waits(self):
        self.feature('next')
        self.main('start', 'next', '--after', f'{FEATURE}:02')
        self.assertEqual(core.hold_reason(REPO, 'next'),
                         f'after {FEATURE}:02: {FEATURE} has no step 02 (pipeline start next drops it)')
        self.main('start', 'next', '--after', 'ghost')
        self.assertEqual(core.hold_reason(REPO, 'next'), 'after ghost: no feature ghost (pipeline start next drops it)')
        self.main('start', 'next', '--after', f'{FEATURE}:01')
        core.mark(self.state(), 'closed', 'merged as PR #5')
        self.assertIsNone(core.hold_reason(REPO, 'next'))
        self.assertEqual(self.main('start', 'next', '--after', 'next'), 2)
        self.assertEqual(self.main('start', 'next', '--after', 'Bad'), 2)
        self.assertEqual(self.main('start', 'next', '--after'), 2)
        self.main('start', 'next')
        self.assertIsNone(core.feature_control(REPO, 'next')['after'], 'a plain start drops the wait')

    def archive(self, name=FEATURE):
        archive = self.fixture.plans / '_archive'
        archive.mkdir(exist_ok=True)
        os.rename(self.fixture.plans / name, archive / name)

    def test_after_an_archived_feature_stays_met(self):
        self.feature('next')
        core.mark(self.state(), 'closed', 'merged as PR #5')
        self.archive()

        for after in (FEATURE, f'{FEATURE}:01'):
            core.update_feature_control(REPO, 'next', after=after)
            self.assertIsNone(core.hold_reason(REPO, 'next'), after)

        core.update_feature_control(REPO, 'next', after=f'{FEATURE}:09')
        self.assertEqual(core.hold_reason(REPO, 'next'),
                         f'after {FEATURE}:09: {FEATURE} has no step 09 (pipeline start next drops it)')

    def test_after_an_archived_unmerged_step_keeps_the_hold(self):
        self.feature('next')
        core.mark(self.state(), 'closed', 'merged as PR #5')
        write(self.fixture.feature / '02-more/brief.md', '# more\n')
        self.archive()
        core.update_feature_control(REPO, 'next', after=FEATURE)
        self.assertEqual(core.hold_reason(REPO, 'next'), f'after {FEATURE} (pipeline start next drops it)')

    def test_after_reads_a_live_namesake_before_the_archive(self):
        self.feature('next')
        core.mark(self.state(), 'closed', 'merged as PR #5')
        self.archive()
        write(self.fixture.step / 'brief.md', '# again\n')
        core.update_feature_control(REPO, 'next', after=FEATURE)
        self.assertEqual(core.hold_reason(REPO, 'next'), f'after {FEATURE} (pipeline start next drops it)')

    def test_reading_an_archived_feature_writes_no_live_folder(self):
        self.feature('next')
        core.mark(self.state(), 'closed', 'merged as PR #5')
        self.archive()
        core.update_feature_control(REPO, 'next', after=FEATURE)
        self.assertIsNone(core.hold_reason(REPO, 'next'))
        self.assertFalse(self.fixture.feature.exists(), 'reading the archive wrote a ghost live folder')

    def test_answer_approves_a_changed_plan_only(self):
        write(self.fixture.step / 'plan.md', '# Plan\n\n## Unresolved questions\n\n1. Q1? Rec: A\n')
        state = self.state()
        core.mark(state, 'awaiting-approval', 'The plan asks you')
        editor = self.fixture.bin / 'edit'
        write(editor, '#!/bin/sh\necho "Answer: A" >> "$1"\n', 0o755)

        with mock.patch.dict(os.environ, {'VISUAL': '', 'EDITOR': 'true'}):
            self.assertEqual(self.main('answer', FEATURE), 0)

        self.assertIn('plan.md unchanged: nothing approved', self.output)
        self.assertEqual(self.state()['status'], 'awaiting-approval')

        with mock.patch.dict(os.environ, {'VISUAL': str(editor)}):
            self.assertEqual(self.main('answer', FEATURE), 0, self.errors)

        state = self.state()
        self.assertEqual((state['status'], state['approved']), ('ready', True))
        self.assertIn('Answer: A', core.approved_plan(state).read_text())
        self.assertEqual(self.kicks, [1])
        self.assertEqual(self.main('answer', FEATURE), 1)
        self.assertIn('no step is awaiting your answer', self.errors)

    def test_answer_via_editor_records_the_answer(self):
        self.happy_path(**{'thing-01-plan': [{
            'run': ["printf '# Plan\\n\\n## Unresolved questions\\n\\n1. Q1? Rec: A\\n' > {step}/plan.md"],
            'result': {'questions': ['Q1? Rec: A']}}]})
        self.main(FEATURE)
        editor = self.fixture.bin / 'edit'
        write(editor, '#!/bin/sh\necho "Answer: B" >> "$1"\n', 0o755)

        with mock.patch.dict(os.environ, {'VISUAL': str(editor)}):
            self.assertEqual(self.main('answer', FEATURE), 0, self.errors)

        self.assertEqual(self.main(FEATURE), 0)
        self.assertEqual(self.state()['stage'], 'done', self.state()['reason'])
        comment = next(iter(self.github.comments.values()))
        self.assertIn('## Decisions\n\n- Owner answered: Q1? Rec: A — Answer: B', comment)
        self.assertNotIn('## Questions', comment)

    def test_log_prints_the_current_steps_tool_calls_and_follows_new_lines(self):
        workspace = str(adapter.clone_path(REPO))
        log = core.state_dir(REPO, FEATURE) / '01-implement.log'
        events = [{'type': 'system', 'subtype': 'init', 'model': 'claude-opus-5-6'},
                  {'type': 'assistant', 'timestamp': '2026-10-02T18:51:34Z', 'message': {'content': [
                      {'type': 'text', 'text': 'x'},
                      {'type': 'tool_use', 'name': 'Bash', 'input': {'command': 'pnpm test\n  --run'}}]}},
                  {'type': 'assistant', 'timestamp': '2026-10-02T18:52:00Z', 'message': {'content': [
                      {'type': 'tool_use', 'name': 'Edit', 'input': {'file_path': f'{workspace}/src/a.ts'}}]}},
                  {'type': 'result', 'structured_output': {'status': 'done', 'summary': 'Built it.'}}]
        write(log, ''.join(json.dumps(event) + '\n' for event in events))
        core.mark(self.state(), 'running', 'implement running')
        self.assertEqual(self.main('log', FEATURE), 0, self.errors)
        clock = time.strftime('%H:%M', time.localtime(core.parse_iso('2026-10-02T18:51:34Z')))
        later = time.strftime('%H:%M', time.localtime(core.parse_iso('2026-10-02T18:52:00Z')))
        self.assertEqual(self.output, f'== {FEATURE} 01-implement.log\n      session start (claude-opus-5-6)\n'
                                      f'{clock} Bash pnpm test --run\n{later} Edit src/a.ts\n      result done: Built it.\n')
        reader = core.log_reader(log, workspace)
        self.assertEqual(len(reader()), 4)
        line = json.dumps(events[1])

        with log.open('a') as handle:
            handle.write(line[:20])

        self.assertEqual(reader(), [], 'half a line waits for the rest')

        with log.open('a') as handle:
            handle.write(line[20:] + '\n')

        self.assertEqual(reader(), [f'{clock} Bash pnpm test --run'])
        write(core.state_dir(REPO, FEATURE) / '01-gates.log', '== 2026-10-02T20:00:00 check `pnpm check` → exit 0\nout\n')
        self.main('log', FEATURE)
        self.assertEqual(self.output, f'== {FEATURE} 01-gates.log\n20:00 check `pnpm check` → exit 0\n')
        self.assertEqual(self.main('log', 'thing', '-x'), 2)
