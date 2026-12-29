"""`pipeline login`: it confirms the Claude login in a VM (or signs in there with /login), stores the end date, copies
the placeholder credentials file into the other VMs a refusal cleared, and requeues the steps paused on the login.

Run: python3 -m unittest discover tests
"""
import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_core import BLOCKED, FEATURE, PLAN, REPO, SANDBOX, write  # noqa: E402
from test_login_end import DAY, EMAIL, LoginCase, iso  # noqa: E402

import core  # noqa: E402

OTHER = 'gadget'  # sorts before FEATURE, so its paused step's VM is the one signed in through
OTHER_SANDBOX = 'pl-shop-gadget-01'
REQUEUED = 'Claude login works again: tick resumes it'
PLACEHOLDERS = json.dumps({'claudeAiOauth': {'accessToken': 'sk-ant-oat01-proxy-managed',
                                             'refreshToken': 'sk-ant-ort01-proxy-managed',
                                             'expiresAt': 1798000000000, 'scopes': ['user:inference']}})


class LoginCommandCase(LoginCase):
    def setUp(self):
        super().setUp()
        write(self.fixture.plans / OTHER / '01-gadget/brief.md', '# 01 Gadget (brief)\n')
        self.addCleanup(lambda: subprocess.run([str(self.fixture.bin / 'sbx'), 'rm', '--force', OTHER_SANDBOX],
                                               env=dict(os.environ, FAKE_SBX_ROOT=str(self.fixture.sbx)),
                                               capture_output=True))
        self.terminal(False)

    def terminal(self, present):
        patch = mock.patch.object(core, 'has_terminal', lambda: present)
        patch.start()
        self.addCleanup(patch.stop)

    def pause_on_login(self, *features):
        self.script({f'{feature}-01-plan': [{'login': 'Failed to authenticate.'}] for feature in features})

        for feature in features:
            self.main(feature)
            state = core.load_state(REPO, feature, '01')
            self.assertEqual((state['status'], state['reason'].splitlines()[0]), ('paused', 'Claude login ended'),
                             state['reason'])

        self.kicks.clear()

    def probes(self, *answers):
        write(self.fixture.base / 'claude-probe.json', json.dumps(list(answers)))

    def probe_calls(self):
        path = self.fixture.base / 'claude-probes.jsonl'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def sessions(self):
        path = self.fixture.base / 'claude-sessions.jsonl'

        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def credentials(self, name):
        return self.fixture.sbx / name / 'home/.claude/.credentials.json'

    def other_state(self):
        return core.load_state(REPO, OTHER, '01')

    def state_bytes(self, feature):
        return core.state_file(REPO, feature, '01').read_bytes()

    def stops(self):
        return [call for call in self.sbx_calls() if call[0] == 'stop']


class WorkingLoginTest(LoginCommandCase):
    def test_a_working_login_requeues_the_step_and_opens_no_session(self):
        self.pause_on_login(FEATURE)
        self.assertEqual(self.sandbox_status(), 'stopped')
        ends = int(time.time()) + 20 * DAY
        self.store(ends=ends, at=ends - 9 * DAY, estimate=False)
        before = self.login_path().read_bytes()
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertEqual(self.sessions(), [])
        self.assertFalse((self.fixture.base / 'claude-sessions.jsonl').exists())
        state = self.state()
        self.assertEqual((state['stage'], state['status'], state['reason']), ('plan', 'ready', REQUEUED))
        self.assertEqual(self.kicks, [1])
        self.assertEqual(self.sandbox_status(), 'stopped', 'a VM found stopped is stopped again')
        self.assertEqual(self.login_path().read_bytes(), before, 'no date read: the stored date stays')
        self.assertEqual([probe['vm'] for probe in self.probe_calls()], [SANDBOX])
        self.assertIn('--max-turns', self.probe_calls()[0]['argv'])
        self.assertIn(f'claude login: works in {SANDBOX}\n', self.output)
        self.assertIn(f'requeued shop/{FEATURE} 01-thing\n', self.output)
        self.assertTrue(self.output.rstrip().splitlines()[-1].startswith('claude login: ends '), self.output)
        self.assertEqual(self.claims(), [], 'the memory claim is released')

    def test_the_resumed_stage_continues_the_paused_session(self):
        self.pause_on_login(FEATURE)
        self.assertEqual(self.main('login'), 0, self.errors)
        self.happy_path(**{'thing-01-plan': [{'login': 'Failed to authenticate.'}, PLAN]})
        self.main(FEATURE, '--until', 'plan')
        first, second = self.claude_calls('thing-01-plan')
        self.assertTrue(second['resume'])
        self.assertEqual(second['session'], first['session'])
        self.assertEqual(self.state()['stage'], 'implement')


class OtherPausesTest(LoginCommandCase):
    def test_another_pause_is_untouched_and_a_held_feature_stays_held(self):
        self.script({f'{OTHER}-01-plan': [dict(BLOCKED, result=dict(BLOCKED['result'],
                                                                  summary='Claude login ended, the summary says'))]})
        self.main(OTHER)
        self.assertEqual(self.other_state()['status'], 'paused')
        self.assertIn('Claude login ended', self.other_state()['reason'])
        self.pause_on_login(FEATURE)
        self.assertEqual(self.main('pause', FEATURE), 0, self.errors)
        other_before = self.state_bytes(OTHER)
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertEqual(self.state_bytes(OTHER), other_before)
        self.assertEqual(self.state()['status'], 'ready')
        self.assertTrue(core.feature_control(REPO, FEATURE)['hold'])
        self.assertIn(f'requeued shop/{FEATURE} 01-thing; held (pipeline start {FEATURE})\n', self.output)
        self.spawned.clear()
        self.assertEqual(self.main('tick'), 0, self.errors)
        self.assertNotIn((REPO, FEATURE), self.spawned)

    def test_with_no_login_pause_nothing_is_requeued(self):
        self.pause_on_login(FEATURE)
        state = self.state()
        core.mark(state, 'ready', 'waiting')
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertNotIn('requeued', self.output)
        self.assertEqual(self.kicks, [])
        self.assertEqual(self.state()['reason'], 'waiting')


class CopyTest(LoginCommandCase):
    def setUp(self):
        super().setUp()
        self.pause_on_login(OTHER, FEATURE)

    def test_the_source_file_lands_in_the_other_paused_vm(self):
        write(self.credentials(OTHER_SANDBOX), PLACEHOLDERS)
        self.assertFalse(self.credentials(SANDBOX).exists())
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertIn(f'claude login: works in {OTHER_SANDBOX}\n', self.output)
        self.assertEqual(self.credentials(SANDBOX).read_text(), PLACEHOLDERS)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('ready', 'ready'))
        self.assertEqual((self.sandbox_status(), self.sandbox_status(OTHER_SANDBOX)), ('stopped', 'stopped'))
        self.assertNotIn('proxy-managed', self.output + self.errors)

    def test_a_failed_copy_leaves_that_step_paused_and_the_source_step_requeued(self):
        write(self.credentials(OTHER_SANDBOX), PLACEHOLDERS)

        with mock.patch.dict(os.environ, FAKE_SBX_CP_FAIL='pipeline-in-'):
            self.assertEqual(self.main('login'), 1, self.errors)

        self.assertIn(f'Could not copy the credentials file into {SANDBOX}: ', self.errors)
        self.assertIn(f'Its step stays paused: run pipeline login {OTHER_SANDBOX}.', self.errors)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('paused', 'ready'))
        self.assertEqual(self.kicks, [1])

    def test_the_named_rerun_after_a_failed_copy_copies_again_with_no_login(self):
        write(self.credentials(OTHER_SANDBOX), PLACEHOLDERS)

        with mock.patch.dict(os.environ, FAKE_SBX_CP_FAIL='pipeline-in-'):
            self.assertEqual(self.main('login'), 1, self.errors)

        self.terminal(True)
        self.assertEqual(self.main('login', OTHER_SANDBOX), 0, self.errors)
        self.assertEqual(self.sessions(), [])
        self.assertEqual(self.credentials(SANDBOX).read_text(), PLACEHOLDERS)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('ready', 'ready'))

    def test_a_source_that_cannot_be_read_requeues_nothing(self):
        write(self.credentials(OTHER_SANDBOX), PLACEHOLDERS)

        with mock.patch.dict(os.environ, FAKE_SBX_CP_FAIL='.credentials.json'):
            self.assertEqual(self.main('login'), 1, self.errors)

        self.assertIn(f'Could not read the credentials file in {OTHER_SANDBOX}: ', self.errors)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('paused', 'paused'))
        self.assertEqual(self.kicks, [])

    def test_a_source_file_that_is_not_the_placeholder_file_is_never_copied(self):
        target = 'the target file as it was'
        files = {'not json': 'not json at all', 'no placeholder': json.dumps({'claudeAiOauth': {}}),
                 'a real token': json.dumps({'claudeAiOauth': {'accessToken': 'sk-ant-oat01-proxy-managed',
                                                               'refreshToken': 'sk-ant-oat01-RealLookingToken'}})}

        for label, text in files.items():
            with self.subTest(label):
                write(self.credentials(OTHER_SANDBOX), text)
                write(self.credentials(SANDBOX), target)
                self.assertEqual(self.main('login'), 1, self.errors)
                self.assertIn(f"The credentials file in {OTHER_SANDBOX} is not sbx's placeholder file: nothing "
                              'copied, nothing requeued.', self.errors)
                self.assertEqual(self.credentials(SANDBOX).read_text(), target)
                self.assertEqual((self.state()['status'], self.other_state()['status']), ('paused', 'paused'))
                self.assertNotIn('RealLookingToken', self.output + self.errors)

        for path in (self.fixture.base / 'logs').rglob('*'):
            if path.is_file():
                self.assertNotIn(b'RealLookingToken', path.read_bytes(), path)

    def test_placeholder_only_reads_the_text_not_the_key_names(self):
        self.assertTrue(core.placeholder_only(PLACEHOLDERS))
        self.assertTrue(core.placeholder_only(json.dumps({'renamed': {'token': 'sk-ant-oat01-proxy-managed'}})))
        self.assertFalse(core.placeholder_only(json.dumps(['sk-ant-oat01-proxy-managed'])))
        self.assertFalse(core.placeholder_only(''))
        self.assertFalse(core.placeholder_only(json.dumps({'a': 'sk-ant-oat01-proxy-managed',
                                                           'b': 'sk-ant-api03-abcdef'})))


class ThrowawayTest(LoginCommandCase):
    def throwaway_calls(self):
        calls = self.sbx_calls()
        created = [call for call in calls if call[0] == 'create']
        removed = [call for call in calls if call[0] == 'rm']

        return created, removed

    def assertRemoved(self):
        created, removed = self.throwaway_calls()
        self.assertEqual(len(created), 1, created)
        name = created[0][created[0].index('--name') + 1]
        self.assertRegex(name, r'^pl-login-\d+$')
        self.assertEqual(created[0][-1], 'claude', 'mountless: no source path')
        self.assertEqual(removed, [['rm', '--force', name]])
        self.assertEqual(json.loads((self.fixture.sbx / 'meta.json').read_text()), {})
        self.assertEqual(self.claims(), [])

        return name

    def test_with_no_vm_it_signs_in_through_a_throwaway_it_removes(self):
        self.assertEqual(self.main('login'), 0, self.errors)
        name = self.assertRemoved()
        self.assertIn(f'claude login: works in {name}\n', self.output)

    def test_a_refusal_with_no_terminal_still_removes_it(self):
        self.probes('login')
        self.assertEqual(self.main('login'), 1)
        name = self.assertRemoved()
        self.assertIn(f'The Claude login does not work in {name}, and /login needs a terminal. Run pipeline login in '
                      'a terminal.', self.errors)
        self.assertNotIn('sbx exec -it', self.errors)

    def test_an_interrupt_still_removes_it_and_gc_skips_while_it_is_in_use(self):
        self.probes('login')
        self.terminal(True)
        seen = []

        def interrupted(name, command):
            with mock.patch.object(core, 'command_gc', lambda: seen.append('gc ran') or 0):
                seen.append(core.upkeep_gc())

            raise KeyboardInterrupt

        with mock.patch.object(core.backend, 'exec_terminal', interrupted):
            self.assertEqual(self.main('login'), 130)

        self.assertEqual(seen, ['skipped'])
        self.assertRemoved()
        self.assertIn('interrupted: nothing requeued after this point', self.errors)

    def test_a_missing_template_is_named_and_never_built(self):
        self.templates('docker.io/library/pipeline-sandbox:claude-0.0.1-node-1')
        self.assertEqual(self.main('login'), 1)
        self.assertIn('no pl-* VM to sign in through, and template claude-2.1.285-node-24.21.0 is not built: '
                      'pipeline template build', self.errors)
        self.assertEqual(self.builds(), [])
        self.assertEqual([call for call in self.sbx_calls() if call[0] == 'create'], [])


class DateTest(LoginCommandCase):
    def sign_in(self, expires):
        self.pause_on_login(FEATURE)
        self.probes('login', 'ok')
        self.terminal(True)
        self.auth(expires)
        before = time.time()
        self.assertEqual(self.main('login'), 0, self.errors)

        return before, time.time()

    def test_a_login_with_no_date_stores_an_estimate(self):
        before, after = self.sign_in(None)
        record = self.stored()
        self.assertTrue(record['estimate'])
        self.assertGreaterEqual(record['ends'], int(before) + 27 * DAY)
        self.assertLessEqual(record['ends'], after + 27 * DAY)
        self.assertEqual(self.sessions(), [{'vm': SANDBOX, 'terminal': True}])
        self.assertIn(['exec', '-it', SANDBOX, '--', 'claude'], self.sbx_calls())
        self.assertIn(f'The Claude login does not work. A Claude session opens in {SANDBOX}: type /login, sign in in '
                      'the browser, then /exit.', self.output)
        self.assertIn('claude login: ends about ', self.output)
        self.assertEqual(self.state()['status'], 'ready')

    def test_a_login_with_a_date_stores_that_date_and_nothing_of_the_account(self):
        ends = int(time.time()) + 29 * DAY
        self.sign_in(iso(ends))
        record = self.stored()
        self.assertEqual((record['ends'], record['estimate']), (ends, False))
        self.assertNotIn(EMAIL, self.output + self.errors)

        for path in (self.fixture.base / 'logs').rglob('*'):
            if path.is_file():
                self.assertNotIn(EMAIL.encode(), path.read_bytes(), path)

    def test_a_working_login_never_stores_an_estimate(self):
        self.pause_on_login(FEATURE)
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertFalse(self.login_path().exists())


class RefusedTest(LoginCommandCase):
    def test_the_guard_refuses_before_any_sbx_call(self):
        with mock.patch.object(core.sbx_host, 'active', lambda: False):
            self.assertEqual(self.main('login'), 1)

        self.assertIn('is not active (systemctl --user start', self.errors)
        self.assertFalse((self.fixture.sbx / 'calls.jsonl').exists())

    def test_the_kill_switch_refuses_before_any_sbx_call(self):
        write(self.fixture.base / 'logs/STOP', '')
        self.assertEqual(self.main('login'), 1)
        self.assertIn('kill switch on: `pipeline stop --clear` first', self.errors)
        self.assertFalse((self.fixture.sbx / 'calls.jsonl').exists())

    def test_a_second_refusal_names_another_vm_and_requeues_nothing(self):
        self.pause_on_login(OTHER, FEATURE)
        self.probes('login', 'login')
        self.terminal(True)
        self.assertEqual(self.main('login'), 1)
        self.assertIn(f'The login still does not work in {OTHER_SANDBOX}. Signing in inside a sandbox is sometimes '
                      f'flaky: run pipeline login {SANDBOX} to sign in through another VM.', self.errors)
        self.assertEqual(len(self.sessions()), 1)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('paused', 'paused'))
        self.assertEqual(self.kicks, [])

    def test_with_no_terminal_it_names_the_hand_steps(self):
        self.pause_on_login(FEATURE)
        self.probes('login')
        self.assertEqual(self.main('login'), 1)
        self.assertEqual(len(self.probe_calls()), 1)
        self.assertEqual(self.sessions(), [])
        self.assertIn(f'The Claude login does not work in {SANDBOX}, and /login needs a terminal. Run pipeline login '
                      f'in a terminal, or by hand: sbx exec -it {SANDBOX} -- claude, then /login, then /exit, then '
                      f'pipeline login {SANDBOX}.', self.errors)
        self.assertEqual(self.state()['status'], 'paused')

    def test_another_probe_failure_opens_no_session(self):
        self.pause_on_login(FEATURE)
        self.probes('error')
        self.terminal(True)
        self.assertEqual(self.main('login'), 1)
        self.assertIn(f'The Claude probe in {SANDBOX} failed: API Error: 529 Overloaded', self.errors)
        self.assertIn('Nothing changed.', self.errors)
        self.assertEqual(self.sessions(), [])
        self.assertEqual(self.state()['status'], 'paused')


class LocksTest(LoginCommandCase):
    def hold(self, lock):
        path = self.fixture.base / 'logs' / f'{lock}.lock'
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(['flock', str(path), 'sleep', '60'], start_new_session=True)
        self.addCleanup(lambda: holder.poll() is None and (os.killpg(holder.pid, signal.SIGKILL), holder.wait()))
        deadline = time.monotonic() + 10

        while subprocess.run(['flock', '-n', str(path), 'true']).returncode == 0:
            self.assertLess(time.monotonic(), deadline, 'the holder never took the lock')
            time.sleep(0.05)

        return holder

    def test_a_feature_whose_run_holds_its_lock_is_skipped_and_named(self):
        self.pause_on_login(FEATURE)
        self.hold(core.run_lock(REPO, FEATURE))
        self.assertEqual(self.main('login'), 1)
        self.assertIn(f'holds {core.run_lock(REPO, FEATURE)}', self.errors)
        self.assertNotIn(SANDBOX, [probe['vm'] for probe in self.probe_calls()], 'its VM is never signed in through')
        self.assertEqual(self.state()['status'], 'paused')
        self.assertIn('claude login: works in pl-login-', self.output)

    def test_a_held_feature_that_cannot_be_read_keeps_its_vms_out(self):
        self.pause_on_login(FEATURE)
        write(self.fixture.plans / FEATURE / '01-dup/brief.md', '# 01 Dup (brief)\n')
        self.hold(core.run_lock(REPO, FEATURE))
        stops = len(self.stops())
        self.main('login')
        self.assertIn('step numbers used twice', self.errors)
        self.assertNotIn(SANDBOX, [probe['vm'] for probe in self.probe_calls()], 'its VM is never signed in through')
        self.assertEqual(len(self.stops()), stops)

    def test_a_step_whose_run_ends_during_the_sign_in_is_never_requeued_without_the_file(self):
        self.pause_on_login(OTHER, FEATURE)
        holder = self.hold(core.run_lock(REPO, FEATURE))
        sign_in = core.sign_in

        def release_then_sign_in(*args, **kwargs):
            os.killpg(holder.pid, signal.SIGKILL)
            holder.wait()

            return sign_in(*args, **kwargs)

        with mock.patch.object(core, 'sign_in', release_then_sign_in):
            self.assertEqual(self.main('login'), 1, self.errors)

        self.assertIn(f'Its step stays paused: run pipeline login {OTHER_SANDBOX}.', self.errors)
        self.assertFalse(self.credentials(SANDBOX).exists())
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('paused', 'ready'))

    def test_a_vm_found_running_is_never_stopped(self):
        self.pause_on_login(FEATURE)
        subprocess.run(['sbx', 'exec', SANDBOX, '--', 'true'], check=True, capture_output=True)
        self.assertEqual(self.sandbox_status(), 'running')
        stops = len(self.stops())
        self.assertEqual(self.main('login'), 0, self.errors)
        self.assertEqual(len(self.stops()), stops)
        self.assertEqual(self.sandbox_status(), 'running')

    def test_a_named_vm_must_be_listed(self):
        self.assertEqual(self.main('login', 'pl-nope'), 2)
        self.assertIn('no VM pl-nope (sbx ls lists them)', self.errors)
        self.assertEqual(self.main('login', 'Not-A-Name'), 2)
        self.assertEqual(self.main('login', 'a', 'b'), 2)
        self.assertIn('usage: pipeline login [<vm>]', self.errors)

    def test_a_named_vm_is_the_one_signed_in_through(self):
        self.pause_on_login(OTHER, FEATURE)
        write(self.credentials(SANDBOX), PLACEHOLDERS)
        self.assertEqual(self.main('login', SANDBOX), 0, self.errors)
        self.assertEqual([probe['vm'] for probe in self.probe_calls()], [SANDBOX])
        self.assertEqual(self.credentials(OTHER_SANDBOX).read_text(), PLACEHOLDERS)
        self.assertEqual((self.state()['status'], self.other_state()['status']), ('ready', 'ready'))


if __name__ == '__main__':
    unittest.main()
