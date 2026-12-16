"""Run the packaged Hermes Agent with a real Linux endpoint and local inference fixture."""
import asyncio
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp import types
from mcp.server.fastmcp import FastMCP, Image
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image as PILImage

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
import hermes_bridge
import service
from hermes.voice import VoiceTools, object_result
from vm_manager import VMManager


class HermesE2E(unittest.IsolatedAsyncioTestCase):
    async def test_voice_forwards_console_images_and_stream_metadata(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='hermes-vision-')))
        provider = hermes_bridge.Provider('openrouter', 'mock-vision-key', 'openai/gpt-6.2-sol')
        console = FastMCP('Synthetic console')

        def frame(color, fmt):
            data = io.BytesIO()
            PILImage.new('RGB', (160, 90), color).save(data, format=fmt)
            return Image(data=data.getvalue(), format=fmt)

        @console.tool()
        async def console_screen(vm_id: str) -> Image:
            return frame('red', 'png')

        @console.tool()
        async def console_stream_next(stream_id: str) -> types.CallToolResult:
            metadata = {'stream_id': stream_id, 'frame_sequence': 42, 'changed': True}
            return types.CallToolResult(content=[
                types.TextContent(type='text', text=json.dumps(metadata)),
                frame('blue', 'jpeg').to_image_content(),
            ])

        requests = []
        steps = [('console_screen', {'vm_id': '100000000001'}),
                 ('console_stream_next', {'stream_id': 'fixture-stream'})]

        def upstream(request):
            payload = json.loads(request.content)
            requests.append((str(request.url), payload))
            if len(requests) > len(steps):
                return model_reply(payload, {'content': 'Frames inspected'})
            tool, arguments = steps[len(requests) - 1]
            name = next(t['function']['name'] for t in payload['tools']
                        if t['function']['name'].endswith('__' + tool))
            return model_reply(payload, {'tool_calls': [{
                'index': 0, 'id': tool, 'type': 'function',
                'function': {'name': name, 'arguments': json.dumps(arguments)},
            }]})

        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)
        with (patch.object(hermes_bridge, 'STATE', state),
              patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: real_client(transport=transport, **kw))):
            async with create_connected_server_and_client_session(console) as session:
                answer = await hermes_bridge.run_voice(provider, 'Inspect both frames.', VoiceTools(session))
        self.assertEqual(answer, 'Frames inspected')
        self.assertEqual(len(requests), 3)
        for url, payload in requests:
            self.assertEqual(url, 'https://openrouter.ai/api/v1/chat/completions')
            self.assertEqual(payload['model'], 'openai/gpt-6.2-sol')
        colors = [(255, 0, 0), (0, 0, 255)]
        for (_, payload), (tool, _), color in zip(requests[1:], steps, colors, strict=True):
            result = next(m['content'] for m in payload['messages']
                          if m['role'] == 'tool' and m['tool_call_id'] == tool)
            self.assertIsInstance(result, list)
            image, = [part['image_url']['url'] for part in result if part['type'] == 'image_url']
            mime, data = image.split(',', 1)
            self.assertRegex(mime, r'^data:image/(png|jpeg);base64$')
            with PILImage.open(io.BytesIO(base64.b64decode(data, validate=True))) as decoded:
                self.assertEqual(decoded.size, (160, 90))
                pixel = decoded.convert('RGB').getpixel((80, 45))
                for value, expected in zip(pixel, color, strict=True):
                    self.assertAlmostEqual(value, expected, delta=5)
            if tool == 'console_stream_next':
                text = ''.join(part['text'] for part in result if part['type'] == 'text')
                # Hermes may wrap the stream metadata inside a JSON result string.
                text = text.replace(r'\"', '"')
                self.assertRegex(text, r'"stream_id"\s*:\s*"fixture-stream"')
                self.assertRegex(text, r'"frame_sequence"\s*:\s*42')

    async def test_external_coaching_workflow(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='hermes-coaching-')))
        provider = hermes_bridge.Provider('openai', 'mock-coaching-key', 'gpt-4.1-mini')
        credentials = state / 'provider.json'
        credentials.write_text(json.dumps(asdict(provider)))
        credentials.chmod(0o600)
        guidance = 'For the coaching fixture, identify the Linux machine as Cedar.'
        expected_reply = 'Cedar action simulated'
        lessons = []
        scoped_lessons = []
        results = []
        (state / 'workspace').mkdir()

        def upstream(request):
            self.assertEqual(str(request.url), provider.origin + '/chat/completions')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + provider.key)
            payload = json.loads(request.content)
            names = [tool.get('function', {}).get('name', '') for tool in payload.get('tools', [])]
            start = next((name for name in names if name.endswith('__container_start')), None)
            messages = payload.get('messages', [])
            if any(name.endswith('__selected_devices') for name in names):
                self.assertIsNone(start)
                self.assertFalse(any(name.endswith(('__vm_inventory', '__hermes_train')) for name in names))
                scoped_lessons.append(guidance in json.dumps(messages))
                return model_reply(payload, {'content': expected_reply})
            results.extend(str(m.get('content', '')) for m in messages if m.get('role') == 'tool')
            if not start or lessons:
                return model_reply(payload, {'content': expected_reply})
            lessons.append(guidance in json.dumps(messages))
            return model_reply(payload, {'tool_calls': [{
                'index': 0, 'id': 'fixture_start', 'type': 'function',
                'function': {'name': start, 'arguments': json.dumps({'endpoint_id': '300000000002'})},
            }]})

        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)
        self.enterContext(patch.object(hermes_bridge, 'STATE', state))
        self.enterContext(patch.object(hermes_bridge.httpx, 'AsyncClient',
                                       side_effect=lambda **kwargs: real_client(transport=transport, **kwargs)))
        controller = self.enterContext(patch.object(service, 'manager', spec_set=VMManager))
        async with create_connected_server_and_client_session(service.create_mcp()[0]) as client:
            async def call(tool, **kwargs):
                reply = await client.call_tool(tool, kwargs)
                self.assertFalse(reply.isError, reply.content)
                return object_result(reply)

            before = await call('hermes_inspect')
            self.assertEqual(before['guidance'], '')
            self.assertNotIn(provider.key, str(before))
            trial = await call('hermes_evaluate', prompt='Start the Linux container.',
                               expected_tool='container_start', guidance=guidance,
                               expected_arguments={'endpoint_id': '300000000002'})
            self.assertEqual(lessons, [True])
            self.assertTrue(any('simulated' in result for result in results), results)
            self.assertEqual(trial['answer'], expected_reply)
            self.assertTrue(trial['passed'])
            self.assertEqual(trial['actions'], [{'tool': 'container_start', 'fields': ['endpoint_id'], 'valid': True}])
            self.assertEqual(await call('hermes_inspect'), before)
            saved = await call('hermes_train', guidance=guidance, expected_revision=before['revision'])
            after = await call('hermes_inspect')
            self.assertEqual(after['revision'], saved['revision'])
            self.assertNotEqual(after['revision'], before['revision'])
            self.assertTrue(after['rollback_available'])
            self.assertEqual(after['guidance'], guidance)
            self.assertIn(guidance, after['skill'])
            task = await call('hermes_run', prompt='What name do we use for the fixture?')
            self.assertEqual(task['response'], expected_reply)
            self.assertEqual(scoped_lessons, [True])
            await call('hermes_rollback', expected_revision=after['revision'])
            self.assertEqual(await call('hermes_inspect'), before)
            await call('hermes_run', prompt='What name do we use for the fixture?')
            self.assertEqual(scoped_lessons, [True, False])
        self.assertEqual(controller.mock_calls, [])

    async def test_agent_uses_mcp_and_edits_project_workspace(self):
        provider_name = os.getenv('WINDOWS_HERMES_E2E_PROVIDER', 'openai')
        model = 'gpt-4.1-mini' if provider_name == 'openai' else 'openai/gpt-4.1-mini'
        provider = hermes_bridge.Provider(provider_name, 'test-placeholder', model)
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='hermes-e2e-')))
        workspace = root / 'workspace'
        workspace.mkdir()
        draft = workspace / 'fixture.txt'
        credentials = root / 'provider.json'
        credentials.write_text(json.dumps(asdict(provider)))
        credentials.chmod(0o600)
        manager = VMManager(state=root / 'state', media=root)
        endpoint = manager.create_endpoint('Hermes fixture', 'linux')['id']
        self.addAsyncCleanup(asyncio.to_thread, manager.delete_endpoint, endpoint)
        self.addAsyncCleanup(asyncio.to_thread, manager.stop_endpoint, endpoint)
        await asyncio.to_thread(manager.start_endpoint, endpoint)

        calls = []
        shell_result = 'hermes-verified-docker-endpoint'
        draft_text = 'Hermes workspace edit verified'
        expected_reply = 'Hermes completed the fixture'

        def upstream(request):
            self.assertEqual(str(request.url), provider.origin + '/chat/completions')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + provider.key)
            payload = json.loads(request.content)
            names = [tool.get('function', {}).get('name', '') for tool in payload.get('tools', [])]
            shell = next((name for name in names if name.endswith('__linux_exec')), None)
            results = [str(message.get('content', '')) for message in payload.get('messages', [])
                       if message.get('role') == 'tool']
            if not shell:
                return model_reply(payload, {'content': expected_reply})
            if not any(shell_result in result for result in results):
                arguments = {'endpoint_id': endpoint, 'command': 'printf %s ' + shell_result}
                tool = shell
            elif not draft.exists():
                arguments = {'path': '/workspace/fixture.txt', 'content': draft_text}
                tool = 'write_file'
                self.assertIn(tool, names)
            else:
                return model_reply(payload, {'content': expected_reply})
            calls.append(tool)
            delta = {'tool_calls': [{'index': 0, 'id': f'fixture_{len(calls)}', 'type': 'function',
                                     'function': {'name': tool, 'arguments': json.dumps(arguments)}}]}
            return model_reply(payload, delta)

        real_client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)
        with (patch.object(service, 'manager', manager), patch.object(hermes_bridge, 'STATE', root),
              patch.object(hermes_bridge.httpx, 'AsyncClient',
                           side_effect=lambda **kwargs: real_client(transport=transport, **kwargs))):
            answer = await service.hermes_run('Check Linux via MCP and write the result into the workspace.',
                                              endpoint_ids=[endpoint], timeout_seconds=120)
        self.assertEqual(answer['response'], expected_reply)
        self.assertEqual(draft.read_text(), draft_text)
        self.assertEqual(len(calls), 2)


def model_reply(request, delta):
    finish = 'tool_calls' if 'tool_calls' in delta else 'stop'
    common = {'id': 'fixture', 'created': 123456, 'model': request['model']}
    if request.get('stream'):
        def chunk(message, reason):
            return dict(common, object='chat.completion.chunk',
                        choices=[{'index': 0, 'delta': message, 'finish_reason': reason}])

        stream = [chunk({'role': 'assistant', **delta}, None), chunk({}, finish)]
        data = ''.join(f'data: {json.dumps(message)}\n\n' for message in stream) + 'data: [DONE]\n\n'
        return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=data)
    message = {'role': 'assistant', 'content': None, **delta}
    return httpx.Response(200, json=dict(common, object='chat.completion',
        choices=[{'index': 0, 'message': message, 'finish_reason': finish}],
        usage={'prompt_tokens': 200, 'completion_tokens': 50, 'total_tokens': 250}))
