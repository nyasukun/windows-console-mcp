"""Expose a narrow set of Chrome extension commands on a private Unix socket."""
import asyncio
import json
import os
import signal
import socket
import sys
from contextlib import suppress
from pathlib import Path
from urllib.parse import urlsplit

COMMANDS = {'Extensions.getExtensions', 'Extensions.loadUnpacked',
            'Extensions.uninstall', 'Extensions.triggerAction'}
ROOT = Path('/endpoint/home/extensions')
SOCKET = Path('/endpoint/socket/ext.sock')
GPU_READY = SOCKET.with_name('browser-gpu.ready')


def saved_extensions():
    profile = ROOT.parent / 'chrome/Default'
    paths = {}
    for name in ('Preferences', 'Secure Preferences'):
        try:
            prefs = json.loads((profile / name).read_text())
        except (OSError, ValueError):
            continue
        for ident, entry in prefs.get('extensions', {}).get('settings', {}).items():
            path = Path(entry.get('path', '')).resolve()
            if path.parent == ROOT and (path / 'manifest.json').is_file():
                paths[ident] = str(path) if not entry.get('disable_reasons') else None
    return paths


async def main():
    SOCKET.unlink(missing_ok=True)
    saved = saved_extensions()
    parent, child = socket.socketpair()
    command = sys.argv[1:]
    gpu_enabled = os.environ.get('ENDPOINT_CHROME_GPU') == '1'
    if gpu_enabled:
        command[1:1] = ['--enable-gpu', '--ozone-platform=headless', '--use-gl=angle', '--use-angle=vulkan',
                         '--enable-features=Vulkan', '--disable-vulkan-surface',
                         '--disable-software-rasterizer']
    try:
        pid = os.posix_spawnp(command[0], command, os.environ, file_actions=[
            (os.POSIX_SPAWN_DUP2, child.fileno(), 3), (os.POSIX_SPAWN_DUP2, child.fileno(), 4),
        ])
    finally:
        child.close()
    loop = asyncio.get_running_loop()
    pipe = None
    force_stop = None

    def terminate():
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)

    def stop():
        nonlocal force_stop
        if pipe is None or pipe.is_closing():
            terminate()
        elif force_stop is None:
            pipe.write(b'{"id":0,"method":"Browser.close"}\0')
            force_stop = loop.call_later(5, terminate)

    for name in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(name, stop)
    wait = asyncio.create_task(asyncio.to_thread(os.waitpid, pid, 0))
    try:
        chrome, pipe = await asyncio.open_connection(sock=parent, limit=1024 * 1024)
        lock = asyncio.Lock()
        sequence = 0
        restored = asyncio.Event()
        permission_lock = asyncio.Lock()
        permissions = {}

        async def execute(method, params):
            nonlocal sequence
            async with lock:
                sequence += 1
                pipe.write(json.dumps(dict(id=sequence, method=method, params=params)).encode() + b'\0')
                await pipe.drain()
                while True:
                    result = json.loads((await chrome.readuntil(b'\0'))[:-1])
                    if result.get('id') == sequence:
                        return result

        if gpu_enabled:
            async with asyncio.timeout(12):
                for _ in range(30):
                    info = await execute('SystemInfo.getInfo', {})
                    renderer = info.get('result', {}).get('gpu', {}).get('auxAttributes', {}).get('glRenderer', '')
                    if 'NVIDIA' in renderer and 'SwiftShader' not in renderer:
                        break
                    await asyncio.sleep(.2)
                else:
                    raise RuntimeError(f'NVIDIA Chrome renderer unavailable: {renderer!r}')
                print(f'Chrome GPU renderer: {renderer}', flush=True)
                GPU_READY.touch()

        async def reply(writer, result):
            writer.write(json.dumps(result).encode() + b'\n')
            await writer.drain()

        async def media_lease(reader, writer, params):
            channel = params['channel']
            if channel not in ('camera', 'microphone'):
                raise ValueError('マイクまたはカメラを指定してください')
            async with asyncio.timeout(10):
                target = await execute('Target.getTargetInfo', {'targetId': params['tab_id']})
                info = target.get('result', {}).get('targetInfo', {})
                url = urlsplit(info.get('url', ''))
                if (info.get('type') != 'page' or url.scheme not in ('http', 'https') or not url.hostname
                        or url.username is not None or url.password is not None):
                    raise ValueError('対象のサイトをChromeタブで開いてください')
                origin = f'{url.scheme}://{url.netloc}'
                if params.get('origin', origin) != origin:
                    raise ValueError('ページを確認してからデバイスを接続してください')
                request = {'origin': origin, 'permission': {'name': channel}}
                key = (origin, channel)
                async with permission_lock:
                    if key not in permissions:
                        granted = await execute('Browser.setPermission', dict(request, setting='granted'))
                        if 'error' in granted:
                            raise ValueError(granted['error']['message'])
                    permissions[key] = permissions.get(key, 0) + 1
            try:
                await reply(writer, {'result': {}})
                await reader.read(1)
            finally:
                async with permission_lock:
                    permissions[key] -= 1
                    if not permissions[key]:
                        del permissions[key]
                        with suppress(OSError, EOFError, TimeoutError, ValueError):
                            async with asyncio.timeout(5):
                                await execute('Browser.setPermission', dict(request, setting='prompt'))

        async def handle(reader, writer):
            try:
                async with asyncio.timeout(20):
                    await restored.wait()
                    request = json.loads(await reader.readline())
                    method, params = request['method'], request['params']
                    if method == 'Media.lease':
                        result = None
                    elif method in COMMANDS:
                        if method == 'Extensions.loadUnpacked':
                            path = Path(params['path']).resolve()
                            if not path.is_relative_to(ROOT) or path == ROOT:
                                raise ValueError('Invalid extension path')
                        result = await execute(method, params)
                    else:
                        raise ValueError('Unsupported method')
                if result is None:
                    await media_lease(reader, writer, params)
                else:
                    await reply(writer, result)
            except (ValueError, KeyError, TypeError, OSError, EOFError, TimeoutError) as exc:
                with suppress(OSError):
                    await reply(writer, {'error': {'message': str(exc) if isinstance(exc, ValueError)
                                                  else 'Chromeに接続できません'}})
            finally:
                writer.close()

        server = await asyncio.start_unix_server(handle, path=SOCKET, limit=65536)
        SOCKET.chmod(0o600)
        async with server:
            try:
                if saved:
                    async with asyncio.timeout(12):
                        result = await execute('Extensions.getExtensions', {})
                        loaded = {entry['id'] for entry in result['result']['extensions']}
                        for ident, path in saved.items():
                            if path and ident not in loaded:
                                await execute('Extensions.loadUnpacked', {'path': path})
            except (ValueError, KeyError, OSError, EOFError, TimeoutError):
                print('Unable to restore saved unpacked extensions', file=sys.stderr)
            finally:
                restored.set()
            _, status = await asyncio.shield(wait)
            return os.waitstatus_to_exitcode(status)
    finally:
        SOCKET.unlink(missing_ok=True)
        if gpu_enabled:
            GPU_READY.unlink(missing_ok=True)
        if force_stop is not None:
            force_stop.cancel()
        if not wait.done():
            terminate()
            await wait


if __name__ == '__main__':
    raise SystemExit(asyncio.run(main()))
