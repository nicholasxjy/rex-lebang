import fcntl
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

scripts = Path(__file__).resolve().parents[1] / 'rex-lebang/scripts'
sys.path.insert(0, str(scripts))
loader = SourceFileLoader('lebang', str(scripts / 'rex-lebang'))
cli = module_from_spec(spec_from_loader(loader.name, loader))
loader.exec_module(cli)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.lock_dir = tempfile.TemporaryDirectory(prefix='lebang-locks-')
        self.env_patch = patch.dict(os.environ, {'REX_LEBANG_LOCK_DIR': self.lock_dir.name})
        self.env_patch.start()

    def tearDown(self):
        self.env_patch.stop()
        self.lock_dir.cleanup()

    def test_terminal_controls_are_rejected_before_delivery(self):
        for invalid in ('\x1b[201~\r', 'a\x03b', '\rcommand', '   '):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                cli.envelope('sender', invalid, 'message')
        msg = cli.envelope('sender', 'line 1\r\nline 2\t', 'message')
        header, sep, body = msg.partition(']\n')
        self.assertEqual(sep, ']\n')
        self.assertEqual(body, 'line 1\nline 2\t')
        self.assertIn("'your reply'", header)
        self.assertIn('- via stdin', header)
        self.assertIn('do not reply just to acknowledge', header)
        task = cli.envelope('sender', 'check `status` $HOME', 'task')
        self.assertTrue(task.startswith('[Rex task from sender.'))
        self.assertIn("]\ncheck `status` $HOME", task)

    def test_uncertain_native_delivery_is_never_repeated_via_terminal(self):
        target = 'block:00000000-0000-0000-0000-000000000001'
        fg = dict(pid=123, argv0='pi', user_id=os.getuid())
        with patch.object(cli, 'foreground', return_value=fg), \
                patch.object(cli, 'try_native', side_effect=RuntimeError('no acknowledgement')), \
                patch.object(cli, 'rex') as input_command:
            with self.assertRaisesRegex(RuntimeError, 'no acknowledgement'):
                cli.deliver(cli.profiles(), 'source', target, 'exactly once')
            input_command.assert_not_called()

    def test_replaced_foreground_cannot_receive_enter_after_paste(self):
        target = 'block:00000000-0000-0000-0000-000000000002'
        fg = dict(pid=123, argv0='claude', user_id=os.getuid())
        modes = {'modes': [{'name': 'bracketed_paste', 'set': True}]}
        with patch.object(cli, 'foreground', side_effect=[fg, fg, dict(fg, pid=124, argv0='sh')]), \
                patch.object(cli, 'block_call', side_effect=[{'records': []}, {'canonical': False}, modes]), \
                patch.object(cli, 'rex') as input_command:
            with self.assertRaisesRegex(RuntimeError, 'foreground agent changed'):
                cli.deliver(cli.profiles(), 'source', target, 'hello')
            self.assertEqual([call.args[0] for call in input_command.call_args_list], ['api'])

    def test_nullable_rex_fields_do_not_crash_delivery(self):
        target = 'block:00000000-0000-0000-0000-000000000003'
        fg = dict(pid=123, name='claude', argv0='claude', user_id=os.getuid())
        status = {'records': [{'owner': None, 'state': 'blocked'}]}
        modes = {'modes': None}
        with patch.object(cli, 'foreground', return_value=fg), \
                patch.object(cli, 'block_call', side_effect=[status, {'canonical': False}, modes]), \
                patch.object(cli, 'rex') as input_command:
            with self.assertRaisesRegex(RuntimeError, 'no paste mode enabled'):
                cli.deliver(cli.profiles(), 'source', target, 'single line')
            input_command.assert_not_called()

    def test_blocked_status_after_paste_aborts_enter(self):
        target = 'block:00000000-0000-0000-0000-000000000004'
        fg = dict(pid=123, name='claude', argv0='claude', user_id=os.getuid())
        ok_status = {'records': []}
        blocked_status = {'records': [{'owner': {'pid': 123, 'name': 'claude'}, 'state': 'blocked'}]}
        modes = {'modes': [{'name': 'bracketed_paste', 'set': True}]}
        with patch.object(cli, 'foreground', return_value=fg), \
                patch.object(cli, 'block_call', side_effect=[ok_status, {'canonical': False}, modes, blocked_status]), \
                patch.object(cli, 'rex') as input_command:
            with self.assertRaisesRegex(RuntimeError, 'prompt requiring attention'):
                cli.deliver(cli.profiles(), 'source', target, 'hello')
            self.assertEqual([call.args[0] for call in input_command.call_args_list], ['api'])

    def test_non_local_host_id_is_rejected_before_delivery(self):
        target = 'block:00000000-0000-0000-0000-000000000005'
        location = {'host_id': 'local-host', 'block_id': 'source'}
        remote_inspect = {'block': {'block_id': target, 'host_id': 'remote-host'}}
        with patch.object(cli, 'rex_json', return_value=remote_inspect), \
                patch.object(cli, 'foreground') as fg_mock:
            with self.assertRaisesRegex(ValueError, 'not on this local Rex host'):
                cli.deliver(cli.profiles(), 'source', target, 'hello', location=location)
            fg_mock.assert_not_called()

    def test_send_lock_times_out_when_held(self):
        target = 'block:00000000-0000-0000-0000-000000000006'
        lock_file = Path(self.lock_dir.name) / target
        with lock_file.open('a') as holder:
            fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with self.assertRaisesRegex(RuntimeError, 'timed out waiting'):
                    with cli.send_lock(target, timeout=0.05):
                        pass
            finally:
                fcntl.flock(holder, fcntl.LOCK_UN)

    def test_list_agents_resilience_host_filter_and_self_flag(self):
        uid = os.getuid()
        b1 = 'block:00000000-0000-0000-0000-000000000011'
        b2 = 'block:00000000-0000-0000-0000-000000000012'
        b_remote = 'block:00000000-0000-0000-0000-000000000013'

        def fake_rex_json(*args):
            if args[0] == 'ls':
                return {'sessions': [
                    {'session_id': 's1', 'label': 'one'},
                    {'session_id': 's_closed', 'label': 'closed'},
                ]}
            if args[:3] == ('block', 'ls', '-s'):
                if args[3] == 's_closed':
                    raise RuntimeError('session not found')
                return {'blocks': [
                    {'block_id': b1, 'creator_name': 'com.superlogical.terminal', 'host_id': 'h1', 'label': 'a'},
                    {'block_id': b2, 'creator_name': 'com.superlogical.terminal', 'host_id': 'h1', 'label': 'b'},
                    {'block_id': b_remote, 'creator_name': 'com.superlogical.terminal', 'host_id': 'h2', 'label': 'r'},
                ]}
            raise AssertionError(f'unexpected rex_json call: {args}')

        def fake_fg(bid):
            if bid == b1:
                return {'pid': 1, 'user_id': uid, 'name': 'pi', 'cwd': '/p1'}
            if bid == b2:
                return {'pid': 2, 'user_id': uid, 'name': 'claude', 'cwd': '/p2'}
            raise AssertionError(f'unexpected foreground call: {bid}')

        with patch.object(cli, 'rex_json', side_effect=fake_rex_json), \
                patch.object(cli, 'foreground', side_effect=fake_fg):
            agents = cli.list_agents(cli.profiles(), None, host_id='h1', current_block=b1)
        self.assertEqual(agents, [
            {'block_id': b1, 'session_id': 's1', 'session': 'one', 'label': 'a', 'client': 'pi', 'cwd': '/p1', 'self': True},
            {'block_id': b2, 'session_id': 's1', 'session': 'one', 'label': 'b', 'client': 'claude', 'cwd': '/p2', 'self': False},
        ])


if __name__ == '__main__':
    unittest.main()
