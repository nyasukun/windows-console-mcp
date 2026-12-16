import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from starlette.applications import Starlette

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hermes_bridge
from hermes.webapp_voice import live_model, voice_routes

PATH = '/voice/v1/live/sessions'


class WebappVoice(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hermes_bridge, 'STATE', state))
        self.config = state / 'gpt-live.json'
        self.configure('host-key', 'gpt-live-1')
        self.requests = []
        self.offer = {
            'session': {
                'instructions': '続きから話す', 'audio': {'output': {'voice': 'cedar'}},
                'input': [{'type': 'message', 'role': 'user',
                           'content': [{'type': 'input_text', 'text': '直前の質問'}]}],
            },
            'transport': {'type': 'webrtc', 'sdp': 'v=0\r\no=offer\r\n'},
        }
        self.answer = {'session': {'id': 'live_id'}, 'transport': {'type': 'webrtc', 'sdp': 'v=0\r\n'}}
        self.reply = httpx.Response(201, json={**self.answer, 'client_secret': 'private'})
        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(self.upstream)))
        app = Starlette(routes=voice_routes(client))
        self.guest = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url='http://guest'))

    def configure(self, key, model):
        self.config.write_text(json.dumps(dict(key=key, model=model)))
        self.config.chmod(0o600)

    def upstream(self, request):
        self.requests.append(request)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    async def test_only_native_fields_and_host_credentials_cross_bridge(self):
        self.assertEqual(live_model(), 'gpt-live-1')
        self.configure('rotated', 'gpt-live-1.1')
        session = dict(self.offer['session'], model='other', delegation={'type': 'server'},
                       tools=['unsafe'], client={'callbacks': ['private']})
        result = await self.guest.post(PATH, json={**self.offer, 'session': session},
                                       headers={'Authorization': 'Bearer guest', 'Cookie': 'unused'})
        request, = self.requests
        self.assertEqual(str(request.url), 'https://api.openai.com/v1/live/sessions')
        self.assertEqual(request.headers['Authorization'], 'Bearer rotated')
        self.assertNotIn('Cookie', request.headers)
        self.assertEqual(json.loads(request.content), {
            **self.offer, 'session': dict(self.offer['session'], model='gpt-live-1.1', delegation={'type': 'client'})})
        self.assertEqual(result.json(), self.answer)
        self.assertEqual(result.headers['cache-control'], 'no-store')

    async def test_invalid_or_missing_config_does_not_block_launch_or_leak_credentials(self):
        self.config.chmod(0o644)
        self.assertEqual((await self.guest.post(PATH, json=self.offer)).status_code, 503)
        self.config.unlink()
        self.assertEqual(live_model(), 'gpt-live-1.1')
        result = await self.guest.post(PATH, json=self.offer)
        self.assertEqual(result.status_code, 503)
        self.assertIn('--gpt-live', result.json()['error']['message'])
        self.assertFalse(self.requests)

    async def test_reject_invalid_offers_locally(self):
        for transport in (None, {'type': 'http', 'sdp': 'url'}, {'type': 'webrtc', 'sdp': ' '}):
            result = await self.guest.post(PATH, json={**self.offer, 'transport': transport})
            self.assertEqual(result.status_code, 400)
        self.assertEqual((await self.guest.post(PATH, content=b' ' * (1024**2 + 1))).status_code, 413)
        self.assertEqual((await self.guest.post('/voice/v1/other', json=self.offer)).status_code, 404)
        self.assertFalse(self.requests)

    async def test_network_and_vendor_errors_are_handled_without_forwarding_details(self):
        for self.reply in (httpx.ConnectError('host-key'), httpx.ReadTimeout('host-key'),
                           httpx.Response(401, text='host-key'), httpx.Response(200, json={'error': 'host-key'})):
            result = await self.guest.post(PATH, json=self.offer)
            self.assertEqual(result.status_code, 502)
            self.assertTrue(result.json()['error']['message'])
            self.assertNotIn('host-key', result.text)
