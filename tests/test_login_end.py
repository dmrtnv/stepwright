"""The Claude login's end date: read at each stage start in the step's VM, stored forward-only, shown by `status -v`
and doctor, and warned about once by tick when 5 days or fewer remain.

Run: python3 -m unittest discover tests
"""
import json
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_core import FEATURE, SANDBOX, RunnerCase, write  # noqa: E402

import core  # noqa: E402

DAY = 86400
EMAIL = 'someone.private@example.com'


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
        lock = self.fixture.base / 'logs/claude-login.lock'
        lock.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen(['flock', str(lock), 'sleep', '1.5'], start_new_session=True)
        self.addCleanup(holder.kill)
        time.sleep(0.5)
        writer = threading.Thread(target=core.record_login_end, args=(int(time.time()) + 20 * DAY,))
        writer.start()
        time.sleep(0.4)
        self.assertFalse(self.login_path().exists(), 'written while another process held the lock')
        writer.join(10)
        self.assertFalse(writer.is_alive())
        self.assertTrue(self.login_path().exists())


if __name__ == '__main__':
    unittest.main()
