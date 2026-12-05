"""Shared tmux operations over a managed endpoint's existing SSH connection."""
import base64
import re
import shlex
import uuid

from endpoint_access import linux_exec


DEFAULT = 'default'
SESSION_NAME = re.compile(r'[\w-]{1,64}')


def target(session):
    if not isinstance(session, str) or not SESSION_NAME.fullmatch(session):
        raise ValueError('セッション名は64文字以内の英数字・文字・ハイフン・下線で指定してください')
    return '=' + session


def attach_command(session):
    return shlex.join(['exec', 'tmux', 'attach-session', '-t', target(session)])


async def sessions(manager, endpoint_id):
    result = await linux_exec(manager, endpoint_id,
        'command -v tmux >/dev/null || exit 127; '
        '(tmux has-session -t =default 2>/dev/null || '
        'tmux new-session -d -s default 2>/dev/null || tmux has-session -t =default) && '
        "tmux list-sessions -F '#{session_name}'", timeout=8)
    if result['exit_status'] == 127:
        return {'available': False, 'sessions': []}
    stdout = checked_output(result)
    names = (name for name in stdout.splitlines() if SESSION_NAME.fullmatch(name))
    return {'available': True, 'sessions': sorted(names, key=lambda name: (name != DEFAULT, name))}


def checked_output(result):
    if result['exit_status'] != 0:
        raise ValueError(result['stderr'].strip() or 'tmux 操作に失敗しました')
    return result['stdout']


async def create(manager, endpoint_id, session):
    target(session)
    command = shlex.join(['tmux', 'new-session', '-d', '-s', session])
    checked_output(await linux_exec(manager, endpoint_id, command, timeout=8))
    return {'session': session}


async def capture(manager, endpoint_id, session, lines=200):
    if type(lines) is not int or not 1 <= lines <= 500:
        raise ValueError('行数を1〜500で指定してください')
    command = shlex.join(['tmux', 'capture-pane', '-p', '-S', str(-lines), '-t', target(session) + ':'])
    output = checked_output(await linux_exec(manager, endpoint_id, command, timeout=8))
    return {'session': session, 'text': '\n'.join(output.splitlines()[-lines:]).rstrip('\n')}


async def send(manager, endpoint_id, session, text, enter=False):
    pane = target(session) + ':'
    if (not isinstance(text, str) or len(text) > 2048 or (text and not text.isprintable())
            or type(enter) is not bool or not (text or enter)):
        raise ValueError('表示可能な文字と Enter を指定してください')
    encoded = base64.b64encode(text.encode('utf-8')).decode('ascii')
    if len(encoded) > 2732:
        raise ValueError('入力は UTF-8 で2 KiBまでです')
    keys = shlex.join(['tmux', 'send-keys', '-t', pane, 'Enter'])
    if encoded:
        buffer = 'windows-console-' + uuid.uuid4().hex
        load = shlex.join(['tmux', 'load-buffer', '-b', buffer, '-'])
        paste = shlex.join(['paste-buffer', '-d', '-p', '-b', buffer, '-t', pane])
        command = f'printf %s {encoded} | base64 -d | {load} \\; {paste}'
        if enter:
            command += ' \\; ' + keys.removeprefix('tmux ')
    else:
        command = keys
    checked_output(await linux_exec(manager, endpoint_id, command, timeout=8))
    return {'session': session}
