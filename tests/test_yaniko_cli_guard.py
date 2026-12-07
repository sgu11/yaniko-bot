"""Exercise the actual CLI gate used inside the shared flock."""
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


SOURCE = Path(__file__).resolve().parents[1] / 'scripts/yaniko/control.sh'
GATE = re.search(r'flock -n "\$runtime/yaniko-bot-turn.lock" bash -c \'(.*?)\' yaniko-bot-cli',
                 SOURCE.read_text(), re.S).group(1)


class CLIGuardTests(unittest.TestCase):
    def test_resident_receipt_container_and_failed_probe_block_launch(self):
        for state in ('idle', 'receipt', 'receipt2', 'dangling_receipt', 'container', 'probe_failed'):
            with self.subTest(state=state), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                owner = root / 'owner'
                owner2 = root / 'owner2'
                if state == 'receipt':
                    owner.write_text('synthetic ownership nonce')
                elif state == 'receipt2':
                    owner2.write_text('synthetic second-stack nonce')
                elif state == 'dangling_receipt':
                    owner.symlink_to(root / 'missing')
                docker = root / 'docker'
                docker.write_text('#!/bin/sh\nprintf "%s" "$PROBE_RESULT"\nexit "$PROBE_EXIT"\n')
                docker.chmod(0o700)
                env = dict(os.environ, PATH=directory + ':' + os.environ['PATH'],
                           PROBE_RESULT='resident' if state == 'container' else '',
                           PROBE_EXIT='1' if state == 'probe_failed' else '0')
                result = subprocess.run(['bash', '-c', GATE, 'yaniko-bot-cli', str(owner), str(owner2),
                                         'printf', '%s', 'literal $(not-a-command)'],
                                        env=env, capture_output=True, text=True, timeout=3)
                if state == 'idle':
                    self.assertEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, 'literal $(not-a-command)')
                else:
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(result.stdout, '')


if __name__ == '__main__':
    unittest.main()
