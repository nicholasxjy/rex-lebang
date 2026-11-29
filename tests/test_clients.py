import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'rex-lebang/scripts'))
import clients


class ClientTests(unittest.TestCase):
    def setUp(self):
        clients._is_cursor_agent_path.cache_clear()

    def tearDown(self):
        clients._is_cursor_agent_path.cache_clear()

    @patch('clients.shutil.which', side_effect=lambda exe: '/bin/' + exe)
    @patch('clients.help_text', return_value='--model --thinking --effort --reasoning-effort -c --prompt-interactive')
    def test_launch_options(self, _help, _which):
        for client, flags in {
            'pi': ['--thinking', 'high'], 'claude': ['--effort', 'high'],
            'codex': ['-c', 'model_reasoning_effort="high"'], 'grok': ['--reasoning-effort', 'high'],
            'antigravity': ['--effort', 'high', '--prompt-interactive'], 'cursor': [],
        }.items():
            with self.subTest(client=client):
                args = clients.launch_args(client, clients.CLIENTS, 'model', 'high' if flags else None, 'the task')
                self.assertEqual(args[1:], ['--model', 'model', *flags, 'the task'])

    @patch('clients.shutil.which', return_value='/bin/opencode')
    def test_opencode_interactive_variants(self, _which):
        for help_outputs, expected in [
            (['--model --variant --prompt'], ['--model', 'p/m', '--variant', 'high']),
            (['  mini    Interactive', '--model --prompt'], ['mini', '--model', 'p/m#high']),
        ]:
            with patch('clients.help_text', side_effect=help_outputs):
                self.assertEqual(clients.launch_args('opencode', clients.CLIENTS, 'p/m', 'high', 'task')[1:],
                                 [*expected, '--prompt', 'task'])

    def test_unsupported_options_and_alias_collision(self):
        with patch('clients.shutil.which', return_value='/bin/cursor-agent'), patch('clients.help_text', return_value='--model M'):
            with self.assertRaisesRegex(ValueError, 'does not advertise'):
                clients.launch_args('cursor', clients.CLIENTS, 'model', 'high', None)
        with patch('clients.shutil.which', return_value='/bin/cursor-agent'), patch('clients.help_text', return_value='--model m[effort=high]'):
            self.assertEqual(clients.launch_args('cursor', clients.CLIENTS, 'm[context=1m]', 'high', None),
                             ['/bin/cursor-agent', '--model', 'm[context=1m,effort=high]'])
        with patch('clients.shutil.which', side_effect=lambda exe: '/bin/agent' if exe == 'agent' else None), \
                patch('clients.help_text', return_value='Grok Build TUI\nworker   Run as a Cursor private worker'):
            with self.assertRaisesRegex(ValueError, 'not installed'):
                clients.launch_args('cursor', clients.CLIENTS, 'model', None, None)
        with patch('clients.shutil.which', side_effect=lambda exe: '/bin/agent' if exe == 'agent' else None), \
                patch('clients.help_text', side_effect=RuntimeError('broken agent')):
            with self.assertRaisesRegex(ValueError, 'not installed'):
                clients.launch_args('cursor', clients.CLIENTS, 'model', None, None)
        with patch('clients.shutil.which', side_effect=lambda exe: '/bin/agent' if exe == 'agent' else None), \
                patch('clients.help_text', return_value='Cursor Agent\n--model m[effort=high]') as help_mock:
            args = clients.launch_args('cursor', clients.CLIENTS, 'm', 'high', None)
            self.assertEqual(args, ['/bin/agent', '--model', 'm[effort=high]'])
            self.assertEqual(help_mock.call_count, 1)
        with patch('clients.shutil.which', return_value='/bin/pi'), patch('clients.help_text', return_value='--thinking-other'):
            with self.assertRaisesRegex(ValueError, 'lacks a supported effort'):
                clients.launch_args('pi', clients.CLIENTS, None, 'high', None)
        self.assertIsNone(clients.identify({'argv0': 'agent', 'user_id': os.getuid()}, clients.CLIENTS))
        self.assertEqual(clients.identify({'argv0': 'agent', 'user_id': os.getuid(),
                                          'path': '/home/me/.grok/downloads/grok-1.0-linux'}, clients.CLIENTS), 'grok')

    def test_effort_flexibility_and_validation(self):
        with patch('clients.shutil.which', return_value='/bin/codex'), \
                patch('clients.help_text', return_value='--model -c'):
            self.assertEqual(clients.launch_args('codex', clients.CLIENTS, None, 'max', None),
                             ['/bin/codex', '-c', 'model_reasoning_effort="max"'])
            with self.assertRaisesRegex(ValueError, 'invalid effort'):
                clients.launch_args('codex', clients.CLIENTS, None, 'high low', None)
            with self.assertRaisesRegex(ValueError, 'invalid effort'):
                clients.launch_args('codex', clients.CLIENTS, None, 'high#fast', None)

    def test_identify_versioned_and_probed_binaries(self):
        uid = os.getuid()
        self.assertEqual(clients.identify({'path': '/Users/me/.local/share/claude/versions/2.1.326', 'user_id': uid}, clients.CLIENTS), 'claude')
        self.assertEqual(clients.identify({'path': '/opt/homebrew/Caskroom/cursor-cli/2026.1/agent', 'user_id': uid}, clients.CLIENTS), 'cursor')
        with tempfile.TemporaryDirectory() as root:
            agent_bin = Path(root) / 'agent'
            agent_bin.write_text('#!/bin/sh\n', encoding='utf-8')
            with patch('clients.help_text', return_value='Cursor Agent CLI'):
                self.assertEqual(clients.identify({'path': str(agent_bin), 'user_id': uid}, clients.CLIENTS), 'cursor')
            clients._is_cursor_agent_path.cache_clear()
            with patch('clients.help_text', return_value='Grok Build TUI'):
                self.assertIsNone(clients.identify({'path': str(agent_bin), 'user_id': uid}, clients.CLIENTS))

    def test_help_text_retries_with_isolated_xdg_and_devnull_stdin(self):
        first = subprocess.CompletedProcess(['opencode', '--help'], 1, stdout='EEXIST ~/.config/opencode')
        second = subprocess.CompletedProcess(['opencode', '--help'], 0, stdout='Usage: opencode')
        with patch('clients.subprocess.run', side_effect=[first, second]) as run_mock:
            self.assertEqual(clients.help_text(['/bin/opencode']), 'Usage: opencode')
        self.assertEqual(run_mock.call_count, 2)
        self.assertEqual(run_mock.call_args_list[0].kwargs['stdin'], subprocess.DEVNULL)
        self.assertEqual(run_mock.call_args_list[1].kwargs['stdin'], subprocess.DEVNULL)
        retry_env = run_mock.call_args_list[1].kwargs['env']
        self.assertEqual(retry_env['XDG_CONFIG_HOME'], retry_env['XDG_DATA_HOME'])

    def test_added_profile_for_launch_and_discovery(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {'XDG_CONFIG_HOME': root}):
            config = Path(root) / 'rex-lebang/clients.json'
            config.parent.mkdir()
            config.write_text('{bad json', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, str(config)):
                clients.profiles()
            config.write_text(json.dumps({'worker': {'executable': 'worker-cli', 'model': '-m', 'task': ''}}))
            profiles = clients.profiles()
            self.assertEqual(clients.identify({'script': '/test/worker-cli', 'user_id': os.getuid()}, profiles), 'worker')
            with patch('clients.shutil.which', return_value='/bin/worker-cli'), patch('clients.help_text', return_value='-m MODEL'):
                self.assertEqual(clients.launch_args('worker', profiles, 'test', None, 'hello'),
                                 ['/bin/worker-cli', '-m', 'test', 'hello'])


if __name__ == '__main__':
    unittest.main()
