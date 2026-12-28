"""`pipeline doctor`: one PASS/FAIL line per install check, a fix under each FAIL, a summary and its exit code. Fake
systemctl, loginctl, docker, claude and sbx answer from a state file on a bare PATH; git is the real one; HOME, the
configs, the state dir, the kit and the runner checkout are temp copies.

Run: python3 -m unittest discover tests
"""
import contextlib
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS))
sys.path.insert(0, str(TESTS.parent))

import adapter  # noqa: E402
import backend  # noqa: E402
import core  # noqa: E402
from backend import sbx_host  # noqa: E402
from test_core import fixture_kit  # noqa: E402
from test_login_end import noon_in  # noqa: E402

REAL_GIT = shutil.which('git')
EXAMPLE = TESTS.parent / 'examples/config.example.json'
# Each fake answers from state.json beside its bin dir; sbx only records that it was called, claude records its call.
FAKES = {
    'systemctl': r'''
args = sys.argv[1:]
assert args[0] == '--user', args
if args[1] == 'is-enabled':
    if isinstance(value := state['enabled'].get(args[2], ''), dict):
        print(value['stderr'], file=sys.stderr)
        sys.exit(1)
    print(value)
    sys.exit(0 if state['enabled'].get(args[2]) in ('enabled', 'static') else 1)
if args[1] == 'is-active':
    sys.exit(0 if state['active'] else 3)
sys.exit(1)
''',
    'loginctl': r'''
assert sys.argv[1:] == ['show-user', pwd.getpwuid(os.getuid()).pw_name, '--property=Linger', '--value'], sys.argv
if state['linger'] is None:
    print('Failed to get user: User is not logged in or lingering', file=sys.stderr)
    sys.exit(1)
print(state['linger'])
''',
    'docker': r'''
assert sys.argv[1:] == ['info', '--format', '{{.ServerVersion}}'], sys.argv
time.sleep(state['docker'].get('sleep', 0))
print(state['docker'].get('stdout', ''))
print(state['docker'].get('stderr', ''), file=sys.stderr)
sys.exit(state['docker'].get('exit', 0))
''',
    'sbx': r'''
with open(root / 'sbx-calls', 'a') as handle:
    handle.write(json.dumps(sys.argv[1:]) + '\n')
sys.exit(1)
''',
    'claude': r'''
with open(root / 'claude-calls', 'a') as handle:
    handle.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd()}) + '\n')
time.sleep(state['claude'].get('sleep', 0))
print(state['claude'].get('stdout', ''))
print(state['claude'].get('stderr', ''), file=sys.stderr)
sys.exit(state['claude'].get('exit', 0))
''',
    'node': '', 'jq': '', 'ssh-keygen': '',
}
HEADER = '#!{python}\nimport json, os, pathlib, pwd, sys, time\nroot = pathlib.Path(__file__).resolve().parent.parent\n' \
         "state = json.loads((root / 'state.json').read_text())\n"


def stream(*events):
    return '\n'.join(json.dumps(event) for event in events)


def windows_event(status='allowed', **more):
    return {'type': 'rate_limit_event', 'rate_limit_info': dict({'status': status, 'unifiedWindows': {
        'seven_day': {'utilization': 0.53, 'resetsAt': 2e9}, 'five_hour': {'utilization': 0.04, 'resetsAt': 2e9}}},
        **more)}


GOOD_STATE = {'enabled': {'sbx.service': 'enabled', 'pipeline-tick.service': 'static', 'pipeline-tick.timer': 'enabled',
                          'pipeline-upkeep.service': 'static', 'pipeline-upkeep.timer': 'enabled'},
              'active': True, 'linger': 'yes', 'docker': {'stdout': '29.8.1'},
              'claude': {'stdout': stream(windows_event(), {'type': 'result', 'subtype': 'success'})}}


def git(directory, *arguments):
    return subprocess.run([REAL_GIT, '-C', str(directory), *arguments], capture_output=True, text=True,
                          check=True).stdout.strip()


class DoctorCase(unittest.TestCase):
    prefix = 'doctor-'

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix=self.prefix))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.home = self.base / 'home'
        self.bin = self.base / 'bin'
        self.bin.mkdir()
        self.runner = self.base / 'runner'
        self.logs = self.base / 'logs'
        self.kit = fixture_kit(self.base)
        self.pipeline_config = self.home / '.config/pipeline/config.json'
        self.host_config = self.home / '.config/sbx-host/config.json'
        self.key = self.home / '.config/pipeline/app.pem'

        environment = {'PATH': str(self.bin), 'HOME': str(self.home), 'GIT_CONFIG_GLOBAL': '/dev/null',
                       'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                       'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com',
                       **{name: os.environ[name] for name in ('TZ',) if name in os.environ}}
        for patcher in (mock.patch.dict(os.environ, environment, clear=True),
                        mock.patch.object(core, 'HOME', self.home),
                        mock.patch.object(backend, 'HOME', self.home),
                        mock.patch.object(core, 'PIPELINE_DIR', self.runner),
                        mock.patch.object(adapter, 'CONFIG', self.pipeline_config),
                        mock.patch.object(adapter, 'LOGS', self.logs),
                        mock.patch.multiple(core, LOGS=self.logs, USAGE=self.logs / 'usage.json',
                                            CLAUDE_LOGIN=self.logs / 'claude-login.json',
                                            STOP_FLAG=self.logs / 'STOP'),
                        mock.patch.object(sbx_host, 'CONFIG', self.host_config),
                        mock.patch.object(backend, 'KIT', self.kit),
                        mock.patch('os.getgroups', return_value=[100, 108]),
                        mock.patch('os.getgid', return_value=100),
                        mock.patch('grp.getgrnam', return_value=mock.Mock(gr_gid=108))):
            patcher.start()
            self.addCleanup(patcher.stop)

        for name, body in FAKES.items():
            self.fake(name, body)
        (self.bin / 'git').write_text(f'#!{sys.executable}\nimport os, sys\n'
                                      f'os.execv({REAL_GIT!r}, [{REAL_GIT!r}] + sys.argv[1:])\n')
        (self.bin / 'git').chmod(0o755)
        self.state(GOOD_STATE)

        self.runner.mkdir()
        git(self.runner, 'init', '-q', '-b', 'main')
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'one')
        git(self.runner, 'tag', 'v0.1.0')
        (self.runner / 'examples').mkdir()
        shutil.copy(EXAMPLE, self.runner / 'examples')

        for item in backend.KIT_ITEMS:
            (self.home / '.claude' / item).mkdir(parents=True)

            for entry in (self.kit / item).iterdir():
                if entry.name != '__pycache__':
                    (self.home / '.claude' / item / entry.name).symlink_to(entry)

        self.key.parent.mkdir(parents=True)
        self.key.write_text('key')
        self.key.chmod(0o600)
        self.config({})

    def fake(self, name, body):
        path = self.bin / name
        path.write_text(HEADER.format(python=sys.executable) + body)
        path.chmod(0o755)

    def state(self, state):
        (self.base / 'state.json').write_text(json.dumps(state))

    def change(self, **changes):
        state = json.loads((self.base / 'state.json').read_text())
        state.update(changes)
        self.state(state)

    def enabled(self, **states):
        self.change(enabled=dict(GOOD_STATE['enabled'], **states))

    def config(self, extra, key=None):
        self.pipeline_config.write_text(json.dumps(dict({
            'app': {'id': 1, 'slug': 'acme-pipeline', 'privateKey': str(key or self.key), 'reviewer': 'alice'},
            'repos': {'acme/shop': '/tmp/shop'}}, **extra)))

    def login(self, ends, estimate=False):
        self.logs.mkdir(exist_ok=True)
        (self.logs / 'claude-login.json').write_text(json.dumps({'ends': ends, 'at': ends - 29 * 86400,
                                                                 'estimate': estimate}))

    def claude_calls(self):
        path = self.base / 'claude-calls'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def doctor(self, *arguments):
        out, err = io.StringIO(), io.StringIO()

        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = core.main(['doctor', *arguments])

        self.err = err.getvalue()

        return code, out.getvalue().splitlines()

    def check(self, label):
        """(the label's line, the line after it) of a doctor run."""
        _, lines = self.doctor()
        found = [index for index, line in enumerate(lines)
                 if line.split('  ', 1)[-1].split(':', 1)[0] == label and line[:4] in ('PASS', 'FAIL', 'SKIP')]
        self.assertEqual(len(found), 1, '\n'.join(lines))

        return lines[found[0]], (lines[found[0] + 1:] or [''])[0]

    def assertPass(self, label, detail=None):
        line, after = self.check(label)
        self.assertEqual(line, f'PASS  {label}' + (f': {detail}' if detail else ''))
        self.assertFalse(after.strip().startswith('fix:'), after)

    def assertFail(self, label, detail, fix):
        line, after = self.check(label)
        self.assertEqual(line, f'FAIL  {label}: {detail}')
        self.assertEqual(after, f'      fix: {fix}')


class SummaryTest(DoctorCase):
    def test_all_pass_exits_0_and_counts_every_line(self):
        self.login(time.time() + 20 * 86400)
        code, lines = self.doctor()
        checks = [line for line in lines if line[:4] in ('PASS', 'FAIL')]
        self.assertEqual(code, 0, '\n'.join(lines))
        self.assertEqual(lines[-1], f'{len(checks)} checks, 0 FAIL')
        self.assertTrue(all(line.startswith('PASS') for line in checks), '\n'.join(lines))
        labels = [line.split('  ', 1)[1].split(':', 1)[0] for line in checks]
        kit = [f'kit {item}/{entry.name}' for item in backend.KIT_ITEMS for entry in sorted((self.kit / item).iterdir())
               if entry.name != '__pycache__']
        self.assertEqual(labels, ['tool claude', 'tool node', 'tool git', 'tool jq', 'tool sbx',
                                  'tool ssh-keygen', 'kvm group', 'docker', 'usage probe',
                                  'runner', *kit, 'unit sbx.service', 'linger', 'app key', 'config',
                                  'sbx-host reserve', 'claude login', 'unit pipeline-tick.service',
                                  'unit pipeline-tick.timer',
                                  'unit pipeline-upkeep.service', 'unit pipeline-upkeep.timer'])

    def test_one_fail_exits_1(self):
        (self.bin / 'jq').unlink()
        code, lines = self.doctor()
        self.assertEqual(code, 1)
        checks = [line for line in lines if line[:4] in ('PASS', 'FAIL')]
        self.assertEqual([line for line in checks if line.startswith('FAIL')], ['FAIL  tool jq: not on PATH'])
        self.assertEqual(lines[-1], f'{len(checks)} checks, 1 FAIL')

    def test_a_skip_is_not_counted(self):
        self.pipeline_config.unlink()
        code, lines = self.doctor()
        self.assertEqual(code, 1)
        self.assertIn('SKIP  sbx-host reserve: needs config.json to load', lines)
        checks = [line for line in lines if line[:4] in ('PASS', 'FAIL')]
        self.assertEqual(lines[-1], f'{len(checks)} checks, {sum(line.startswith("FAIL") for line in checks)} FAIL')
        self.assertNotIn('sbx-host reserve', ' '.join(checks))

    def test_extra_arguments_are_a_usage_error(self):
        code, _ = self.doctor('extra')
        self.assertEqual(code, 2)
        self.assertIn('usage: pipeline doctor', self.err)

    def test_no_sbx_call_whether_the_unit_is_up_or_down(self):
        for active in (True, False):
            self.change(active=active)
            self.doctor()
            self.assertFalse((self.base / 'sbx-calls').exists(), f'active={active}')

    def test_the_real_home_is_never_read_or_written(self):
        real = Path.home()

        def listing():
            return {str(path): path.lstat().st_mtime_ns for directory in (real / '.claude', real / '.config/pipeline')
                    if directory.is_dir() for path in directory.iterdir()}

        before = listing()
        self.doctor()
        self.assertEqual(listing(), before)
        line, _ = self.check('kit skills/plan-harden')
        self.assertIn(str(self.kit / 'skills/plan-harden'), line)

    def test_the_real_state_dir_is_never_read_or_written(self):
        """Not by comparing listings: an installed runner on this box writes there while the tests run."""
        for state_path in (adapter.LOGS, core.LOGS, core.USAGE, core.CLAUDE_LOGIN, core.STOP_FLAG):
            self.assertTrue(state_path.is_relative_to(self.base), state_path)
            self.assertFalse(state_path.is_relative_to(Path.home() / '.local/state'), state_path)

        self.doctor()
        self.assertEqual([call['cwd'] for call in self.claude_calls()], [str(self.logs)])
        self.assertEqual(sorted(path.name for path in self.logs.iterdir()), ['usage.json'])
        self.assertEqual(json.loads((self.logs / 'usage.json').read_text())['seven_day']['utilization'], 0.53)


class ClaudeLoginTest(DoctorCase):
    def day(self, epoch):
        return time.strftime('%Y-%m-%d', time.localtime(epoch))

    def test_a_date_still_ahead_passes_even_within_the_warning(self):
        ends = noon_in(20)
        self.login(ends)
        self.assertPass('claude login', f'ends {self.day(ends - 3 * 86400)} (17 days)')
        ends = noon_in(5)
        self.login(ends)
        self.assertPass('claude login', f'ends {self.day(ends - 3 * 86400)} (2 days)')
        self.login(ends, estimate=True)
        self.assertPass('claude login', f'ends about {self.day(ends)} (5 days)')

    def test_an_unknown_or_passed_date_is_a_skip_that_is_not_counted(self):
        for ends, detail in ((None, 'end date unknown (read at a stage start in the VM the login ran in)'),
                             (time.time() - 86400, f'{self.day(time.time() - 4 * 86400)} has passed (renewed since, '
                                                   'or ended)')):
            if ends:
                self.login(ends)

            code, lines = self.doctor()
            self.assertEqual(code, 0, '\n'.join(lines))
            self.assertIn(f'SKIP  claude login: {detail}', lines)
            checks = [line for line in lines if line[:4] in ('PASS', 'FAIL')]
            self.assertEqual(lines[-1], f'{len(checks)} checks, 0 FAIL')
            self.assertNotIn('claude login', ' '.join(checks))

    def test_no_sbx_call_with_or_without_a_stored_date(self):
        self.doctor()
        self.login(time.time() + 20 * 86400)
        self.doctor()
        self.assertFalse((self.base / 'sbx-calls').exists())


class ToolsTest(DoctorCase):
    def test_each_tool_on_path(self):
        for name in ('claude', 'node', 'git', 'jq', 'sbx', 'ssh-keygen'):
            self.assertPass(f'tool {name}', str(self.bin / name))

    def test_a_missing_tool_fails_alone_with_its_install_fix(self):
        (self.bin / 'jq').unlink()
        self.assertFail('tool jq', 'not on PATH', 'sudo apt install jq (INSTALL: What you need)')
        self.assertPass('tool node', str(self.bin / 'node'))

    def test_the_sbx_fix_names_step_1(self):
        (self.bin / 'sbx').unlink()
        self.assertFail('tool sbx', 'not on PATH', 'install the docker-sbx package (INSTALL step 1)')

    def test_the_ssh_keygen_fix_names_openssh_client(self):
        (self.bin / 'ssh-keygen').unlink()
        self.assertFail('tool ssh-keygen', 'not on PATH', 'sudo apt install openssh-client (INSTALL: What you need)')


class KvmTest(DoctorCase):
    def test_in_the_group(self):
        self.assertPass('kvm group', 'you are in it')

    def test_primary_group_counts(self):
        with mock.patch('os.getgroups', return_value=[100]), mock.patch('os.getgid', return_value=108):
            self.assertPass('kvm group', 'you are in it')

    def test_not_in_the_group(self):
        with mock.patch('os.getgroups', return_value=[100]):
            self.assertFail('kvm group', 'you are not in it',
                            'sudo usermod -aG kvm "$USER", then log out and back in (INSTALL step 1)')

    def test_no_kvm_group(self):
        with mock.patch('grp.getgrnam', side_effect=KeyError('kvm')):
            self.assertFail('kvm group', 'this box has no kvm group',
                            'check that /dev/kvm exists (hardware virtualization on), then install docker-sbx '
                            '(INSTALL step 1)')


class DockerTest(DoctorCase):
    FIX = 'start Docker and let your user run it without sudo (INSTALL: What you need)'

    def test_daemon_answers(self):
        self.assertPass('docker', 'server 29.8.1')

    def test_daemon_refuses(self):
        self.change(docker={'exit': 1, 'stderr': 'Client: ...\npermission denied while trying to connect'})
        self.assertFail('docker', 'permission denied while trying to connect', self.FIX)

    def test_no_answer(self):
        self.change(docker={'sleep': 5})

        with mock.patch.object(core, 'DOCTOR_TIMEOUT_SECONDS', 1):
            self.assertFail('docker', 'no answer in 1 s', self.FIX)

    def test_no_binary(self):
        (self.bin / 'docker').unlink()
        line, after = self.check('docker')
        self.assertTrue(line.startswith('FAIL  docker: '), line)
        self.assertEqual(after, f'      fix: {self.FIX}')


class UsageProbeTest(DoctorCase):
    FIX = ('run claude -p hi on this host and fix what it reports; sign in with /login if it asks '
           '(INSTALL: What you need)')

    def test_a_reading_passes_with_its_windows(self):
        self.assertPass('usage probe', 'weekly 53% · 5h 4%')

    def test_the_call_is_the_usage_gate_s_own(self):
        self.doctor()
        self.assertEqual([call['argv'] for call in self.claude_calls()], [core.usage_probe_argv()[1:]])
        self.assertEqual(core.usage_probe_argv()[0], 'claude')

    def test_a_failure_names_its_cause_and_the_fix(self):
        self.change(claude={'exit': 1, 'stdout': stream({
            'type': 'result', 'subtype': 'success', 'is_error': True, 'terminal_reason': 'prompt_too_long',
            'api_error_status': 400, 'result': 'Prompt is too long · the request is ~213675 tokens (limit 200000)'})})
        self.assertFail('usage probe', 'prompt_too_long: Prompt is too long · the request is ~213675 tokens '
                                       '(limit 200000) (exit 1)', self.FIX)
        self.assertEqual(self.doctor()[0], 1)
        self.assertEqual(core.usage_probe_problem()['text'],
                         'usage probe failed: prompt_too_long: Prompt is too long · the request is ~213675 tokens '
                         '(limit 200000) (exit 1)')

    def test_a_signed_out_claude_fails_with_what_it_printed(self):
        self.change(claude={'exit': 1, 'stderr': 'Invalid API key · Please run /login'})
        self.assertFail('usage probe', 'Invalid API key · Please run /login (exit 1)', self.FIX)

    def test_no_answer(self):
        self.change(claude={'sleep': 5})

        with mock.patch.object(core, 'DOCTOR_TIMEOUT_SECONDS', 1):
            self.assertFail('usage probe', 'no answer in 1 s', self.FIX)

    def test_without_claude_it_is_skipped_and_the_tool_line_fails(self):
        (self.bin / 'claude').unlink()
        line, _ = self.check('usage probe')
        self.assertEqual(line, 'SKIP  usage probe: needs claude on PATH')
        self.assertFail('tool claude', 'not on PATH', 'install Claude Code and sign in (INSTALL: What you need)')

    def test_a_reached_limit_passes(self):
        self.change(claude={'exit': 1, 'stdout': stream(windows_event('rejected', rateLimitType='five_hour'))})
        self.assertPass('usage probe', 'usage limit (five_hour) reached')
        self.change(claude={'exit': 1, 'stdout': stream({'type': 'rate_limit_event', 'rate_limit_info': {
            'status': 'rejected', 'rateLimitType': 'seven_day'}})})
        self.assertPass('usage probe', 'usage limit (seven_day) reached')

    def test_the_kill_switch_skips_it_without_a_call(self):
        self.logs.mkdir()
        (self.logs / 'STOP').write_text('now\n')
        code, lines = self.doctor()
        self.assertEqual(code, 0, '\n'.join(lines))
        self.assertIn('SKIP  usage probe: kill switch on (pipeline stop --clear)', lines)
        self.assertEqual(self.claude_calls(), [])
        self.assertFalse((self.logs / 'usage.json').exists())


NEWEST = 'the newest local release tag (`pipeline update` moves to a newer one, if any)'


class RunnerTest(DoctorCase):
    def test_at_the_newest_tag(self):
        self.assertPass('runner', f'v0.1.0, {NEWEST}')

    def test_an_older_tag_checked_out(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'two')
        git(self.runner, 'tag', 'v0.2.0')
        git(self.runner, 'checkout', '-q', 'v0.1.0')
        self.assertFail('runner', 'at v0.1.0, the newest local release tag is v0.2.0',
                        'pipeline update (INSTALL Update)')

    def test_several_tags_on_the_head_commit(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'two')
        for tag in ('v0.2', 'v1.0', 'v0.10'):  # describe names v0.10 here: only a commit comparison passes
            git(self.runner, 'tag', tag)
        self.assertPass('runner', f'v1.0, {NEWEST}')

    def test_only_release_tags_count(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'two')
        git(self.runner, 'tag', 'v0.3-rc1')
        git(self.runner, 'tag', 'nightly')
        git(self.runner, 'checkout', '-q', 'v0.1.0')
        self.assertPass('runner', f'v0.1.0, {NEWEST}')

    def test_ahead_of_the_newest_tag_passes(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'fix')
        short = git(self.runner, 'rev-parse', '--short', 'HEAD')
        self.assertPass('runner', f'at v0.1.0-1-g{short}, ahead of v0.1.0, {NEWEST}')

    def test_ahead_names_only_release_tags(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'one')
        git(self.runner, 'tag', 'nightly-1')
        git(self.runner, 'tag', 'v0.2-rc1')
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'two')
        short = git(self.runner, 'rev-parse', '--short', 'HEAD')
        self.assertPass('runner', f'at v0.1.0-2-g{short}, ahead of v0.1.0, {NEWEST}')

    def test_a_position_git_cannot_name_fails(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'fix')

        with mock.patch.object(core, 'release_position', side_effect=core.PipelineError('git describe failed')):
            self.assertFail('runner', 'git describe failed', 'clone it as INSTALL step 2 says')

    def test_a_branch_off_an_older_tag_fails(self):
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'fix on v0.1.0')
        fix = git(self.runner, 'rev-parse', 'HEAD')
        git(self.runner, 'checkout', '-q', 'v0.1.0')
        git(self.runner, 'commit', '-q', '--allow-empty', '-m', 'two')
        git(self.runner, 'tag', 'v0.2.0')
        git(self.runner, 'checkout', '-q', fix)
        short = git(self.runner, 'rev-parse', '--short', 'HEAD')
        self.assertFail('runner', f'at v0.1.0-1-g{short}, the newest local release tag is v0.2.0',
                        'pipeline update (INSTALL Update)')

    def test_no_tags(self):
        git(self.runner, 'tag', '-d', 'v0.1.0')
        self.assertPass('runner', 'no release tags (INSTALL step 2 checks out main then)')

    def test_not_a_checkout(self):
        shutil.rmtree(self.runner / '.git')
        self.assertFail('runner', f'{self.runner} is not a git checkout', 'clone it as INSTALL step 2 says')


class KitTest(DoctorCase):
    def test_every_entry_links_into_the_kit(self):
        _, lines = self.doctor()
        self.assertNotIn('__pycache__', '\n'.join(lines))

        for item in backend.KIT_ITEMS:
            for entry in (self.kit / item).iterdir():
                if entry.name != '__pycache__':
                    self.assertIn(f'PASS  kit {item}/{entry.name}: links to {entry}', lines)

    def test_missing(self):
        (self.home / '.claude/skills/wrap-up').unlink()
        self.assertFail('kit skills/wrap-up', 'not linked',
                        f'ln -s {self.kit}/skills/wrap-up {self.home}/.claude/skills/')

    def test_linked_elsewhere(self):
        link = self.home / '.claude/agents/web-researcher.md'
        link.unlink()
        link.symlink_to('/tmp/elsewhere/web-researcher.md')
        self.assertFail('kit agents/web-researcher.md', 'links to /tmp/elsewhere/web-researcher.md',
                        f'ln -sfn {self.kit}/agents/web-researcher.md {link}')

    def test_your_own_convention_link_passes(self):
        link = self.home / '.claude/agents/web-researcher.md'
        link.unlink()
        dotfiles = self.base / 'dotfiles/web-researcher.md'
        dotfiles.parent.mkdir()
        dotfiles.write_text('# mine\n')
        link.symlink_to(dotfiles)
        self.assertPass('kit agents/web-researcher.md', 'your own, stage VMs use it')

    def test_a_contract_link_elsewhere_fails(self):
        link = self.home / '.claude/skills/plan-harden'
        link.unlink()
        elsewhere = self.base / 'dotfiles/plan-harden'
        elsewhere.mkdir(parents=True)
        link.symlink_to(elsewhere)
        self.assertFail('kit skills/plan-harden', f'links to {elsewhere}', f'ln -sfn {self.kit}/skills/plan-harden {link}')

    def test_your_own_copy(self):
        link = self.home / '.claude/skills/review-branch'
        link.unlink()
        link.mkdir()
        self.assertFail('kit skills/review-branch', 'your own copy, not the kit\'s',
                        f'move {link} aside, then ln -s {self.kit}/skills/review-branch {self.home}/.claude/skills/')

    def test_your_own_deferred_sweep_copy_fails(self):
        link = self.home / '.claude/skills/deferred-sweep'
        link.unlink()
        link.mkdir()
        self.assertFail('kit skills/deferred-sweep', "your own copy, not the kit's",
                        f'move {link} aside, then ln -s {self.kit}/skills/deferred-sweep {self.home}/.claude/skills/')

    def test_your_own_pr_text_with_check_py_passes(self):
        link = self.home / '.claude/skills/pr-text'
        link.unlink()
        link.mkdir()
        (link / 'check.py').write_text('import sys\nsys.exit(0)\n')
        self.assertPass('kit skills/pr-text', 'your own, stage VMs use it')

    def test_your_own_pr_text_without_check_py_fails(self):
        link = self.home / '.claude/skills/pr-text'
        link.unlink()
        link.mkdir()
        (link / 'SKILL.md').write_text('# mine\n')
        self.assertFail('kit skills/pr-text', 'your own, without check.py: the respond gate runs it',
                        f"add check.py to {link} (the kit's: {self.kit}/skills/pr-text/check.py), "
                        f'or move {link} aside, then ln -s {self.kit}/skills/pr-text {self.home}/.claude/skills/')

    def test_your_own_linked_pr_text_without_check_py_fails(self):
        mine = self.home / 'dotfiles/pr-text'
        mine.mkdir(parents=True)
        (mine / 'SKILL.md').write_text('# mine\n')
        link = self.home / '.claude/skills/pr-text'
        link.unlink()
        link.symlink_to(mine)
        self.assertFail('kit skills/pr-text', 'your own, without check.py: the respond gate runs it',
                        f"add check.py to {link} (the kit's: {self.kit}/skills/pr-text/check.py), "
                        f'or ln -sfn {self.kit}/skills/pr-text {link}')


class KitLoopTest(DoctorCase):
    def test_a_symlink_loop(self):
        link = self.home / '.claude/skills/pr-text'
        link.unlink()
        link.symlink_to(link)
        self.assertFail('kit skills/pr-text', f'links to {link}', f'ln -sfn {self.kit}/skills/pr-text {link}')


class UnitsTest(DoctorCase):
    NO_FILE = {'stderr': 'Failed to get unit file state for x: No such file or directory'}
    NO_BUS = {'stderr': 'Failed to connect to bus: No medium found'}
    # An XDG_RUNTIME_DIR with no bus socket in it, e.g. after su; the second is newer systemd's wording.
    NO_SOCKET = ({'stderr': 'Failed to connect to bus: No such file or directory'},
                 {'stderr': 'Failed to connect to user scope bus via local transport: No such file or directory'})
    BUS_FIX = ('run doctor as yourself in a login session, not through sudo or su: systemctl --user cannot reach '
               'your user manager here')

    def test_sbx_service_enabled_and_active(self):
        self.assertPass('unit sbx.service', 'enabled, active')

    def test_sbx_service_disabled(self):
        self.enabled(**{'sbx.service': 'disabled'})
        self.assertFail('unit sbx.service', 'disabled, active', 'systemctl --user enable --now sbx.service')

    def test_sbx_service_enabled_but_inactive(self):
        self.change(active=False)
        self.assertFail('unit sbx.service', 'enabled, inactive', 'systemctl --user enable --now sbx.service')

    def test_sbx_service_not_found(self):
        for state in ('not-found', '', self.NO_FILE):
            self.enabled(**{'sbx.service': state})
            self.change(active=False)
            self.assertFail('unit sbx.service', 'not installed, inactive',
                            f'{self.runner}/pipeline init, then systemctl --user daemon-reload && '
                            'systemctl --user enable --now sbx.service (INSTALL step 3)')

    def test_no_user_manager_is_not_read_as_not_installed(self):
        for answer in (self.NO_BUS, *self.NO_SOCKET):
            with self.subTest(answer['stderr']):
                self.enabled(**{'sbx.service': answer, 'pipeline-tick.service': answer,
                                'pipeline-tick.timer': answer, 'pipeline-upkeep.service': answer,
                                'pipeline-upkeep.timer': answer})
                self.change(active=False)
                error = answer['stderr']
                self.assertFail('unit sbx.service', f'{error}, inactive', self.BUS_FIX)
                self.assertFail('unit pipeline-tick.service', error, self.BUS_FIX)
                self.assertFail('unit pipeline-tick.timer', error, self.BUS_FIX)
                self.assertFail('unit pipeline-upkeep.service', error, self.BUS_FIX)
                self.assertFail('unit pipeline-upkeep.timer', error, self.BUS_FIX)

    def test_no_systemctl_is_not_installed(self):
        missing = subprocess.CompletedProcess([], 1, '', "[Errno 2] No such file or directory: 'systemctl'")
        with mock.patch.object(sbx_host, 'systemctl', return_value=missing):
            self.assertEqual(core.unit_state('sbx.service'), ('', 'not installed'))

    def test_tick_service_states(self):
        for state in ('static', 'enabled', 'disabled', 'indirect', 'linked', 'alias'):
            self.enabled(**{'pipeline-tick.service': state})
            self.assertPass('unit pipeline-tick.service', state)

    def test_tick_service_masked(self):
        self.enabled(**{'pipeline-tick.service': 'masked'})
        self.assertFail('unit pipeline-tick.service', 'masked', 'systemctl --user unmask pipeline-tick.service')

    def test_tick_service_missing(self):
        for state in ('not-found', '', self.NO_FILE):
            self.enabled(**{'pipeline-tick.service': state})
            self.assertFail('unit pipeline-tick.service', 'not installed',
                            f'{self.runner}/pipeline init, then systemctl --user daemon-reload (INSTALL step 8)')

    def test_timer_enabled(self):
        self.assertPass('unit pipeline-tick.timer', 'enabled')

    def test_timer_disabled(self):
        self.enabled(**{'pipeline-tick.timer': 'disabled'})
        self.assertFail('unit pipeline-tick.timer', 'disabled', 'systemctl --user enable --now pipeline-tick.timer')

    def test_timer_not_found(self):
        self.enabled(**{'pipeline-tick.timer': 'not-found'})
        self.assertFail('unit pipeline-tick.timer', 'not installed',
                        f'{self.runner}/pipeline init, then systemctl --user daemon-reload && '
                        'systemctl --user enable --now pipeline-tick.timer (INSTALL step 8)')

    def test_upkeep_service_states(self):
        for state in ('static', 'enabled', 'disabled', 'indirect', 'linked', 'alias'):
            self.enabled(**{'pipeline-upkeep.service': state})
            self.assertPass('unit pipeline-upkeep.service', state)

    def test_upkeep_service_masked(self):
        self.enabled(**{'pipeline-upkeep.service': 'masked'})
        self.assertFail('unit pipeline-upkeep.service', 'masked', 'systemctl --user unmask pipeline-upkeep.service')

    def test_upkeep_service_missing(self):
        for state in ('not-found', '', self.NO_FILE):
            self.enabled(**{'pipeline-upkeep.service': state})
            self.assertFail('unit pipeline-upkeep.service', 'not installed',
                            f'{self.runner}/pipeline init, then systemctl --user daemon-reload (INSTALL step 8)')

    def test_upkeep_timer_enabled(self):
        self.assertPass('unit pipeline-upkeep.timer', 'enabled')

    def test_upkeep_timer_off_is_a_skip_that_names_the_enable_command(self):
        for state in ('disabled', 'linked', 'static'):
            with self.subTest(state):
                self.enabled(**{'pipeline-upkeep.timer': state})
                code, lines = self.doctor()
                self.assertEqual(code, 0, '\n'.join(lines))
                self.assertIn(f'SKIP  unit pipeline-upkeep.timer: {state}; nightly upkeep is off: systemctl --user '
                              'enable --now pipeline-upkeep.timer (INSTALL step 8.2)', lines)
                self.assertFalse(any(line.startswith('FAIL') for line in lines), '\n'.join(lines))
                self.assertEqual(lines[-1], f"{sum(line[:4] == 'PASS' for line in lines)} checks, 0 FAIL")

    def test_upkeep_timer_masked_names_unmask_first(self):
        self.enabled(**{'pipeline-upkeep.timer': 'masked'})
        line, after = self.check('unit pipeline-upkeep.timer')
        self.assertEqual(line, 'SKIP  unit pipeline-upkeep.timer: masked; nightly upkeep is off: systemctl --user '
                               'unmask pipeline-upkeep.timer, then systemctl --user enable --now pipeline-upkeep.timer '
                               '(INSTALL step 8.2)')
        self.assertFalse(after.strip().startswith('fix:'), after)

    def test_upkeep_timer_not_installed(self):
        for state in ('not-found', self.NO_FILE):
            self.enabled(**{'pipeline-upkeep.timer': state})
            self.assertFail('unit pipeline-upkeep.timer', 'not installed',
                            f'{self.runner}/pipeline init, then systemctl --user daemon-reload (INSTALL step 8)')

    def test_upkeep_timer_without_a_user_manager(self):
        self.enabled(**{'pipeline-upkeep.timer': self.NO_BUS})
        self.assertFail('unit pipeline-upkeep.timer', self.NO_BUS['stderr'], self.BUS_FIX)


class SpacedRunnerTest(DoctorCase):
    prefix = 'doctor runner-'

    def fix(self, label):
        _, after = self.check(label)
        self.assertTrue(after.startswith('      fix: '), after)

        return after.removeprefix('      fix: ')

    def assertInitFirst(self, label):
        command = self.fix(label).split(', then ', 1)[0]
        pipeline = str(self.runner / 'pipeline')
        self.assertEqual(shlex.split(command), [pipeline, 'init'])
        self.assertEqual(command, f'{shlex.quote(pipeline)} init')

    def test_the_unit_fixes_quote_the_runner_path(self):
        self.enabled(**{'sbx.service': 'not-found', 'pipeline-tick.service': 'not-found',
                        'pipeline-tick.timer': 'not-found', 'pipeline-upkeep.service': 'not-found',
                        'pipeline-upkeep.timer': 'not-found'})

        for label in ('unit sbx.service', 'unit pipeline-tick.service', 'unit pipeline-tick.timer',
                      'unit pipeline-upkeep.service', 'unit pipeline-upkeep.timer'):
            with self.subTest(label):
                self.assertInitFirst(label)

    def test_the_config_fix_quotes_the_runner_path(self):
        self.pipeline_config.unlink()
        self.assertInitFirst('config')

    def assertCommand(self, label, argv):
        command = self.fix(label).split(', then ', 1)[-1]
        self.assertEqual(shlex.split(command), argv)
        self.assertIn(shlex.quote(argv[2]), command)

    def test_the_not_linked_fix_quotes_the_kit_path(self):
        linked = self.home / '.claude/skills'
        (linked / 'wrap-up').unlink()
        self.assertCommand('kit skills/wrap-up', ['ln', '-s', str(self.kit / 'skills/wrap-up'), f'{linked}/'])

    def test_the_linked_elsewhere_fix_quotes_the_kit_path(self):
        link = self.home / '.claude/agents/web-researcher.md'
        link.unlink()
        link.symlink_to('/tmp/elsewhere/web-researcher.md')
        self.assertCommand('kit agents/web-researcher.md',
                           ['ln', '-sfn', str(self.kit / 'agents/web-researcher.md'), str(link)])

    def test_the_own_copy_fix_quotes_the_kit_path(self):
        link = self.home / '.claude/skills/review-branch'
        link.unlink()
        link.mkdir()
        self.assertCommand('kit skills/review-branch',
                           ['ln', '-s', str(self.kit / 'skills/review-branch'), f'{link.parent}/'])


class LingerTest(DoctorCase):
    FIX = 'loginctl enable-linger "$USER" (INSTALL step 3)'

    def test_on(self):
        self.assertPass('linger', 'on')

    def test_off(self):
        self.change(linger='no')
        self.assertFail('linger', 'off', self.FIX)

    def test_no_value(self):
        self.change(linger='')
        self.assertFail('linger', 'loginctl gave no Linger value', self.FIX)

    def test_loginctl_fails(self):
        self.change(linger=None)
        self.assertFail('linger', 'Failed to get user: User is not logged in or lingering', self.FIX)


class AppKeyTest(DoctorCase):
    def test_mode_600(self):
        self.assertPass('app key', f'{self.key}, mode 0o600')

    def test_mode_400(self):
        self.key.chmod(0o400)
        self.assertPass('app key', f'{self.key}, mode 0o400')

    def test_readable_by_others(self):
        self.key.chmod(0o644)
        self.assertFail('app key', f'the GitHub App key {self.key} is mode 0o644: chmod 600 it', f'chmod 600 {self.key}')

    def test_missing(self):
        self.key.unlink()
        line, after = self.check('app key')
        self.assertTrue(line.startswith(f'FAIL  app key: the GitHub App key {self.key} is missing'), line)
        self.assertEqual(after, f'      fix: generate a private key in the App settings and save it as {self.key} '
                                '(INSTALL step 4)')

    def test_the_configured_key_is_checked(self):
        other = self.base / 'keys/other.pem'
        other.parent.mkdir()
        other.write_text('key')
        other.chmod(0o644)
        self.config({}, key=other)
        self.assertFail('app key', f'the GitHub App key {other} is mode 0o644: chmod 600 it', f'chmod 600 {other}')

    def test_without_a_config_app_pem_is_checked(self):
        self.pipeline_config.unlink()
        self.key.chmod(0o640)
        self.assertFail('app key', f'the GitHub App key {self.key} is mode 0o640: chmod 600 it', f'chmod 600 {self.key}')


class ConfigTest(DoctorCase):
    def test_loads(self):
        self.assertPass('config', str(self.pipeline_config))

    def test_missing(self):
        self.pipeline_config.unlink()
        self.assertFail('config', f'no {self.pipeline_config}: it names the GitHub App and the repos the pipeline '
                                  'serves',
                        f'{self.runner}/pipeline init, then edit {self.pipeline_config} (INSTALL step 5)')

    def test_not_json(self):
        self.pipeline_config.write_text('{')
        line, after = self.check('config')
        self.assertTrue(line.startswith(f'FAIL  config: {self.pipeline_config}: not JSON'), line)
        self.assertEqual(after, f'      fix: edit {self.pipeline_config} (INSTALL step 5)')

    def test_a_missing_key(self):
        self.pipeline_config.write_text(json.dumps({'app': {'id': 1}, 'repos': {}}))
        self.assertFail('config', f'{self.pipeline_config} lacks app.slug, app.privateKey, app.reviewer, repos',
                        f'edit {self.pipeline_config} (INSTALL step 5)')


    def test_not_an_object(self):
        self.pipeline_config.write_text('[]')
        self.assertFail('config', f'{self.pipeline_config}: not a JSON object',
                        f'edit {self.pipeline_config} (INSTALL step 5)')


    def test_example_placeholders(self):
        self.pipeline_config.write_text(EXAMPLE.read_text())
        self.assertFail('config', f"{self.pipeline_config}: still has the example's app.id, app.slug, app.reviewer, "
                                  'repos your-github-login/your-repo',
                        f'edit {self.pipeline_config} (INSTALL step 5)')

    def test_one_placeholder_left(self):
        example = json.loads(EXAMPLE.read_text())
        self.config({'app': dict(example['app'], id=1, slug='acme-pipeline', privateKey=str(self.key))})
        self.assertFail('config', f"{self.pipeline_config}: still has the example's app.reviewer",
                        f'edit {self.pipeline_config} (INSTALL step 5)')

    def test_a_malformed_example_skips_the_placeholder_check(self):
        (self.runner / 'examples/config.example.json').write_text(json.dumps({'app': 1, 'repos': 2}))
        self.pipeline_config.write_text(EXAMPLE.read_text())
        self.assertPass('config', str(self.pipeline_config))

    def test_an_unreadable_example_skips_the_placeholder_check(self):
        (self.runner / 'examples/config.example.json').unlink()
        self.pipeline_config.write_text(EXAMPLE.read_text())
        self.assertPass('config', str(self.pipeline_config))


class ReserveTest(DoctorCase):
    def host(self, value):
        self.host_config.parent.mkdir(parents=True, exist_ok=True)
        self.host_config.write_text(value if isinstance(value, str) else json.dumps(value))

    def test_defaults(self):
        self.assertPass('sbx-host reserve', 'pl 8704 MiB ≥ 8192 MiB (vm.memoryGb 8 × 1024)')

    def test_a_tuned_box(self):
        self.host({'reserve': {'pl': 8512}})
        self.assertPass('sbx-host reserve', 'pl 8512 MiB ≥ 8192 MiB (vm.memoryGb 8 × 1024)')

    def test_a_bigger_vm(self):
        self.config({'vm': {'memoryGb': 10}})
        self.assertFail('sbx-host reserve', 'pl 8704 MiB < 10240 MiB (vm.memoryGb 10 × 1024)',
                        f'set "reserve": {{"pl": 10752}} in {self.host_config} (at least 10240)')

    def test_not_a_number(self):
        for value in ('8704', True, None):
            self.host({'reserve': {'pl': value}})
            self.assertFail('sbx-host reserve', f'pl is {value!r}, not a number of MiB',
                            f'set "reserve": {{"pl": 8704}} in {self.host_config} (at least 8192)')

    def test_unreadable(self):
        self.host('{')
        line, after = self.check('sbx-host reserve')
        self.assertTrue(line.startswith(f'FAIL  sbx-host reserve: {self.host_config}: unreadable'), line)
        self.assertEqual(after, f'      fix: edit {self.host_config}')

    def test_not_an_object(self):
        for value, detail in (([], 'not a JSON object'), ({'reserve': 'x'}, "reserve is an object, not 'x'"),
                              ({'reserve': [8192]}, 'reserve is an object, not [8192]')):
            self.host(value)
            self.assertFail('sbx-host reserve', f'{self.host_config}: {detail}', f'edit {self.host_config}')

    def test_skipped_without_a_pipeline_config(self):
        self.pipeline_config.write_text('{')
        line, after = self.check('sbx-host reserve')
        self.assertEqual(line, 'SKIP  sbx-host reserve: needs config.json to load')


if __name__ == '__main__':
    unittest.main()
