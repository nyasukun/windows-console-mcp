"""Both MCP transports on the same authenticated HTTPS listener."""
import asyncio
from contextlib import asynccontextmanager
import io
from ipaddress import IPv4Interface
from pathlib import Path
import socket
import ssl
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from aiohttp import web
from mcp import ClientSession, types
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError
from PIL import Image
from pydantic import AnyUrl
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
import hermes_bridge
import service
import sse
from hermes.voice import object_result
from console.tests.test_published_mcp import make_certificate
from vm_manager import VMManager
from walkthrough import Walkthrough


FORWARDED_HOST = '127.0.0.1:16084'


class StreamableMcp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hermes_bridge, 'STATE', state))
        self.enterContext(patch('sse_connection.SERVICE_STATE', state))
        cert, key = make_certificate(state)
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        token = b'local-streamable-mcp-fixture-token'
        self.base = f'https://127.0.0.1:{port}'
        app = sse.application(IPv4Interface('127.0.0.1/8'), port, token)
        server = uvicorn.Server(uvicorn.Config(app, log_level='error', access_log=False, ssl_certfile=cert,
                                               ssl_keyfile=key, proxy_headers=False, timeout_graceful_shutdown=2))
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup(sockets=[listener])
        self.addAsyncCleanup(server.shutdown)
        self.headers = {'Authorization': 'Bearer ' + token.decode()}
        self.tls = ssl.create_default_context(cafile=str(cert))
        self.client = await self.enterAsyncContext(self.http_client())

    def http_client(self, **kwargs):
        return httpx.AsyncClient(verify=self.tls, trust_env=False, **kwargs)

    async def start_displays(self):
        state = hermes_bridge.STATE
        manager = VMManager(state=state / 'inventory', media=state, legacy_state=state / 'legacy')
        self.enterContext(patch.object(service, 'manager', manager))
        control = state / 'control.sock'
        for name in ('CONTROL', 'LEGACY_CONTROL'):
            self.enterContext(patch.object(service, name, control))
        chrome = manager.create_endpoint('Chrome', 'browser')['id']
        android = manager.create_endpoint('Android', 'android')['id']
        tab = 'A' * 32
        self.chrome = dict(endpoint_id=chrome, tab_id=tab, views='demo')
        self.android = dict(endpoint_id=android, views='demo')
        self.disconnected = asyncio.Queue()
        self.overlays = {}
        app = web.Application()

        async def frames(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            image = io.BytesIO()
            size = (320, 180) if '/browser/' in request.path else (180, 320)
            Image.new('RGB', size).save(image, 'PNG')
            try:
                await ws.send_bytes(image.getvalue())
                await ws.receive()
            finally:
                self.disconnected.put_nowait(request.path)
            return ws

        for endpoint, suffix in ((chrome, f'/browser/tabs/{tab}'), (android, '')):
            path = f'/endpoints/{endpoint}{suffix}'
            overlay = self.overlays[endpoint] = Walkthrough()
            self.addCleanup(overlay.clear)
            app.router.add_get(path + '/walkthrough', overlay.events)
            app.router.add_get(path + '/frames', frames)
        runner = web.AppRunner(app, access_log=None, handler_cancellation=True)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, str(control)).start()

    @asynccontextmanager
    async def connect(self, path, *, headers=None):
        async with (self.http_client(headers=headers or self.headers) as http,
                    streamable_http_client(self.base + path, http_client=http) as (read, write, get_id),
                    ClientSession(read, write) as session):
            info = await session.initialize()
            self.assertTrue(info.capabilities.resources.subscribe)
            self.assertTrue(get_id())
            yield session, get_id()

    async def test_parallel_demo_streams_disconnect_with_the_session(self):
        await self.start_displays()
        async with asyncio.timeout(20):
            async with self.connect('/mcp') as (session, _):
                results = await asyncio.gather(session.call_tool('console_stream_open', self.chrome),
                                               session.call_tool('console_stream_open', self.android))
            for result in results:
                self.assertFalse(result.isError, result.content)
            self.assertNotEqual(object_result(results[0])['stream_id'], object_result(results[1])['stream_id'])
            self.assertCountEqual([await self.disconnected.get(), await self.disconnected.get()], [
                f"/endpoints/{self.chrome['endpoint_id']}/browser/tabs/{self.chrome['tab_id']}/frames",
                f"/endpoints/{self.android['endpoint_id']}/frames"])

    async def test_demo_streams_are_recoverable_and_isolated_across_transports(self):
        await self.start_displays()
        updates = asyncio.Queue()

        async def receive(message):
            if isinstance(message, types.ServerNotification) and isinstance(message.root, types.ResourceUpdatedNotification):
                updates.put_nowait(str(message.root.params.uri))

        async def call(session, name, **args):
            result = await session.call_tool(name, args)
            self.assertFalse(result.isError, result.content)
            return object_result(result)

        async def open_pair(session):
            chrome, android = await asyncio.gather(call(session, 'console_stream_open', **self.chrome),
                                                   call(session, 'console_stream_open', **self.android))
            self.assertNotEqual(chrome['stream_id'], android['stream_id'])
            again = await call(session, 'console_stream_open', **self.chrome)
            self.assertEqual(again['stream_id'], chrome['stream_id'])
            listed = (await call(session, 'console_stream_list'))['streams']
            self.assertCountEqual([(s['stream_id'], s['endpoint_id'], s['tab_id']) for s in listed], [
                (chrome['stream_id'], self.chrome['endpoint_id'], self.chrome['tab_id']),
                (android['stream_id'], self.android['endpoint_id'], None)])
            return chrome, android

        async with (asyncio.timeout(20),
                    self.connect('/mcp') as (http, _),
                    sse_client(self.base + '/sse', headers=self.headers, httpx_client_factory=self.http_client) as streams,
                    ClientSession(*streams, message_handler=receive) as legacy):
            await legacy.initialize()
            chrome, android = await open_pair(legacy)
            chrome_uri, android_uri = AnyUrl(chrome['frame_uri']), AnyUrl(android['frame_uri'])
            self.assertEqual((await call(http, 'console_stream_list'))['streams'], [])
            with self.assertRaises(McpError):
                await http.read_resource(chrome_uri)
            with self.assertRaises(McpError):
                await http.subscribe_resource(android_uri)
            denied = await http.call_tool('console_stream_close', {'stream_id': chrome['stream_id']})
            self.assertTrue(denied.isError)

            other = await open_pair(http)
            for item in other:
                uri = AnyUrl(item['frame_uri'])
                await http.subscribe_resource(uri)
                self.assertEqual((await http.read_resource(uri)).contents[0].mimeType, 'image/jpeg')
            closed = await call(http, 'console_stream_close_all')
            self.assertEqual(closed['closed'], 2)
            self.assertCountEqual(closed['stream_ids'], [item['stream_id'] for item in other])
            self.assertEqual((await call(http, 'console_stream_list'))['streams'], [])

            await legacy.subscribe_resource(chrome_uri)
            await legacy.subscribe_resource(android_uri)
            first = (await legacy.read_resource(chrome_uri)).contents[0].blob
            second = (await legacy.read_resource(android_uri)).contents[0].blob
            self.assertNotEqual(first, second)
            self.overlays[self.chrome['endpoint_id']].show(dict(x=100, y=100, text='', duration_seconds=30))
            self.assertEqual(await asyncio.wait_for(updates.get(), 3), str(chrome_uri))
            self.assertNotEqual((await legacy.read_resource(chrome_uri)).contents[0].blob, first)
            await legacy.unsubscribe_resource(chrome_uri)
            await call(legacy, 'console_stream_close', stream_id=chrome['stream_id'])
            with self.assertRaises(McpError):
                await legacy.read_resource(chrome_uri)
            listed = (await call(legacy, 'console_stream_list'))['streams']
            self.assertEqual([item['stream_id'] for item in listed], [android['stream_id']])
            self.overlays[self.android['endpoint_id']].show(dict(x=100, y=100, text='', duration_seconds=30))
            self.assertEqual(await asyncio.wait_for(updates.get(), 3), str(android_uri))
            self.assertNotEqual((await legacy.read_resource(android_uri)).contents[0].blob, second)
            await legacy.unsubscribe_resource(android_uri)

    async def test_both_paths_require_authentication_and_reject_untrusted_origins(self):
        for path in ('/sse', '/mcp'):
            for method in ('POST', 'GET', 'DELETE'):
                response = await self.client.request(method, self.base + path)
                self.assertEqual(response.status_code, 401)
                for header in ({'Origin': 'https://elsewhere.invalid'}, {'Host': 'another.invalid'}):
                    response = await self.client.request(method, self.base + path, headers={**self.headers, **header})
                    self.assertEqual(response.status_code, 403)
            unknown = await self.client.post(self.base + path, headers={**self.headers, 'Mcp-Session-Id': 'missing'})
            self.assertEqual(unknown.status_code, 404)

    async def test_forwarded_host_requires_bearer_and_matching_origin(self):
        for method, path in (('POST', '/mcp'), ('GET', '/sse'), ('POST', '/messages/')):
            for headers, expected in (
                ({'Host': FORWARDED_HOST}, 401),
                ({'Host': FORWARDED_HOST, 'Authorization': 'Bearer invalid'}, 401),
                ({**self.headers, 'Host': '127.0.0.1:16085'}, 403),
                ({**self.headers, 'Host': FORWARDED_HOST, 'Origin': self.base}, 403),
                ({**self.headers, 'Origin': f'https://{FORWARDED_HOST}'}, 403),
                ({**self.headers, 'Host': FORWARDED_HOST, 'Origin': f'http://{FORWARDED_HOST}'}, 403),
            ):
                with self.subTest(path=path, host=headers.get('Host'), origin=headers.get('Origin'),
                                  authenticated='Authorization' in headers):
                    async with self.client.stream(method, self.base + path, headers=headers) as response:
                        self.assertEqual(response.status_code, expected)

    async def test_forwarded_host_supports_both_transports_and_advertises_forwarded_wss(self):
        endpoint = 'a' * 12
        path = '/devtools/browser/1234-abcd'
        expected = f'wss://{FORWARDED_HOST}/cdp/{endpoint}{path}'
        self.enterContext(patch('endpoint_access.chrome_client'))
        self.enterContext(patch('endpoint_access.browser_debug_path', return_value=path))
        for origin in (None, f'https://{FORWARDED_HOST}'):
            headers = {**self.headers, 'Host': FORWARDED_HOST}
            if origin:
                headers['Origin'] = origin
            with self.subTest(origin=origin):
                async with (asyncio.timeout(20),
                            self.connect('/mcp', headers=headers) as (streamable, _),
                            sse_client(self.base + '/sse', headers=headers,
                                       httpx_client_factory=self.http_client) as streams,
                            ClientSession(*streams) as legacy):
                    await legacy.initialize()
                    for session in (streamable, legacy):
                        result = await session.call_tool('browser_playwright_connection', {'endpoint_id': endpoint})
                        self.assertFalse(result.isError, result.content)
                        self.assertEqual(object_result(result)['cdp_url'], expected)

    async def test_same_url_serves_legacy_sse_and_independent_streamable_sessions(self):
        async with (asyncio.timeout(20),
                    sse_client(self.base + '/sse', headers=self.headers, httpx_client_factory=self.http_client) as streams,
                    ClientSession(*streams) as legacy):
            await legacy.initialize()
            names = {t.name for t in (await legacy.list_tools()).tools}
            self.assertIn('hermes_inspect', names)
            self.assertTrue({'agentmail_status', 'agentmail_list_messages', 'agentmail_list_all_messages',
                             'agentmail_get_message',
                             'agentmail_send_message', 'agentmail_reply_to_message'} <= names)
            self.assertFalse(object_result(await legacy.call_tool('agentmail_status', {}))['configured'])
            async with self.connect('/sse') as (first, ident):
                async with self.connect('/mcp') as (second, other):
                    self.assertNotEqual(ident, other)
                    for session in (first, second):
                        self.assertEqual({t.name for t in (await session.list_tools()).tools}, names)
                        result = await session.call_tool('hermes_inspect', {})
                        self.assertFalse(result.isError)
                        self.assertIn('revision', object_result(result))
                        self.assertFalse(object_result(await session.call_tool('agentmail_status', {}))['configured'])
                stale = await self.client.post(self.base + '/mcp', headers={**self.headers, 'Mcp-Session-Id': other})
                self.assertEqual(stale.status_code, 404)
                await first.send_ping()
            await legacy.send_ping()
