#!/usr/bin/env python3
"""Run with `python3 tests/rex_smoke.py` against an installed local Rex CLI."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote


CLI = Path(__file__).resolve().parents[1] / "rex-lebang" / "scripts" / "rex-lebang"
TIMEOUT = 10
SHELL_PROMPT = "rex-smoke-shell> "

# The script filename identifies this Python process as Claude to Rex. The
# ready file records its argv; the receipt file contains one JSON line per Enter.
AGENT = r'''
import json
import os
from pathlib import Path
import sys
import termios
import tty

if sys.argv[1:] == ["--help"]:
    print("usage: claude [--model NAME] [--effort LEVEL] [TASK]")
    sys.exit(0)

base = Path(__file__).parent.parent / os.environ["REX_BLOCK"].replace(":", "-")
fd = sys.stdin.fileno()
settings = termios.tcgetattr(fd)
begin, end = b"\x1b[200~", b"\x1b[201~"
try:
    tty.setraw(fd)
    os.write(1, b"\x1b[?2004hfixture ready\r\n")
    startup = base.with_suffix(".tmp")
    startup.write_text(json.dumps(sys.argv[1:]), encoding="utf-8")
    startup.rename(base.with_suffix(".argv"))
    pending = b""
    with base.with_suffix(".in").open("a", encoding="utf-8", buffering=1) as receipts:
        while True:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            pending += chunk
            # Enter submits the whole paste, even when it contains newlines.
            while pending.startswith(begin) and end in pending:
                message, rest = pending[len(begin):].split(end, 1)
                if not rest:
                    break
                if rest[:1] not in (b"\r", b"\n"):
                    raise ValueError(f"expected Enter after paste, received {rest!r}")
                receipts.write(json.dumps(message.decode("utf-8")) + "\n")
                pending = rest[1:]
            if pending and not (begin.startswith(pending) or pending.startswith(begin)):
                raise ValueError(f"expected bracketed paste, received {pending!r}")
finally:
    os.write(1, b"\x1b[?2004l")
    termios.tcsetattr(fd, termios.TCSANOW, settings)
'''


def check(condition, detail):
    if not condition:
        raise RuntimeError(detail)


def wait_for(description, probe):
    deadline = time.monotonic() + TIMEOUT
    while True:
        value = probe()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for {description}")
        time.sleep(0.1)


def run(argv, env, cwd, block=None, succeeds=True):
    scoped = dict(env)
    if block is not None:
        scoped["REX_BLOCK"] = block
    result = subprocess.run(argv, env=scoped, cwd=cwd, capture_output=True, encoding="utf-8",
                            errors="replace", timeout=TIMEOUT)
    if succeeds is not None:
        check((result.returncode == 0) == succeeds,
              f"{shlex.join(map(str, argv))}: exit {result.returncode}\n"
              f"stdout: {result.stdout!r}\nstderr: {result.stderr!r}")
    return result


def response(result):
    try:
        return json.loads(result.stdout)
    except ValueError as exc:
        raise RuntimeError(f"{result.args!r}: expected JSON, got {result.stdout!r}; "
                           f"stderr: {result.stderr!r}") from exc


def check_envelope(message, sender, text, kind):
    header, separator, body = message.partition("]\n")
    check(separator and body == text, f"Rex {kind} got {message!r}, expected exact body {text!r}")
    reply = r"\brex-lebang[\"']?\s+send\s+" + re.escape(sender) + r"\s+'your reply'"
    check(header.startswith(f"[Rex {kind} from {sender}. ") and "\n" not in header
          and re.search(reply, header) and "- via stdin" in header,
          f"Rex {kind} header lacks sender {sender} or its reply command: {header!r}")


def sibling_split(layout, first, second):
    split = layout.get("split")
    if not split:
        return False
    before, after = split["before"], split["after"]
    return ({before.get("block_id"), after.get("block_id")} == {first, second}
            or sibling_split(before, first, second) or sibling_split(after, first, second))


def exercise(rex, lebang, root, sessions, panes):
    a = response(rex("new", "smoke-a", "-c", root, "--shell=none", "--json",
                     "--", "/bin/sh", "-i"))
    session_a = a["session_id"]
    sessions.append(session_a)
    anchor = a["initial_windows"][0]
    shell = anchor["block_ids"][0]
    panes.append(shell)
    wait_for("the test shell prompt", lambda: SHELL_PROMPT.strip() in capture(rex, shell))

    b = response(rex("new", "smoke-b", "-c", root, "--keep-open", "--shell=none",
                     "--json", "--", root / "bin" / "claude"))
    session_b = b["session_id"]
    sessions.append(session_b)
    block_b = b["initial_windows"][0]["block_ids"][0]
    panes.append(block_b)
    block_a = response(rex("window", "new", "Manual", "-s", session_a, "-c", root,
                           "--keep-open", "--shell=none", "--json",
                           "--", root / "bin" / "claude"))["block_ids"][0]
    panes.append(block_a)

    def event_file(block, suffix):
        return root / (block.replace(":", "-") + suffix)

    def messages(block):
        path = event_file(block, ".in")
        if not path.exists():
            return []
        # The fixture may be mid-write when we read the last record.
        raw = path.read_text(encoding="utf-8")
        return [json.loads(line) for line in raw.split("\n")[:-1]]

    def bracketed_paste(block):
        modes = response(rex("block", "call", "-b", block, "modes"))["modes"]
        return any(mode["number"] == 2004 and not mode.get("ansi") and mode["set"]
                   for mode in modes)

    for block in (block_a, block_b):
        wait_for(f"fixture argv in {block}", lambda: event_file(block, ".argv").is_file())
        wait_for(f"bracketed paste in {block}", lambda: bracketed_paste(block))

    def listed(*args):
        entries = response(lebang("list", *args, block=block_a))
        check(isinstance(entries, list), f"list returned {entries!r}")
        return [(row["block_id"], row["session_id"], row["client"], row.get("self")) for row in entries]

    manual_a = (block_a, session_a, "claude", True)
    manual_b = (block_b, session_b, "claude", False)
    actual = listed()
    check(sorted(actual) == sorted([manual_a, manual_b]),
          f"Expected both manual Claude agents (and no shell), got {actual!r}")
    scoped = listed("--session", session_b)
    check(scoped == [manual_b], f"list --session {session_b} returned {scoped!r}")

    a_to_b = "甲 → 乙：你好🙂\n$HOME `literal` 'quote' \"double\" \\ | ; & [ ]\n末行"
    b_to_a = "乙 → 甲：收到！\n  Tab:\t$(literal) > < # * ?\n\n尾随空格  "
    for sender, receiver, text in ((block_a, block_b, a_to_b), (block_b, block_a, b_to_a)):
        sent = response(lebang("send", receiver, text, block=sender))
        check(sent.get("block_id") == receiver and sent.get("transport") == "terminal",
              f"send returned unexpected metadata: {sent!r}")
        received = wait_for(f"submitted message in {receiver}", lambda: messages(receiver))
        check(len(received) == 1, f"{receiver} got {len(received)} submissions: {received!r}")
        check_envelope(received[0], sender, text, "message")
    check(len(messages(block_a)) == 1 and len(messages(block_b)) == 1,
          "Cross-session send delivered extra messages")

    batch = [f"parallel {i}\n第二行" for i in range(3)]
    with ThreadPoolExecutor(max_workers=len(batch)) as pool:
        for result in pool.map(lambda text: lebang('send', block_b, text, block=block_a), batch):
            check(response(result)['transport'] == 'terminal', 'Concurrent send used an unexpected transport')
    wait_for('three independent submissions', lambda: len(messages(block_b)) >= 1 + len(batch))
    check(sorted(m.partition(']\n')[2] for m in messages(block_b)[1:]) == sorted(batch),
          'Concurrent submissions interleaved or duplicated their bodies')

    marker = "rex-smoke-unexpected-shell-input"
    rejected = lebang("send", shell, f"echo {marker}", block=block_b, succeeds=False)
    check("foreground" in (rejected.stderr + rejected.stdout).lower(),
          f"Shell rejection gave no foreground diagnostic: {rejected!r}")
    check(marker not in capture(rex, shell), "Shell rejection still typed into its TTY")

    task = "启动任务：保持中文\n保留 '$HOME' 与 $(literal) \\"
    started = response(lebang("start", "claude", "--model", "sonnet", "--effort", "high",
                              "--task", task, "--anchor", shell, block=block_b))
    new = started["block_id"]
    check(new not in panes, f"start returned an existing pane: {started!r}")
    layout = response(rex("session", "inspect", session_a, "--json"))
    check(any(sibling_split(layer["layout"], shell, new)
              for window in layout["windows"] if window["window_id"] == anchor["window_id"]
              for layer in window["layers"]),
          f"start pane {new} did not split anchor {shell} in {anchor['window_id']}: {layout!r}")
    panes.append(new)

    argv_path = event_file(new, ".argv")
    argv = wait_for(f"launch arguments for {new}",
                    lambda: argv_path.read_text(encoding="utf-8") if argv_path.exists() else "")
    argv = json.loads(argv)
    expected = ["--model", "sonnet", "--effort", "high"]
    check(len(argv) == 5 and argv[:4] == expected,
          f"{new} started with argv {argv!r}, expected {expected!r} followed by the task")
    check_envelope(argv[4], block_b, task, "task")

    anchored = response(lebang("start", "claude", "--anchor", new))
    anchored_id = anchored["block_id"]
    check(anchored_id not in panes, f"start without REX_BLOCK returned an existing pane: {anchored!r}")
    panes.append(anchored_id)


def capture(rex, block):
    return rex("capture", "-b", block, "--trim", "--unwrap").stdout


def smoke(root, rex_path):
    bin_dir = root / "bin"
    bin_dir.mkdir()
    fixture = bin_dir / "claude"
    fixture.write_text("#!/usr/bin/env python3\n" + AGENT, encoding="utf-8")
    fixture.chmod(0o700)
    (bin_dir / "python3").symlink_to(Path(sys.executable).resolve())
    config = root / "init.lua"
    config.touch()
    endpoint = "unix://" + quote(str(root / "rex.sock"))
    shim = bin_dir / "rex"
    rex_command = [rex_path, "--autostart=false", "-S", endpoint]
    shim.write_text(f'#!/bin/sh\nexec {shlex.join(rex_command)} "$@"\n', encoding="utf-8")
    shim.chmod(0o700)
    env = {
        "HOME": str(root), "XDG_CONFIG_HOME": str(root), "XDG_DATA_HOME": str(root),
        "XDG_STATE_HOME": str(root), "XDG_CACHE_HOME": str(root), "TMPDIR": str(root),
        "REX_LEBANG_LOCK_DIR": str(root / "locks"),
        "PATH": os.pathsep.join((str(bin_dir), "/usr/bin", "/bin")),
        "SHELL": "/bin/sh", "PS1": SHELL_PROMPT, "LANG": "C.UTF-8", "TERM": "xterm-256color",
        "REX_SERVER": endpoint, "REX_CONFIG": str(config),
    }

    def rex(*args, **kwargs):
        return run([*rex_command, *args], env, root, **kwargs)

    def lebang(*args, **kwargs):
        return run([CLI, *args], env, root, **kwargs)

    sessions, panes = [], []
    log_path = root / "server.log"
    with log_path.open("wb") as log:
        server = subprocess.Popen([rex_path, "server", "run", "--listen", endpoint,
                                   "--state-dir", root / "state", "--restore=false",
                                   "--config", config, "--log-level", "warn"], env=env,
                                  cwd=root, stdout=log, stderr=log, start_new_session=True)
        try:
            def ready():
                check(server.poll() is None, f"Private Rex server exited with {server.returncode}")
                result = rex("whoami", "--json", succeeds=None)
                return response(result) if result.returncode == 0 else None

            identity = wait_for("private Rex server", ready)
            check(identity.get("pid") == server.pid, f"Connected to a different server: {identity!r}")
            exercise(rex, lebang, root, sessions, panes)
        except Exception:
            for block in panes:
                for args in (("block", "call", "-b", block, "process"),
                             ("capture", "-b", block, "--trim", "--unwrap")):
                    try:
                        result = rex(*args, succeeds=None)
                        print(f"{block} {args[0]}: {result.stdout[-2000:]}{result.stderr}",
                              file=sys.stderr)
                    except (OSError, subprocess.SubprocessError) as exc:
                        print(f"Could not diagnose {block}: {exc}", file=sys.stderr)
            print(log_path.read_text(encoding="utf-8", errors="replace")[-4000:], file=sys.stderr)
            raise
        finally:
            try:
                for session in sessions:
                    try:
                        result = rex("kill", session, succeeds=None)
                        if result.returncode:
                            print(f"Could not close {session}: {result.stderr}", file=sys.stderr)
                    except (OSError, subprocess.SubprocessError) as exc:
                        print(f"Could not close {session}: {exc}", file=sys.stderr)
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=TIMEOUT)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait()


def interrupted(signum, frame):
    raise KeyboardInterrupt


def main():
    try:
        check(CLI.is_file() and os.access(CLI, os.X_OK), f"Expected an executable CLI at {CLI}")
        rex_path = shutil.which("rex")
        check(rex_path, "Rex CLI not found on PATH")
        signal.signal(signal.SIGTERM, interrupted)
        # The bound on Unix socket paths is much shorter than many macOS TMPDIRs.
        with tempfile.TemporaryDirectory(prefix="rex-smoke-", dir="/tmp") as directory:
            smoke(Path(directory), os.path.abspath(rex_path))
    except (Exception, KeyboardInterrupt) as exc:
        print(f"Rex smoke failed: {exc or 'interrupted'}", file=sys.stderr)
        return 1
    print("PASS: manual discovery, bidirectional cross-session paste, shell rejection, anchored start")
    return 0


if __name__ == "__main__":
    sys.exit(main())
