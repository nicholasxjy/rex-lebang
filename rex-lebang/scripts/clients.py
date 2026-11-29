"""Interactive agent launch arguments and Rex foreground-process identification."""
from functools import lru_cache
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


# (executable, model flag, effort flag, task flag). Empty task flag = positional prompt.
CLIENTS = {
    'pi': ('pi', '--model', '--thinking', ''),
    'codex': ('codex', '--model', '-c', ''),
    'claude': ('claude', '--model', '--effort', ''),
    'grok': ('grok', '--model', '--reasoning-effort', ''),
    'antigravity': ('agy', '--model', '--effort', '--prompt-interactive'),
    'cursor': ('cursor-agent', '--model', None, ''),
    'opencode': ('opencode', '--model', '--variant', '--prompt'),
}

_IDENTIFY_PATTERNS = (
    ('grok', re.compile(r'/\.grok/downloads/grok-[^/]+$')),
    ('cursor', re.compile(
        r'/cursor-agent/versions/[^/]+/(?:index\.js|cursor-agent|agent)$'
        r'|/Caskroom/cursor-cli/[^/]+/(?:.*/)?(?:index\.js|cursor-agent|agent)$'
        r'|/Cursor\.app/Contents/Resources/app/bin/(?:cursor-agent|agent)$'
    )),
    ('opencode', re.compile(r'/@opencode-ai/[^/]+/bin/opencode$|/opencode-(?:darwin|linux)-[^/]+/bin/opencode$')),
    ('claude', re.compile(r'/(?:\.local/share/)?claude/versions/[^/]+$|/@anthropic-ai/claude-code/cli\.js$')),
    ('codex', re.compile(r'/@openai/codex/bin/codex(?:\.js)?$')),
    ('pi', re.compile(r'/@mariozechner/pi-coding-agent/dist/cli\.js$')),
)


def profiles():
    clients = CLIENTS.copy()
    config = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'rex-lebang/clients.json'
    if config.exists():
        try:
            records = json.loads(config.read_text(encoding='utf-8'))
        except json.JSONDecodeError as exc:
            raise ValueError(f'{config}: invalid JSON: {exc}') from None
        if not isinstance(records, dict):
            raise ValueError(f'{config}: expected a JSON object of client profiles')
        for key, profile in records.items():
            if (not re.fullmatch(r'[a-z][a-z0-9_-]*', key) or key in clients
                    or not isinstance(profile, dict) or set(profile) - {'executable', 'model', 'effort', 'task'}):
                raise ValueError(f'{config}: invalid or duplicate client {key!r}')
            exe = profile.get('executable', key)
            model_flag = profile.get('model')
            effort_flag = profile.get('effort')
            task_flag = profile.get('task')
            valid_flag = lambda f: isinstance(f, str) and re.fullmatch(r'--?[A-Za-z][\w-]*', f)
            if (not isinstance(exe, str) or not re.fullmatch(r'[\w.-]+', exe)
                    or any(f is not None and not valid_flag(f) for f in (model_flag, effort_flag))
                    or (task_flag is not None and task_flag != '' and not valid_flag(task_flag))):
                raise ValueError(f'{config}: expected an executable name and single option names for {key}')
            if exe in {p[0] for p in clients.values()} | {'agent', 'sh', 'bash', 'zsh', 'fish', 'node', 'python', 'python3', 'bun'}:
                raise ValueError(f'{config}: {exe} must identify a distinct interactive agent')
            clients[key] = (exe, model_flag, effort_flag, task_flag or '')
    return clients


def _probe_cursor_agent(candidate):
    try:
        text = help_text([candidate])
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return None
    return text if re.search(r'\bcursor[- ]agent\b', text, re.I) else None


@lru_cache(maxsize=64)
def _is_cursor_agent_path(path):
    return bool(_probe_cursor_agent(path))


def identify(fg, clients):
    if not fg or fg.get('user_id') != os.getuid():
        return None
    paths = [fg.get(k) or '' for k in ('script', 'invoked_path', 'path', 'argv0', 'name')]
    for path in paths:
        for client, profile in clients.items():
            if os.path.basename(path) == profile[0]:
                return client
    # Some launchers retain only a versioned binary or their package entry script.
    for path in paths:
        for client, pattern in _IDENTIFY_PATTERNS:
            if pattern.search(path):
                return client
    for key in ('invoked_path', 'path'):
        path = fg.get(key)
        if isinstance(path, str) and os.path.basename(path) == 'agent' and os.path.isabs(path) and os.path.isfile(path):
            if _is_cursor_agent_path(path):
                return 'cursor'
    return None


def help_text(command):
    argv = [*command, '--help']
    result = subprocess.run(argv, text=True, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
    if result.returncode == 0:
        return result.stdout
    with tempfile.TemporaryDirectory(prefix='rex-lebang-help-') as xdg:
        env = os.environ.copy()
        for var in ('XDG_CONFIG_HOME', 'XDG_DATA_HOME', 'XDG_STATE_HOME', 'XDG_CACHE_HOME'):
            env[var] = xdg
        retry = subprocess.run(argv, text=True, stdin=subprocess.DEVNULL, env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=10)
        if retry.returncode == 0:
            return retry.stdout
    raise RuntimeError(f'{command[0]}: could not read interactive CLI help')


def has_flag(help_output, flag):
    return bool(flag and re.search(r'(?<![\w-])' + re.escape(flag) + r'(?![\w-])', help_output))


def launch_args(client, clients, model, effort, task):
    exe, model_flag, effort_flag, task_flag = clients[client]
    if effort and not effort_flag and client != 'cursor':
        raise ValueError(f'{client} has no supported effort option')
    for name, value in [('model', model), ('effort', effort)]:
        if value is not None and (not value.strip() or value.startswith('-') or any(ord(c) < 32 for c in value)):
            raise ValueError(f'invalid {name} value')
    if effort is not None and not re.fullmatch(r'[\w.-]+', effort):
        raise ValueError('invalid effort value')
    executable = shutil.which(exe)
    cached_help = None
    if not executable and client == 'cursor':
        candidate = shutil.which('agent')
        if candidate:
            cached_help = _probe_cursor_agent(candidate)
            if cached_help is not None:
                executable = candidate
    if not executable:
        raise ValueError(f'{client}: {exe} is not installed on PATH')
    args = [os.path.abspath(executable)]
    options = (cached_help if cached_help is not None else help_text(args)) if model or effort or (task and task_flag) else ''
    if client == 'cursor' and effort:
        if 'effort=' not in options or not has_flag(options, '--model'):
            raise ValueError('this Cursor CLI does not advertise parameterized model effort')
        if not model:
            raise ValueError('Cursor effort requires an explicit --model and a single effort level')
        spec = re.fullmatch(r'([^\[\]]+)(?:\[([^\[\]]+)\])?', model)
        if not spec:
            raise ValueError('invalid Cursor model parameters')
        overrides = spec[2].split(',') if spec[2] else []
        if any(k.partition('=')[0].strip() == 'effort' for k in overrides):
            raise ValueError('set Cursor effort either in --model or with --effort')
        model = spec[1] + '[' + ','.join([*overrides, f'effort={effort}']) + ']'
        effort = None
    if client == 'opencode' and (model or effort) and not has_flag(options, '--model'):
        if not re.search(r'^\s*mini\s', options, re.M):
            raise ValueError('this opencode has no interactive model selector')
        args.append('mini')
        options = help_text(args)
        if effort:
            if not model or '#' in model or '#' in effort:
                raise ValueError('opencode mini requires --model provider/model and one unambiguous effort variant')
            model = f'{model}#{effort}'
            effort = None
    for name, flag, value in [('model', model_flag, model), ('effort', effort_flag, effort), ('task', task_flag, task)]:
        if value is None:
            continue
        if name == 'task' and not flag:
            args.append(value)
            continue
        if not has_flag(options, flag):
            raise ValueError(f'{client}: installed interactive CLI lacks a supported {name} option')
        if client == 'codex' and name == 'effort':
            value = 'model_reasoning_effort=' + json.dumps(value)
        args.extend([flag, value])
    return args
