import base64
from contextlib import ExitStack, nullcontext
import hashlib
import importlib.util
import os
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT/'scripts/yaniko'))
import model_profiles as profiles

def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT/'scripts/yaniko'/filename)
    result = importlib.util.module_from_spec(spec); spec.loader.exec_module(result)
    return result

switch = load('switch', 'switch-model.py')
proxy = load('profiles_proxy', 'model-proxy.py')

class ProfileTests(unittest.TestCase):
    def test_unknown_or_expanded_selection_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            p = Path(directory)/'selection.json'
            self.assertEqual(profiles.SELECTABLE_PROFILES, ('deepseek', 'deepseek-fast', 'astra', 'ember', 'helium'))
            self.assertEqual(load('apply_settings', 'apply-profile.py').PROFILES['model'], profiles.SELECTABLE_PROFILES)
            for alias in profiles.SELECTABLE_PROFILES:
                p.write_text(json.dumps({'profile': alias}))
                self.assertEqual(profiles.selected_profile(p)['name'], alias)
            for value in ({'profile':'other'}, {'profile':'deepseek','host':'attacker'}, [],
                          {'profile':'muse'}, {'profile':'mimo'}, {'profile':'astra-fast'}, {'profile':[]}):
                p.write_text(json.dumps(value))
                with self.assertRaises(ValueError):profiles.selected_profile(p)

    def test_all_profiles_render_only_model_and_reasoning_settings(self):
        text = (ROOT/'config/yaniko/config.yaml').read_text()
        before, rest = text.split('model:\n', 1)
        original_tail = rest[rest.index('terminal:\n'):]
        for name, profile in profiles.PROFILES.items():
            rendered = switch.render_config(text, name)
            head, tail = rendered.split('terminal:\n', 1)
            expected_tail = original_tail.replace('  reasoning_effort: low\n',
                                                 '  reasoning_effort: ' + profile.get('effort', 'low') + '\n')
            self.assertEqual('terminal:\n'+tail, expected_tail)
            self.assertTrue(head.startswith(before+'model:\n'))
            fields = dict(line.strip().split(': ', 1) for line in head.split('model:\n',1)[1].splitlines())
            expected = {k: str(v).lower() if isinstance(v,bool) else v for k,v in profiles.model_config(profile).items()}
            self.assertEqual(fields, expected)
            self.assertEqual(switch.render_config(rendered, name), rendered)

    def test_header_contract_depends_on_fixed_profile(self):
        for name, profile in profiles.PROFILES.items():
            with self.subTest(name=name), patch.object(proxy, 'PROFILE', {'name': name, **profile}):
                incoming={'User-Agent':'Hermes/fixture','x-opencode-session':'synthetic','Authorization':'attacker','Host':'attacker'}
                headers=proxy.upstream_headers(incoming,'fixture')
                self.assertEqual(headers['Authorization'],'Bearer fixture')
                self.assertNotIn('Host',headers)
                if profile['provider'] == 'opencode-go':
                    self.assertEqual(headers['x-opencode-session'],'synthetic')
                    for user_agent in ('HermesAgent/fixture', 'Yaniko-Bot-Verify/fixture'):
                        verified = proxy.upstream_headers(dict(incoming, **{'User-Agent': user_agent}), 'fixture')
                        self.assertEqual(verified['User-Agent'], user_agent)
                    with self.assertRaises(ValueError):proxy.upstream_headers({},'fixture')
                else:
                    self.assertNotIn('x-opencode-session',headers)
                    self.assertEqual(proxy.upstream_headers({},'fixture')['User-Agent'],'yaniko-bot/2026.9.11')


class SwitchRollbackTests(unittest.TestCase):
    def setUp(self):
        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        self.root = Path(cleanup.enter_context(tempfile.TemporaryDirectory()))
        self.apply = load('apply_profile', 'apply-profile.py')
        self.targets = {source: str(self.root / Path(source).name)
                        for source in self.apply.TARGETS['model']}
        for target in self.targets.values():
            Path(target).write_bytes(b'previous')
            Path(target).chmod(0o640)
        previous = hashlib.sha256(b'previous').hexdigest()
        new = hashlib.sha256(b'new').hexdigest()
        self.payload = {'kind': 'model', 'profile': 'deepseek', 'commit': 'f' * 40, 'previous_commit': 'e' * 40,
                        'image': 'fixture@sha256:fixture',
                        'files': {source: {'old_sha256': previous, 'new_sha256': new,
                                           'content': base64.b64encode(b'new').decode()}
                                  for source in self.targets},
                        'manifest': {source: {'targets': [target], 'sha256': new}
                                     for source, target in self.targets.items()}}
        for name, value in (('TARGETS', {'model': self.targets}), ('RECEIPT_ROOT', self.root),
                            ('turn_locks', lambda stacks: nullcontext()),
                            ('worker_stacks', lambda: (1, 2, 3)),
                            ('protected_file', lambda path: Path(path).lstat()),
                            ('run', lambda *args: 'sha256:fixture arm64 linux')):
            cleanup.enter_context(patch.object(self.apply, name, value))
        self.stop = cleanup.enter_context(patch.object(self.apply, 'stop'))
        self.boot = cleanup.enter_context(patch.object(self.apply, 'boot', side_effect=self.boot_checked))
        self.replace = os.replace

    def boot_checked(self, stacks, receipt, *, image=False, verify):
        self.assertEqual(stacks, (1, 2, 3))
        self.assertTrue((receipt / 'receipt.json').is_file())
        verify()
        return {'seconds': 1}

    def assert_old(self):
        for target in self.targets.values():
            self.assertEqual(Path(target).read_bytes(), b'previous')
            self.assertEqual(Path(target).stat().st_mode & 0o777, 0o640)

    def test_second_replace_failure_rolls_back_first_file(self):
        def replace(source, target):
            if target == str(self.root / 'model-profile.json'):
                raise OSError('second planned replacement failed')
            self.replace(source, target)
        with patch.object(self.apply.os, 'replace', side_effect=replace):
            result = self.apply.apply_locked(self.payload)
        self.assertFalse(result['ok'])
        self.assertTrue(result['rolled_back'])
        self.assertEqual(self.stop.call_count, 2)
        self.boot.assert_called_once()
        self.assert_old()
        self.assertFalse((self.root / self.apply.PENDING_NAME).exists())

    def test_interrupted_publish_blocks_next_switch_and_can_recover(self):
        def replace(source, target):
            if target == str(self.root / 'model-profile.json'):
                raise KeyboardInterrupt()
            self.replace(source, target)
        with patch.object(self.apply.os, 'replace', side_effect=replace):
            with self.assertRaises(KeyboardInterrupt):
                self.apply.apply_locked(self.payload)
        self.assertEqual((self.root / 'config.yaml').read_bytes(), b'new')
        self.assertEqual(self.apply.apply_locked(dict(self.payload, check=True))['error'], 'recovery_required')
        receipt = self.apply.pending_receipt() / 'receipt.json'
        original = receipt.read_bytes()
        record = json.loads(original)
        record['files'] = {source.replace('config/yaniko/', 'config/other-layout/', 1): entry
                           for source, entry in record['files'].items()}
        receipt.write_text(json.dumps(record))
        self.assertEqual(self.apply.apply_locked({'recover': True})['error'], 'recovery_required')
        self.assertEqual((self.root / 'config.yaml').read_bytes(), b'new')
        self.boot.assert_not_called()
        receipt.write_bytes(original)
        self.boot.side_effect = OSError('restored boot also failed')
        self.assertEqual(self.apply.apply_locked({'recover': True})['error'], 'recovery_required')
        self.assertTrue((self.root / self.apply.PENDING_NAME).exists())
        self.boot.side_effect = self.boot_checked
        self.assertTrue(self.apply.apply_locked({'recover': True})['rolled_back'])
        self.assertFalse(self.apply.apply_locked({'recover': True})['rolled_back'])
        self.assert_old()

    def test_staging_failure_never_drains_and_preflight_rejects_mixed_state(self):
        with patch.object(self.apply, 'stage', side_effect=OSError('staging failed')):
            with self.assertRaises(OSError):
                self.apply.apply_locked(self.payload)
        self.stop.assert_not_called()
        self.assert_old()
        (self.root / 'config.yaml').write_bytes(b'new')
        result = self.apply.apply_locked(dict(self.payload, check=True))
        self.assertEqual(result['error'], 'mixed_profile_requires_inspection')
        self.stop.assert_not_called()

if __name__=='__main__':unittest.main()
