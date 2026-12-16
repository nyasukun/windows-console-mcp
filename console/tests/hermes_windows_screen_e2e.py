"""Opt-in acceptance test against the Windows 11 installer on a disposable QEMU VM.

Use the Japanese ISO in the project directory. No unattended install, user VM,
external account, physical microphone, or production listener is used. The boot
media, SPICE display, input socket, REST/WS and private MCP are real. Only the
Live peer (including transcript events), Web App preload and agent are fixtures.
"""
import asyncio
import base64
from io import BytesIO
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp.test_utils import TestServer
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image, ImageChops
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
from console.tests.hermes_chat_e2e import mock_webapp
from console.tests.hermes_webapp_e2e import VOICE_PEER
import hermes_bridge
import hermes_http
from server import admin_site, create_app
from vm_manager import VMManager


async def boot(page):
    await expect(page.locator('#spice_surface_0')).to_be_visible(timeout=40000)
    # "Press any key to boot from CD". Only this VM has the empty test disk.
    for _ in range(12):
        await page.evaluate("""async () => {
          const {currentSurface} = await import('/ui/hermes_surface.js');
          let s;
          try { s = currentSurface(); } catch { return; }
          s.capture();
          try { await s.input({kind:'key', key:'Space'}); }
          catch (e) { if (e.code !== 'stale') throw e; }
        }""")
        await page.wait_for_timeout(500)
    # Wait for the white language dialog on purple, not a boot logo.
    await page.wait_for_function("""() => {
      const c = document.querySelector('#spice_surface_0');
      if (!c) return false;
      const rgb = (x,y) => c.getContext('2d').getImageData(c.width*x,c.height*y,1,1).data;
      return rgb(.5,.5)[0]>240 && rgb(.06,.06)[2]>50 && rgb(.06,.06)[0]<80;
    }""", timeout=75000)
    await page.wait_for_timeout(1600)


async def exercise(page):
    errors = []
    page.on('pageerror', errors.append)
    await boot(page)
    await page.evaluate("""() => {
      window.wire = [];
      window.spoken = delta => sendVoiceEvent({type:'session.input_transcript.delta', delta});
      const send = WebSocket.prototype.send;
      WebSocket.prototype.send = function(data) {
        const out = send.call(this,data);
        if (typeof data !== 'string' || !data.startsWith('{')) return out;
        const {type,op,key,down,x,y,changed} = JSON.parse(data);
        wire.push({type,op,key,down,x,y,changed,time:performance.now()});
        if (op==='button' && down && window.intervene) {
          const action = window.intervene;
          window.intervene = null;
          setTimeout(action,40);
        }
        return out;
      };
    }""")
    await page.locator('#hermes-screen-open').click()
    await expect(page.locator('#hermes-screen-connection')).to_have_text('共有中')
    await expect(page.locator('#hermes-screen-device')).to_contain_text('Test VM')
    control = page.locator('#hermes-screen-control')
    await control.check()
    await page.locator('#hermes-screen-mic').click()
    await expect(page.locator('#hermes-screen-state')).to_contain_text('音声入力中', timeout=12000)
    # Recognition has started, but there is no verb yet.
    await page.evaluate("spoken('タブキーを')")
    await page.wait_for_timeout(400)
    assert not await page.evaluate("wire.some(e=>e.type==='turn'||e.op==='key')")
    await page.evaluate("window.start=performance.now(); spoken('押して')")
    await page.wait_for_function("wire.some(e=>e.op==='key')", timeout=1000)
    await page.evaluate("spoken('ください。')")
    keys = await page.evaluate("wire.filter(e=>e.op==='key').map(e=>[e.key,e.down,e.time-start])")
    assert [(key, down) for key, down, _ in keys] == [('tab', True), ('tab', False)], keys
    overlay = page.locator('#hermes-annotations')
    answer = overlay.locator('.screen-answer')
    await expect(answer).to_have_text('次へはここです。')
    assert await page.evaluate("wire.some(e=>e.type==='feedback'&&e.changed)")
    await expect(overlay.locator('ellipse')).to_be_visible()
    await expect(overlay.locator('line')).to_be_visible()
    print('Windows Tab down/up at %.0f ms, visible change and direct text, line and circle' % keys[0][2], flush=True)
    # The display is centered with bars, then scaled by the console itself.
    for w, h in [(1280, 720), (960, 660), (1580, 920)]:
        await page.set_viewport_size(dict(width=w, height=h))
        await page.wait_for_timeout(220)
        bounds = await page.locator('#spice_surface_0').bounding_box()
        dot = await overlay.locator('.screen-pointer').bounding_box()
        for axis, size, ratio in [('x', 'width', .704), ('y', 'height', .795)]:
            err = abs(dot[axis] + dot[size]/2 - bounds[axis] - bounds[size]*ratio)
            assert err < 2, (axis, err, dot, bounds)
        print('Windows display fit', w, h, 'within 2 CSS px', flush=True)

    async def ask(text):
        query = page.locator('#hermes-screen-query')
        await query.fill(text)
        await query.press('Enter')

    await ask('次へ')
    try:
        await expect(answer).to_have_text('画面が変わりました。')
    except AssertionError:
        print(await page.evaluate("wire.map(({type,op,time,changed})=>[type||op,Math.round(time-start),changed])"))
        raise
    await expect(overlay.locator('ellipse')).to_have_count(0)
    click = await page.evaluate("wire.filter(e=>e.op==='button')")
    assert [e['down'] for e in click] == [True, False]
    assert abs(click[0]['x']/32767-.704)<.002 and abs(click[0]['y']/32767-.795)<.002
    print('Windows click → new display, old annotations gone', flush=True)

    for mode in ('stop', 'correct', 'manual'):
        await control.check()
        await page.evaluate("""mode => {
          wire.length = 0;
          window.intervene = () => {
            if (mode === 'manual') document.querySelector('#surface').dispatchEvent(
                new WheelEvent('wheel',{deltaY:5,bubbles:true}));
            else spoken(mode==='stop' ? '止めて' : '違う、左上を指して');
          };
        }""", mode)
        await ask('ドラッグ')
        await page.wait_for_function("wire.some(e=>e.op==='button'&&!e.down)", timeout=2500)
        if mode == 'correct':
            await expect(answer).to_have_text('左上です。')
        else:
            await expect(control).not_to_be_checked()
            await page.wait_for_timeout(1650)
        wire = await page.evaluate("wire.filter(e=>['move','button','key'].includes(e.op))")
        assert [(e['op'], e['down']) for e in wire if e['op']!='move'] == [('button', True), ('button', False)], wire
        assert wire[-1]['op']=='button' and len(wire)<14, wire
        print('Windows', mode, 'released after %.0f ms, %d moves' %
              (wire[-1]['time']-wire[0]['time'],len(wire)-2), flush=True)
    await page.locator('#hermes-screen-close').click()
    await expect(overlay).to_have_count(0)
    assert not errors, errors


async def main():
    @asynccontextmanager
    async def runner(provider, mcp):
        async with create_connected_server_and_client_session(mcp) as tools:
            async def ask(body, image):
                prompt = json.loads(body)
                assert prompt['target']['current_vm_id'] == ident and image
                w, h = (prompt['screen'][k] for k in ('width', 'height'))
                x, y = round(w*.704), round(h*.795)

                async def tool(name, kind, **args):
                    result = await tools.call_tool('screen_' + name, dict(turn=prompt['turn'], kind=kind, **args))
                    assert not result.isError
                    return result

                if prompt.get('sent_key') == 'Tab':
                    assert prompt['review'] and not prompt['control'] and prompt['change_observed']
                    await tool('mark', 'circle', x=x-55, y=y-22, x2=x+55, y2=y+22)
                    await tool('mark', 'line', x=x-80, y=y-50, x2=x, y2=y)
                    await tool('mark', 'pointer', x=x, y=y)
                    return '次へはここです。'
                if prompt['request'] == '次へ':
                    result = await tool('input', 'click', x=x, y=y)
                    assert json.loads(result.content[0].text)['change_observed']
                    # Verify changed text in the dialog, not just the focus
                    # highlight or a blank page between two SPICE updates.
                    def title(encoded):
                        with Image.open(BytesIO(base64.b64decode(encoded))) as screen:
                            return screen.crop((w*.24, h*.19, w*.59, h*.28)).convert('L')
                    before, after = title(image), title(result.content[-1].data)
                    assert after.getextrema()[0] < 180
                    assert ImageChops.difference(before, after).getextrema()[1] > 70
                    return '画面が変わりました。'
                if prompt['request'] == 'ドラッグ':
                    await tool('input', 'drag', x=50, y=50, x2=110, y2=180)
                    raise AssertionError('Drag should have been interrupted')
                assert prompt['interrupted'] == 'ドラッグ' and prompt['request'].startswith('違う')
                await tool('mark', 'pointer', x=40, y=40)
                return '左上です。'
            yield SimpleNamespace(ask=ask)

    async def offer(route):
        sdp = await page.evaluate(VOICE_PEER, route.request.post_data_json['sdp'])
        await route.fulfill(json=dict(sdp=sdp))

    with (tempfile.TemporaryDirectory(prefix='wc-windows-test-') as work,
          patch.object(hermes_http, 'open_agent', runner),
          patch.object(hermes_bridge, 'inference_provider', return_value=None)):
        directory = Path(work)
        manager = VMManager(state=directory/'state', media=ROOT, legacy_state=directory/'legacy')
        template = manager.save_template('Test', next(ROOT.glob('Windows11*ja-jp*.iso')).name, 2, 4096, 64)
        ident = manager.create_vm('Test VM', template['id'])['id']
        app = create_app(manager)
        app.cleanup_ctx.remove(admin_site)
        try:
            with patch('vm_manager.build_setup_iso'):
                await asyncio.to_thread(manager.start_vm, ident)
            async with TestServer(app) as server, async_playwright() as pw:
                browser = await pw.chromium.launch(channel='chrome', args=[
                    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'])
                try:
                    context = await browser.new_context()
                    await mock_webapp(context, server, [])
                    page = await context.new_page()
                    await page.route('**/api/hermes/screen/offer', offer)
                    await page.goto(str(server.make_url(f'/vms/{ident}/console/')))
                    await exercise(page)
                finally:
                    await browser.close()
        finally:
            await asyncio.to_thread(manager.delete_vm, ident, force=True)


if __name__ == '__main__':
    logging.disable(logging.INFO)
    asyncio.run(main())
