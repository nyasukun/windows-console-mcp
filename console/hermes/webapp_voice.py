"""GPT Live signaling for the isolated native Webapp. Audio uses WebRTC."""
import asyncio
import json

import httpx
from starlette.responses import JSONResponse
from starlette.routing import Route

import hermes_bridge
from hermes.config import GPTLive, GPT_LIVE_MODELS, LIVE_URL


def live_config():
    # The Webapp can stay open while the host rotates the key or enables voice.
    try:
        return GPTLive.load(hermes_bridge.STATE / 'gpt-live.json')
    except (OSError, ValueError, TypeError):
        return None


def live_model():
    config = live_config()
    return config.model if config else GPT_LIVE_MODELS[0]


def text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError
    return value


def offer(payload, model):
    # Rebuild only the fields used by the native client. Preserve SDP's final CRLF.
    transport, source = payload['transport'], payload['session']
    if transport['type'] != 'webrtc':
        raise ValueError
    session = {
        'model': model, 'delegation': {'type': 'client'},
        'instructions': text(source['instructions']),
        'audio': {'output': {'voice': text(source['audio']['output']['voice'])}},
    }
    if 'input' in source:
        history = source['input']
        if not isinstance(history, list) or len(history) > 24:
            raise ValueError
        session['input'] = []
        for turn in history:
            role = turn['role']
            kind = {'user': 'input_text', 'assistant': 'output_text'}[role]
            part, = turn['content']
            session['input'].append({'type': 'message', 'role': role,
                                     'content': [{'type': kind, 'text': text(part['text'])}]})
    return {'session': session, 'transport': {'type': 'webrtc', 'sdp': text(transport['sdp'])}}


def error(message, status):
    return JSONResponse({'error': {'message': message}}, status_code=status)


def voice_routes(client):
    async def create(request):
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > 1024 * 1024:
                return error('GPT Live request too large', 413)
            body.extend(chunk)
        config = live_config()
        if not config:
            return error('Configure GPT Live on the host with console/hermes/setup.sh --gpt-live', 503)
        try:
            payload = offer(json.loads(body), config.model)
        except (KeyError, ValueError, TypeError, RecursionError):
            return error('Invalid GPT Live WebRTC offer', 400)
        try:
            # Hermes waits 30 seconds for the answer. Return a handled HTTP error
            # before its urllib timeout, even if the provider stalls.
            async with asyncio.timeout(25):
                response = await client.post(LIVE_URL, json=payload,
                                             headers={'Authorization': 'Bearer ' + config.key})
            if not response.is_success:
                return error(f'GPT Live returned HTTP {response.status_code}', 502)
            result = response.json()
            answer = {'session': {'id': text(result['session']['id'])},
                      'transport': {'type': 'webrtc', 'sdp': text(result['transport']['sdp'])}}
        except (TimeoutError, httpx.HTTPError):
            return error('Cannot connect to GPT Live from Windows Console', 502)
        except (KeyError, ValueError, TypeError, RecursionError):
            return error('Invalid GPT Live WebRTC response', 502)
        return JSONResponse(answer, headers={'Cache-Control': 'no-store'})

    return [Route('/voice/v1/live/sessions', create, methods=['POST'])]
