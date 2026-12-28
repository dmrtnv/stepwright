"""The docs hold together: links and anchors resolve, every INSTALL step has a command block and a Check, INSTALL's
commands paste cleanly, the step numbers and doc sections the code cites exist, README is short and in order, no
box's history ships, README's cost numbers match the code, and each CHANGELOG release has one Rerun the
gate line.

Run: python3 -m unittest tests/test_docs.py
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import adapter  # noqa: E402
import backend  # noqa: E402
import core  # noqa: E402

DOCS_PAGES = ('docs/how-it-works.md', 'docs/troubleshooting.md')
LINKED_DOCS = ('README.md', 'INSTALL.md', 'SECURITY.md', 'CONTRIBUTING.md', 'CHANGELOG.md', *DOCS_PAGES,
               'sandbox/README.md')
NO_TABLE_DOCS = ('README.md', 'INSTALL.md', 'SECURITY.md', 'CONTRIBUTING.md', *DOCS_PAGES, 'sandbox/README.md')
STEP_CITERS = ('core.py', 'README.md', 'CHANGELOG.md', *DOCS_PAGES)
HISTORY_FREE_DOCS = ('README.md', *DOCS_PAGES, 'sandbox/README.md')
README_SECTIONS = ['Before you run it', 'Requirements', 'Quickstart', 'Usage', 'Troubleshooting', 'Update', 'Uninstall',
                   'License']
README_MAX_LINES = 190
INSTALL_SECTIONS_WITH_STEPS = ('Update', 'Manual setup (without init)', 'Uninstall')
FENCE = re.compile(r'^\s*```')
LINK = re.compile(r'\]\(([^)\s]+)\)')
HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*$')
NUMBERED = re.compile(r'^\d+(\.\d+)*\.?\s')
SUB_STEP = re.compile(r'^\d+\.\d+\s')
PROMPT = re.compile(r'^\s*\$ ')
CD = re.compile(r'(^|[;&|(])\s*cd\s')
QUOTED = re.compile(r'"[^"\n]*"|\'[^\'\n]*\'')
COMMAND_V = re.compile(r'\$\(command -v ')
XARGS = re.compile(r'\bxargs\b(?! -d \'\\n\')')
STEP_REFERENCE = re.compile(r'INSTALL steps? (\d+)(?:-(\d+))?')
NAMED_REFERENCE = re.compile(r'INSTALL(?::| ) ?(What you need|Update)\b')
CITED_SECTION = re.compile(r'(?<![\w/])(README(?:\.md)?|docs/[\w-]+\.md|sandbox/README\.md) "([^"]+)"')
BOX_HISTORY = re.compile(r'cut ?over|\bR2\b|phase 3|pilot|db:squash|\be2e\b', re.I)
GATE_LINE_EXEMPT = ('v0.1',)
STEP_TWO = '2. Get stepwright and run init'
GIT = shutil.which('git')
GIT_ENVIRONMENT = {'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'GIT_CONFIG_GLOBAL': '/dev/null',
                   'GIT_CONFIG_NOSYSTEM': '1', 'GIT_AUTHOR_NAME': 'Test', 'GIT_AUTHOR_EMAIL': 'test@example.com',
                   'GIT_COMMITTER_NAME': 'Test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}


def read(name):
    return (ROOT / name).read_text()


def prose_lines(text):
    """The lines outside fenced code blocks."""
    inside = False

    for line in text.splitlines():
        if FENCE.match(line):
            inside = not inside
        elif not inside:
            yield line


def bash_blocks(text):
    blocks, current = [], None

    for line in text.splitlines():
        if current is None and line.strip() == '```bash':
            current = []
        elif current is not None and FENCE.match(line):
            blocks.append('\n'.join(current))
            current = None
        elif current is not None:
            current.append(line)

    return blocks


def slug(heading):
    return re.sub(r'[^\w\- ]', '', heading.lower()).replace(' ', '-')


def headings(text):
    """(level, title) for each heading outside fenced code."""
    return [(len(match[1]), match[2]) for match in map(HEADING.match, prose_lines(text)) if match]


def sections(text):
    """(title, body) per heading, the body running to the next heading of any level."""
    found, title, body, inside = [], None, [], False

    for line in text.splitlines():
        if FENCE.match(line):
            inside = not inside
        match = None if inside else HEADING.match(line)

        if match:
            if title is not None:
                found.append((title, '\n'.join(body)))
            title, body = match[2], []
        else:
            body.append(line)

    if title is not None:
        found.append((title, '\n'.join(body)))

    return found


def install_steps():
    """INSTALL's top-level step numbers: `## 5. Configure` gives 5."""
    return {int(title.split('.')[0]) for level, title in headings(read('INSTALL.md'))
            if level == 2 and re.match(r'^\d+\.\s', title)}


class Links(unittest.TestCase):
    def test_every_relative_link_and_anchor_resolves(self):
        problems = []

        for name in LINKED_DOCS:
            for line in prose_lines(read(name)):
                for target in LINK.findall(line):
                    if re.match(r'^[a-z]+:', target):
                        continue
                    path, _, anchor = target.partition('#')
                    linked = ((ROOT / name).parent / path).resolve() if path else ROOT / name

                    if not linked.exists():
                        problems.append(f'{name}: {target} (no file {path})')
                    elif anchor and anchor not in {slug(title) for _, title in headings(linked.read_text())}:
                        problems.append(f'{name}: {target} (no heading #{anchor} in {path or name})')

        self.assertEqual(problems, [])


class InstallSteps(unittest.TestCase):
    def test_every_step_has_a_command_block_and_a_check(self):
        text = read('INSTALL.md')
        titles = [title for _, title in headings(text)]
        parents = {title.split('.')[0] for title in titles if SUB_STEP.match(title)}
        steps = [(title, body) for title, body in sections(text)
                 if title in INSTALL_SECTIONS_WITH_STEPS
                 or (NUMBERED.match(title) and not (re.match(r'^\d+\.\s', title) and title.split('.')[0] in parents))]
        self.assertGreaterEqual(len(steps), 9)
        missing = [title for title, body in steps if '```bash' not in body or '**Check:**' not in body]

        self.assertEqual(missing, [])

    def test_what_you_need_has_a_check(self):
        body = dict(sections(read('INSTALL.md')))['What you need']

        self.assertIn('**Check:**', body)

    def test_commands_paste_cleanly(self):
        problems = []

        for block in bash_blocks(read('INSTALL.md')):
            for line in block.splitlines():
                if PROMPT.match(line):
                    problems.append(f'prompt: {line}')
                if CD.search(line):
                    problems.append(f'cd: {line}')
                if any('~' in quoted for quoted in QUOTED.findall(line)):
                    problems.append(f'~ inside quotes: {line}')
                if COMMAND_V.search(line):
                    problems.append(f'$(command -v) prints an alias as text, use type -P: {line}')
                if XARGS.search(line):
                    problems.append(f"xargs without -d '\\n' splits names on spaces and quotes: {line}")

        self.assertEqual(problems, [])

    def test_no_tables(self):
        for name in NO_TABLE_DOCS:
            with self.subTest(name):
                self.assertEqual([line for line in read(name).splitlines() if line.startswith('|')], [])


class StepTwoCheckout(unittest.TestCase):
    """Step 2 checks out the tag `pipeline update` would pick: the newest release tag by version, else main."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix='docs-'))
        self.addCleanup(shutil.rmtree, self.base, True)

    def git(self, directory, *arguments):
        return subprocess.run([GIT, '-C', str(directory), *arguments], capture_output=True, text=True, check=True,
                              env=GIT_ENVIRONMENT).stdout.strip()

    def block(self):
        return next(block for block in bash_blocks(dict(sections(read('INSTALL.md')))[STEP_TWO])
                    if 'git clone' in block)

    def checkout_lines(self):
        """The lines between the clone and init, picked by position, not by what they say."""
        lines = self.block().splitlines()
        clone = next(index for index, line in enumerate(lines) if 'git clone' in line)
        init = next(index for index, line in enumerate(lines) if '"$R/pipeline" init' in line)

        return lines[clone + 1:init]

    def clone_with_tags(self, *tags):
        origin, runner = self.base / 'origin', self.base / 'runner'
        origin.mkdir()
        self.git(origin, 'init', '-q', '-b', 'main')

        for tag in tags:
            self.git(origin, 'commit', '-q', '--allow-empty', '-m', tag)
            self.git(origin, 'tag', '-a', '-m', tag, tag)

        self.git(origin, 'commit', '-q', '--allow-empty', '-m', 'tip')
        subprocess.run([GIT, 'clone', '-q', str(origin), str(runner)], check=True, env=GIT_ENVIRONMENT)
        lines = self.checkout_lines()
        self.assertTrue(lines)
        result = subprocess.run(['bash', '-c', '\n'.join(lines)], capture_output=True, text=True,
                                env=GIT_ENVIRONMENT | {'R': str(runner)})
        self.assertEqual(result.returncode, 0, result.stderr)

        return runner

    def test_step_2_checks_out_the_newest_release_tag(self):
        runner = self.clone_with_tags('v0.9', 'v0.10', 'v0.11-rc1', 'v1.2.3.4', 'nightly')
        self.assertEqual(self.git(runner, 'rev-parse', 'HEAD'), self.git(runner, 'rev-parse', 'v0.10^{commit}'))

    def test_step_2_stays_on_main_without_a_release_tag(self):
        runner = self.clone_with_tags('nightly')
        self.assertEqual(self.git(runner, 'symbolic-ref', '--short', 'HEAD'), 'main')

    def test_install_release_pattern_is_the_code_s(self):
        self.assertEqual(re.findall(r"grep -xE '([^']*)'", self.block()), [core.RELEASE_TAG.pattern])


class StepReferences(unittest.TestCase):
    def test_cited_step_numbers_exist(self):
        steps = install_steps()
        missing = []

        kit = [str(path.relative_to(ROOT)) for path in sorted((ROOT / 'kit').rglob('*.md'))]

        for name in (*STEP_CITERS, *kit):
            for first, last in STEP_REFERENCE.findall(read(name)):
                for number in range(int(first), int(last or first) + 1):
                    if number not in steps:
                        missing.append(f'{name}: INSTALL step {number}')

        self.assertEqual(missing, [])

    def test_cited_section_names_exist(self):
        titles = {title for _, title in headings(read('INSTALL.md'))}
        cited = set(NAMED_REFERENCE.findall(read('core.py')))

        self.assertEqual(cited, {'What you need', 'Update'})
        self.assertLessEqual(cited, titles)

    def test_cited_doc_sections_exist(self):
        sources = sorted(path for path in ROOT.rglob('*.py')
                         if path.relative_to(ROOT).parts[0] not in {'tests', '.git'})
        citers = [*sources, *sorted((ROOT / 'kit').rglob('*.md'))]
        cited = [(path.relative_to(ROOT), document, section) for path in citers
                 for document, section in CITED_SECTION.findall(path.read_text())]
        self.assertGreaterEqual(len(cited), 4)
        missing = []

        for citer, document, section in cited:
            name = 'README.md' if document.startswith('README') else document

            if section not in {title for _, title in headings(read(name))}:
                missing.append(f'{citer}: {document} "{section}"')

        self.assertEqual(missing, [])


class Readme(unittest.TestCase):
    def test_readme_is_short_and_in_order(self):
        text = read('README.md')

        self.assertEqual([title for level, title in headings(text) if level == 2], README_SECTIONS)
        self.assertLessEqual(len(text.splitlines()), README_MAX_LINES)

    def test_no_box_history(self):
        found = [f'{name}: {line.strip()}' for name in HISTORY_FREE_DOCS for line in read(name).splitlines()
                 if BOX_HISTORY.search(line)]

        self.assertEqual(found, [])


class Changelog(unittest.TestCase):
    def test_each_release_has_one_rerun_the_gate_line(self):
        text = read('CHANGELOG.md')
        sections = core.changelog_sections(text)

        self.assertIn('Unreleased', sections)
        self.assertIn('v0.1', sections)
        self.assertEqual(len(sections), len(core.CHANGELOG_HEADING.findall(text)))

        problems = []

        for key, body in sections.items():
            if key in GATE_LINE_EXEMPT or (key == 'Unreleased' and not body):
                continue

            count = len(core.GATE_LINE.findall(body))

            if count != 1:
                problems.append(f'{key}: {count} Rerun the gate lines answering yes or no, expected 1')

            lines = body.splitlines()

            if any(core.GATE_LINE.match(line) and next_line.strip() for line, next_line in zip(lines, lines[1:])):
                problems.append(f'{key}: keep the Rerun the gate line on one line, followed by a blank line')

        self.assertEqual(problems, [])


class Cost(unittest.TestCase):
    def setUp(self):
        self.readme = read('README.md')

    def test_each_stage_cap_is_listed(self):
        for stage, caps in core.STAGES.items():
            with self.subTest(stage):
                self.assertIn(f"\n- {stage}: {caps['hours']} h, ${caps['budget']}\n", self.readme)

    def test_normal_path_total(self):
        def normal_path(key):
            return (core.STAGES['plan'][key] + core.STAGES['implement'][key]
                    + core.MAX_ROUNDS * (core.STAGES['review'][key] + core.STAGES['respond'][key]))

        self.assertIn(f"up to {core.MAX_ROUNDS} review and respond rounds: {normal_path('hours')} h and "
                      f"${normal_path('budget')} in caps", self.readme)

    def test_extra_sessions_and_admission(self):
        admission = adapter.DEFAULT_ADMISSION
        sentences = (f'A red gate resumes the stage, up to {core.GATE_RESUMES} times.',
                     f'A red CI run gets {core.CI_FIXES} fixer sessions, then more while the failure moves, up to '
                     f'{core.CI_FIXES_MAX} in all.',
                     f"weekly usage is at {admission['weeklyMax']} % or more, or your five-hour usage is at "
                     f"{admission['fiveHourMax']} % or more",
                     'When Claude reports no five-hour window, only the weekly limit applies.',
                     f'up to {core.NTFY_CHARACTERS:,} characters per message',
                     f"the tail of a failed CI job's log (up to {core.CI_LOG_CHARACTERS:,} characters), when a CI fixer "
                     'session runs')
        flat = ' '.join(self.readme.split())

        for sentence in sentences:
            with self.subTest(sentence):
                self.assertIn(sentence, flat)

    def test_the_sweep_cap_is_listed(self):
        self.assertIn(f'${core.SWEEP_BUDGET_USD} and {core.SWEEP_TIMEOUT_SECONDS // 60} minutes each',
                      ' '.join(self.readme.split()))

    def test_models(self):
        self.assertEqual({caps['model'] for caps in core.STAGES.values()}, {'claude-opus-5-6'})
        self.assertIn('Opus 5.6 (`claude-opus-5-6`)', self.readme)
        self.assertEqual(core.FALLBACK_MODEL, 'claude-sonnet-5-6')
        self.assertIn('falls back to Sonnet 5.6', self.readme)
        self.assertEqual(core.USAGE_PROBE_MODEL, 'claude-haiku-5-5')
        self.assertEqual({key: value for key, value in backend.STAGE_ENV.items() if key.endswith('_MODEL')},
                         {'ANTHROPIC_DEFAULT_OPUS_MODEL': 'claude-opus-5-6',
                          'ANTHROPIC_DEFAULT_SONNET_MODEL': 'claude-sonnet-5-6',
                          'ANTHROPIC_DEFAULT_HAIKU_MODEL': 'claude-haiku-5-5',
                          'CLAUDE_CODE_SUBAGENT_MODEL': 'claude-sonnet-5-6'})


class HostCalls(unittest.TestCase):
    def test_the_sandbox_readme_names_the_probe_s_flags_as_the_code_builds_them(self):
        argv = core.usage_probe_argv()
        flags = shlex.join(argv[argv.index('--model') + 2:argv.index('--output-format')])
        self.assertEqual(flags, "--safe-mode --tools '' --strict-mcp-config --disallowedTools 'mcp__*' "
                                '--no-session-persistence')
        self.assertIn(f'A host Haiku call (`{flags}`', ' '.join(read('sandbox/README.md').split()))


class CacheRecipe(unittest.TestCase):
    """The `deps.tar` command in docs/how-it-works.md, run as the pipeline runs it, on an archive built like INSTALL
    step 8.3, lands the store and the lockfile record and writes nothing else in the clone."""

    def recipe(self):
        body = dict(sections(read('docs/how-it-works.md')))['The `cache` key']
        block = re.search(r'```json\n(.*?)\n```', body, re.S)[1]

        return json.loads('{' + block + '}')['cache']['deps.tar']

    def archive(self, base, *members):
        work = base / 'work'
        (work / 'store/v10/files/00').mkdir(parents=True)
        (work / 'store/v10/files/00/blob').write_text('package')
        (work / 'cache').mkdir()
        (work / 'cache/lockfile-verified.jsonl').write_text('{}\n')
        archive = base / 'deps.tar'
        subprocess.run(['tar', '-cf', str(archive), '-C', str(work), 'store'], check=True)
        subprocess.run(['tar', '-rf', str(archive), '-C', str(work), *members], check=True)

        return archive

    def test_the_deps_recipe_writes_only_the_store_and_the_record(self):
        for members in (['cache/lockfile-verified.jsonl'], ['cache']):
            with self.subTest(members), tempfile.TemporaryDirectory() as temporary:
                base = Path(temporary)
                archive, clone, home = self.archive(base, *members), base / 'clone', base / 'home'
                clone.mkdir()
                home.mkdir()

                with open(archive, 'rb') as handle:
                    result = subprocess.run(['bash', '-c', backend.cache_command(self.recipe())], cwd=clone,
                                            stdin=handle, capture_output=True, text=True,
                                            env={'PATH': os.environ.get('PATH', '/usr/bin:/bin'), 'HOME': str(home)})

                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(sorted(path.name for path in clone.iterdir()), ['node_modules'])
                self.assertEqual((clone / 'node_modules/.pnpm-store/v10/files/00/blob').read_text(), 'package')
                self.assertEqual(sorted(path.name for path in (home / '.cache/pnpm').iterdir()),
                                 ['lockfile-verified.jsonl'])


if __name__ == '__main__':
    unittest.main()
