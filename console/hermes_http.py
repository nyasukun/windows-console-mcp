"""Hermes chat and GPT Live call signaling for the loopback console."""
import asyncio
from collections import OrderedDict, deque
import json
import re

from aiohttp import WSMsgType, web
import httpx

import hermes_bridge
import linux_tmux
import sse_connection
from hermes import webapp
from hermes.config import LIVE_URL
from hermes.voice import Conversation, recent_turns
from hermes.screen import ScreenSession
from hermes.screen_runner import open_agent
from vm_manager import Conflict, VM_ID, VMManager

THREADS = web.AppKey('hermes_threads', OrderedDict)
MANAGER = web.AppKey('hermes_manager', VMManager)
THREAD_ID = re.compile('[0-9a-f]{32}')
LIVE_INSTRUCTIONS = (
    'You are the voice of Hermes inside Windows Console (manager, Windows, Android, Chrome or Linux). '
    'Speak briefly in the caller’s language. A request for a Windows machine here means a virtual '
    'machine in this console. Delegate VM requests, corrections, and questions to Hermes. '
    'Hermes uses the published Windows Console MCP to manage VMs, containers, networks, screens, and input. '
    'Delegate requests about the current screen, actions and follow-ups to Hermes. '
    'Hermes has the current device, selected tab or terminal and recent shared chat and voice context. '
    'VM creation uses an editable form and a confirmation button. '
    'Preserve spelled names and passwordless setup. Never ask for passwords. '
    'Wait for the backend result and convey it faithfully. Never claim creation before console confirmation. '
    'Only handle greetings and conversation about the call yourself.'
)


SCREEN_VOICE = (
    'Listen only. The client uses input transcripts for silent, on-screen assistance. '
    'Do not speak or answer, even to acknowledge a request. The client handles all turns and stops.'
)
SCREENS = web.AppKey('hermes_screens', dict)


async def create_live_session(config, sdp, instructions=LIVE_INSTRUCTIONS):
    async with httpx.AsyncClient(timeout=httpx.Timeout(25, connect=10), trust_env=False) as client:
        response = await client.post(
            LIVE_URL,
            headers={'Authorization': 'Bearer ' + config.key},
            json={
                'session': {
                    'model': config.model,
                    'instructions': instructions,
                    'delegation': {'type': 'client'},
                    'client': {'data_channel': {
                        'allowed_client_events': (['session.close'] if instructions == SCREEN_VOICE
                                                  else ['session.commentary.append', 'session.close']),
                    }},
                },
                'transport': {'type': 'webrtc', 'sdp': sdp},
            },
        )
    if not response.is_success:
        raise RuntimeError(f'GPT Live が HTTP {response.status_code} を返しました')
    try:
        answer = response.json()['transport']['sdp']
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError
    except (ValueError, TypeError, KeyError):
        raise RuntimeError('GPT Live から通話の接続情報を受信できませんでした') from None
    return answer


async def history(request):
    # The browser keeps a random key per origin. Never put the key in URLs or prompts.
    key = request.headers.get('X-Hermes-Thread', '')
    if not THREAD_ID.fullmatch(key):
        raise web.HTTPBadRequest(text='会話 ID が無効です')
    threads = request.app[THREADS]
    if request.method == 'DELETE':
        threads.pop(key, None)
        return web.Response(status=204)
    return web.json_response(list(threads.get(key, ())), headers={'Cache-Control': 'no-store'})


def selection(target, event):
    current = target.copy()
    kind = target.get('current_endpoint_kind')
    if event.get('endpoint_kind') != kind:
        raise ValueError
    if 'tab_id' in event:
        tab = event['tab_id']
        if kind != 'browser' or not isinstance(tab, str) or not re.fullmatch('[0-9a-fA-F]{32}', tab):
            raise ValueError
        current['current_tab_id'] = tab
    if 'tmux_session' in event:
        name = event['tmux_session']
        if kind != 'linux' or not isinstance(name, str) or not linux_tmux.SESSION_NAME.fullmatch(name):
            raise ValueError
        current['current_tmux_session'] = name
    return current


async def serve_session(socket, provider, live, session, target, app):
    threads = app[THREADS]
    chat = live is None
    conversation = None
    thread_id = None
    queued = None
    unsent_draft = None
    ready = {'type': 'ready', 'inference_model': provider.model}
    if live:
        ready['live_model'] = live.model
    await socket.send_json(ready)
    # Keep reading while GPT Live or Docker is busy so hangup cancels the work.
    # Only this loop writes to the socket and advances the call state.
    incoming = asyncio.create_task(socket.receive())
    pending = None
    connected = chat
    seen = deque(maxlen=64)
    try:
        while True:
            if pending:
                done, _ = await asyncio.wait((incoming, pending), return_when=asyncio.FIRST_COMPLETED)
                if pending in done:
                    if connected:
                        result = pending.result()
                        if 'draft' in result:
                            unsent_draft = result['draft']
                        if queued:
                            active_id = queued[0]
                            pending = asyncio.create_task(conversation.delegate(provider, *queued))
                            queued = None
                            continue
                        # Supersede the spoken reply, but retain a form generated
                        # before the caller's follow-up reached the backend.
                        if unsent_draft is not None and conversation.draft_id:
                            result.update(draft=unsent_draft, draft_id=conversation.draft_id)
                        unsent_draft = None
                        if result:
                            await socket.send_json({'type': 'result', 'id': active_id, **result})
                    else:
                        try:
                            answer = pending.result()
                        except httpx.HTTPError:
                            await socket.send_json({'type': 'error', 'message': 'GPT Live に接続できませんでした'})
                            return
                        except RuntimeError as exc:
                            await socket.send_json({'type': 'error', 'message': str(exc)})
                            return
                        await socket.send_json({'type': 'answer', 'sdp': answer})
                        connected = True
                    pending = None
            message = await incoming
            if message.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                return
            incoming = asyncio.create_task(socket.receive())
            if message.type != WSMsgType.TEXT:
                continue
            try:
                event = json.loads(message.data)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            if not connected:
                if pending is None and event.get('type') == 'offer':
                    offer = event.get('sdp')
                    if not isinstance(offer, str) or not offer.strip():
                        await socket.send_json({'type': 'error', 'message': '通話の接続情報が無効です'})
                        return
                    pending = asyncio.create_task(create_live_session(live, offer))
                continue
            if thread_id and threads.get(thread_id) is not conversation.history:
                await socket.send_json({'type': 'error', 'message': '会話がリセットされました。'})
                return
            if event.get('type') == 'decision' and conversation:
                if notice := await conversation.decision(event):
                    await socket.send_json(notice)
                continue
            review = chat and event.get('type') == 'review'
            if not review and event.get('type') != 'delegate':
                continue
            ident = event.get('id')
            transcript = 'Web アプリの作成案を確認' if review else event.get('transcript')
            previous = '' if chat else event.get('previous_reply', '')
            if (not isinstance(ident, str) or not 0 < len(ident) <= 128 or ident in seen or
                    not isinstance(transcript, str) or not transcript.strip() or len(transcript) > 6000 or
                    not isinstance(previous, str) or len(previous) > 1000):
                if chat:
                    await socket.send_json({'type': 'error', 'id': ident,
                                            'message': 'メッセージ ID と本文（1〜6,000文字）を確認してください。'})
                continue
            if chat and pending:
                await socket.send_json({'type': 'error', 'id': ident,
                                        'message': '前の回答を待ってから送信してください。'})
                continue
            try:
                current = selection(target, event)
                key = event.get('thread_id')
                if 'thread_id' in event and (not isinstance(key, str) or not THREAD_ID.fullmatch(key)):
                    raise ValueError
                if conversation and key != thread_id:
                    raise ValueError
            except ValueError:
                await socket.send_json({'type': 'error', 'id': ident, 'message': '対象の画面または会話 ID が無効です。'})
                continue
            if conversation is None:
                thread_id = key
                entries = deque(maxlen=60)
                if key:
                    entries = threads.setdefault(key, entries)
                    if len(threads) > 16:
                        threads.popitem(last=False)
                conversation = Conversation(session, chat=chat, history=entries)
            if thread_id:
                threads.move_to_end(thread_id)
            seen.append(ident)
            if review:
                draft_id = event.get('draft_id')
                for profile in app[webapp.PROFILES].values():
                    if thread_id and profile.review and profile.review[:2] == (draft_id, thread_id):
                        conversation.draft_id, _, conversation.draft = profile.review
                        profile.review = None
                        message = 'Web アプリで提案した VM です。内容を確認してください。'
                        conversation.history.append({'console': message})
                        await socket.send_json(dict(type='result', id=ident, content=message,
                                                    draft=conversation.draft, draft_id=draft_id))
                        break
                else:
                    await socket.send_json(dict(type='error', id=ident, message='この作成案は利用できません。'))
                continue
            if pending:
                # Coalesce rapid follow-ups without dropping the caller's corrections.
                if queued:
                    transcript = (queued[1] + '\n' + transcript)[-6000:]
                queued = ident, transcript, previous, current
            else:
                active_id = ident
                pending = asyncio.create_task(conversation.delegate(provider, ident, transcript, previous, current))
    finally:
        tasks = [task for task in (incoming, pending) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def console_target(request):
    vm_ids = request.query.getall('vm_id', [])
    endpoints = request.query.getall('endpoint_id', [])
    ids = vm_ids + endpoints
    if ids and (len(ids) != 1 or not re.fullmatch(VM_ID, ids[0])):
        raise web.HTTPBadRequest(text='端末 ID が無効です')
    target = {}
    if ids:
        resource = 'vms' if vm_ids else 'endpoints'
        try:
            item = await asyncio.to_thread(request.app[MANAGER].session_target, resource, ids[0])
        except (ValueError, Conflict):
            raise web.HTTPBadRequest(text='端末が見つかりません') from None
        target['current_device_name'] = item['name']
        if vm_ids:
            target['current_vm_id'] = ids[0]
        else:
            target.update(current_endpoint_id=ids[0], current_endpoint_kind=item['kind'])
    return target


async def launch_webapp(request):
    preload = request.headers.get('X-Hermes-Preload') == '1'
    try:
        data = await request.json()
        if not isinstance(data, dict) or not all(
                isinstance(data.get(k), str) and THREAD_ID.fullmatch(data[k]) for k in ('profile_id', 'thread_id')):
            raise ValueError
        if preload and (request.query or set(data) != {'profile_id', 'thread_id'}):
            raise ValueError
        target = {} if preload else selection(await console_target(request), data)
    except (ValueError, web.HTTPBadRequest):
        return web.json_response({'error': '対象の端末と会話を確認してください。'}, status=400)
    profiles = request.app[webapp.PROFILES]
    threads = request.app[THREADS]
    thread_id = data['thread_id']
    profile_id = webapp.profile_key(data['profile_id'])
    if profile_id not in profiles:
        for key, profile in list(profiles.items()):
            if not profile.lock.locked() and (not profile.task or profile.task.done()):
                profiles.pop(key)
        if len(profiles) >= 4:
            return web.json_response({'error': 'Web アプリの同時起動数が上限に達しました。'}, status=503)
        profiles[profile_id] = webapp.Profile(profile_id)

    def context():
        return {**target, 'recent_turns': recent_turns(threads.get(thread_id, ()))}

    profile = profiles[profile_id]
    try:
        url = await profile.launch(str(request.url.origin()), thread_id, context, preload=preload,
                                   instance=request.headers.get('X-Hermes-Instance'))
    except (OSError, ValueError, TypeError, RuntimeError):
        return web.json_response({'error': 'Hermes Web アプリを起動できません。推論設定、イメージ、公開 MCP を確認してください。'},
                                 status=503)
    if not preload and webapp.SUPERVISOR in request.app:
        webapp.remember_profile(profile)
    headers = {'Cache-Control': 'no-store', 'X-Hermes-Instance': profile.instance}
    return web.Response(status=204, headers=headers) if url is None else web.json_response({'url': url}, headers=headers)


async def connect(request, *, chat):
    target = await console_target(request)
    socket = web.WebSocketResponse(heartbeat=25, max_msg_size=65536, compress=False)
    await socket.prepare(request)
    try:
        try:
            provider = hermes_bridge.inference_provider()
        except (OSError, ValueError, TypeError):
            await socket.send_json({'type': 'error', 'message':
                                    'ホストで console/hermes/setup.sh を実行して Hermes の推論を設定してください'})
            return socket
        live = None
        if not chat:
            try:
                live = hermes_bridge.GPTLive.load(hermes_bridge.STATE / 'gpt-live.json')
            except (OSError, ValueError, TypeError):
                await socket.send_json({'type': 'error', 'message':
                                        'ホストで console/hermes/setup.sh --gpt-live を実行して通話を設定してください'})
                return socket
        try:
            async with sse_connection.published_mcp() as session:
                await serve_session(socket, provider, live, session, target, request.app)
        except RuntimeError:
            if not socket.closed:
                await socket.send_json({'type': 'error', 'message': sse_connection.MCP_UNAVAILABLE})
    finally:
        await socket.close()
    return socket


async def call(request):
    return await connect(request, chat=False)


async def chat(request):
    return await connect(request, chat=True)


async def screen_offer(request):
    try:
        payload = await request.json()
        sdp = payload.get('sdp') if isinstance(payload, dict) else None
        if not isinstance(sdp, str) or not 0 < len(sdp) <= 65536:
            raise ValueError
    except ValueError:
        raise web.HTTPBadRequest() from None
    try:
        live = hermes_bridge.GPTLive.load(hermes_bridge.STATE / 'gpt-live.json')
        answer = await create_live_session(live, sdp, SCREEN_VOICE)
    except (ValueError, OSError, TypeError):
        return web.json_response({'error': 'ホストで GPT Live を設定してください。'}, status=503)
    except (httpx.HTTPError, RuntimeError):
        return web.json_response({'error': 'GPT Live に接続できませんでした。'}, status=502)
    return web.json_response({'sdp': answer}, headers={'Cache-Control': 'no-store'})


async def screen(request):
    target = await console_target(request)
    if not target:
        raise web.HTTPBadRequest(text='対象のコンソールを指定してください。')
    sockets = request.app[SCREENS]
    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=2**21, compress=False)
    await ws.prepare(request)
    if len(sockets) >= 4:
        await ws.send_json(dict(type='error', message='画面共有の同時接続数が上限に達しました。'))
        await ws.close()
        return ws
    # aiohttp may cancel a handler as soon as the client acknowledges Close.
    # Let the screen task own and finish its gateway and MCP cleanup.
    worker = sockets[ws] = asyncio.create_task(serve_screen(request.app, ws, target))
    try:
        await asyncio.shield(worker)
    finally:
        if not ws.closed:
            await ws.close()
    return ws


async def serve_screen(app, ws, target):
    try:
        try:
            start = await ws.receive_json(timeout=10)
            if not isinstance(start, dict) or start.get('type') != 'start':
                raise ValueError
            current = selection(target, start)
            if current.get('current_endpoint_kind') == 'browser' and not current.get('current_tab_id'):
                raise ValueError
            key = start.get('thread_id')
            if not isinstance(key, str) or not THREAD_ID.fullmatch(key):
                raise ValueError
        except (ValueError, TypeError, TimeoutError):
            if not ws.closed:
                await ws.send_json(dict(type='error', message='共有する画面または会話を確認してください。'))
            return
        threads = app[THREADS]
        history = threads.setdefault(key, deque(maxlen=60))
        threads.move_to_end(key)
        if len(threads) > 16:
            threads.popitem(last=False)
        session = ScreenSession(ws, current, history)
        async with open_agent(hermes_bridge.inference_provider(), session.mcp) as agent:
            try:
                await ws.send_json(dict(type='ready'))
                while not ws.closed:
                    message = await ws.receive(timeout=900)
                    if message.type != WSMsgType.TEXT:
                        break
                    if threads.get(key) is not history:
                        await ws.send_json(dict(type='error', message='会話がリセットされました。'))
                        break
                    try:
                        event = json.loads(message.data)
                        if not isinstance(event, dict):
                            raise ValueError
                        if event.get('type') == 'stop':
                            await session.stop(event.get('correcting') is True)
                        elif event.get('type') == 'displayed':
                            session.displayed(event)
                        elif event.get('type') == 'feedback':
                            session.feedback(event)
                        elif event.get('type') == 'turn':
                            await session.start(agent, event)
                    except (ValueError, RecursionError):
                        await ws.send_json(dict(type='error', message='共有する画面または入力が無効です。'))
                        break
            finally:
                await session.stop()
    except (RuntimeError, ValueError, TypeError, OSError):
        if not ws.closed:
            await ws.send_json(dict(type='error', message='Hermes に接続できません。推論設定とイメージを確認してください。'))
    finally:
        app[SCREENS].pop(ws, None)
        await ws.close()


async def close_screens(app):
    # Closing the browser transport starts, but does not finish, guest cleanup.
    current = app[SCREENS].copy()
    await asyncio.gather(*(ws.close() for ws in current))
    await asyncio.gather(*current.values())


def install(app, manager):
    app[THREADS] = OrderedDict()
    app[SCREENS] = {}
    app.on_shutdown.append(close_screens)
    app.router.add_get('/api/hermes/screen', screen, name='hermes_screen')
    app.router.add_post('/api/hermes/screen/offer', screen_offer)
    app[MANAGER] = manager
    app[webapp.PROFILES] = {}
    app.on_shutdown.append(webapp.close_profiles)
    app.router.add_post('/api/hermes/webapp', launch_webapp)
    app.router.add_get('/api/hermes/history', history)
    app.router.add_delete('/api/hermes/history', history)
    app.router.add_get('/api/hermes/call', call)
    app.router.add_get('/api/hermes/chat', chat)
