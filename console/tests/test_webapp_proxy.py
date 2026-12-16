"""Exercise the Webapp virtual host through a real loopback listener and a fake Unix gateway."""
import asyncio
import hashlib
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes.webapp import PROFILES
from hermes.webapp_proxy import proxy
from server import local_only


class WebappProxy(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.received = []
        self.finish = asyncio.Event()
        ui = Path(self.enterContext(tempfile.TemporaryDirectory()))
        gateway = web.Application()
        gateway.router.add_route('*', '/{path:.*}', self.upstream)
        runner = web.AppRunner(gateway)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, str(ui / 'web.sock')).start()

        async def management(request):
            return web.Response(text='console')

        profile_id = 'a' * 32
        digest = hashlib.sha256(profile_id.encode()).hexdigest()
        hostname = f'hermes-{digest[:32]}.localhost'
        task = asyncio.create_task(asyncio.Event().wait())
        self.addCleanup(task.cancel)
        app = web.Application(middlewares=[proxy, local_only])
        self.profile = SimpleNamespace(hostname=hostname, port=8766, ui=ui, task=task)
        app[PROFILES] = {profile_id: self.profile}
        app.router.add_get('/api/management', management)
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))
        self.profile.origin = f'http://127.0.0.1:{self.client.port}'
        self.authority = f'{hostname}:{self.client.port}'
        self.headers = {'Host': self.authority, 'Origin': 'http://' + self.authority}

    async def upstream(self, request):
        self.received.append(request)
        if request.path in ('/', '/webapp/launch', '/preview'):
            return web.Response(body=b'guest', content_type='text/html', headers={
                'Content-Security-Policy': "script-src 'nonce-demo'; frame-ancestors 'none'; form-action 'none'"})
        if request.path == '/api/ws':
            socket = web.WebSocketResponse(protocols=['hermes-gateway-v1'])
            await socket.prepare(request)
            async for msg in socket:
                if msg.type == web.WSMsgType.BINARY:
                    await socket.send_bytes(msg.data)
                else:
                    await socket.send_str(msg.data)
            return socket
        if request.path == '/stream':
            response = web.StreamResponse(headers={'Content-Type': 'text/event-stream'})
            await response.prepare(request)
            await response.write(b'data: first\n\n')
            await self.finish.wait()
            await response.write_eof(b'data: last\n\n')
            return response
        if request.path == '/api/management':
            raise web.HTTPNotFound()
        return web.Response(body=await request.read() or b'guest')

    async def test_native_routes_cannot_reach_console_api(self):
        plain = await self.client.get('/api/management')
        self.assertEqual(await plain.text(), 'console')
        self.assertFalse(self.received)
        headers = {'Host': self.authority}
        index = await self.client.get('/webapp/launch', headers=headers)
        self.assertEqual(await index.read(), b'guest')
        self.assertEqual(self.received[0].host, '127.0.0.1:8766')
        other = await self.client.get('/api/management', headers=headers)
        self.assertEqual(other.status, 404)
        self.assertEqual(self.received[-1].path, '/api/management')

    async def test_only_console_can_frame_native_handoff_and_app(self):
        headers = {'Host': self.authority, 'Referer': 'https://unrelated.example/'}
        for path in ('/', '/webapp/launch', '/preview'):
            for dest in ('iframe', 'document'):
                reply = await self.client.get(path, headers={**headers, 'Sec-Fetch-Dest': dest})
                parent = self.profile.origin if dest == 'iframe' and path != '/preview' else "'none'"
                self.assertEqual(reply.headers['Content-Security-Policy'],
                                 f"script-src 'nonce-demo'; frame-ancestors {parent}; form-action 'none'")
                if parent != "'none'":
                    self.assertEqual(reply.headers['Cache-Control'], 'no-store')
        self.profile.origin = 'https://unrelated.example'
        reply = await self.client.get('/', headers={**headers, 'Sec-Fetch-Dest': 'iframe'})
        self.assertIn("frame-ancestors 'none'", reply.headers['Content-Security-Policy'])

    async def test_disallow_unknown_hosts_and_cross_origin_access(self):
        hostname = self.authority.split(':')[0]
        for host in ('hermes-' + '0' * 32 + f'.localhost:{self.client.port}',
                     f'{hostname}.example:{self.client.port}', hostname + ':1'):
            result = await self.client.get('/api/management', headers={'Host': host})
            self.assertIn(result.status, (400, 403, 404), host)
        for origin in (None, 'null', 'http://127.0.0.1:' + str(self.client.port), 'https://' + self.authority):
            headers = {'Host': self.authority}
            if origin:
                headers['Origin'] = origin
            result = await self.client.post('/webapp/window-session', headers=headers)
            self.assertEqual(result.status, 403, origin)
            with self.assertRaises(WSServerHandshakeError) as error:
                await self.client.ws_connect('/api/ws', headers=headers)
            self.assertEqual(error.exception.status, 403, origin)
        self.assertFalse(self.received)

    async def test_http_auth_and_multipart_survive_without_cookie_or_forwarding_headers(self):
        foreign = {'Cookie': 'fixture=console', 'Forwarded': 'for=invalid', 'X-Forwarded-Host': 'invalid',
                   'X-Forwarded-Proto': 'https', 'X-Forwarded-Prefix': '/other', 'X-Forwarded-For': '1.2.3.4'}
        headers = {**self.headers, **foreign, 'X-Hermes-Window-Ticket': 'fixture'}
        result = await self.client.post('/webapp/window-session', headers=headers)
        self.assertEqual(result.status, 200)
        request, = self.received
        self.assertEqual(request.headers['Origin'], 'http://127.0.0.1:8766')
        self.assertEqual(request.headers['X-Hermes-Window-Ticket'], 'fixture')
        for name in foreign:
            self.assertNotIn(name, request.headers)

        payload = b'--test\r\nContent-Disposition: form-data; name="file"\r\n\r\n\x00\xff\r\n--test--\r\n'
        headers = {**self.headers, 'Content-Type': 'multipart/form-data; boundary=test',
                   'X-Hermes-Session-Token': 'fixture-session'}
        response = await self.client.post('/api/files?profile=default', headers=headers, data=payload)
        self.assertEqual(await response.read(), payload)
        request = self.received[-1]
        self.assertEqual(request.query['profile'], 'default')
        self.assertEqual(request.headers['Content-Type'], headers['Content-Type'])
        self.assertEqual(request.headers['X-Hermes-Session-Token'], 'fixture-session')

    async def test_stream_yields_before_upstream_finishes(self):
        try:
            async with asyncio.timeout(3):
                result = await self.client.get('/stream', headers=self.headers)
                self.assertEqual(result.content_type, 'text/event-stream')
                self.assertEqual(await result.content.readuntil(b'\n\n'), b'data: first\n\n')
        finally:
            self.finish.set()
        self.assertEqual(await result.read(), b'data: last\n\n')

    async def test_websocket_rewrites_origin_and_preserves_protocol_tickets_and_frames(self):
        protocols = ['hermes-gateway-v1', 'hermes-gateway-ticket.fixture']
        async with asyncio.timeout(5):
            ws = await self.client.ws_connect('/api/ws?profile=default', headers=self.headers, protocols=protocols)
            request, = self.received
            self.assertEqual(request.host, '127.0.0.1:8766')
            self.assertEqual(request.headers['Origin'], 'http://127.0.0.1:8766')
            self.assertEqual(request.query['profile'], 'default')
            self.assertIn(protocols[1], request.headers['Sec-WebSocket-Protocol'])
            self.assertEqual(ws.protocol, protocols[0])
            await ws.send_str('通話')
            self.assertEqual(await ws.receive_str(), '通話')
            await ws.send_bytes(b'\x00\xff')
            self.assertEqual(await ws.receive_bytes(), b'\x00\xff')
            await ws.close()
