"""Repo adapter tests: the registry, feature lookup, the clean clone and pipeline.json validation.

Run: python3 -m unittest discover tests
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import adapter  # noqa: E402

VALID = {
    'base': 'main', 'setup': ['pnpm install'], 'setupEgress': ['registry.npmjs.org'],
    'checkFast': [{'name': 'check', 'run': 'pnpm check'}], 'protected': ['.github/**'],
    'ci': {'requiredChecks': ['check']},
}


# git's own lines (git 2.53.0, LC_ALL=C), as templates on the remote URL.
RESET = "fatal: unable to access '{url}/': Recv failure: Connection reset by peer\n"
# A push's real output: git prints the RPC line, then two lines of its own.
RPC_RESET = ('error: RPC failed; curl 56 Recv failure: Connection reset by peer\n'
             'send-pack: unexpected disconnect while reading sideband packet\n'
             'fatal: the remote end hung up unexpectedly\n')
RPC_503 = 'error: RPC failed; HTTP 503 curl 22 The requested URL returned error: 503\n'
ACCESS_403 = "fatal: unable to access '{url}/': The requested URL returned error: 403\n"
NOT_FOUND = "fatal: repository '{url}/' not found\n"


def git(directory, *arguments):
    return subprocess.run(['git', '-C', str(directory), *arguments], capture_output=True, text=True,
                          check=True).stdout.strip()


def write(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


class AdapterCase(unittest.TestCase):
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='adapter-test-'))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.config = self.base / 'config.json'
        patches = mock.patch.multiple(adapter, CONFIG=self.config, LOGS=self.base / 'logs', CLONES=self.base / 'clones')
        patches.start()
        self.addCleanup(patches.stop)
        environment = mock.patch.dict(os.environ, {'GIT_CONFIG_GLOBAL': '/dev/null'})
        environment.start()
        self.addCleanup(environment.stop)

    def register(self, repos, **extra):
        write(self.config, json.dumps(dict({'app': {'id': 1, 'slug': 's', 'privateKey': '~/k.pem', 'reviewer': 'me'},
                                            'repos': {name: str(path) for name, path in repos.items()}}, **extra)))

    def checkout(self, name, features=()):
        path = self.base / name
        path.mkdir(parents=True)

        for feature in features:
            write(path / f'.claude/plans/{feature}/01-x/brief.md', '# x\n')

        return path


class ConfigTest(AdapterCase):
    def test_the_example_config_loads_with_defaults(self):
        shutil.copy(Path(adapter.__file__).parent / 'examples/config.example.json', self.config)
        config = adapter.load_config()
        self.assertEqual(config['app']['privateKey'], str(Path.home() / '.config/pipeline/app.pem'))
        self.assertEqual((config['admission'], config['template'], config['vm']),
                         (adapter.DEFAULT_ADMISSION, adapter.DEFAULT_TEMPLATE, adapter.DEFAULT_VM))

    def test_a_missing_config_or_missing_keys_are_named(self):
        with self.assertRaisesRegex(adapter.AdapterError, 'no .*config.json'):
            adapter.load_config()

        write(self.config, json.dumps({'app': {'id': 1}, 'repos': {}}))

        with self.assertRaisesRegex(adapter.AdapterError, 'lacks app.slug, app.privateKey, app.reviewer, repos'):
            adapter.load_config()

    def test_a_config_of_the_wrong_shape_is_named(self):
        app = {'id': 1, 'slug': 's', 'privateKey': '~/k.pem', 'reviewer': 'me'}

        for value, message in (([], 'not a JSON object'), ({'app': 'x', 'repos': {'a/r': '/r'}}, 'app is an object'),
                               ({'app': app, 'repos': {'a/r': '/r'}, 'admission': 'x'}, 'admission is an object')):
            write(self.config, json.dumps(value))

            with self.assertRaisesRegex(adapter.AdapterError, re.escape(message), msg=repr(value)):
                adapter.load_config()

    def test_repos_are_owner_slash_repo_with_unique_names(self):
        self.register({'shop': self.base})

        with self.assertRaisesRegex(adapter.AdapterError, 'keyed "<owner>/<repo>"'):
            adapter.load_config()

        self.register({'a/shop': self.base, 'b/shop': self.base})

        with self.assertRaisesRegex(adapter.AdapterError, 'share a name'):
            adapter.load_config()

    def test_admission_defaults_and_the_key_path_expand(self):
        self.register({'a/r': self.base}, admission={'slots': 3})
        config = adapter.load_config()
        self.assertEqual(config['admission'], {'slots': 3, 'weeklyMax': 80, 'fiveHourMax': 70})
        self.assertEqual(config['app']['privateKey'], str(Path.home() / 'k.pem'))

    def test_old_min_memory_key_is_a_config_error(self):
        self.register({'a/r': self.base}, admission={'slots': 3, 'minMemoryGb': 10})

        with self.assertRaisesRegex(adapter.AdapterError, re.escape(
                'admission.minMemoryGb moved to ~/.config/sbx-host/config.json floorGib')):
            adapter.load_config()

    def test_the_template_policy_defaults_to_host_auto_and_rejects_anything_else(self):
        self.register({'a/r': self.base})
        self.assertEqual(adapter.load_config()['template'], {'claude': 'host', 'build': 'auto'})
        self.register({'a/r': self.base}, template={'claude': '2.1.286', 'build': 'manual'})
        self.assertEqual(adapter.load_config()['template'], {'claude': '2.1.286', 'build': 'manual'})

        for template, message in (({'claude': 'latest'}, 'template.claude is "host" or a version'),
                                  ({'claude': '2.1'}, 'template.claude'),
                                  ({'build': 'sometimes'}, 'template.build is "auto" or "manual"'),
                                  ({'pin': '2.1.286'}, 'template is {'),
                                  (['host'], 'template is {')):
            self.register({'a/r': self.base}, template=template)

            with self.assertRaisesRegex(adapter.AdapterError, re.escape(message)):
                adapter.load_config()

    def test_the_vm_size_defaults_to_6_cpus_8_gb_and_rejects_anything_else(self):
        self.register({'a/r': self.base})
        self.assertEqual(adapter.load_config()['vm'], {'cpus': 6, 'memoryGb': 8})

        for vm, expected in (({'cpus': 6, 'memoryGb': 8}, {'cpus': 6, 'memoryGb': 8}),
                             ({'memoryGb': 16}, {'cpus': 6, 'memoryGb': 16})):
            self.register({'a/r': self.base}, vm=vm)
            self.assertEqual(adapter.load_config()['vm'], expected)

        for vm in ({'cpus': 0}, {'memoryGb': -1}, {'cpus': '6'}, {'cpus': True}, {'memoryGb': 8.5}, {'disk': 10},
                   ['6'], 0):
            self.register({'a/r': self.base}, vm=vm)

            with self.assertRaisesRegex(adapter.AdapterError, re.escape('vm is {"cpus"'), msg=repr(vm)):
                adapter.load_config()


class FeatureLookupTest(AdapterCase):
    def test_the_one_checkout_holding_the_feature_is_found(self):
        self.register({'a/one': self.checkout('one', ['csv']), 'a/two': self.checkout('two', ['other'])})
        self.assertEqual(adapter.repo_for('csv', cwd=self.base), 'a/one')

        with self.assertRaisesRegex(adapter.AdapterError, 'no feature missing in any registered checkout'):
            adapter.repo_for('missing', cwd=self.base)

    def test_an_ambiguous_feature_needs_repo_unless_you_stand_in_one_checkout(self):
        one, two = self.checkout('one', ['csv']), self.checkout('two', ['csv'])
        self.register({'a/one': one, 'a/two': two})

        with self.assertRaisesRegex(adapter.AdapterError, 'exists in a/one, a/two: pass --repo'):
            adapter.repo_for('csv', cwd=self.base)

        (two / 'src').mkdir()
        self.assertEqual(adapter.repo_for('csv', cwd=two / 'src'), 'a/two')
        self.assertEqual(adapter.repo_for('csv', repo='a/one', cwd=two), 'a/one')

        with self.assertRaisesRegex(adapter.AdapterError, 'not registered'):
            adapter.repo_for('csv', repo='a/three')

    def test_all_features_lists_step_folders_only(self):
        one = self.checkout('one', ['csv', 'pdf'])
        write(one / '.claude/plans/notes/readme.md', 'x\n')
        self.register({'a/one': one})
        self.assertEqual(adapter.all_features(), [('a/one', 'csv'), ('a/one', 'pdf')])


class UnreachableTest(unittest.TestCase):
    URL = 'https://github.com/acme/shop.git'

    def access(self, reason, url=URL):
        return f"fatal: unable to access '{url}/': {reason}\n"

    def test_git_failing_to_reach_github_is_transport(self):
        for stderr in (RESET.format(url=self.URL), self.access('The requested URL returned error: 503'),
                       self.access('Failed to connect to github.com port 443 after 0 ms: Could not connect to server'),
                       RPC_RESET, RPC_503, 'To github.com\nremote: Internal Server Error\n',
                       self.access('Could not resolve host: github.com'),
                       self.access('Connection timed out after 10001 milliseconds'),
                       'error: RPC failed; curl 28 Operation timed out after 300000 milliseconds\n',
                       self.access('SSL connect error'), self.access('CONNECT tunnel failed, response 502'),
                       'warning: something first\n' + RESET.format(url=self.URL)):
            with self.subTest(stderr=stderr):
                self.assertTrue(adapter.unreachable(stderr, self.URL))

        self.assertTrue(adapter.unreachable(RESET.format(url=self.URL), self.URL + '/'))

    def test_a_refusal_or_another_failure_is_not_transport(self):
        for stderr in (ACCESS_403.format(url=self.URL), 'error: RPC failed; HTTP 403 curl 22 The requested URL returned '
                       'error: 403\n', NOT_FOUND.format(url=self.URL),
                       "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n",
                       'fatal: bad object 0123456789abcdef0123456789abcdef01234567\n',
                       self.access('CONNECT tunnel failed, response 407'),
                       "fatal: unable to access '/home/someone/.gitconfig': Permission denied\n",
                       RESET.format(url='https://github.com/acme/other.git'),
                       'remote: Failed to connect to github.com port 443\n', 'remote: Connection reset by peer\n',
                       'remote: pre-receive hook timed out\n', '  ' + RESET.format(url=self.URL),
                       'remote: ' + RESET.format(url=self.URL), ''):
            with self.subTest(stderr=stderr):
                self.assertFalse(adapter.unreachable(stderr, self.URL))


class CleanCloneTest(AdapterCase):
    def setUp(self):
        super().setUp()
        self.origin = self.base / 'origin.git'
        work = self.base / 'work'
        git(self.base, 'init', '-q', '--bare', '-b', 'main', str(self.origin))
        git(self.base, 'clone', '-q', str(self.origin), str(work))

        for key, value in (('user.email', 't@t'), ('user.name', 't'), ('commit.gpgsign', 'false')):
            git(work, 'config', key, value)

        write(work / '.claude/pipeline.json', json.dumps(VALID))
        git(work, 'add', '-A')
        git(work, 'commit', '-qm', 'init')
        git(work, 'push', '-q', 'origin', 'main')
        write(work / '.claude/pipeline.json', json.dumps(dict(VALID, base='agent-wants-this')))
        git(work, 'checkout', '-q', '-b', 'agent/x')
        git(work, 'commit', '-qam', 'agent edits its recipe')
        git(work, 'push', '-q', 'origin', 'agent/x')
        self.work = work
        self.register({'a/r': work})
        patch = mock.patch.object(adapter, 'remote_url', lambda repo: str(self.origin))
        patch.start()
        self.addCleanup(patch.stop)

    def test_the_clone_follows_origin_and_is_never_checked_out(self):
        path = adapter.clean_clone('a/r', dict(os.environ))
        self.assertEqual(sorted(item.name for item in path.iterdir()), ['.git'])
        self.assertEqual(git(path, 'rev-parse', 'main'), git(self.origin, 'rev-parse', 'main'))
        self.assertEqual(git(path, 'config', 'transfer.fsckObjects'), 'true')
        git(self.work, 'checkout', '-q', 'main')
        write(self.work / 'more.txt', 'x\n')
        git(self.work, 'add', '-A')
        git(self.work, 'commit', '-qm', 'more')
        git(self.work, 'push', '-q', 'origin', 'main')
        adapter.clean_clone('a/r', dict(os.environ))
        self.assertEqual(git(path, 'rev-parse', 'main'), git(self.origin, 'rev-parse', 'main'),
                         'a sandbox fetching origin from the clone sees the new base')

    def test_the_clone_mirrors_origin_tags_and_keeps_its_own_refs(self):
        def tags(directory):
            return git(directory, 'for-each-ref', '--format=%(refname) %(objectname)', 'refs/tags')

        git(self.work, 'tag', 'moves', 'main')
        git(self.work, 'tag', 'goes', 'main')
        git(self.work, 'push', '-q', 'origin', 'moves', 'goes')
        path = adapter.clean_clone('a/r', dict(os.environ))
        git(path, 'update-ref', 'refs/pipeline/thing/01', 'refs/remotes/origin/agent/x')
        git(self.work, 'tag', '-a', '-m', 'release', 'added')
        git(self.work, 'tag', '-f', 'moves', 'agent/x')
        git(self.work, 'push', '-q', '--force', 'origin', 'added', 'moves')
        git(self.origin, 'update-ref', '-d', 'refs/tags/goes')
        adapter.clean_clone('a/r', dict(os.environ))
        self.assertEqual(tags(path), tags(self.origin), 'tags added, moved and deleted on origin are mirrored')
        self.assertEqual(git(path, 'rev-parse', 'refs/pipeline/thing/01'), git(self.origin, 'rev-parse', 'agent/x'))
        self.assertEqual(git(path, 'rev-parse', 'refs/heads/main'), git(self.origin, 'rev-parse', 'main'))

    def test_the_recipe_is_read_from_the_base_branch_never_an_agent_branch_or_your_checkout(self):
        adapter.clean_clone('a/r', dict(os.environ))
        self.assertEqual(adapter.repo_config('a/r')['base'], 'main')

    def test_stray_files_in_the_clone_are_refused(self):
        path = adapter.clean_clone('a/r', dict(os.environ))
        write(path / 'apps/api/.env', 'SECRET=1\n')

        with self.assertRaisesRegex(adapter.AdapterError, r'holds files outside \.git \(apps\).*env files'):
            adapter.clean_clone('a/r', dict(os.environ))

    def test_a_missing_recipe_is_named(self):
        git(self.work, 'checkout', '-q', 'main')
        git(self.work, 'rm', '-q', '.claude/pipeline.json')
        git(self.work, 'commit', '-qm', 'drop')
        git(self.work, 'push', '-q', 'origin', 'main')

        with self.assertRaisesRegex(adapter.AdapterError, 'no .claude/pipeline.json on'):
            adapter.clean_clone('a/r', dict(os.environ))

    def failing(self, command, stderr=None, exception=None, before=None):
        """adapter's subprocess.run with real git, except the first call whose argv holds `command`: it fails with
        `stderr` (a template on the origin URL) or raises `exception`. Records every call's argv and env."""
        real = subprocess.run
        self.calls = []

        def run(argv, *arguments, **options):
            self.calls.append((argv, options.get('env')))

            if command in argv and not any(command in earlier for earlier, _ in self.calls[:-1]):
                if before:
                    before()

                if exception:
                    raise exception

                return subprocess.CompletedProcess(argv, 128, '', stderr.format(url=str(self.origin)))

            return real(argv, *arguments, **options)

        return mock.patch.object(adapter.subprocess, 'run', run)

    def test_a_fetch_that_cannot_reach_github_is_unavailable_and_named_fetch(self):
        with self.failing('fetch', RESET), self.assertRaises(adapter.GitUnavailable) as raised:
            adapter.clean_clone('a/r', dict(os.environ))

        self.assertIn('git fetch --quiet --prune --no-tags in', str(raised.exception))
        self.assertTrue(str(raised.exception).splitlines()[-1].startswith('fatal: unable to access'),
                        "git's reason has a line of its own, so a long label cannot cut it")
        self.assertNotIn('fsckObjects', str(raised.exception))

    def test_after_an_rpc_failure_git_s_reason_ends_the_message(self):
        with self.failing('fetch', RPC_RESET), self.assertRaises(adapter.GitUnavailable) as raised:
            adapter.clean_clone('a/r', dict(os.environ))

        lines = str(raised.exception).splitlines()
        self.assertEqual(lines[-1], 'error: RPC failed; curl 56 Recv failure: Connection reset by peer')
        self.assertIn('fatal: the remote end hung up unexpectedly', lines[1:-1])

    def test_a_refused_or_missing_fetch_is_a_plain_error(self):
        for stderr in (ACCESS_403, NOT_FOUND):
            with self.subTest(stderr=stderr):
                with self.failing('fetch', stderr), self.assertRaises(adapter.AdapterError) as raised:
                    adapter.clean_clone('a/r', dict(os.environ))

                self.assertNotIsInstance(raised.exception, adapter.GitUnavailable)

    def test_commands_that_reach_github_run_in_the_c_locale(self):
        with mock.patch.dict(os.environ, {'LC_ALL': 'de_DE.UTF-8'}), self.failing('never'):
            adapter.clean_clone('a/r', dict(os.environ))

        network = {word: env['LC_ALL'] for argv, env in self.calls for word in ('clone', 'fetch', 'set-head')
                   if word in argv}
        self.assertEqual(network, {'clone': 'C', 'fetch': 'C', 'set-head': 'C'})
        local = [env and env.get('LC_ALL') for argv, env in self.calls if 'rev-parse' in argv]
        self.assertEqual(local, [None], 'a local command keeps its environment')

    def test_a_timeout_reaching_github_is_its_own_verdict_and_a_local_one_stays(self):
        expired = subprocess.TimeoutExpired('git', adapter.GIT_TIMEOUT_SECONDS)
        adapter.clean_clone('a/r', dict(os.environ))

        with self.failing('fetch', exception=expired), self.assertRaisesRegex(adapter.GitTimedOut, 'fetch .*:\ntimed out after'):
            adapter.clean_clone('a/r', dict(os.environ))

        with self.failing('rev-parse', exception=expired), self.assertRaises(subprocess.TimeoutExpired):
            adapter.clean_clone('a/r', dict(os.environ))

    def test_a_clone_killed_by_its_timeout_leaves_no_partial_clone(self):
        path = adapter.clone_path('a/r')
        expired = subprocess.TimeoutExpired('git', adapter.GIT_TIMEOUT_SECONDS)

        def partial():
            (path / '.git/objects').mkdir(parents=True)

        with self.failing('clone', exception=expired, before=partial), self.assertRaises(adapter.GitTimedOut):
            adapter.clean_clone('a/r', dict(os.environ))

        self.assertFalse((path / '.git').exists())
        adapter.clean_clone('a/r', dict(os.environ))
        self.assertEqual(git(path, 'config', 'transfer.fsckObjects'), 'true', 'the next run clones afresh')

    def test_an_interrupted_clone_leaves_no_partial_clone(self):
        path = adapter.clone_path('a/r')

        def partial():
            (path / '.git/objects').mkdir(parents=True)

        with self.failing('clone', exception=KeyboardInterrupt(), before=partial), self.assertRaises(KeyboardInterrupt):
            adapter.clean_clone('a/r', dict(os.environ))

        self.assertFalse((path / '.git').exists())


class ValidateTest(unittest.TestCase):
    def check(self, config, message):
        with self.assertRaisesRegex(adapter.AdapterError, message):
            adapter.validate('a/r', config)

    def test_every_validation_error_is_named(self):
        self.check(dict(VALID, appendOnly=True), 'unknown key appendOnly')
        self.check({key: value for key, value in VALID.items() if key != 'ci'}, 'missing key ci')
        self.check(dict(VALID, base=''), 'base must be a branch name')
        self.check(dict(VALID, setup='pnpm install'), 'setup must be a list')
        self.check(dict(VALID, checkFast=[]), 'checkFast must list at least one')
        self.check(dict(VALID, checkFast=[{'name': 'x'}]), 'checkFast entries are')
        self.check(dict(VALID, checkFast=[{'name': 'x', 'run': 'y', 'retries': 2}]), 'checkFast entries are')
        self.check(dict(VALID, ci={'requiredChecks': ['x'], 'e2e': True}), 'ci must be')
        self.check(dict(VALID, migrations={'journal': 'x'}), 'migrations is')
        self.check(dict(VALID, migrations={'dir': 'x', 'appendOnly': True}), 'migrations is')
        self.check(dict(VALID, github={'protected': 'staging'}), 'github.protected must be a list')
        self.check(dict(VALID, gateConfig=[1]), 'gateConfig must be a list')

    def test_optional_keys_get_defaults(self):
        config = adapter.validate('a/r', dict(VALID, migrations={'dir': 'packages/db/drizzle'}))
        self.assertEqual((config['gateConfig'], config['dependencyFields'], config['github']), ([], [], {'protected': []}))
        self.assertEqual(config['migrations']['dir'], 'packages/db/drizzle/')

    def test_cache_validation_errors_are_named(self):
        for cache in (['deps.tar'], {'deps.tar': 1}, {'deps.tar': ''}, {'a/deps.tar': 'cat'}, {'': 'cat'}):
            self.check(dict(VALID, cache=cache), r'cache is \{"<file name>": "<command>"\}')

    def test_cache_defaults_to_empty_and_keeps_its_shape(self):
        self.assertEqual(adapter.validate('a/r', dict(VALID))['cache'], {})
        self.assertEqual(adapter.validate('a/r', dict(VALID, cache={}))['cache'], {})
        commands = {'deps.tar': 'tar -x', 'images.tar': 'docker load -q'}
        self.assertEqual(adapter.validate('a/r', dict(VALID, cache=dict(commands)))['cache'], commands)

    def test_the_node_pnpm_preset_is_valid(self):
        draft = json.loads((Path(adapter.__file__).parent / 'examples/pipeline.node-pnpm.json').read_text())
        config = adapter.validate('acme/shop', draft)
        self.assertEqual([check['name'] for check in config['checkFast']], ['lint', 'test'])
        self.assertIsNone(config['migrations'])

    def test_the_python_preset_is_valid(self):
        draft = json.loads((Path(adapter.__file__).parent / 'examples/pipeline.python.json').read_text())
        self.assertEqual([check['name'] for check in adapter.validate('acme/shop', draft)['checkFast']], ['test'])

    def run_python_preset(self, key, directory):
        draft = json.loads((Path(adapter.__file__).parent / 'examples/pipeline.python.json').read_text())
        commands = draft[key] if key == 'setup' else [check['run'] for check in draft[key]]

        return [subprocess.run(['bash', '-c', command], cwd=directory, capture_output=True).returncode
                for command in commands]

    def test_the_python_preset_passes_in_an_empty_repo(self):
        with tempfile.TemporaryDirectory() as directory:
            self.assertEqual(self.run_python_preset('setup', directory), [0])
            self.assertEqual(self.run_python_preset('checkFast', directory), [0])

    def test_the_python_preset_fails_on_an_empty_tests_dir(self):
        with tempfile.TemporaryDirectory() as directory:
            os.mkdir(os.path.join(directory, 'tests'))
            self.assertEqual(self.run_python_preset('checkFast', directory), [5])


class GlobTest(unittest.TestCase):
    def test_globs_match_like_gitignore(self):
        cases = [('pnpm-lock.yaml', ['pnpm-lock.yaml'], True), ('apps/web/pnpm-lock.yaml', ['pnpm-lock.yaml'], True),
                 ('.github/workflows/check.yml', ['.github/**'], True), ('docs/.github/x', ['.github/**'], False),
                 ('apps/api/tsconfig.build.json', ['tsconfig*.json'], True),
                 ('scripts/check-docs.ts', ['scripts/check-*'], True), ('scripts/sub/check-x.ts', ['scripts/check-*'], False),
                 ('apps/api/vitest.config.ts', ['vitest.config.*'], True), ('src/thing.ts', ['turbo.json'], False)]

        for path, patterns, expected in cases:
            self.assertEqual(adapter.matches(path, patterns), expected, (path, patterns))


if __name__ == '__main__':
    unittest.main()
