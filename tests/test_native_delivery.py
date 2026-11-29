import http.server
import json
import os
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'rex-lebang/scripts'))
import native_delivery


class _UnixHTTPServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _make_pi_server(sock_path, label, get_status=200, get_body=None, post_status=204, received=None):
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'

        def log_message(self, format, *args):
            pass

        def do_GET(self):
            payload = get_body if get_body is not None else json.dumps({'label': label, 'cwd': '/repo'}).encode()
            self.send_response(get_status)
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = self.rfile.read(length)
            if received is not None:
                received.append((self.headers.get('Content-Type'), json.loads(body)))
            self.send_response(post_status)
            self.send_header('Content-Length', '0')
            self.end_headers()

    Path(sock_path).unlink(missing_ok=True)
    server = _UnixHTTPServer(str(sock_path), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server


class NativeDeliveryTests(unittest.TestCase):
    def test_codex_target_parses_flags_and_rejects_invalid_commands(self):
        uid_thread = '01234567-89ab-cdef-0123-456789abcdef'
        fg = {'pid': 10, 'name': 'codex'}
        cases = [
            (['codex', 'resume', uid_thread, '--remote', 'unix:///tmp/c.sock'], (uid_thread, 'unix:///tmp/c.sock')),
            (['codex', '--model', 'gpt-5.4', '-c', 'model_reasoning_effort="high"', '--no-alt-screen',
              '--remote=unix:///tmp/Application%20Support/c.sock', 'resume', uid_thread.upper()],
             (uid_thread, 'unix:///tmp/Application%20Support/c.sock')),
            (['codex', 'resume', uid_thread, '-m', 'gpt-5.4', '--remote', 'unix:///tmp/c.sock'],
             (uid_thread, 'unix:///tmp/c.sock')),
            (['codex', 'fork', uid_thread, '--remote', 'unix:///tmp/c.sock'], None),
            (['codex', 'resume', '--last', '--remote', 'unix:///tmp/c.sock'], None),
            (['codex', '--model', 'resume', '--remote', 'unix:///tmp/c.sock'], None),
            (['codex', 'resume', uid_thread, '--remote', 'unix:///a.sock', '--remote', 'unix:///b.sock'], None),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                records = {'records': [{'program': 'codex', 'owner': {'pid': 10, 'name': 'codex'}, 'command': command}]}
                self.assertEqual(native_delivery._codex_target(lambda *_: records, 'block:1', fg), expected)

        # Read-only failure must return None rather than raising RuntimeError.
        self.assertIsNone(native_delivery._codex_target(lambda *_: (_ for _ in ()).throw(RuntimeError('boom')), 'block:1', fg))
        self.assertIsNone(native_delivery._codex_target(lambda *_: {'records': [{'program': 'codex', 'owner': {'pid': 10, 'name': 'codex'}, 'command': 'bad'}]}, 'block:1', fg))

    def test_send_codex_with_percent_encoded_socket_path(self):
        uid = os.getuid()
        thread = '01234567-89ab-cdef-0123-456789abcdef'
        with tempfile.TemporaryDirectory(prefix='nd-codex-', dir='/tmp') as root:
            root_path = Path(root)
            sock_dir = root_path / 'Application Support'
            sock_dir.mkdir(mode=0o700)
            sock_path = sock_dir / 'codex.sock'
            server = socketserver.UnixStreamServer(str(sock_path), socketserver.BaseRequestHandler)
            thread_srv = threading.Thread(target=server.serve_forever, daemon=True)
            thread_srv.start()
            try:
                fake_codex = root_path / 'codex'
                args_file = root_path / 'codex_args.json'
                fake_codex.write_text(
                    '#!/usr/bin/env python3\n'
                    'import json, os, sys\n'
                    'if sys.argv[1:] == ["queue", "--help"]:\n'
                    '    print("--thread --message --remote unix://")\n'
                    '    sys.exit(0)\n'
                    f'open({str(args_file)!r}, "w").write(json.dumps(sys.argv[1:]))\n'
                    'sys.exit(int(os.environ.get("FAKE_CODEX_EXIT", "0")))\n',
                    encoding='utf-8',
                )
                fake_codex.chmod(0o700)
                endpoint = 'unix://' + quote(str(sock_path))
                fg = {'pid': 200, 'user_id': uid, 'name': 'codex', 'path': str(fake_codex)}
                resume = {'records': [{'program': 'codex', 'owner': {'pid': 200, 'name': 'codex'},
                                       'command': [str(fake_codex), '-m', 'gpt-5.4', 'resume', thread, '--remote', endpoint]}]}

                def fake_rex(*args):
                    if args[-1] == 'program_resume_records':
                        return resume
                    if args[-1] == 'process':
                        return {'foreground': fg}
                    raise AssertionError(args)

                with patch('native_delivery.shutil.which', return_value=str(fake_codex)), \
                        patch('native_delivery._peer_identity', return_value=(200, uid)):
                    self.assertEqual(native_delivery._send_codex(fake_rex, 'block:target', fg, '-dash message'), 'codex-queue')
                    recorded = json.loads(args_file.read_text(encoding='utf-8'))
                    self.assertEqual(recorded, ['queue', '--thread', thread, '--message=-dash message', '--remote', endpoint])

                with patch('native_delivery.shutil.which', return_value=str(fake_codex)), \
                        patch('native_delivery._peer_identity', return_value=(200, uid)), \
                        patch.dict(os.environ, {'FAKE_CODEX_EXIT': '2'}):
                    with self.assertRaisesRegex(RuntimeError, 'exited with status 2'):
                        native_delivery._send_codex(fake_rex, 'block:target', fg, 'hello')
            finally:
                server.shutdown()
                server.server_close()

    def test_send_pi_read_fallback_and_write_error(self):
        uid = os.getuid()
        with tempfile.TemporaryDirectory(prefix='nd-pi-', dir='/tmp') as root:
            root_path = Path(root)
            root_path.chmod(0o700)
            s_sock = root_path / 'aaaaaaaaaaaaaaaaaaaaaaaa.sock'
            t_sock = root_path / 'bbbbbbbbbbbbbbbbbbbbbbbb.sock'
            received = []
            s_srv = _make_pi_server(s_sock, 'SRC-1')
            t_srv = _make_pi_server(t_sock, 'DST-2', received=received)
            src_fg = {'pid': 301, 'user_id': uid, 'name': 'node', 'argv0': 'pi'}
            dst_fg = {'pid': 302, 'user_id': uid, 'name': 'node', 'argv0': 'pi'}

            def fake_rex(*args):
                block = args[3]
                if block == 'block:src':
                    return {'foreground': src_fg}
                if block == 'block:dst':
                    return {'foreground': dst_fg}
                raise AssertionError(args)

            def fake_peer(sock):
                peer = sock.getpeername()
                return (301, uid) if peer == str(s_sock) else (302, uid)

            regs = [('SRC-1', s_sock), ('DST-2', t_sock)]
            real_paths = {os.path.realpath(s_sock), os.path.realpath(t_sock)}
            try:
                with patch('native_delivery._pi_registrations', return_value=regs), \
                        patch('native_delivery._darwin_unix_paths', return_value=real_paths), \
                        patch('native_delivery._linux_unix_paths', return_value=real_paths), \
                        patch('native_delivery._peer_identity', side_effect=fake_peer):
                    result = native_delivery._send_pi(fake_rex, 'block:dst', dst_fg, 'block:src', src_fg, 'ping')
                self.assertEqual(result, 'pi-caller')
                self.assertEqual(received, [('application/json', {'from': 'SRC-1', 'text': 'ping'})])
            finally:
                s_srv.shutdown()
                s_srv.server_close()
                t_srv.shutdown()
                t_srv.server_close()

            # Read-only GET failure must return None (safe terminal fallback).
            s_srv = _make_pi_server(s_sock, 'SRC-1')
            t_srv = _make_pi_server(t_sock, 'DST-2', get_status=500, get_body=b'oops')
            try:
                with patch('native_delivery._pi_registrations', return_value=regs), \
                        patch('native_delivery._darwin_unix_paths', return_value=real_paths), \
                        patch('native_delivery._linux_unix_paths', return_value=real_paths), \
                        patch('native_delivery._peer_identity', side_effect=fake_peer):
                    self.assertIsNone(native_delivery._send_pi(fake_rex, 'block:dst', dst_fg, 'block:src', src_fg, 'ping'))
            finally:
                s_srv.shutdown()
                s_srv.server_close()
                t_srv.shutdown()
                t_srv.server_close()

            # POST failure must raise RuntimeError (never repeat via terminal).
            s_srv = _make_pi_server(s_sock, 'SRC-1')
            t_srv = _make_pi_server(t_sock, 'DST-2', post_status=500)
            try:
                with patch('native_delivery._pi_registrations', return_value=regs), \
                        patch('native_delivery._darwin_unix_paths', return_value=real_paths), \
                        patch('native_delivery._linux_unix_paths', return_value=real_paths), \
                        patch('native_delivery._peer_identity', side_effect=fake_peer):
                    with self.assertRaisesRegex(RuntimeError, 'HTTP 500'):
                        native_delivery._send_pi(fake_rex, 'block:dst', dst_fg, 'block:src', src_fg, 'ping')
            finally:
                s_srv.shutdown()
                s_srv.server_close()
                t_srv.shutdown()
                t_srv.server_close()


if __name__ == '__main__':
    unittest.main()