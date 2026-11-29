"""Native delivery to an identified local Rex foreground process."""

import http.client
import json
import os
from pathlib import Path
import re
import shutil
import socket
import stat
import struct
import subprocess
import sys
from contextlib import ExitStack
from typing import Optional
from urllib.parse import unquote


_UUID = re.compile(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}')
_LABEL = re.compile(r'[A-Z]{3}-[0-9]')
_CLAIM = re.compile(rf'({_LABEL.pattern})(?:\.[0-9]+)?\.peer')
_SOCKET = re.compile(r'[0-9a-f]{24}\.sock')
_PI_LIMIT = 64 * 1024
_SOCKET_TIMEOUT = 1.5
_DELIVERY_TIMEOUT = 15.0
_CODEX_VALUE_FLAGS = {
    '-c', '--config', '--enable', '--disable', '--remote', '--remote-auth-token-env',
    '-i', '--image', '-m', '--model', '--local-provider', '-p', '--profile',
    '-s', '--sandbox', '-C', '--cd', '--add-dir', '-a', '--ask-for-approval',
}


def _block_call(rex_json, block, method):
    return rex_json('block', 'call', '-s', block, '-b', block, method)


def _local_block(rex_json, block, host):
    info = rex_json('block', 'inspect', '-s', block, block, '--json').get('block')
    return isinstance(info, dict) and info.get('block_id') == block and info.get('host_id') == host


def _matches_foreground(process, program):
    if not isinstance(process, dict):
        return False
    pid = process.get('pid')
    if type(pid) is not int or pid <= 0 or process.get('user_id') != os.getuid():
        return False
    for key in ('script', 'invoked_path', 'path', 'argv0', 'name'):
        value = process.get(key)
        if isinstance(value, str) and os.path.basename(value) == program:
            return True
    return False


def _foreground(rex_json, block, program):
    process = _block_call(rex_json, block, 'process').get('foreground')
    return process if _matches_foreground(process, program) else None


def _same_process(a, b):
    return (isinstance(a, dict) and isinstance(b, dict)
            and a.get('pid') == b.get('pid')
            and a.get('user_id') == b.get('user_id')
            and a.get('name') == b.get('name'))


def _records(rex_json, block, method):
    try:
        records = _block_call(rex_json, block, method).get('records')
    except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError):
        return None
    if not isinstance(records, list) or any(not isinstance(item, dict) for item in records):
        return None
    return records


def _owns(record, foreground):
    owner = record.get('owner')
    name = foreground.get('name')
    return (isinstance(name, str) and bool(name) and isinstance(owner, dict)
            and type(owner.get('pid')) is int and owner['pid'] == foreground['pid']
            and owner.get('name') == name)


def _codex_target(rex_json, block, foreground):
    records = _records(rex_json, block, 'program_resume_records')
    if records is None:
        return None
    matches = [record for record in records if record.get('program') == 'codex' and _owns(record, foreground)]
    if len(matches) != 1:
        return None
    command = matches[0].get('command')
    if not isinstance(command, list) or not command or any(not isinstance(arg, str) for arg in command):
        return None
    if os.path.basename(command[0]) != 'codex':
        return None
    args = command[1:]
    endpoints = []
    positionals = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            positionals.extend(args[index + 1:])
            break
        if arg == '--remote':
            if index + 1 >= len(args):
                return None
            endpoints.append(args[index + 1])
            index += 2
        elif arg.startswith('--remote='):
            endpoints.append(arg.split('=', 1)[1])
            index += 1
        elif arg in _CODEX_VALUE_FLAGS:
            if index + 1 >= len(args):
                return None
            index += 2
        elif arg.startswith('-'):
            index += 1
        else:
            positionals.append(arg)
            index += 1
    if len(endpoints) != 1:
        return None
    endpoint = endpoints[0]
    if (len(positionals) == 2 and positionals[0] == 'resume' and _UUID.fullmatch(positionals[1])
            and endpoint.startswith('unix:///') and '\0' not in endpoint):
        return positionals[1].lower(), endpoint
    return None


def _darwin_unix_paths(*pids):
    try:
        result = subprocess.run(
            ['/usr/sbin/lsof', '-nP', '-a', '-p', ','.join(map(str, pids)), '-U', '-F0pfn'],
            capture_output=True, timeout=3,
        )
    except (OSError, subprocess.TimeoutExpired):
        return set()
    if result.returncode:
        return set()
    paths = set()
    owners = {str(pid).encode() for pid in pids}
    owner = None
    for line in result.stdout.split(b'\x00\n'):
        fields = {field[:1]: field[1:] for field in line.split(b'\x00') if field}
        if b'p' in fields:
            owner = fields[b'p']
        name = fields.get(b'n', b'')
        if owner in owners and fields.get(b'f', b'').isdigit() and name.startswith(b'/'):
            paths.add(os.path.realpath(os.fsdecode(name)))
    return paths


def _linux_unix_paths(pid):
    proc = Path(f'/proc/{pid}')
    sockets = set()
    try:
        for fd in (proc / 'fd').iterdir():
            try:
                sockets.add(os.readlink(fd))
            except FileNotFoundError:
                continue
        names = (proc / 'net/unix').read_text(errors='surrogateescape').split('\n')
    except OSError:
        return set()
    paths = set()
    for line in names:
        fields = line.split(maxsplit=7)
        if len(fields) == 8 and f'socket:[{fields[6]}]' in sockets and fields[7].startswith('/'):
            paths.add(os.path.realpath(fields[7]))
    return paths


def _send_codex(rex_json, block, foreground, text):
    target = _codex_target(rex_json, block, foreground)
    if not target or '\0' in text:
        return None
    thread, endpoint = target
    executable = shutil.which('codex')
    process_path = foreground.get('path')
    if not executable or not isinstance(process_path, str):
        return None
    try:
        executable = str(Path(executable).resolve(strict=True))
        if not os.path.samefile(executable, process_path):
            return None
        help_result = subprocess.run([executable, 'queue', '--help'], stdin=subprocess.DEVNULL,
                                     capture_output=True, timeout=3)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    if help_result.returncode or any(flag not in help_result.stdout for flag in (
            b'--thread', b'--message', b'--remote', b'unix://')):
        return None
    uid = os.getuid()
    raw_path = endpoint[len('unix://'):]
    decoded = unquote(raw_path)
    if '\0' in decoded:
        return None
    path = Path(raw_path)
    if not path.exists() and decoded != raw_path:
        path = Path(decoded)
    if (_codex_target(rex_json, block, foreground) != target
            or not _same_process(_foreground(rex_json, block, 'codex'), foreground)
            or not _private_directory(path.parent, uid) or not _owned_socket(path, uid)):
        return None
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(_SOCKET_TIMEOUT)
            sock.connect(str(path))
            _, peer_uid = _peer_identity(sock)
            if peer_uid != uid:
                return None
    except OSError:
        return None
    # Pass the same explicit endpoint from the foreground process's resume record.
    message = ['--message=' + text] if text.startswith('-') else ['--message', text]
    try:
        result = subprocess.run([executable, 'queue', '--thread', thread, *message, '--remote', endpoint],
                                stdin=subprocess.DEVNULL, capture_output=True, timeout=15)
    except (FileNotFoundError, PermissionError):
        return None
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise RuntimeError('Codex queue did not acknowledge delivery') from None
    if result.returncode:
        raise RuntimeError(f'Codex queue exited with status {result.returncode}')
    return 'codex-queue'


def _private_directory(path, uid):
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and info.st_uid == uid and info.st_mode & 0o077 == 0


def _owned_socket(path, uid):
    try:
        info = path.lstat()
    except OSError:
        return False
    return stat.S_ISSOCK(info.st_mode) and info.st_uid == uid


def _pi_registrations(uid):
    user_run = Path(f'/run/user/{uid}')
    if sys.platform == 'linux' and _private_directory(user_run, uid):
        directory = user_run / 'pi-caller'
    else:
        directory = Path(f'/tmp/pi-caller-{uid}')
    if not _private_directory(directory, uid):
        return []
    try:
        claims = list(directory.iterdir())
    except FileNotFoundError:
        return []
    registrations = []
    for claim in claims:
        match = _CLAIM.fullmatch(claim.name)
        if not match:
            continue
        try:
            claim_info = claim.lstat()
            if not stat.S_ISLNK(claim_info.st_mode) or claim_info.st_uid != uid:
                continue
            name = os.readlink(claim)
            if not _SOCKET.fullmatch(name):
                continue
            path = directory / name
            if _owned_socket(path, uid):
                registrations.append((match[1], path))
        except FileNotFoundError:
            continue
    return registrations


def _peer_identity(sock):
    if sys.platform == 'linux':
        credentials = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize('@iII'))
        pid, uid, _ = struct.unpack('@iII', credentials)
    else:
        # Darwin's SOL_LOCAL, LOCAL_PEERPID and LOCAL_PEERCRED.
        pid = sock.getsockopt(0, 2)
        version, uid = struct.unpack_from('@II', sock.getsockopt(0, 1, 256))
        if version != 0:
            raise OSError('Unknown Darwin peer credential format')
    return pid, uid


def _pi_label(connection, label):
    try:
        connection.request('GET', '/')
        with connection.getresponse() as response:
            data = response.read(_PI_LIMIT + 1)
            if response.status != 200 or len(data) > _PI_LIMIT:
                return False
        peer = json.loads(data)
    except (OSError, http.client.HTTPException, ValueError):
        return False
    if (not isinstance(peer, dict) or not isinstance(peer.get('label'), str)
            or not _LABEL.fullmatch(peer['label']) or not isinstance(peer.get('cwd'), str)):
        return False
    return peer['label'] == label


def _send_pi(rex_json, target_block, target, source_block, source, text):
    uid = os.getuid()
    pids = (source['pid'], target['pid'])
    if pids[0] == pids[1]:
        return None
    registrations = set(_pi_registrations(uid))
    if not registrations:
        return None
    if sys.platform == 'darwin':
        paths = _darwin_unix_paths(*pids)
    else:
        paths = _linux_unix_paths(pids[0]) | _linux_unix_paths(pids[1])
    matches = {pid: [] for pid in pids}
    with ExitStack() as sockets:
        for label, path in registrations:
            if os.path.realpath(path) not in paths:
                continue
            with ExitStack() as probe:
                sock = probe.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                sock.settimeout(_SOCKET_TIMEOUT)
                try:
                    sock.connect(str(path))
                    pid, peer_uid = _peer_identity(sock)
                except (FileNotFoundError, ConnectionRefusedError):
                    continue
                except OSError:
                    return None
                if peer_uid == uid and pid in matches:
                    matches[pid].append((label, sock))
                    sockets.enter_context(probe.pop_all())
        if any(len(matches[pid]) != 1 for pid in pids):
            return None
        (sender, source_sock), (recipient, target_sock) = [matches[pid][0] for pid in pids]
        if sender == recipient or any(sum(name == label for name, _ in registrations) != 1
                                      for label in (sender, recipient)):
            return None
        body = json.dumps({'from': sender, 'text': text}, ensure_ascii=False, separators=(',', ':'))
        body = body.encode('utf-8', errors='backslashreplace')
        if len(body) > _PI_LIMIT:
            return None
        connections = []
        for label, sock in ((sender, source_sock), (recipient, target_sock)):
            connection = http.client.HTTPConnection('localhost', timeout=_SOCKET_TIMEOUT)
            sockets.callback(connection.close)
            connection.sock = sock
            connection.auto_open = False
            if not _pi_label(connection, label):
                return None
            connections.append(connection)
        source_connection, target_connection = connections
        if (source_connection.sock is None or target_connection.sock is None
                or not _same_process(_foreground(rex_json, source_block, 'pi'), source)
                or not _same_process(_foreground(rex_json, target_block, 'pi'), target)):
            return None
        labels = {sender, recipient}
        current = {(label, path) for label, path in _pi_registrations(uid) if label in labels}
        if current != {(label, path) for label, path in registrations if label in labels}:
            return None
        # Write on the same connection that authenticated the recipient.
        try:
            target_connection.sock.settimeout(_DELIVERY_TIMEOUT)
            target_connection.timeout = _DELIVERY_TIMEOUT
            target_connection.request('POST', '/', body=body, headers={'Content-Type': 'application/json'})
            with target_connection.getresponse() as response:
                if response.status != 204:
                    raise RuntimeError(f'Pi Caller did not acknowledge delivery (HTTP {response.status})')
        except (OSError, http.client.HTTPException):
            raise RuntimeError('Pi Caller did not acknowledge delivery') from None
    return 'pi-caller'


def try_native(target_client, target_block, target_pid, source_block, text, rex_json,
               location=None, target_fg=None, target_local=False) -> Optional[str]:
    """Return the accepted transport or None when terminal delivery is safe to try."""
    if (target_client not in ('codex', 'pi') or sys.platform not in ('darwin', 'linux')
            or type(target_pid) is not int or target_pid <= 0 or not text.strip()):
        return None
    if location is None:
        location = rex_json('whoami', '--json')
    principal = location.get('principal')
    host = location.get('host_id')
    if (not isinstance(principal, dict) or principal.get('transport') != 'unix'
            or principal.get('uid') != os.getuid() or not host):
        return None
    if not target_local and not _local_block(rex_json, target_block, host):
        return None
    if target_fg is not None:
        target = target_fg if _matches_foreground(target_fg, target_client) else None
    else:
        target = _foreground(rex_json, target_block, target_client)
    if not target or target['pid'] != target_pid:
        return None
    if target_client == 'codex':
        return _send_codex(rex_json, target_block, target, text)
    if (not source_block or source_block == target_block or source_block != location.get('block_id')
            or not _local_block(rex_json, source_block, host)):
        return None
    source = _foreground(rex_json, source_block, 'pi')
    if not source:
        return None
    return _send_pi(rex_json, target_block, target, source_block, source, text)
