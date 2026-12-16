"""Deliver browser uploads and published MCP transfers through the VM's guest-only NIC."""
import asyncio
from contextlib import suppress
import errno
import json
import re
import shutil

from aiohttp import web

import transfers
from qmp import SocketReplaced


def windows_filename(name):
    try:
        transfers.filename(name)
    except ValueError:
        raise ValueError('フォルダーを含まないファイル名を指定してください。') from None
    stem = name.split('.', 1)[0].rstrip(' ')
    if (name.endswith((' ', '.')) or len(name.encode('utf-16-le')) > 510
            or re.search(r'[<>:"|?*]', name)
            or re.fullmatch(r'CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³]', stem, re.I)):
        raise ValueError('Windows で使用できないファイル名です。')
    return name


def error(status, message):
    return web.json_response({'error': message}, status=status)


async def deliver(request, shared, token, bridge):
    """The owner of the slot decides when to discard it. MCP URLs stay available."""
    state, monitor = shared['state'], shared['monitor']
    store = state / 'transfers'
    if not isinstance(token, str):
        raise ValueError('転送 ID を指定してください。')
    if monitor.identity is None:
        return error(409, 'VM を起動し、Windows にサインインしてください。')
    with transfers.locked(token, store=store) as (slot, info):
        if info['direction'] != 'to_vm' or not (slot / 'payload').is_file():
            raise ValueError('公開済みの Windows 向けファイルを指定してください。')
        name = windows_filename(info['name'])
        size = info['size']
        sessions = request.app['console_sessions']
        monitor.check_socket()
        network = await sessions.guest_server(request, state, monitor)
        if network['guest_network'] != 'attached':
            return error(409, '転送用 NIC を接続するには Windows をシャットダウンしてから VM を起動してください。')
        host = sessions.guests[state][1].host
        url = transfers.describe(token, store=store, host=host)['url']
        message = json.dumps(dict(name=name, size=size, url=url), ensure_ascii=False)
        # Serialize COM1, but keep QMP mouse and keyboard input usable during a large download.
        async with shared['input_lock']:
            if shared.get('downloading'):
                return error(409, '別のファイルを Windows に転送中です。')
            shared['downloading'] = True
        try:
            path = await bridge('download', message, state, monitor.check_socket)
        except ValueError as exc:
            if str(exc) == 'Unsupported operation':
                return error(409, 'Windows の補助ツールを更新してください。最新版の CONSOLE_TOOLS から install.cmd を実行してください。')
            return error(409, 'Windows にファイルを保存できませんでした。ダウンロード先と空き容量を確認してください。')
        finally:
            shared.pop('downloading', None)
        if not path:
            return error(503, 'Windows の保存先を確認できませんでした。')
        return web.json_response(dict(name=name, size=size, path=path))


async def upload(request, bridge):
    """Stream a raw File into a private, short-lived transfer slot."""
    if request.content_type != 'application/octet-stream' or 'Content-Encoding' in request.headers:
        return error(415, 'ファイルをバイナリ形式で送信してください。')
    size = request.content_length
    if size is None:
        return error(411, 'ファイルサイズを指定してください。')
    names = request.query.getall('filename', [])
    if len(names) != 1:
        return error(400, 'ファイル名を1つ指定してください。')
    try:
        name = windows_filename(names[0])
    except ValueError as exc:
        return error(400, str(exc))
    sessions = request.app['console_sessions']
    try:
        shared = sessions.get(request.match_info['vm_id'])
    except web.HTTPNotFound:
        return error(404, '指定された VM が見つかりません。')
    monitor, state = shared['monitor'], shared['state']
    if monitor.identity is None:
        return error(409, 'VM を起動し、Windows にサインインしてください。')
    store = state / 'transfers'
    try:
        if size > shutil.disk_usage(state).free:
            return error(507, 'ホストの空き容量が不足しています。')
        with sessions.manager.edit():
            monitor.check_socket()
            token = transfers.create('to_vm', name, size, store=store)
        try:
            with transfers.locked(token, exclusive=True, store=store) as (slot, _):
                with (slot / 'partial').open('wb') as out:
                    async for block in request.content.iter_chunked(transfers.CHUNK):
                        await asyncio.to_thread(out.write, block)
            transfers.publish(token, store=store)
            return await deliver(request, shared, token, bridge)
        finally:
            # A VM deletion during upload may already have removed the whole store.
            with suppress(ValueError, FileNotFoundError):
                transfers.discard(token, store=store)
    except SocketReplaced:
        return error(409, 'VM が再起動されました。再接続してください。')
    except TimeoutError:
        return error(503, 'Windows の応答がありません。サインインして CONSOLE_TOOLS の install.cmd を確認してください。')
    except (RuntimeError, ValueError, KeyError):
        return error(409, 'VM または転送の状態が変更されました。再確認してください。')
    except OSError as exc:
        if exc.errno in (errno.ENOSPC, errno.EDQUOT, errno.EFBIG):
            return error(507, 'ホストの空き容量またはファイルサイズの上限に達しました。')
        return error(503, 'Windows の補助ツールに接続できません。サインイン状態を確認してください。')
