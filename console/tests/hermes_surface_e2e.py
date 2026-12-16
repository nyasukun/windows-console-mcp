"""Run the real display controllers against isolated, recording guest sockets."""
import asyncio
import base64
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1] / 'web'
TABS = [dict(id=c * 32, title=c, url='about:blank') for c in 'AB']


async def check(browser, server, kind):
    page = await browser.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on('pageerror', errors.append)
    events = asyncio.Queue()
    display = None
    power_request = asyncio.Event()

    async def event():
        return await asyncio.wait_for(events.get(), 2)

    def guest(ws):
        nonlocal display
        path = urlsplit(ws.url).path
        if path.endswith('/logs'):
            return

        def record(data):
            if isinstance(data, bytes):
                events.put_nowait(data.decode())
                return
            message = json.loads(data)
            if message.get('op') == 'display_state':
                power_request.set()
                return
            if 'cols' in message or message.get('type') == 'resize' or message.get('op') == 'release':
                return
            events.put_nowait(message)
            if 'id' in message:
                ws.send(json.dumps({'id': message['id'], 'result': None}))

        ws.on_message(record)
        if path.endswith('/input'):
            ws.send(json.dumps(dict(ready=True, display='frames')))
            return
        display = ws
        if kind == 'terminal':
            ws.send(b'private scrollback\r\n' + b'\r\n' * 100 + b'visible line\x1b[8mhidden\x1b[0m!')
        else:
            if kind == 'android':
                ws.send(json.dumps(dict(width=1080, height=1920, rotation=1)))
            frame = BytesIO()
            Image.new('RGB', (1920, 1080), 'red').save(frame, 'PNG')
            ws.send(frame.getvalue())

    await page.route('**/ui/hermes_chat.js', lambda r: r.fulfill(content_type='text/javascript', body=''))
    await page.route('**/spice/main.js', lambda r: r.fulfill(
        content_type='text/javascript', body='export class SpiceMainConn {}'))
    await page.route('**/session', lambda r: r.fulfill(json=dict(name='fixture')))
    await page.route('**/walkthrough', lambda r: r.fulfill(status=204))
    await page.route('**/browser/tabs', lambda r: r.fulfill(json=TABS))
    await page.route('**/browser/tabs/*/history', lambda r: r.fulfill(json={}))
    await page.route('**/terminal/sessions', lambda r: r.fulfill(json=dict(available=True, sessions=['default', 'work'])))
    await page.route_web_socket('**', guest)
    path = 'vms' if kind == 'index' else 'endpoints'
    url = f'/{path}/aaaaaaaaaaaa/console/'
    await page.route('**' + url, lambda r: r.fulfill(path=WEB / f'{kind}.html'))
    await page.goto(str(server.make_url(url)))
    if kind == 'terminal':
        await expect(page.locator('.xterm-rows')).to_contain_text('visible line')
    else:
        await expect(page.locator('#spice_surface_0, #page-frame, #android-frame')).to_be_visible()
        if kind == 'index':
            await expect(page.locator('#status.online')).to_be_visible()
    assert not errors, errors
    if kind == 'android':
        await asyncio.wait_for(power_request.wait(), 2)
        assert await page.evaluate("""async () => {
          const {currentSurface} = await import('/ui/hermes_surface.js');
          try { currentSurface(); return false; } catch { return true; }
        }"""), 'An emulator can send its last frame before reporting that the display is asleep'
        display.send(json.dumps({'awake': True}))
        await page.wait_for_function("""async () => {
          const {currentSurface} = await import('/ui/hermes_surface.js');
          try { return currentSurface().valid(); } catch { return false; }
        }""")
    ready = await page.evaluate("""async () => {
      const module = await import('/ui/hermes_surface.js').catch(() => null);
      if (!module?.currentSurface) return false;
      window.surface = module.currentSurface();
      window.rejected = async action => {
        try { await surface.input(action); return false; } catch { return true; }
      };
      return surface.valid();
    }""")
    assert ready, f'No live Hermes surface for {kind}'
    assert await page.evaluate("rejected({kind: 'type', text: 'before capture'})")
    shot = await page.evaluate('surface.capture()')
    # Moving back and forth between assistant and guest must keep suspending IME input.
    await page.evaluate("""() => document.body.insertAdjacentHTML('beforeend',
      '<div id="hermes-screen" style="position:fixed;top:0;z-index:99"><input></div>')""")
    direct = page.locator('#hermes-screen input')
    remote = page.locator('#ime, .remote-input, .xterm-helper-textarea')
    ime = await page.context.new_cdp_session(page)
    for _ in range(2):
        await remote.focus()
        await ime.send('Input.imeSetComposition', dict(text='途中', selectionStart=2, selectionEnd=2))
        await direct.click()
        await page.evaluate("window.dispatchEvent(new Event('hermes:close'))")
        await expect(direct).to_be_focused()
    await ime.detach()
    await page.evaluate("""() => {
      document.querySelector('#hermes-screen').hidden = true;
      window.dispatchEvent(new Event('hermes:close'));
    }""")
    await expect(remote).to_be_focused()
    assert events.empty(), ('Unfinished composition sent to the guest', events.get_nowait())
    if kind in ('index', 'browser'):
        await page.keyboard.down('Control')
        await event()
        assert await page.evaluate("rejected({kind:'type', text:'held'})")
        await page.keyboard.up('Control')
        await event()
    if kind == 'terminal':
        assert 'visible line      !' in shot['text'] and 'private' not in shot['text']
        assert shot['height'] == await page.locator('.xterm-rows > div').count()
        assert await page.evaluate("rejected({kind:'type', text:'a\\rb'})")
        assert await page.evaluate("rejected({kind:'click', x:1, y:1})")
        await page.evaluate("surface.input({kind:'type', text:'テスト'})")
        assert await event() == 'テスト'
        await page.evaluate("surface.input({kind:'key', key:'Control+c'})")
        assert await event() == '\x03'
        await page.evaluate("surface.input({kind:'key', key:'Enter'})")
        assert await event() == '\r'
    else:
        assert [shot['width'], shot['height']] == [1440, 810]
        assert len(shot['image']) <= 1572864
        image = Image.open(BytesIO(base64.b64decode(shot['image'], validate=True)))
        assert image.format == 'JPEG' and image.size == (1440, 810) and image.getpixel((0, 0))[0] > 240
        assert await page.evaluate("rejected({kind:'click',x:1440,y:0})")
        await page.evaluate("surface.input({kind:'click',x:360,y:405})")
        down, up = await event(), await event()
        if kind == 'android':
            assert down == dict(x=540, y=480, pressed=True) and up == dict(x=540, y=480, pressed=False)
            assert await page.evaluate("rejected({kind:'right_click',x:0,y:0})")
            await page.evaluate("surface.input({kind:'key', key:'GoBack'})")
            assert await event() == {'key': 'GoBack'}
        elif kind == 'browser':
            assert down['type'] == 'mousePressed' and up['type'] == 'mouseReleased'
            assert down['x'] == 480 and down['y'] == 540 and up['buttons'] == 0
            await page.evaluate("surface.input({kind:'key', key:'Control+a'})")
            press, release = await event(), await event()
            assert press['type'] == 'rawKeyDown' and press['keyCode'] == 65 and press['modifiers'] == 2
            assert release['type'] == 'keyUp'
        else:
            assert down['op'] == 'button' and down['down'] and not up['down']
            assert down['x'] == 8192 and down['y'] == 16384
            await page.evaluate("surface.input({kind:'key', key:'Control+a'})")
            keys = [await event() for _ in range(4)]
            assert [(k['key'], k['down']) for k in keys] == [('ctrl', True), ('a', True), ('a', False), ('ctrl', False)]

        await page.evaluate("surface.input({kind:'type',text:'入力'})")
        assert (await event())['text'] == '入力'
        assert await page.evaluate("""async () => {
          const stop = new AbortController();
          const drag = surface.input({kind:'drag', x:18,y:20,x2:1000,y2:600}, stop.signal);
          stop.abort();
          // A manual press can arrive in the same event that stops the agent.
          await surface.input({kind:'click', x:100,y:80});
          try { await drag; return false; } catch { return true; }
        }""")
        first, last = await event(), await event()
        assert first['x'] == last['x'] and first['y'] == last['y']
        assert last.get('type') == 'mouseReleased' or last.get('pressed', last.get('down')) is False
        manual, released = await event(), await event()
        assert manual['x'] != first['x'] and manual['x'] == released['x']
        if kind == 'index':
            await page.evaluate("""async () => {
              const {annotations} = await import('/ui/hermes_annotations.js');
              window.guides = annotations(surface.element);
              guides.show({kind:'box', x:550, y:135, x2:850, y2:385, label:'Next'}, {width:1440, height:810});
              guides.show({kind:'pointer', x:585, y:202}, {width:1440, height:810});
            }""")
            await page.set_viewport_size({'width': 390, 'height': 800})
            await page.wait_for_function('''() => {
              const layer = document.querySelector('#hermes-annotations').getBoundingClientRect();
              const canvas = surface.element.getBoundingClientRect();
              return canvas.width <= 390 && Math.abs(layer.width - canvas.width) < 1 &&
                Math.abs(layer.y - canvas.y) < 1;
            }''', timeout=1200)
            label = await page.locator('#hermes-annotations .screen-label').bounding_box()
            dot = await page.locator('#hermes-annotations .screen-pointer').bounding_box()
            assert label['y'] + label['height'] <= dot['y'] or label['y'] >= dot['y'] + dot['height']
            await page.evaluate('guides.close()')
        await page.evaluate("surface.element.width = 800")
        assert await page.evaluate("rejected({kind:'click',x:0,y:0})")

    if kind in ('terminal', 'browser'):
        await page.get_by_role('tab').nth(1).click()
    elif kind == 'android':
        display.send(json.dumps({'awake': False}))
    else:
        await display.close()
    await page.wait_for_function('!surface.valid()')
    assert await page.evaluate("rejected({kind:'type',text:'stale'})")
    assert events.empty()
    assert not errors, errors
    await page.close()


async def main():
    app = web.Application()
    app.router.add_static('/ui/', WEB)
    async with TestServer(app) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel='chrome')
        for kind in ('index', 'browser', 'android', 'terminal'):
            await check(browser, server, kind)
            print(kind, 'screen, input and cancellation OK')
        await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
