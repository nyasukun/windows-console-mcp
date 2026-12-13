"""GPT Live call signaling and Hermes delegation for the loopback console."""
import asyncio
from collections import deque
import json

from aiohttp import WSMsgType, web
import httpx

import hermes_bridge
import sse_connection
from hermes.voice import Conversation

LIVE_URL = 'https://api.openai.com/v1/live/sessions'
LIVE_INSTRUCTIONS = (
    'You are the voice of Hermes inside the Windows Console VM management page. '
    'Speak briefly in the caller’s language. A request for a Windows machine here means a virtual '
    'machine in this console. Delegate VM requests, corrections, and questions to Hermes. '
    'Hermes uses the published Windows Console MCP to manage VMs, containers, networks, screens, and input. '
    'Delegate action requests to Hermes. VM creation uses an editable form and a confirmation button. '
    'Preserve spelled names and passwordless setup. Never ask for passwords. '
    'Wait for the backend result and convey it faithfully. Never claim creation before console confirmation. '
    'Only handle greetings and conversation about the call yourself.'
)


async def create_live_session(config, sdp):
    async with httpx.AsyncClient(timeout=httpx.Timeout(25, connect=10), trust_env=False) as client:
        response = await client.post(
            LIVE_URL,
            headers={'Authorization': 'Bearer ' + config.key},
            json={
                'session': {
                    'model': config.model,
                    'instructions': LIVE_INSTRUCTIONS,
                    'delegation': {'type': 'client'},
                    'client': {'data_channel': {
                        'allowed_client_events': ['session.commentary.append', 'session.close'],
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


async def serve_call(socket, provider, live, session):
    conversation = Conversation(session)
    queued = None
    unsent_draft = None
    await socket.send_json({'type': 'ready', 'live_model': live.model, 'inference_model': provider.model})
    # Keep reading while GPT Live or Docker is busy so hangup cancels the work.
    # Only this loop writes to the socket and advances the call state.
    incoming = asyncio.create_task(socket.receive())
    pending = None
    connected = False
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
                            active_id, transcript, previous = queued
                            queued = None
                            pending = asyncio.create_task(conversation.delegate(provider, active_id, transcript, previous))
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
            if event.get('type') == 'decision':
                if notice := await conversation.decision(event):
                    await socket.send_json(notice)
                continue
            if event.get('type') != 'delegate':
                continue
            ident, transcript = event.get('id'), event.get('transcript')
            previous = event.get('previous_reply', '')
            if (not isinstance(ident, str) or not 0 < len(ident) <= 128 or ident in seen or
                    not isinstance(transcript, str) or not transcript.strip() or len(transcript) > 6000 or
                    not isinstance(previous, str) or len(previous) > 1000):
                continue
            seen.append(ident)
            if pending:
                # Coalesce rapid follow-ups without dropping the caller's corrections.
                if queued:
                    transcript = (queued[1] + '\n' + transcript)[-6000:]
                queued = ident, transcript, previous
            else:
                active_id = ident
                pending = asyncio.create_task(conversation.delegate(provider, ident, transcript, previous))
    finally:
        tasks = [task for task in (incoming, pending) if task]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def call(request):
    socket = web.WebSocketResponse(heartbeat=25, max_msg_size=65536, compress=False)
    await socket.prepare(request)
    try:
        try:
            provider = hermes_bridge.inference_provider()
        except (OSError, ValueError, TypeError):
            await socket.send_json({'type': 'error', 'message':
                                    'ホストで console/hermes/setup.sh を実行して Hermes の推論を設定してください'})
            return socket
        try:
            live = hermes_bridge.GPTLive.load(hermes_bridge.STATE / 'gpt-live.json')
        except (OSError, ValueError, TypeError):
            await socket.send_json({'type': 'error', 'message':
                                    'ホストで console/hermes/setup.sh --gpt-live を実行して通話を設定してください'})
            return socket
        try:
            async with sse_connection.published_mcp() as session:
                await serve_call(socket, provider, live, session)
        except RuntimeError:
            if not socket.closed:
                await socket.send_json({'type': 'error', 'message': sse_connection.MCP_UNAVAILABLE})
    finally:
        await socket.close()
    return socket


def install(app):
    app.router.add_get('/api/hermes/call', call)
