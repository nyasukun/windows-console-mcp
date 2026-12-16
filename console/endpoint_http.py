"""Web sessions for container Chrome and an SSH PTY."""
import asyncio
import base64
import json
import subprocess
import tempfile
from contextlib import suppress
from datetime import datetime, timedelta, timezone

import aiohttp
import asyncssh
import grpc
from aiohttp import web

import android_access
import android_apk
import endpoint_access as access
import endpoint_media as media
import browser_extensions as extensions
import linux_tmux
from control_config import ROOT
from stream_utils import until_closed
from endpoint_walkthrough import CHROME_TAB_SCOPE, ENDPOINT_SCOPE, EndpointWalkthroughs


ENDPOINT_ADMIN = web.AppKey('endpoint_admin')
CHROME_PICKER = (ROOT / 'chrome_picker.js').read_text(encoding='utf-8')


async def install_chrome_picker(browser, session=None):
    # Page.enable covers later navigations. runImmediately covers existing documents.
    await browser.send('Page.enable', {}, session=session)
    await browser.send('Page.addScriptToEvaluateOnNewDocument', {
        'worldName': 'windows-console-picker', 'source': CHROME_PICKER, 'runImmediately': True,
    }, session=session)
    # Chrome may render an embedded form in a separate process. Attach only
    # to descendant frames, without pausing their page loads.
    await browser.send('Target.setAutoAttach', {
        'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True, 'filter': [{'type': 'iframe'}],
    }, session=session)


async def send_android_frames(source, send_frame):
    # Send the first image immediately. While sending or waiting for the next
    # 30 Hz slot, retain only the newest image, even if the display goes idle.
    frames = aiter(source)
    async for frame in frames:
        if frame.image:
            break
    else:
        return

    pending = None
    changed = asyncio.Event()

    async def collect():
        nonlocal pending
        try:
            async for update in frames:
                if update.image:
                    pending = update
                    changed.set()
        finally:
            changed.set()

    loop = asyncio.get_running_loop()
    reader = asyncio.create_task(collect())
    try:
        while frame is not None:
            deadline = loop.time() + 1 / 30
            await send_frame(frame)
            if not reader.done():
                await changed.wait()
            delay = deadline - loop.time()
            if pending is not None and delay > 0:
                await asyncio.sleep(delay)
            frame, pending = pending, None
            changed.clear()
        await reader
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)


def viewport_options(event):
    width = access.bounded_int(event, 'width', 0, 3840)
    height = access.bounded_int(event, 'height', 0, 2160)
    if not width or not height:
        raise ValueError('表示領域の幅と高さを指定してください')
    return dict(width=width, height=height, deviceScaleFactor=1, mobile=False)


def install(app, manager):
    android_viewers = {}
    walkthroughs = EndpointWalkthroughs(manager)

    async def console(request):
        try:
            item = manager.endpoint(request.match_info['endpoint_id'])
        except ValueError as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        name = {'browser': 'browser', 'linux': 'terminal', 'android': 'android'}[item['kind']]
        return web.FileResponse(ROOT / 'web' / (name + '.html'))

    async def startup_logs(request):
        try:
            name, legacy = manager.log_container(request.match_info['resource'], request.match_info['ident'])
        except (ValueError, RuntimeError) as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        earliest = (datetime.now(timezone.utc) - timedelta(seconds=1)
                    if request.query.get('fresh') == '1' else None)
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=1024, compress=False)
        await ws.prepare(request)

        async def follow():
            generation = None
            while not ws.closed:
                try:
                    source = await asyncio.to_thread(manager.log_source, name, legacy)
                except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired):
                    source = None
                if source and not source[1].startswith('0001-') and source != generation:
                    generation = source
                    container, started = generation
                    if earliest is None or datetime.fromisoformat(started) >= earliest:
                        await ws.send_json({'reset': True})
                        process = await asyncio.create_subprocess_exec(
                            'docker', 'container', 'logs', '--follow', '--tail', '150', '--since', started, container,
                            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
                        try:
                            while chunk := await process.stdout.read(8192):
                                await ws.send_bytes(chunk)
                        finally:
                            if process.returncode is None:
                                with suppress(ProcessLookupError):
                                    process.kill()
                            await process.wait()
                await asyncio.sleep(.65)

        async def receive():
            async for _ in ws:
                pass

        with suppress(OSError):
            await until_closed(follow, receive)
        return ws

    async def session_target(request):
        try:
            item = manager.session_target(request.match_info['resource'], request.match_info['ident'])
        except (ValueError, RuntimeError) as exc:
            raise web.HTTPNotFound(text=str(exc)) from exc
        info = {key: item[key] for key in ('id', 'name', 'kind') if key in item}
        if 'hermes_screen' in request.app.router:
            info['hermes_screen'] = True
        return web.json_response(info, headers={'Cache-Control': 'no-store'})

    async def install_android_apk(request):
        if request.content_type != 'application/octet-stream':
            raise web.HTTPUnsupportedMediaType()
        endpoint_id = request.match_info['endpoint_id']
        name = request.query.get('filename')
        replace = request.query.get('replace', '0')
        try:
            android_apk.validate(name, request.content_length)
            if replace not in ('0', '1'):
                raise ValueError('既存アプリを更新するか指定してください')
            access.service_socket(manager, endpoint_id, 'android')
            size = 0
            with tempfile.TemporaryFile(dir=manager.endpoint_dir(endpoint_id)) as apk:
                async for chunk in request.content.iter_chunked(1024 * 1024):
                    size += len(chunk)
                    if size > android_apk.MAX_BYTES:
                        raise web.HTTPRequestEntityTooLarge(max_size=android_apk.MAX_BYTES, actual_size=size)
                    await asyncio.to_thread(apk.write, chunk)
                result = await android_apk.install(manager, endpoint_id, name, apk, size, replace == '1')
            return web.json_response(result, status=201)
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (OSError, RuntimeError) as exc:
            return web.json_response({'error': str(exc)}, status=409)

    async def android_display(request, *, readonly=False):
        endpoint_id = request.match_info['endpoint_id']
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=4096, compress=False)
        touching = None
        touch_id = None
        if not readonly:
            viewers = android_viewers.setdefault(endpoint_id, set())
            touch_id = next((ident for ident in range(9) if ident not in viewers), None)
            if touch_id is None:
                raise web.HTTPServiceUnavailable(text='Androidコンソールの接続数が上限に達しました')
            viewers.add(touch_id)
        geometry = track = None
        try:
            async with android_access.connect(manager, endpoint_id) as device:
                track = walkthroughs.scope(endpoint_id)
                await ws.prepare(request)

                async def send_frame(frame):
                    nonlocal geometry
                    current = frame.format.rotation.rotation
                    if geometry is None or current != geometry[2]:
                        picture = await device.screenshot()
                        width, height = sorted((picture.format.width, picture.format.height))
                        if not width or not height:
                            return
                        geometry = (width, height, current)
                        track.observe(ws, geometry)
                        await ws.send_json(dict(width=width, height=height, rotation=current))
                    await ws.send_bytes(frame.image)

                async def send():
                    await send_android_frames(device.frames(), send_frame)

                async def receive():
                    nonlocal touching
                    async for message in ws:
                        if readonly or message.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            event = message.json()
                            if event == {'op': 'display_state'}:
                                await ws.send_json({'awake': await device.display_awake()})
                                continue
                            await device.event(event, touch_id)
                            if 'pressed' in event:
                                touching = dict(event, pressed=False) if event['pressed'] else None
                                if geometry:
                                    track.move(event['x'], event['y'], geometry)
                        except ValueError as exc:
                            await ws.send_json({'error': str(exc)})

                try:
                    await until_closed(send, receive)
                finally:
                    if touching:
                        with suppress(grpc.RpcError, OSError, TimeoutError):
                            await device.event(touching, touch_id)
        except (ValueError, OSError, grpc.RpcError, TimeoutError) as exc:
            if not ws.prepared:
                raise web.HTTPServiceUnavailable(text='Androidに接続できません') from exc
            await ws.close(code=1011)
        finally:
            if track is not None:
                track.forget(ws)
            if touch_id is not None:
                viewers.remove(touch_id)
                if not viewers:
                    android_viewers.pop(endpoint_id, None)
        return ws

    async def media_socket(request):
        endpoint_id = request.match_info['endpoint_id']
        channel = request.match_info['channel']
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=media.CAMERA_LIMIT, compress=False)
        async def incoming():
            async for message in ws:
                if message.type == aiohttp.WSMsgType.BINARY:
                    yield message.data
                elif message.type == aiohttp.WSMsgType.TEXT:
                    raise ValueError('バイナリフレームを送信してください')

        try:
            await media.serve(manager, endpoint_id, channel, facing=request.query.get('facing'),
                              tab_id=request.query.get('tab_id'), site_origin=request.query.get('site_origin'),
                              accept=lambda: ws.prepare(request),
                              incoming=incoming, send=ws.send_bytes)
        except (ValueError, OSError, grpc.RpcError, aiohttp.ClientError, TimeoutError) as exc:
            if not ws.prepared:
                raise web.HTTPServiceUnavailable(text=str(exc)) from exc
            with suppress(OSError):
                if isinstance(exc, ValueError):
                    await ws.send_json({'error': str(exc)})
                await ws.close(code=1011)
        return ws

    async def media_info(request):
        try:
            result = await asyncio.to_thread(media.describe, manager, request.match_info['endpoint_id'])
            return web.json_response(result,
                                     headers={'Cache-Control': 'no-store'})
        except (ValueError, OSError) as exc:
            return web.json_response({'error': str(exc)}, status=400)

    async def tabs(request):
        endpoint_id = request.match_info['endpoint_id']
        tab_id = request.match_info.get('tab_id')
        try:
            if request.method == 'GET':
                result = await walkthroughs.tabs(endpoint_id)
            elif request.method == 'DELETE':
                result = await access.close_tab(manager, endpoint_id, tab_id)
            else:
                body = await request.json()
                if not isinstance(body, dict) or not isinstance(body.get('url', ''), str):
                    raise ValueError('URLを指定してください')
                if tab_id:
                    result = await access.navigate(manager, endpoint_id, tab_id, body.get('url', ''))
                else:
                    result = await access.new_tab(manager, endpoint_id, body.get('url', 'about:blank'))
        except (ValueError, KeyError) as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (OSError, aiohttp.ClientError, TimeoutError) as exc:
            return web.json_response({'error': str(exc) or 'Chromeに接続できません'}, status=503)
        return web.json_response(result)

    async def history(request):
        try:
            action = None
            if request.method == 'POST':
                body = await request.json()
                if not isinstance(body, dict) or body.get('action') is None:
                    raise ValueError('履歴操作を指定してください')
                action = body['action']
            data = await access.navigation_history(manager, request.match_info['endpoint_id'],
                                                   request.match_info['tab_id'], action)
        except (ValueError, TypeError, KeyError) as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (OSError, aiohttp.ClientError, TimeoutError) as exc:
            return web.json_response({'error': str(exc) or 'Chromeに接続できません'}, status=503)
        return web.json_response(data, headers={'Cache-Control': 'no-store'})

    async def display(request, *, readonly=False):
        endpoint_id, tab_id = request.match_info['endpoint_id'], request.match_info['tab_id']
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=16384, compress=False)
        track = None
        try:
            async with access.devtools(manager, endpoint_id, tab_id, activate=not readonly) as browser:
                geometry = None
                if not readonly:
                    if 'width' in request.query or 'height' in request.query:
                        params = viewport_options({key: int(request.query.get(key, '0')) for key in ('width', 'height')})
                        await browser.call('Emulation.setDeviceMetricsOverride', params)
                        geometry = (params['width'], params['height'], 0)
                    else:
                        viewport = (await browser.call('Page.getLayoutMetrics', {}))['cssLayoutViewport']
                        geometry = (viewport['clientWidth'], viewport['clientHeight'], 0)
                    track = walkthroughs.scope(endpoint_id, tab_id)
                    track.observe(ws, geometry)
                options = {'format': 'jpeg', 'quality': 78}
                first = await browser.call('Page.captureScreenshot', options)
                # Register after the last call() so it cannot consume frame attachment events.
                if not readonly:
                    await install_chrome_picker(browser)
                start = await browser.send('Page.startScreencast', options)
                await ws.prepare(request)
                await ws.send_bytes(base64.b64decode(first['data']))
                permissions = {}

                async def send():
                    async for message in browser.websocket:
                        if message.type != aiohttp.WSMsgType.TEXT:
                            continue
                        event = message.json()
                        if event.get('id') == start and 'error' in event:
                            raise ValueError(event['error']['message'])
                        if not readonly and event.get('method') == 'Target.attachedToTarget':
                            if event['params']['targetInfo']['type'] == 'iframe':
                                await install_chrome_picker(browser, event['params']['sessionId'])
                            continue
                        if event.get('method') != 'Page.screencastFrame':
                            continue
                        frame = event['params']
                        await ws.send_bytes(base64.b64decode(frame['data']))
                        await browser.send('Page.screencastFrameAck', {'sessionId': frame['sessionId']})

                async def receive():
                    nonlocal geometry
                    async for message in ws:
                        if readonly or message.type != aiohttp.WSMsgType.TEXT:
                            continue
                        try:
                            event = message.json()
                            if isinstance(event, dict) and event.get('type') == 'resize':
                                command = 'Emulation.setDeviceMetricsOverride'
                                params = viewport_options(event)
                            elif isinstance(event, dict) and event.get('type') == 'media-permission':
                                channel = event.get('channel')
                                request_id = access.bounded_int(event, 'id', 0, 2147483647)
                                try:
                                    enabled = event.get('enabled')
                                    if channel not in ('microphone', 'camera') or type(enabled) is not bool:
                                        raise ValueError('マイクまたはカメラを指定してください')
                                    origin = access.normalize_origin(event.get('origin'))
                                    key = (origin, channel)
                                    if enabled and key not in permissions:
                                        if len(permissions) >= 8:
                                            raise ValueError('デバイスの許可数が上限に達しました')
                                        lease = access.media_permission(manager, endpoint_id, tab_id, channel, origin)
                                        await lease.__aenter__()
                                        permissions[key] = lease
                                    elif not enabled and (lease := permissions.pop(key, None)):
                                        await lease.__aexit__(None, None, None)
                                    await ws.send_json({'permission': request_id, 'error': None})
                                except ValueError as exc:
                                    await ws.send_json({'permission': request_id, 'error': str(exc)})
                                continue
                            else:
                                command, params = access.browser_event(event)
                            await browser.send(command, params)
                            if command == 'Emulation.setDeviceMetricsOverride':
                                geometry = (params['width'], params['height'], 0)
                                track.observe(ws, geometry)
                            elif command == 'Input.dispatchMouseEvent':
                                track.move(params['x'], params['y'], geometry)
                        except ValueError as exc:
                            await ws.send_json({'error': str(exc)})

                try:
                    await until_closed(send, receive)
                finally:
                    for lease in permissions.values():
                        with suppress(OSError, TimeoutError):
                            await lease.__aexit__(None, None, None)
        except (ValueError, OSError, aiohttp.ClientError, TimeoutError) as exc:
            if not ws.prepared:
                raise web.HTTPServiceUnavailable(text=str(exc) or 'Chromeに接続できません') from exc
            await ws.close(code=1011)
        finally:
            if track is not None:
                track.forget(ws)
        return ws

    async def import_session(request):
        try:
            body = await request.json()
            if not isinstance(body, dict) or set(body) != {'origin', 'data'}:
                raise ValueError('オリジンとセッションデータを指定してください')
            outcome = await access.import_session(manager, request.match_info['endpoint_id'],
                                                  request.match_info['tab_id'], **body)
        except (ValueError, TypeError):
            return web.json_response({'error': '取り込めません。対象タブ、オリジン、JSONを確認してください'}, status=400)
        except (OSError, aiohttp.ClientError, TimeoutError):
            return web.json_response({'error': 'Chromeに接続できません'}, status=503)
        return web.json_response(outcome, headers={'Cache-Control': 'no-store'})

    async def browser_tools(request):
        endpoint_id = request.match_info['endpoint_id']
        try:
            if 'tab_id' in request.match_info:
                result = await access.selection(manager, endpoint_id, request.match_info['tab_id'])
            elif request.method == 'GET':
                result = await extensions.list_installed(manager, endpoint_id)
            else:
                if request.content_type != 'application/zip':
                    raise web.HTTPUnsupportedMediaType()
                archive = bytearray()
                async for chunk in request.content.iter_chunked(65536):
                    archive += chunk
                    if len(archive) > extensions.MAX_ZIP:
                        raise ValueError('ZIPは8 MiBまでです')
                result = await extensions.install(manager, endpoint_id, archive)
        except (ValueError, KeyError) as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (OSError, aiohttp.ClientError, TimeoutError):
            return web.json_response({'error': 'Chromeに接続できません'}, status=503)
        return web.json_response(result, headers={'Cache-Control': 'no-store'})

    async def terminal_sessions(request):
        endpoint_id = request.match_info['endpoint_id']
        try:
            if request.method == 'PUT':
                result = await linux_tmux.sessions(manager, endpoint_id)
            else:
                body = await request.json()
                if not isinstance(body, dict) or set(body) != {'session'}:
                    raise ValueError('セッション名を指定してください')
                result = await linux_tmux.create(manager, endpoint_id, body['session'])
        except ValueError as exc:
            return web.json_response({'error': str(exc)}, status=400)
        except (OSError, asyncssh.Error, TimeoutError):
            return web.json_response({'error': 'SSHに接続できません'}, status=503)
        return web.json_response(result, headers={'Cache-Control': 'no-store'})

    async def terminal(request):
        endpoint_id = request.match_info['endpoint_id']
        command = ()
        if 'session' in request.query:
            try:
                command = (linux_tmux.attach_command(request.query['session']),)
            except ValueError as exc:
                raise web.HTTPBadRequest(text=str(exc)) from exc
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=65536)
        try:
            async with access.linux_ssh(manager, endpoint_id) as connection:
                async with connection.create_process(*command, term_type='xterm-256color', term_size=(100, 30),
                                                     encoding=None) as process:
                    await ws.prepare(request)

                    async def send():
                        while data := await process.stdout.read(16384):
                            await ws.send_bytes(data)

                    async def receive():
                        async for message in ws:
                            if message.type == aiohttp.WSMsgType.BINARY:
                                process.stdin.write(message.data)
                                await process.stdin.drain()
                            elif message.type == aiohttp.WSMsgType.TEXT:
                                with suppress(ValueError, KeyError, TypeError):
                                    size = json.loads(message.data)
                                    cols, rows = size['cols'], size['rows']
                                    if (type(cols) is int and type(rows) is int
                                            and 1 <= cols <= 500 and 1 <= rows <= 300):
                                        process.change_terminal_size(cols, rows)

                    await until_closed(send, receive)
        except (ValueError, OSError, asyncssh.Error, TimeoutError) as exc:
            if not ws.prepared:
                raise web.HTTPServiceUnavailable(text=str(exc) or 'SSHに接続できません') from exc
            await ws.close(code=1011)
        return ws

    async def android_frames(request):
        return await android_display(request, readonly=True)

    async def browser_frames(request):
        return await display(request, readonly=True)

    async def clear_walkthroughs(app):
        walkthroughs.clear()

    def attach_admin(private):
        for scope, frames in ((ENDPOINT_SCOPE, android_frames), (CHROME_TAB_SCOPE, browser_frames)):
            private.router.add_get(scope + '/walkthrough', walkthroughs.events)
            private.router.add_get(scope + '/frames', frames)
            private.router.add_post(scope + '/walkthrough/move', walkthroughs.move)
            private.router.add_post(scope + '/walkthrough/{action:show|clear}', walkthroughs.control)

    app[ENDPOINT_ADMIN] = attach_admin
    app.on_cleanup.append(clear_walkthroughs)
    app.router.add_get('/endpoints/{endpoint_id}/console/', console)
    base = '/api/endpoints/{endpoint_id}'
    resource = r'/api/{resource:vms|endpoints}/{ident:[0-9a-f]{12}}'
    app.router.add_get(resource + '/logs', startup_logs)
    app.router.add_get(resource + '/session', session_target)
    app.router.add_route('GET', base + '/browser/tabs', tabs)
    app.router.add_route('POST', base + '/browser/tabs', tabs)
    app.router.add_route('PUT', base + '/browser/tabs/{tab_id}', tabs)
    app.router.add_route('DELETE', base + '/browser/tabs/{tab_id}', tabs)
    app.router.add_get(base + '/browser/tabs/{tab_id}/history', history)
    app.router.add_post(base + '/browser/tabs/{tab_id}/history', history)
    app.router.add_get(base + '/browser/display/{tab_id}', display)
    app.router.add_get(base + '/android/display', android_display)
    app.router.add_post(base + '/android/apk', install_android_apk)
    for scope in (ENDPOINT_SCOPE, CHROME_TAB_SCOPE):
        app.router.add_get('/api' + scope + '/walkthrough', walkthroughs.events)
    app.router.add_get(base + '/media', media_info)
    app.router.add_get(base + '/media/{channel}', media_socket)
    app.router.add_post(base + '/browser/tabs/{tab_id}/session', import_session)
    app.router.add_get(base + '/browser/tabs/{tab_id}/selection', browser_tools)
    app.router.add_get(base + '/browser/extensions', browser_tools)
    app.router.add_post(base + '/browser/extensions', browser_tools)
    app.router.add_get(base + '/terminal', terminal)
    app.router.add_put(base + '/terminal/sessions', terminal_sessions)
    app.router.add_post(base + '/terminal/sessions', terminal_sessions)
