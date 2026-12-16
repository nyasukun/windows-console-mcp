"""Exercise the stdio frame subscription and duplex input with a synthetic desktop."""
import asyncio
import base64
import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
from aiohttp import web
from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from PIL import Image
from pydantic import AnyUrl

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'mcp')]
import live
import service
from stream_input import batch_input
from walkthrough import Walkthrough


async def serve_fixture():
    updated = asyncio.Event()
    calls = []
    class Monitor:
        async def command(self, name, payload):
            calls.extend(payload['events'])
            updated.set()

    async def frames(_fps):
        while True:
            yield Image.new('RGB',(640,360),(len(calls)*35 % 255,0,0))
            await updated.wait()
            updated.clear()

    live.frames = frames
    app = web.Application()
    demo = Walkthrough()
    mcp = FastMCP('test-live')

    @mcp.tool()
    async def show_demo():
        demo.show(dict(text='スタートメニュー', x=8000, y=10000,
                       pointer_x=6000, pointer_y=8000, duration_seconds=1.5))

    app['shared'] = {'input_lock':asyncio.Lock(), 'held':False, 'monitor':Monitor()}
    app.router.add_get('/stream-input', batch_input)
    app.router.add_get('/walkthrough', demo.events)
    import tempfile
    with tempfile.TemporaryDirectory() as root:
        path = str(Path(root)/'stream.sock')
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        try:
            await web.UnixSite(runner,path).start()
            def connect():
                return aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path))
            await live.install(mcp,connect)()
        finally:
            demo.clear()
            await runner.cleanup()


class StreamLifecycle(unittest.IsolatedAsyncioTestCase):
    """Use the real VM resolver with a controllable, local framebuffer."""

    def setUp(self):
        self.ids = [f'{i:012x}' for i in range(1, 6)]
        self.vms = {ident: {'id': ident} for ident in self.ids}
        self.enterContext(patch.object(service.manager, 'read', return_value={'vms': self.vms}))
        self.enterContext(patch.object(live, 'frames', self.frames))
        self.mcp = FastMCP('stream-lifecycle')
        self.input_client = Mock(spec=aiohttp.ClientSession)
        self.input_client.ws_connect = AsyncMock(side_effect=ConnectionRefusedError())
        live.install(self.mcp, lambda: self.input_client, service.stream_target)
        self.started = asyncio.Queue()
        self.stopped = asyncio.Queue()
        self.disconnect = {ident: asyncio.Event() for ident in self.ids}
        self.blocked = {}
        self.addAsyncCleanup(self.call, 'close_all')

    async def frames(self, fps, state=None):
        ident = state.name if state else 'legacy'
        self.started.put_nowait(ident)
        try:
            if ident in self.blocked:
                await self.blocked[ident].wait()
            if self.disconnect[ident].is_set():
                raise ConnectionError('Display not available')
            yield Image.new('RGB', (320, 180))
            await self.disconnect[ident].wait()
        finally:
            self.stopped.put_nowait(ident)

    async def call(self, tool, **args):
        content = await self.mcp.call_tool('console_stream_' + tool, args)
        return json.loads(content[0].text)

    async def test_slow_first_frame_does_not_block_other_targets_or_close_all(self):
        a, b = self.ids[:2]
        self.blocked[a] = asyncio.Event()
        slow = asyncio.create_task(self.call('open', vm_id=a))
        try:
            async with asyncio.timeout(2):
                self.assertEqual(await self.started.get(), a)
                await self.call('open', vm_id=b)
                opening = next(s for s in (await self.call('list'))['streams'] if s['vm_id'] == a)
                with self.assertRaisesRegex(ToolError, 'still starting'):
                    await self.call('input', stream_id=opening['stream_id'], sequence=1,
                                    events=[dict(op='move', x=0, y=0)])
                self.assertEqual((await self.call('close_all'))['closed'], 2)
                with self.assertRaises(ToolError):
                    await slow
                self.assertCountEqual([await self.stopped.get(), await self.stopped.get()], [a, b])
                self.assertEqual((await self.call('list'))['streams'], [])
        finally:
            slow.cancel()
            await asyncio.gather(slow, return_exceptions=True)

    async def test_concurrent_retries_and_implicit_vm_share_one_capture(self):
        a = self.ids[0]
        self.vms.clear()
        self.vms[a] = {'id': a}
        first, retry = await asyncio.gather(self.call('open'), self.call('open', vm_id=a))
        sid = first['stream_id']
        self.assertEqual(retry['stream_id'], sid)
        self.assertEqual(first['vm_id'], a)
        self.assertEqual(self.started.qsize(), 1)
        with self.assertRaises(ToolError) as conflict:
            await self.call('open', vm_id=a, max_width=640)
        self.assertIn(sid, str(conflict.exception))
        self.assertIn('console_stream_close', str(conflict.exception))
        with self.assertRaisesRegex(ToolError, 'console_stream_list'):
            await self.call('close', stream_id=a)
        self.assertEqual((await self.call('list'))['streams'][0]['stream_id'], sid)

    async def test_cancelling_first_opener_keeps_duplicate_waiter_alive(self):
        a = self.ids[0]
        self.blocked[a] = asyncio.Event()
        async with asyncio.timeout(2):
            first = asyncio.create_task(self.call('open', vm_id=a))
            await self.started.get()
            retry = asyncio.create_task(self.call('open', vm_id=a))
            await asyncio.sleep(0)
            pending, = (await self.call('list'))['streams']
            self.assertEqual(pending['status'], 'starting')
            first.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await first
            self.blocked[a].set()
            self.assertEqual((await retry)['stream_id'], pending['stream_id'])
            self.assertTrue(self.stopped.empty())

    async def test_failed_handshake_releases_the_stream_before_retry(self):
        a = self.ids[0]
        sid = (await self.call('open', vm_id=a))['stream_id']
        with self.assertRaisesRegex(ToolError, 'no input sent'):
            await self.call('input', stream_id=sid, sequence=1, events=[dict(op='move', x=0, y=0)])
        self.assertEqual((await self.call('list'))['streams'], [])
        self.assertNotEqual((await self.call('open', vm_id=a))['stream_id'], sid)

    async def test_lost_ack_warns_before_any_retry_and_releases_stream(self):
        ws = Mock(spec=aiohttp.ClientWebSocketResponse, closed=False)
        ws.receive_json.side_effect = TimeoutError()
        self.input_client.ws_connect = AsyncMock(return_value=ws)
        sid = (await self.call('open', vm_id=self.ids[0]))['stream_id']
        with self.assertRaisesRegex(ToolError, 'inspect the screen before retrying'):
            await self.call('input', stream_id=sid, sequence=1, events=[dict(op='move', x=0, y=0)])
        self.assertEqual((await self.call('list'))['streams'], [])

    async def test_id_is_recoverable_after_one_of_two_parallel_calls_fails(self):
        slow, failed = self.ids[:2]
        self.blocked[slow] = asyncio.Event()
        self.disconnect[failed].set()
        with self.assertRaisesRegex(ToolError, 'Display not available'):
            await asyncio.gather(self.call('open', vm_id=slow), self.call('open', vm_id=failed))
        pending, = (await self.call('list'))['streams']
        self.assertEqual((pending['vm_id'], pending['status']), (slow, 'starting'))
        self.blocked[slow].set()
        async with asyncio.timeout(2):
            while True:
                item, = (await self.call('list'))['streams']
                if item['status'] == 'ready':
                    break
                await asyncio.sleep(.01)
        self.assertEqual(item['stream_id'], pending['stream_id'])
        await self.call('close', stream_id=item['stream_id'])
        self.assertEqual((await self.call('list'))['streams'], [])

    async def test_capacity_leaves_existing_ids_recoverable(self):
        opened = [await self.call('open', vm_id=ident) for ident in self.ids[:4]]
        with self.assertRaisesRegex(ToolError, 'console_stream_list'):
            await self.call('open', vm_id=self.ids[4])
        again = await self.call('open', vm_id=self.ids[0])
        self.assertEqual(again['stream_id'], opened[0]['stream_id'])
        await self.call('close', stream_id=again['stream_id'])
        await self.call('open', vm_id=self.ids[4])
        self.assertCountEqual([item['vm_id'] for item in (await self.call('list'))['streams']], self.ids[1:])

    async def test_failed_frame_source_is_reaped_and_can_reopen(self):
        a = self.ids[0]
        first = await self.call('open', vm_id=a)
        self.disconnect[a].set()
        async with asyncio.timeout(2):
            self.assertEqual(await self.stopped.get(), a)
            while (await self.call('list'))['streams']:
                await asyncio.sleep(.01)
        self.disconnect[a].clear()
        again = await self.call('open', vm_id=a)
        self.assertNotEqual(again['stream_id'], first['stream_id'])

    async def test_imported_vm_metadata_matches_explicit_reopen(self):
        self.vms[self.ids[0]]['legacy_container'] = 'original'
        self.disconnect['legacy'] = asyncio.Event()
        opened = await self.call('open')
        explicit = await self.call('open', vm_id=self.ids[0])
        self.assertEqual(explicit['stream_id'], opened['stream_id'])
        self.assertEqual(opened['vm_id'], self.ids[0])

    async def test_failed_capture_can_finish_when_terminal_notification_stalls(self):
        a = self.ids[0]
        stream = live.LiveStream(None, service.stream_target(a), 'bare', 12, 320)
        await stream.open()
        writing = asyncio.Event()

        class StalledSubscriber:
            async def send_resource_updated(self, uri):
                writing.set()
                await asyncio.Event().wait()

        stream.get_view().subscriber = StalledSubscriber()
        self.disconnect[a].set()
        async with asyncio.timeout(2):
            await writing.wait()
            await stream.close()
        self.assertTrue(stream.task.done())

    async def test_idle_reaper_respects_reads_and_ignores_inventory_calls(self):
        self.enterContext(patch.object(live, 'STREAM_IDLE_SECONDS', .4, create=True))
        first, second = self.ids[:2]
        active = await self.call('open', vm_id=first)
        await self.call('open', vm_id=second)
        async with asyncio.timeout(2):
            while self.stopped.empty():
                await self.mcp.call_tool('console_stream_next', {'stream_id': active['stream_id']})
                await self.call('list')
                await asyncio.sleep(.04)
            self.assertEqual(await self.stopped.get(), second)
            self.assertEqual(await self.stopped.get(), first)
            self.assertEqual((await self.call('list'))['streams'], [])


class StreamProtocol(unittest.IsolatedAsyncioTestCase):
    async def test_subscription_input_and_latest_frame(self):
        updated = asyncio.Event()
        async def receive(msg):
            if isinstance(msg, types.ServerNotification) and isinstance(msg.root, types.ResourceUpdatedNotification):
                updated.set()
        params = StdioServerParameters(command=sys.executable, args=[__file__, '--serve'])
        async with stdio_client(params) as streams, ClientSession(*streams,message_handler=receive) as client:
            self.assertTrue((await client.initialize()).capabilities.resources.subscribe)
            async def call(name, **kwargs):
                r = await client.call_tool(name,kwargs)
                self.assertFalse(r.isError, r.content[0].text[:200])
                return r.content
            info = json.loads((await call('console_stream_open',max_width=320))[0].text)
            ident,uri = info['stream_id'],AnyUrl(info['frame_uri'])
            self.assertEqual(info['image_size'],[320,180])
            await client.subscribe_resource(uri)
            first = (await client.read_resource(uri)).contents[0]
            self.assertEqual(base64.b64decode(first.blob)[:2],b'\xff\xd8')
            pending = asyncio.create_task(call('console_stream_next',stream_id=ident,after=1))
            actions=[dict(op='key',key='shift',down=True)]
            for _ in range(2):
                ack=json.loads((await call('console_stream_input',stream_id=ident,sequence=1,events=actions))[0].text)
                self.assertEqual((ack['accepted'],ack['held']),(1,1))
            recovered = json.loads((await call('console_stream_open', max_width=320))[0].text)
            self.assertEqual((recovered['stream_id'], recovered['next_input_sequence']), (ident, 2))
            await asyncio.wait_for(updated.wait(),3)
            frame = await pending
            self.assertIsInstance(frame[1],types.ImageContent)
            second=(await client.read_resource(uri)).contents[0]
            self.assertNotEqual(first.blob,second.blob)
            ack=json.loads((await call('console_stream_input',stream_id=ident,sequence=2,
                                      events=[dict(op='key',key='shift',down=False)]))[0].text)
            self.assertEqual(ack['held'],0)
            await client.unsubscribe_resource(uri)
            await call('console_stream_close',stream_id=ident)

    async def test_demo_updates_independently_on_static_screen(self):
        notifications = asyncio.Queue()

        async def receive(msg):
            if isinstance(msg, types.ServerNotification) and isinstance(msg.root, types.ResourceUpdatedNotification):
                notifications.put_nowait(str(msg.root.params.uri))

        params = StdioServerParameters(command=sys.executable, args=[__file__, '--serve'])
        async with stdio_client(params) as streams, ClientSession(*streams, message_handler=receive) as client:
            await client.initialize()

            async def call(name, **kwargs):
                result = await client.call_tool(name, kwargs)
                self.assertFalse(result.isError, result.content)
                return result.content

            opened = json.loads((await call('console_stream_open', views='both', max_width=320))[0].text)
            ident = opened['stream_id']
            bare, demo = (AnyUrl(opened['views'][name]['frame_uri']) for name in ('bare', 'demo'))
            for uri in (bare, demo):
                await client.subscribe_resource(uri)
            pristine = (await client.read_resource(bare)).contents[0].blob
            self.assertEqual((await client.read_resource(demo)).contents[0].blob, pristine)
            await call('show_demo')
            self.assertEqual(await asyncio.wait_for(notifications.get(), 2), str(demo))
            annotated = (await client.read_resource(demo)).contents[0].blob
            self.assertNotEqual(annotated, pristine)
            self.assertEqual(await asyncio.wait_for(notifications.get(), 2), str(demo))
            countdown = (await client.read_resource(demo)).contents[0].blob
            self.assertNotIn(countdown, (annotated, pristine))

            seq = 1
            async with asyncio.timeout(4):
                while True:
                    meta, frame = await call('console_stream_next', stream_id=ident, view='demo', after=seq)
                    seq = json.loads(meta.text)['frame_sequence']
                    if frame.data == pristine:
                        break
            bare_result = await call('console_stream_next', stream_id=ident, view='bare', after=1, timeout_ms=0)
            self.assertFalse(json.loads(bare_result[0].text)['changed'])
            self.assertEqual((await client.read_resource(bare)).contents[0].blob, pristine)
            await call('console_stream_close', stream_id=ident)


if __name__ == '__main__':
    if '--serve' in sys.argv:
        asyncio.run(serve_fixture())
    else:
        unittest.main()
