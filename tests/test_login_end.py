"""The Claude login's end date: read at each stage start in the step's VM, stored forward-only, shown by `status -v`
and doctor, and warned about once by tick when 5 days or fewer remain.

Run: python3 -m unittest discover tests
"""
import datetime
import contextlib
import errno
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_core import FEATURE, REPO, SANDBOX, RunnerCase, write  # noqa: E402

import core  # noqa: E402

DAY = 86400
EMAIL = 'someone.private@example.com'


def local_noon(year, month, day, hour=12):
    return time.mktime((year, month, day, hour, 0, 0, 0, 0, -1))


def noon_in(days):
    """Local noon `days` calendar days from today, so a DST change in between never shifts the day count."""
    day = datetime.date.today() + datetime.timedelta(days=days)

    return local_noon(day.year, day.month, day.day)


NOW = local_noon(2026, 12, 28)


def iso(epoch):
    return time.strftime('%Y-%m-%dT%H:%M:%S.132Z', time.gmtime(epoch))


class LoginCase(RunnerCase):
    def auth(self, expires, exit_code=0, stdout=None):
        """What the fake `claude auth status` prints in the VM."""
        if stdout is None:
            stdout = json.dumps({'loggedIn': expires is not None, 'authMethod': 'claude.ai', 'email': EMAIL,
                                 'orgName': 'Private Org', 'loginExpiresAt': expires})
        write(self.fixture.base / 'claude-auth.json', json.dumps({'stdout': stdout, 'exit': exit_code}))

    def login_path(self):
        return self.fixture.base / 'logs/claude-login.json'

    def stored(self):
        return json.loads(self.login_path().read_text())

    def store(self, **record):
        write(self.login_path(), json.dumps(record))

    @contextlib.contextmanager
    def held_lock(self):
        """Another process holds the login lock until the block ends."""
        lock = self.fixture.base / 'logs/claude-login.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(['flock', str(lock), 'sleep', '60'], start_new_session=True)
        self.addCleanup(lambda: holder.poll() is None and os.killpg(holder.pid, signal.SIGKILL))
        deadline = time.monotonic() + 10

        while subprocess.run(['flock', '-n', str(lock), 'true']).returncode == 0:
            self.assertLess(time.monotonic(), deadline, 'the holder never took the lock')
            time.sleep(0.05)

        try:
            yield
        finally:
            os.killpg(holder.pid, signal.SIGKILL)
            holder.wait()


class StageStartReadTest(LoginCase):
    def test_a_stage_start_stores_the_end_date_and_nothing_of_the_account(self):
        ends = int(time.time()) + 29 * DAY
        self.auth(iso(ends))
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0, self.output)
        record = self.stored()
        self.assertEqual((record['ends'], record['estimate']), (ends, False))
        self.assertLessEqual(abs(record['at'] - time.time()), 600)
        calls = self.sbx_calls()
        read = ['exec', SANDBOX, '--', 'claude', 'auth', 'status', '--json']
        self.assertIn(read, calls)
        self.assertLess(calls.index(['exec', SANDBOX, '--', 'date', '+%s']), calls.index(read),
                        "the read comes after the stage's clock stamp")

        for path in (self.fixture.base / 'logs').rglob('*'):
            if path.is_file():
                self.assertNotIn(EMAIL.encode(), path.read_bytes(), path)
        self.assertNotIn(EMAIL, self.output + self.errors)
        self.assertNotIn('Private Org', self.login_path().read_text())

    def test_a_read_with_no_date_leaves_the_stored_date_as_it_is(self):
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0, self.output)
        self.assertFalse(self.login_path().exists(), 'the default answer has a null date')
        ends = int(time.time()) + 20 * DAY
        self.store(ends=ends, at=ends - 9 * DAY, estimate=False, warned_ends=ends)
        before = self.login_path().read_bytes()
        answers = {'logged out': dict(expires=None, exit_code=1),
                   'null with exit 0': dict(expires=None),
                   'not json': dict(expires=None, stdout='not json'),
                   'no key': dict(expires=None, stdout=json.dumps({'loggedIn': True, 'email': EMAIL})),
                   'not a string': dict(expires=None, stdout=json.dumps({'loginExpiresAt': {'at': 5}}))}

        for label, answer in answers.items():
            self.auth(**answer)
            core.read_login_end({'name': SANDBOX})
            self.assertEqual(self.login_path().read_bytes(), before, label)


class ResumeReadTest(LoginCase):
    def test_a_resumed_stage_reads_the_date_again_and_a_done_one_does_not(self):
        self.happy_path()
        self.assertEqual(self.main(FEATURE, '--until', 'plan'), 0, self.output)
        ends = int(time.time()) + 29 * DAY
        self.auth(iso(ends))
        state = {'results': {}, 'started': {'plan': 1000}}
        context = {'name': SANDBOX}
        read = ['exec', SANDBOX, '--', 'claude', 'auth', 'status', '--json']

        with mock.patch.object(core, 'run_stage') as run_stage, mock.patch.object(core, 'save_state'):
            core.ensure_stage(state, 'plan', context, 'prompt')
            self.assertEqual(self.stored()['ends'], ends)
            self.auth(iso(ends + 30 * DAY))
            core.ensure_stage(state, 'plan', context, 'prompt')
            self.assertEqual(self.stored()['ends'], ends + 30 * DAY)
            state['results']['plan'] = {'status': 'done'}
            core.ensure_stage(state, 'plan', context, 'prompt')

        self.assertEqual(state['started'], {'plan': 1000}, 'a resume keeps the first start')
        self.assertEqual(run_stage.call_count, 2)
        self.assertEqual(self.sbx_calls().count(read), 3, 'the first run read once, the two resumes once each')


class ForwardOnlyTest(LoginCase):
    def test_an_earlier_read_changes_nothing_and_a_later_one_keeps_the_warning_mark(self):
        ends = int(time.time()) + 20 * DAY
        self.store(ends=ends, at=100, estimate=False, warned_ends=ends)
        before = self.login_path().read_bytes()
        core.record_login_end(ends - DAY)
        core.record_login_end(ends)
        self.assertEqual(self.login_path().read_bytes(), before)
        core.record_login_end(ends + 3 * DAY)
        record = self.stored()
        self.assertEqual((record['ends'], record['warned_ends'], record['estimate']), (ends + 3 * DAY, ends, False))
        self.assertGreater(record['at'], 100)

    def test_a_writer_waits_for_the_lock(self):
        with self.held_lock():
            writer = threading.Thread(target=core.record_login_end, args=(int(time.time()) + 20 * DAY,))
            writer.start()
            time.sleep(0.4)
            self.assertFalse(self.login_path().exists(), 'written while another process held the lock')

        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertTrue(self.login_path().exists())


class LoginTextTest(unittest.TestCase):
    def text(self, earliest, estimate=False):
        ends = earliest + (0 if estimate else 3 * DAY)

        return core.login_end_text({'ends': ends, 'at': NOW, 'estimate': estimate}, NOW)

    def test_each_form_counts_calendar_days_to_the_earliest_date(self):
        self.assertEqual(self.text(local_noon(2027, 1, 23)), 'ends 2027-01-23 (26 days)')
        self.assertEqual(self.text(local_noon(2027, 1, 23), estimate=True), 'ends about 2027-01-23 (26 days)')
        self.assertEqual(self.text(local_noon(2026, 12, 28, 23)), 'ends 2026-12-28 (today)')
        self.assertEqual(self.text(local_noon(2026, 12, 29, 1)), 'ends 2026-12-29 (1 day)')
        self.assertEqual(self.text(local_noon(2026, 12, 27, 23)), '2026-12-27 has passed (renewed since, or ended)')
        self.assertEqual(core.login_end_text(None, NOW),
                         'end date unknown (read at a stage start in the VM the login ran in)')

    def test_the_count_is_by_day_not_by_hour(self):
        record = {'ends': local_noon(2027, 1, 2, 1) + 3 * DAY, 'estimate': False}
        self.assertEqual(core.login_days_left(record, local_noon(2026, 12, 28, 23)), 5)
        record = {'ends': local_noon(2027, 1, 3, 1) + 3 * DAY, 'estimate': False}
        self.assertEqual(core.login_days_left(record, local_noon(2026, 12, 28, 23)), 6)


class StatusLineTest(LoginCase):
    def status_lines(self):
        self.assertEqual(self.main('status', '-v'), 0, self.errors)
        lines = self.output.splitlines()
        usage = next(index for index, line in enumerate(lines) if line.startswith('claude usage:'))

        return lines[usage + 1]

    def test_status_shows_the_line_right_after_the_usage_line(self):
        self.assertEqual(self.status_lines(),
                         'claude login: end date unknown (read at a stage start in the VM the login ran in)')
        ends = noon_in(29)
        self.store(ends=ends, at=time.time(), estimate=False)
        day = time.strftime('%Y-%m-%d', time.localtime(ends - 3 * DAY))
        self.assertEqual(self.status_lines(), f'claude login: ends {day} (26 days)')
        self.store(ends=ends, at=time.time(), estimate=True)
        day = time.strftime('%Y-%m-%d', time.localtime(ends))
        self.assertEqual(self.status_lines(), f'claude login: ends about {day} (29 days)')


class WarningTest(LoginCase):
    def setUp(self):
        super().setUp()
        self.pings = []
        patch = mock.patch.object(core, 'ping', lambda title, message, click=None, priority='default':
                                  self.pings.append((title, message, priority)))
        patch.start()
        self.addCleanup(patch.stop)

    def login_pings(self):
        return [sent for sent in self.pings if sent[0] == 'claude login']

    def ends_in(self, days_left):
        """A stored end date whose earliest day is `days_left` days away."""
        return int(noon_in(days_left + 3))

    def message(self, ends, days):
        day = time.strftime('%Y-%m-%d', time.localtime(ends - 3 * DAY))

        return (f'Claude login ends {day} ({days} days): sign in again before then (docs/troubleshooting.md '
                '"Claude login").')

    def test_tick_pings_once_for_a_date_3_days_ahead(self):
        ends = self.ends_in(3)
        self.store(ends=ends, at=time.time(), estimate=False)

        for _ in range(3):
            self.assertEqual(self.main('tick'), 0, self.errors)

        self.assertEqual(self.login_pings(), [('claude login', self.message(ends, 3), 'high')])
        self.assertEqual(self.stored()['warned_ends'], ends)

    def test_5_days_is_inside_the_warning_and_6_is_outside(self):
        self.store(ends=self.ends_in(6), at=time.time(), estimate=False)
        core.warn_login_end()
        self.assertEqual(self.login_pings(), [])
        self.store(ends=self.ends_in(5), at=time.time(), estimate=False)
        core.warn_login_end()
        self.assertEqual(len(self.login_pings()), 1)

    def test_a_later_date_arms_the_warning_once_more(self):
        ends = self.ends_in(3)
        self.store(ends=ends, at=time.time(), estimate=False)
        self.main('tick')
        core.record_login_end(int(noon_in(7)))
        self.main('tick')
        self.main('tick')
        self.assertEqual(self.login_pings(), [('claude login', self.message(ends, 3), 'high'),
                                              ('claude login', self.message(int(noon_in(7)), 4), 'high')])

    def test_no_ping_far_ahead_or_for_a_passed_date(self):
        self.store(ends=self.ends_in(9), at=time.time(), estimate=False)
        self.main('tick')
        self.store(ends=int(time.time()) - DAY, at=time.time() - 30 * DAY, estimate=False)
        self.main('tick')
        self.assertEqual(self.login_pings(), [])
        self.assertNotIn('warned_ends', self.stored())

    def test_the_kill_switch_still_sends_the_warning_and_starts_nothing(self):
        self.store(ends=self.ends_in(3), at=time.time(), estimate=False)
        write(self.fixture.base / 'logs/STOP', '')
        self.assertEqual(self.main('tick'), 0, self.errors)
        self.assertEqual(len(self.login_pings()), 1)
        self.assertIn('tick: kill switch on, nothing started', self.output)
        self.assertEqual(self.spawned, [])

    def test_the_warning_waits_for_the_lock_and_keeps_a_later_date_stored_meanwhile(self):
        self.store(ends=self.ends_in(3), at=time.time(), estimate=False)
        later = self.ends_in(4)

        with self.held_lock():
            warner = threading.Thread(target=core.warn_login_end)
            warner.start()
            time.sleep(0.4)
            self.assertNotIn('warned_ends', self.stored(), 'written while another process held the lock')
            self.store(ends=later, at=time.time(), estimate=False)

        warner.join(10)
        self.assertFalse(warner.is_alive())
        self.assertEqual((self.stored()['ends'], self.stored()['warned_ends']), (later, later))
        self.assertEqual(self.login_pings(), [('claude login', self.message(later, 4), 'high')])

    def test_a_mark_that_cannot_be_written_sends_no_ping_and_tick_goes_on(self):
        self.store(ends=self.ends_in(3), at=time.time(), estimate=False)

        def full(path, value):
            raise OSError(errno.ENOSPC, 'No space left on device')

        with mock.patch.object(core, 'write_json_file', full):
            self.assertEqual(self.main('tick'), 0, self.errors)

        self.assertIn('tick: claude login warning not recorded: [Errno 28] No space left on device', self.output)
        self.assertEqual(self.login_pings(), [])
        self.assertEqual(self.spawned, [(REPO, FEATURE)])


if __name__ == '__main__':
    unittest.main()
