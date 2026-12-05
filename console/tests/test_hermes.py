import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]

from hermes_bridge import Provider, container_command, private_bridge, provider_routes, scoped_mcp
from starlette.applications import Starlette


class HermesBoundary(unittest.IsolatedAsyncioTestCase):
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
