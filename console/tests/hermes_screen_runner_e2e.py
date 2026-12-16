"""Exercise the installed Hermes gateway with real MCP tools and a local inference fixture."""
import asyncio
import base64
import io
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from mcp.server.fastmcp import FastMCP
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console')]
from console.tests.hermes_e2e import model_reply
from hermes import screen_runner
from hermes.config import Provider


def frame(color):
    data = io.BytesIO()
    Image.new('RGB', (160, 90), color).save(data, 'JPEG')
    return base64.b64encode(data.getvalue()).decode()


class ScreenRunner(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = Provider('openrouter', 'fixture-only', 'openai/gpt-6.2-sol')
        self.tools = FastMCP('Test screen', stateless_http=True, json_response=True, streamable_http_path='/')
        self.markers = []

        @self.tools.tool()
        async def mark(x: int) -> str:
            self.markers.append(x)
            return 'marked'

        self.requests = []
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        client = httpx.AsyncClient
        transport = httpx.MockTransport(self.upstream)
        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: client(transport=transport, **kw)))

    async def upstream(self, request):
        message = json.loads(request.content)
        self.requests.append(message)
        conversation = message['messages']
        text = json.dumps(conversation)
        if ('first-turn' in text or 'wait-turn' in text) and not any(m['role'] == 'tool' for m in conversation):
            if 'wait-turn' in text:
                # Return a tool call after the stop. It must never reach the MCP.
                self.started.set()
                await self.release.wait()
            tool = next(t['function']['name'] for t in message['tools'] if t['function']['name'].endswith('__mark'))
            return model_reply(message, {'tool_calls': [{
                'index': 0, 'id': 'mark1', 'type': 'function',
                'function': {'name': tool, 'arguments': '{"x":77}'},
            }]})
        return model_reply(message, {'content': 'checked' if 'first-turn' in text else 'continued'})

    async def test_fresh_frame_and_only_session_tools(self):
        async with screen_runner.open_agent(self.provider, self.tools) as agent:
            self.assertEqual(await agent.ask('first-turn', frame('red')), 'checked')
            self.assertEqual(await agent.ask('second-turn', frame('blue')), 'continued')
            self.assertEqual(await agent.ask('terminal-turn', None), 'continued')
        self.assertEqual(self.markers, [77])
        self.assertEqual(len(self.requests), 4)
        for request in self.requests:
            names = [t['function']['name'] for t in request['tools']]
            self.assertEqual(len(names), 1, names)
            self.assertTrue(names[0].endswith('__mark'), names)
        for request, channel in zip((self.requests[0], self.requests[2]), (0, 2), strict=True):
            user, = [m['content'] for m in request['messages'] if m['role'] == 'user']
            image, = [part['image_url']['url'] for part in user if part['type'] == 'image_url']
            with Image.open(io.BytesIO(base64.b64decode(image.split(',', 1)[1]))) as displayed:
                self.assertEqual(displayed.size, (160, 90))
                self.assertGreater(displayed.getpixel((80, 45))[channel], 245)
        self.assertNotIn('first-turn', json.dumps(self.requests[2]))
        self.assertNotIn('data:image/', json.dumps(self.requests[3]))

    async def test_interrupt_discards_pending_answer_and_accepts_correction(self):
        async with screen_runner.open_agent(self.provider, self.tools) as agent:
            worker = agent.process.pid
            pending = asyncio.create_task(agent.ask('wait-turn', None))
            try:
                await asyncio.wait_for(self.started.wait(), 30)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(pending, 10)
            finally:
                self.release.set()
            self.assertEqual(await agent.ask('correct-turn', None), 'continued')
            self.assertEqual(agent.process.pid, worker)
        self.assertEqual(self.markers, [])
        self.assertEqual(len(self.requests), 2)

    async def test_shutdown_during_spawn_removes_the_worker(self):
        # Cancel the request after Docker has received 'run' but before asyncio
        # has returned the process handle. No orphan can retain the screen.
        started, release = asyncio.Event(), asyncio.Event()
        removing, finish = asyncio.Event(), asyncio.Event()
        spawn = asyncio.create_subprocess_exec
        worker = name = None

        async def slow_spawn(*args, **kwargs):
            nonlocal worker, name
            if args[:3] == ('docker', 'rm', '-f'):
                removing.set()
                await finish.wait()
            process = await spawn(*args, **kwargs)
            if args[:2] == ('docker', 'run'):
                name = args[args.index('--name') + 1]
                worker = process
                started.set()
                await release.wait()
            return process

        async def open_screen():
            async with screen_runner.open_agent(self.provider, self.tools):
                self.fail('The cancelled startup should not open the screen')

        with patch.object(asyncio, 'create_subprocess_exec', slow_spawn):
            task = asyncio.create_task(open_screen())
            try:
                await asyncio.wait_for(started.wait(), 10)
                task.cancel()
                await asyncio.sleep(0)
                release.set()
                # A second cancellation can arrive during final web shutdown.
                await asyncio.wait_for(removing.wait(), 10)
                task.cancel()
                await asyncio.sleep(0)
                finish.set()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 12)
                self.assertIsNotNone(worker.returncode)
            finally:
                release.set()
                finish.set()
                if worker and worker.returncode is None:
                    worker.stdin.close()
                    await asyncio.sleep(1)
                    cleanup = await spawn('docker', 'rm', '-f', name)
                    await cleanup.wait()
                    await worker.wait()

    async def test_missing_bridge_terminates_guest_without_docker_cleanup(self):
        async with screen_runner.open_agent(self.provider, self.tools) as agent:
            (agent.directory / 'bridge.sock').unlink()
            await asyncio.wait_for(agent.process.wait(), 7)
