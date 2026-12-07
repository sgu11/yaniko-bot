import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest


spec = importlib.util.spec_from_file_location(
    'verify_docs', Path(__file__).resolve().parents[1] / 'scripts/verify_docs.py'
)
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


class VerifyDocsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in verifier.REQUIRED:
            self.write(name, '# Example\n')

    def write(self, name, source):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding='utf-8')
        return path

    def test_resolves_markdown_links_and_anchors(self):
        self.write('docs/features.md', '## Discord `서식`\n## Discord 서식\n\nSetext title\n------------\n')
        self.write('docs/view.html', '<section id="summary"></section>')
        self.write('docs/tables (demo).txt', 'data')
        self.write('README.md', '''# Start

[Section](docs/features.md#discord-%EC%84%9C%EC%8B%9D-1)
[Reference][ref]
[ref]: docs/features.md#setext-title "Heading"

[Local](#start)
[HTML][]
[HTML]: docs/view.html#summary
[Table [demo]](docs/tables%20(demo).txt "Table")
[Angle](<docs/tables (demo).txt>)
[Code](docs/tables%20(demo).txt#L1)
<a href="docs/features.md#discord-서식">Raw link</a>
[External](https://example.com/missing)
<!-- [Comment](missing.md) -->
`[Inline](missing.md)`

~~~~md
[Example](missing.md)
~~~
[Still fenced](missing.md)
~~~~
''')
        self.assertEqual(verifier.verify(self.root)[0], [])

    def test_reports_missing_documents_relative_paths_and_fragments(self):
        self.write('README.md', '''# Start
[Missing](docs/absent.md)
[Missing fragment](docs/features.md#absent)
[Local](#absent)
[Escapes root](../)
[Missing reference][ref]
[ref]: docs/absent.md
''')
        (self.root / 'docs/persona.md').unlink()
        errors, _ = verifier.verify(self.root)
        self.assertEqual(len(errors), 6, errors)
        self.assertIn('docs/persona.md: missing required file', errors)
        self.assertTrue(any(error.startswith('README.md:2: broken relative link') for error in errors))
        self.assertTrue(any(error.startswith('README.md:4: missing link anchor') for error in errors))
        self.assertTrue(any(error.startswith('README.md:7: broken relative link') for error in errors))

    def test_privacy_checks_ranges_urls_and_narrow_fixture_exceptions(self):
        findings = verifier.privacy_errors
        self.assertEqual(findings('a.txt', '/Us' + 'ers/sample/notes'), {'local user path'})
        for suffix in ('local', 'lan', 'internal', 'home.arpa'):
            self.assertEqual(findings('a.txt', f'//person@device.{suffix}.:8080/x'), {'internal host URL'})
        for address in ('10.0.' + '0.2', '172.31.' + '0.3', '192.168.' + '0.4', '100.127.' + '0.5'):
            self.assertEqual(findings('a.txt', address), {'private IPv4 range'})
        self.assertEqual(findings('a.txt', '172.32.0.3 192.0.2.1 127.0.0.1 https://example.internal.com/'), set())
        self.assertEqual(findings('tests/e2e_web_broker.py', '100.64.' + '0.1'), set())
        self.assertEqual(findings('tests/e2e_web_broker.py', '100.64.' + '0.2'), {'private IPv4 range'})
        self.assertEqual(findings('config/systemd/example.service', '100.64.' + '0.2'), set())

    def test_scans_index_or_export_and_validates_relative_symlink(self):
        for args in (['init', '-q'], ['add', '--', 'README.md']):
            subprocess.run(['git', *args], cwd=self.root, check=True, capture_output=True)
        self.write('untracked.txt', 'http://service.' + 'lan')
        alias = self.root / 'CLAUDE.md'
        alias.symlink_to('AGENTS.md')
        self.assertEqual(verifier.verify(self.root)[0], [])
        self.assertEqual(verifier.verify(self.root, public_tree=True)[0], ['untracked.txt: internal host URL'])
        alias.unlink()
        alias.symlink_to(self.root / 'AGENTS.md')
        self.assertIn('CLAUDE.md: expected a relative symlink to AGENTS.md', verifier.verify(self.root)[0])
        alias.unlink()
        self.assertIn('CLAUDE.md: expected a relative symlink to AGENTS.md', verifier.verify(self.root)[0])
        export = self.write('export/README.md', '# Export\n').parent
        for name in verifier.REQUIRED:
            self.write('export/' + name, '# Example\n')
        self.assertEqual(verifier.verify(export)[0], [])
