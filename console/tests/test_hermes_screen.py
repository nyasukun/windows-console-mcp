"""Exercise browser/agent turn isolation on the real aiohttp and FastMCP paths."""
import asyncio
import base64
from contextlib import asynccontextmanager
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web, WSServerHandshakeError
from aiohttp.test_utils import TestClient, TestServer
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hermes_bridge
import hermes_http


def frame():
    data = io.BytesIO()
    Image.new('RGB', (48, 32), 'orange').save(data, 'JPEG')
    return dict(width=48, height=32, image=base64.b64encode(data.getvalue()).decode())


class ScreenSession(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.kind = 'browser'
        manager = SimpleNamespace(session_target=lambda *_: dict(kind=self.kind, name='Test'))
        self.app = web.Application()
        hermes_http.install(self.app, manager)
        self.client = await self.enterAsyncContext(TestClient(TestServer(self.app)))
        self.thread = '9' * 32
        self.route = '/api/hermes/screen?endpoint_id=' + 'c' * 12
        self.tab = 'a' * 32
        self.requests = asyncio.Queue()
        self.enterContext(patch.object(hermes_bridge, 'inference_provider',
                                      return_value=hermes_bridge.Provider('openai', 'secret', 'test')))

    @asynccontextmanager
    async def runner(self, provider, mcp):
        async def ask(prompt, image):
            result = asyncio.get_running_loop().create_future()
            self.requests.put_nowait((json.loads(prompt), image, result))
            return await result
        async with create_connected_server_and_client_session(mcp) as tools:
            self.tools = tools
            yield SimpleNamespace(ask=ask)

    async def start(self):
        self.enterContext(patch.object(hermes_http, 'open_agent', self.runner, create=True))
        self.ws = await self.client.ws_connect(self.route)
        self.startup = dict(type='start', thread_id=self.thread, endpoint_kind=self.kind)
        if self.kind == 'browser':
            self.startup.update(tab_id=self.tab)
        await self.ws.send_json(self.startup)
        self.assertEqual((await self.read())['type'], 'ready')

    async def read(self):
        return await self.ws.receive_json(timeout=2)

    async def turn(self, ident, text, control=False):
        snapshot = frame() if self.kind != 'linux' else dict(text='test$ ', width=80, height=24)
        await self.ws.send_json(dict(type='turn', id=ident, text=text, control=control, frame=snapshot))
        return await asyncio.wait_for(self.requests.get(), 2)

    async def test_shutdown_waits_for_worker_cleanup(self):
        done = asyncio.Event()
        @asynccontextmanager
        async def worker(*args):
            try:
                yield None
            finally:
                await asyncio.sleep(.08)
                done.set()
        self.runner = worker
        await self.start()
        closing = asyncio.create_task(hermes_http.close_screens(self.app))
        await self.ws.receive(timeout=1)
        await closing
        self.assertTrue(done.is_set())

    async def test_direct_screen_requires_managed_target(self):
        with self.assertRaises(WSServerHandshakeError) as exc:
            await self.client.ws_connect('/api/hermes/screen')
        self.assertEqual(exc.exception.status, 400)

    async def test_only_private_tools_and_visible_frame_available_read_only(self):
        await self.start()
        prompt, image, result = await self.turn('1', 'どこ？')
        self.assertEqual(image, frame()['image'])
        self.assertEqual(prompt['target']['current_tab_id'], self.tab)
        self.assertEqual({t.name for t in (await self.tools.list_tools()).tools},
                         {'screen_view', 'screen_mark', 'screen_input'})
        denied = await self.tools.call_tool('screen_input', dict(turn=prompt['turn'], kind='click', x=1, y=2))
        self.assertTrue(denied.isError)
        mark = await self.tools.call_tool('screen_mark', dict(turn=prompt['turn'], kind='box',
                                                             x=0, y=1, x2=47, y2=31, label='選択'))
        self.assertFalse(mark.isError)
        event = await self.read()
        self.assertEqual((event['id'], event['type'], event['mark']['label']), ('1', 'mark', '選択'))
        result.set_result('ここです')
        self.assertEqual((await self.read())['content'], 'ここです')
        await self.ws.send_json(dict(type='displayed', id='1'))
        answer, _, _ = await self.turn('2', '続き')
        self.assertEqual(answer['recent_turns'][-1], {'hermes': 'ここです'})
        headers = {'X-Hermes-Thread': self.thread}
        history = await (await self.client.get('/api/hermes/history', headers=headers)).json()
        self.assertEqual(history[0]['caller'], 'どこ？')
        self.assertNotIn('image', json.dumps(history))

    async def test_one_input_at_a_time_and_feedback_contains_fresh_pixels(self):
        await self.start()
        prompt, _, _ = await self.turn('a', 'クリック', True)
        args = dict(turn=prompt['turn'], kind='click', x=47, y=31)
        for invalid in [dict(x=48), dict(y=-1), dict(turn='old')]:
            self.assertTrue((await self.tools.call_tool('screen_input', args | invalid)).isError)
        task = asyncio.create_task(self.tools.call_tool('screen_input', args))
        event = await self.read()
        self.assertEqual(event['type'], 'input')
        self.assertEqual(event['action']['x'], 47)
        self.assertTrue((await self.tools.call_tool('screen_input', args)).isError)
        await self.ws.send_json(dict(type='feedback', id='a', request=event['request'], frame=frame()))
        result = await asyncio.wait_for(task, 2)
        self.assertFalse(result.isError)
        self.assertEqual(result.content[-1].data, frame()['image'])

    async def test_overlay_geometry_and_review_after_input(self):
        await self.start()
        prompt, _, _ = await self.turn('1', 'ここを囲んで')
        for kind in ('circle', 'line'):
            args = dict(turn=prompt['turn'], kind=kind, x=1, y=1, x2=47, y2=31)
            bad = await self.tools.call_tool('screen_mark', args | dict(x2=48))
            self.assertTrue(bad.isError)
            mark = await self.tools.call_tool('screen_mark', args)
            self.assertFalse(mark.isError)
            self.assertEqual((await self.read())['mark']['kind'], kind)
        await self.ws.send_json(dict(type='turn', id='2', text='次へ', frame=frame(),
                                     control=True, review=True))
        review, _, _ = await asyncio.wait_for(self.requests.get(), 2)
        self.assertTrue(review['review'])
        self.assertFalse(review['control'])

    async def test_not_sent_and_no_observed_change_are_distinct(self):
        await self.start()
        prompt, _, _ = await self.turn('1', 'タブキーを押して', True)
        args = dict(turn=prompt['turn'], kind='key', key='Tab')
        for stale in (True, False):
            task = asyncio.create_task(self.tools.call_tool('screen_input', args))
            event = await self.read()
            await self.ws.send_json(dict(type='feedback', id='1', request=event['request'],
                                         frame=frame(), stale=stale, changed=False))
            result = await asyncio.wait_for(task, 2)
            self.assertFalse(result.isError)
            status = json.loads(result.content[0].text)
            self.assertNotEqual(status['turn'], args['turn'])
            denied = await self.tools.call_tool('screen_input', args)
            self.assertTrue(denied.isError)
            args['turn'] = status['turn']
            self.assertEqual(status['input_sent'], not stale)
            self.assertFalse(status['change_observed'])
            self.assertEqual(result.content[-1].data, frame()['image'])

    async def test_stop_revokes_outstanding_and_future_calls_before_correction(self):
        await self.start()
        prompt, _, first = await self.turn('a', '右へ', True)
        args = dict(turn=prompt['turn'])
        task = asyncio.create_task(self.tools.call_tool('screen_view', args))
        view = await self.read()
        await self.ws.send_json(dict(type='stop', id='a', correcting=True))
        self.assertTrue((await asyncio.wait_for(task, 2)).isError)
        await self.ws.send_json(dict(type='feedback', id='a', request=view['request'], frame=frame()))
        corrected, _, second = await self.turn('b', '左でした', True)
        self.assertTrue(first.cancelled())
        self.assertEqual(corrected['interrupted'], '右へ')
        self.assertNotEqual(prompt['turn'], corrected['turn'])
        self.assertTrue((await self.tools.call_tool('screen_input', dict(**args, kind='key', key='Enter'))).isError)
        second.set_result('左です')
        self.assertEqual((await self.read())['id'], 'b')

    async def test_discarded_response_is_not_memory(self):
        await self.start()
        _, _, result = await self.turn('1', '古い画面')
        result.set_result('古い答え')
        await self.read()
        await self.ws.send_json(dict(type='displayed', id='unknown'))
        prompt, _, _ = await self.turn('2', '新しい画面')
        self.assertFalse(prompt['recent_turns'])

    async def test_early_windows_navigation_is_gated_and_never_replayed(self):
        self.kind = None
        self.route = '/api/hermes/screen?vm_id=' + 'a' * 12
        await self.start()
        event = dict(type='turn', id='a', early=True, text='タブキーを押して', frame=frame())
        for extra in [dict(control=False), dict(early=False, control=True),
                      dict(text='タブキーを押してほしくない', control=True),
                      dict(text='press Enter', control=True), dict(review=True, control=True)]:
            await self.ws.send_json(event | extra)
            await asyncio.wait_for(self.requests.get(), 2)
        await self.ws.send_json(event | dict(control=True))
        message = await self.read()
        self.assertEqual(message['action'], {'kind': 'key', 'key': 'Tab'})
        await self.ws.send_json(dict(type='feedback', id='a', request=message['request'],
                                     changed=True, frame=frame()))
        prompt, image, _ = await asyncio.wait_for(self.requests.get(), 2)
        self.assertFalse(prompt['control'])
        self.assertTrue(prompt['review'])
        self.assertEqual(prompt['sent_key'], 'Tab')
        self.assertTrue(prompt['change_observed'])
        self.assertEqual(image, frame()['image'])

    async def test_terminal_visible_buffer_only_and_no_mouse(self):
        self.kind = 'linux'
        await self.start()
        prompt, image, _ = await self.turn('a', '何が見える？', True)
        self.assertIsNone(image)
        self.assertEqual(prompt['screen']['text'], 'test$ ')
        for action in [dict(kind='click', x=0, y=0), dict(kind='type', text='one\ntwo')]:
            denied = await self.tools.call_tool('screen_input', dict(turn=prompt['turn'], **action))
            self.assertTrue(denied.isError)

    async def test_mismatched_frame_rejected_without_inference(self):
        await self.start()
        await self.ws.send_json(dict(type='turn', id='a', text='hi', control=True, frame=frame() | dict(width=9)))
        self.assertEqual((await self.read())['type'], 'error')
        self.assertTrue(self.requests.empty())
