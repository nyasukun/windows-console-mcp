import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from contextlib import asynccontextmanager
from mcp.shared.memory import create_connected_server_and_client_session

import httpx
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]

from hermes_bridge import Provider, container_command, private_bridge, provider_routes, scoped_mcp
from hermes import setup
import hermes_http
import service
import sse_connection
from vm_manager import VMManager, template_fingerprint
import hermes_bridge
from starlette.applications import Starlette


class HermesSetup(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(setup, 'STATE', self.root))
        self.provider = self.root / 'provider.json'
        self.provider.write_text('existing inference settings')

    def test_update_pulls_pinned_image_without_replacing_settings(self):
        with (patch.object(sys, 'argv', ['setup.py', '--update-image']),
              patch.object(setup.subprocess, 'run') as docker):
            setup.main()
        argv = docker.call_args.args[0]
        self.assertEqual(argv[:2], ['docker', 'pull'])
        self.assertRegex(argv[2], r'^nousresearch/hermes-agent:v1\.0\.3@sha256:[a-f0-9]{64}$')
        self.assertEqual(self.provider.read_text(), 'existing inference settings')

    def test_live_setup_only_writes_private_live_settings(self):
        with (patch.object(sys, 'argv', ['setup.py', '--gpt-live', '--live-model', 'gpt-live-1']),
              patch.object(setup, 'getpass', return_value='voice-key')):
            setup.main()
        live = self.root / 'gpt-live.json'
        self.assertEqual(live.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(live.read_text()), {'model': 'gpt-live-1', 'key': 'voice-key'})
        self.assertEqual(self.provider.read_text(), 'existing inference settings')


class HermesCall(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hermes_bridge, 'STATE', self.root))
        self.configure('provider.json', name='openrouter', model='demo/model', key='inference-key')
        self.configure('gpt-live.json', model='gpt-live-1.1', key='voice-key')
        self.reply = httpx.Response(201, json={'transport': {'type': 'webrtc', 'sdp': 'answer'}})
        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(self.upstream)
        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=lambda **kwargs:
                                      real_client(transport=transport, **kwargs)))
        app = web.Application()
        self.manager = VMManager(state=self.root / "managed", media=self.root)
        self.enterContext(patch.object(service, 'manager', self.manager))
        self.enterContext(patch.object(self.manager, 'statuses', return_value={}))
        self.enterContext(patch.object(sse_connection, 'published_mcp', self.published))
        self.sessions = []
        hermes_http.install(app)
        self.client = await self.enterAsyncContext(TestClient(TestServer(app)))

    @asynccontextmanager
    async def published(self):
        mcp, _ = service.create_mcp()
        async with create_connected_server_and_client_session(mcp) as session:
            self.sessions.append(session)
            yield session

    def configure(self, filename, **config):
        path = self.root / filename
        path.write_text(json.dumps(config))
        path.chmod(0o600)

    def upstream(self, request):
        self.assertEqual(request.method, 'POST')
        self.assertEqual(str(request.url), 'https://api.openai.com/v1/live/sessions')
        self.assertEqual(request.headers['authorization'], 'Bearer voice-key')
        self.assertNotIn(b'inference-key', request.content)
        body = json.loads(request.content)
        self.assertEqual(body['transport'], {'type': 'webrtc', 'sdp': 'offer'})
        self.assertEqual(body['session']['model'], 'gpt-live-1.1')
        self.assertEqual(body['session']['delegation'], {'type': 'client'})
        self.assertCountEqual(body['session']['client']['data_channel']['allowed_client_events'],
                              ['session.commentary.append', 'session.close'])
        return self.reply

    async def offer(self):
        socket = await self.client.ws_connect('/api/hermes/call')
        self.assertEqual(await socket.receive_json(timeout=2), {
            'type': 'ready', 'live_model': 'gpt-live-1.1', 'inference_model': 'demo/model'})
        await socket.send_json({'type': 'offer', 'sdp': 'offer'})
        return socket

    async def test_call_uses_original_provider_even_if_settings_change(self):
        socket = await self.offer()
        self.assertEqual(await socket.receive_json(timeout=2), {'type': 'answer', 'sdp': 'answer'})
        self.configure('provider.json', name='openai', model='replacement', key='replacement-key')
        calls = []

        async def infer(provider, prompt, mcp):
            calls.append((provider, prompt))
            return '返答' * 500

        with patch.object(hermes_bridge, 'run_voice', infer):
            for ident in ('a', 'b'):
                await socket.send_json({'type': 'delegate', 'id': ident, 'transcript': 'あなた　こんにちは'})
                await socket.send_json({'type': 'delegate', 'id': ident, 'transcript': 'duplicate'})
                result = await socket.receive_json(timeout=2)
                self.assertEqual(result['id'], ident)
                self.assertTrue(result['content'].startswith('返答'))
                self.assertLessEqual(len(result['content'].encode()), 500)
        self.assertEqual(len(calls), 2)
        for provider, prompt in calls:
            self.assertEqual(provider, Provider('openrouter', 'inference-key', 'demo/model'))
            self.assertIn('こんにちは', prompt)

    async def test_call_exposes_public_tools_and_prepares_a_vm_without_automatic_creation(self):
        (self.root / 'private-iso-filename.iso').touch()
        template = self.manager.save_template('Windows 11', 'private-iso-filename.iso', 4, 8192, 64)
        socket = await self.offer()
        await socket.receive_json(timeout=2)
        prompts = []

        async def infer(provider, prompt, mcp):
            prompts.append(prompt)
            tools = await mcp.list_tools()
            self.assertEqual(tools, (await self.sessions[0].list_tools()).tools)
            self.assertTrue({'vm_create', 'container_start', 'console_stream_open', 'hermes_train',
                             'linux_exec', 'vm_inventory'} <= {tool.name for tool in tools})
            if len(prompts) == 1:
                await mcp.call_tool('vm_create', {'name': 'Example', 'template_id': template['id'], 'username': 'L U N A'})
                return 'created'  # An unverified claim must not announce success.
            return '返答'

        with patch.object(hermes_bridge, 'run_voice', infer):
            await socket.send_json({'type': 'delegate', 'id': 'a',
                'transcript': '新しくWindowsマシンを作ってほしいです。ユーザー名はルナ、L U N A、で、パスワードは無し'})
            result = await socket.receive_json(timeout=2)
            self.assertIn('Windows Console', prompts[0])
            self.assertNotIn('private-iso-filename', json.dumps(result))
            self.assertNotIn('created', result['content'])
            draft = result['draft']
            self.assertEqual(draft['username'], 'LUNA')
            self.assertEqual(draft['template_id'], template['id'])
            self.assertEqual(draft['templates'][0]['revision'], template_fingerprint(template))
            await socket.send_json({'type': 'delegate', 'id': 'b', 'transcript': 'それでいいです'})
            await socket.receive_json(timeout=2)
            self.assertIn('LUNA', prompts[1])
            self.assertIn('新しくWindows', prompts[1])
            self.assertFalse(self.manager.read()['vms'])
            await socket.send_json({'type': 'decision', 'status': 'dismissed', 'draft_id': 'a'})
            notice = await socket.receive_json(timeout=2)
            self.assertEqual(notice['type'], 'notice')
            self.assertFalse(self.manager.read()['vms'])

    async def test_overlapping_correction_is_processed_in_context_and_not_discarded(self):
        (self.root / 'test.iso').touch()
        self.manager.save_template('Windows', 'test.iso', 2, 4096, 64)
        socket = await self.offer()
        await socket.receive_json(timeout=2)
        started, resume = asyncio.Event(), asyncio.Event()
        prompts = []

        async def infer(provider, prompt, mcp):
            prompts.append(prompt)
            if len(prompts) == 1:
                started.set()
                await resume.wait()
                await mcp.call_tool('vm_create', {'name': 'Example', 'username': 'LUNA'})
            return 'answer'

        with patch.object(hermes_bridge, 'run_voice', infer):
            await socket.send_json({'type': 'delegate', 'id': 'first', 'transcript': '新しい仮想マシンをお願い'})
            await asyncio.wait_for(started.wait(), 2)
            await socket.send_json({'type': 'delegate', 'id': 'second', 'transcript': '名前はルナで'})
            await asyncio.sleep(.02)
            resume.set()
            result = await socket.receive_json(timeout=2)
            self.assertEqual(result['id'], 'second')
            self.assertEqual(result['draft']['username'], 'LUNA')
            self.assertFalse(self.manager.read()['vms'])
            self.assertIn('新しい仮想マシン', prompts[1])
            self.assertIn('名前はルナで', prompts[1])
            await socket.close()
            another = await self.offer()
            await another.receive_json(timeout=2)
            await another.send_json({'type': 'delegate', 'id': 'another', 'transcript': '初めまして'})
            await another.receive_json(timeout=2)
            self.assertNotIn('名前はルナで', prompts[2])

    async def test_create_is_confirmed_once_through_published_mcp_and_other_tools_relay(self):
        (self.root / 'test.iso').touch()
        template = self.manager.save_template('Test', 'test.iso', 2, 4096, 64)
        socket = await self.offer()
        await socket.receive_json(timeout=2)

        async def infer(provider, prompt, mcp):
            reply = await mcp.call_tool('vm_inventory', {})
            self.assertFalse(reply.isError)
            self.assertIn(template['id'], reply.content[0].text)
            await mcp.call_tool('vm_create', {'name': 'Preview', 'template_id': template['id']})
            return 'ok'

        with patch.object(hermes_bridge, 'run_voice', infer):
            await socket.send_json({'type': 'delegate', 'id': 'one', 'transcript': 'Windows VM'})
            reply = await socket.receive_json(timeout=3)
        self.assertFalse(self.manager.read()['vms'])
        confirmation = dict(type='decision', draft_id=reply['draft_id'], status='create', name='Final',
                            template_id=template['id'], template_revision=reply['draft']['templates'][0]['revision'],
                            username='LUNA')
        with patch.object(self.sessions[0], 'call_tool', wraps=self.sessions[0].call_tool) as send:
            await socket.send_json(confirmation)
            result = await socket.receive_json(timeout=2)
            self.assertEqual(result['type'], 'notice')
            self.assertEqual(send.await_args.args[0], 'vm_create')
            self.assertEqual(self.manager.vm(result['vm']['id'])['username'], 'LUNA')
            await socket.send_json(confirmation)
            self.assertEqual((await socket.receive_json(timeout=2))['type'], 'decision_error')
            self.assertEqual(send.await_count, 1)
        self.assertEqual(len(self.manager.read()['vms']), 1)

    async def test_mcp_unavailable_never_silently_uses_another_console(self):
        with patch.object(sse_connection, 'published_mcp', side_effect=RuntimeError('sensitive marker')):
            socket = await self.client.ws_connect('/api/hermes/call')
            result = await socket.receive_json(timeout=2)
        self.assertEqual(result['type'], 'error')
        self.assertIn('MCP', result['message'])
        self.assertNotIn('sensitive marker', result['message'])

    async def test_bad_live_key_permissions_fail_before_microphone(self):
        (self.root / 'gpt-live.json').chmod(0o644)
        socket = await self.client.ws_connect('/api/hermes/call')
        result = await socket.receive_json(timeout=2)
        self.assertEqual(result['type'], 'error')
        self.assertIn('--gpt-live', result['message'])
        self.assertNotIn('voice-key', result['message'])

    async def test_rejected_offer_closes_socket_and_allows_fresh_call(self):
        self.reply = httpx.Response(401, text='secret')
        socket = await self.offer()
        error = await socket.receive_json(timeout=2)
        self.assertEqual(error['type'], 'error')
        self.assertIn('401', error['message'])
        self.assertNotIn('secret', error['message'])
        self.assertEqual((await socket.receive(timeout=2)).type, WSMsgType.CLOSE)
        self.reply = httpx.Response(201, json={'transport': {'type': 'webrtc', 'sdp': 'retry'}})
        socket = await self.offer()
        self.assertEqual(await socket.receive_json(timeout=2), {'type': 'answer', 'sdp': 'retry'})

    async def test_disconnect_cancels_pending_inference(self):
        socket = await self.offer()
        self.assertEqual((await socket.receive_json(timeout=2))['type'], 'answer')
        started, stopped = asyncio.Event(), asyncio.Event()

        async def infer(provider, prompt, mcp):
            started.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()

        with patch.object(hermes_bridge, 'run_voice', infer):
            await socket.send_json({'type': 'delegate', 'id': 'd', 'transcript': '質問'})
            await asyncio.wait_for(started.wait(), 2)
            await socket.close()
            await asyncio.wait_for(stopped.wait(), 2)


class HermesBoundary(unittest.IsolatedAsyncioTestCase):
    def test_voice_uses_no_project_files(self):
        command = container_command('hermes-test', None, Path('/tmp/hermes-run'))
        self.assertEqual(command.count('--mount'), 1)
        self.assertIn('none', command)
        self.assertNotIn('target=/workspace', ' '.join(command))

    def test_live_model_cannot_be_used_for_inference(self):
        for model in ('gpt-live-1', 'openai/GPT-LIVE-1.1'):
            with self.assertRaises(ValueError):
                Provider('openrouter', 'key', model)
        with self.assertRaises(ValueError):
            hermes_bridge.GPTLive('key', 'gpt-5-mini')

    async def test_private_mcp_restricts_methods_and_checks_each_target(self):
        manager = Mock()
        manager.vm.return_value = {'id': 'allowed', 'internet_enabled': False}
        calls = []

        async def console_text(text: str, vm_id: str | None = None):
            calls.append((vm_id, text))
            return 'ok'

        async def configure_console(port: int):
            raise AssertionError('host administration was exposed')

        mcp = scoped_mcp(manager, [console_text, configure_console], ['allowed'], [])
        self.assertEqual({tool.name for tool in await mcp.list_tools()}, {'console_text', 'selected_devices'})
        for arguments in ({'text': 'hello'}, {'text': 'hello', 'vm_id': 'other'}):
            with self.assertRaisesRegex(Exception, 'scope'):
                await mcp.call_tool('console_text', arguments)
        await mcp.call_tool('console_text', {'text': 'hello', 'vm_id': 'allowed'})
        manager.vm.return_value['internet_enabled'] = True
        with self.assertRaisesRegex(Exception, 'isolated'):
            await mcp.call_tool('console_text', {'text': 'hello', 'vm_id': 'allowed'})
        self.assertEqual(calls, [('allowed', 'hello')])

    async def test_networked_devices_can_be_inspected_and_powered_without_guest_input(self):
        manager = Mock()
        manager.vm.return_value = {'id': 'allowed', 'topology_id': 'network'}

        async def vm_stop(vm_id: str):
            return {'stopped': vm_id}

        async def console_screen(vm_id: str):
            return {'screen': vm_id}

        async def console_keys(vm_id: str):
            raise AssertionError('networked guest input was allowed')

        mcp = scoped_mcp(manager, [vm_stop, console_screen, console_keys], ['allowed'], [])
        await mcp.call_tool('console_screen', {'vm_id': 'allowed'})
        await mcp.call_tool('vm_stop', {'vm_id': 'allowed'})
        with self.assertRaisesRegex(Exception, 'isolated'):
            await mcp.call_tool('console_keys', {'vm_id': 'allowed'})

    def test_container_uses_only_project_and_per_invocation_socket_mounts(self):
        command = container_command('hermes-test', Path('/tmp/hermes-work'), Path('/tmp/hermes-run'))
        self.assertIn('none', command)
        self.assertIn('--read-only', command)
        self.assertEqual(command.count('--mount'), 2)
        self.assertIn('source=/tmp/hermes-work,target=/workspace,type=bind', command)
        self.assertIn('source=/tmp/hermes-run,target=/run/windows-console,type=bind,readonly', command)
        self.assertNotIn('/var/run/docker.sock', ' '.join(command))

    def test_provider_choices_have_fixed_https_origins(self):
        self.assertEqual(Provider('openai', 'account-key', 'gpt-5-mini').origin, 'https://api.openai.com/v1')
        self.assertEqual(Provider('openrouter', 'account-key', 'openai/gpt-5-mini').origin,
                         'https://openrouter.ai/api/v1')
        with self.assertRaises(ValueError):
            Provider('https://localhost', 'account-key', 'model')

    async def test_private_bridge_serves_scoped_mcp_over_its_unix_socket(self):
        mcp = scoped_mcp(Mock(), [], [], [])
        provider = Provider('openai', 'fixture-key', 'fixture-model')
        path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        async with private_bridge(path, provider, mcp):
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(path / 'bridge.sock'))) as client:
                async with streamable_http_client('http://127.0.0.1:8765/mcp/', http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        tools = await session.list_tools()
                        self.assertEqual([tool.name for tool in tools.tools], ['selected_devices'])

    async def test_provider_bridge_uses_fixed_origin_and_keeps_key_local(self):
        for name, origin in [('openai', 'https://api.openai.com/v1'),
                             ('openrouter', 'https://openrouter.ai/api/v1')]:
            requests = []

            def upstream(request):
                requests.append(str(request.url))
                self.assertEqual(request.headers['authorization'], 'Bearer fixture-key')
                self.assertNotIn('x-forwarded-host', request.headers)
                return httpx.Response(200, headers={'Content-Type': 'text/event-stream'},
                                      content=b'data: [DONE]\n\n')

            provider = Provider(name, 'fixture-key', 'fixture-model')
            async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
                app = Starlette(routes=provider_routes(provider, client))
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                             base_url='http://localhost') as agent:
                    response = await agent.post('/provider/v1/chat/completions',
                                                json={'model': provider.model},
                                                headers={'Authorization': 'Bearer client-value',
                                                         'X-Forwarded-Host': 'other.example'})
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.text, 'data: [DONE]\n\n')
                    self.assertEqual(requests, [origin + '/chat/completions'])
                    self.assertEqual((await agent.post('/provider/v1/chat/completions', json={
                        'model': 'not-configured'
                    })).status_code, 400)
