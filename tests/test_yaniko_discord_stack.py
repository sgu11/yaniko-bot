"""Second-server stack isolation; no containers, sockets, or credentials touched."""
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = str(ROOT / 'scripts/yaniko')


def load_stack(name, filename, env):
    spec = importlib.util.spec_from_file_location(name, ROOT / 'scripts/yaniko' / filename)
    module = importlib.util.module_from_spec(spec)
    with patch.dict(os.environ, env, clear=False):
        for key in ('HERMES_DISCORD_STACK', 'HERMES_DISCORD_WORKER_SOCK',
                    'HERMES_DISCORD_CONTROL_SOCK', 'HERMES_DISCORD_PEER_FILE'):
            os.environ.pop(key, None)
        os.environ.update(env)
        spec.loader.exec_module(module)
    return module


class WorkerStackTests(unittest.TestCase):
    def test_stack_two_selects_isolated_names(self):
        worker = load_stack('stack_worker_two', 'discord-worker.py', {'HERMES_DISCORD_STACK': '2'})
        self.assertEqual(worker.LOCK_PATH, '/run/user/1003/yaniko-bot-turn-2.lock')
        self.assertEqual(worker.OWNER_PATH, '/run/user/1003/yaniko-bot-discord-resident-2.owner')
        self.assertEqual(worker.CONTAINER, 'yaniko-bot-discord-turn-2')
        self.assertEqual(worker.MEMORY_NAME, 'discord-memory-2')
        args = worker.launch_args('f' * 32)
        self.assertIn('--env', args)
        self.assertIn('HERMES_DISCORD_MEMORY_NAME=discord-memory-2', args)
        self.assertIn('yaniko-bot-discord-turn-2', args)

    def test_unknown_stack_fails_closed(self):
        with self.assertRaises(ValueError):
            load_stack('stack_worker_bad', 'discord-worker.py', {'HERMES_DISCORD_STACK': 'x'})


class TurnMemoryTests(unittest.TestCase):
    def test_memory_escape_fails_closed(self):
        turn = load_stack('stack_turn_probe', 'discord-turn.py', {})
        with patch.dict(os.environ, {'HERMES_DISCORD_MEMORY_NAME': '../escape'}):
            with self.assertRaises(turn.TurnFailure):
                turn.memory_dir()
        with patch.dict(os.environ, {'HERMES_DISCORD_MEMORY_NAME': ''}):
            with self.assertRaises(turn.TurnFailure):
                turn.memory_dir()


if __name__ == '__main__':
    unittest.main()
