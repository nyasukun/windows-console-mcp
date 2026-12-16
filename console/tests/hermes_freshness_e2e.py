"""Exercise freshness checks on the real VM canvas and xterm, with isolated guest sockets."""
import asyncio
from io import BytesIO
import json
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright, expect

from hermes_surface_e2e import WEB


def frame(rect=None):
    image = Image.new('RGB', (1920, 1080), '#eeeeee')
    if rect:
        ImageDraw.Draw(image).rectangle(rect, fill='black')
    data = BytesIO()
    image.save(data, 'PNG')
    return data.getvalue()


async def check(browser, server, terminal):
    page = await browser.new_page()
    page.set_default_timeout(4000)
    errors, events = [], []
    page.on('pageerror', errors.append)
    display = None

    def guest(ws):
        nonlocal display
        path = urlsplit(ws.url).path
        if path.endswith('/logs'):
            return

        def record(message):
            if isinstance(message, bytes):
                events.append(message)
            else:
                event = json.loads(message)
                if 'cols' not in event and event.get('op') != 'release':
                    events.append(event)

        ws.on_message(record)
        if path.endswith('/input'):
            ws.send(json.dumps(dict(ready=True, display='frames')))
        else:
            display = ws
            ws.send(b'same\r\n' * 100 + b'same' if terminal else frame())

    url = ('/endpoints' if terminal else '/vms') + '/aaaaaaaaaaaa/console/'
    await page.route('**' + url, lambda r: r.fulfill(path=WEB / ('terminal.html' if terminal else 'index.html')))
    await page.route('**/ui/hermes_chat.js', lambda r: r.fulfill(content_type='text/javascript', body=''))
    await page.route('**/spice/main.js', lambda r: r.fulfill(
        content_type='text/javascript', body='export class SpiceMainConn {}'))
    await page.route('**/session', lambda r: r.fulfill(json=dict(name='fixture')))
    await page.route('**/walkthrough', lambda r: r.fulfill(status=204))
    await page.route('**/terminal/sessions', lambda r: r.fulfill(json=dict(available=True, sessions=['default'])))
    await page.route_web_socket('**', guest)
    await page.goto(str(server.make_url(url)))
    if terminal:
        await expect(page.locator('.xterm-rows')).to_contain_text('same')
    else:
        await expect(page.locator('#status.online')).to_be_visible()
    await page.evaluate("""async () => {
      const {currentSurface} = await import('/ui/hermes_surface.js');
      window.s = currentSurface();
      window.shot = s.capture();
      window.before = s.fingerprint();
      window.stale = action => s.input(action).then(() => false, err => err.code === 'stale');
    }""")
    assert not await page.evaluate('s.changed(before)')
    if terminal:
        # Identical lines in scrollback should still invalidate anchored labels.
        await page.locator('.xterm-screen').hover()
        await page.mouse.wheel(0, -200)
        await page.wait_for_function('s.changed(before)')
        assert await page.evaluate('shot.text === s.capture().text')
        await page.mouse.wheel(0, 2000)
        await page.wait_for_function('!s.changed(before)')
        await page.evaluate('s.capture()')
        display.send(b' prompt')
        await expect(page.locator('.xterm-rows')).to_contain_text('prompt')
        assert await page.evaluate("s.changed(before) && stale({kind:'key',key:'Enter'})")
    else:
        # Check received pixels, independently of the fingerprint being tested.
        await page.evaluate("""() => {
          window.dark = (x, y) => s.element.getContext('2d').getImageData(x, y, 1, 1).data[0] < 50;
        }""")
        display.send(frame((100, 100, 101, 118)))
        await page.wait_for_function('dark(100,100)')
        assert not await page.evaluate('s.changed(before)'), 'Blinking caret invalidated the whole screen'
        display.send(frame((800, 400, 809, 409)))
        await page.wait_for_function('dark(800,400)')
        assert await page.evaluate("stale({kind:'click',x:603,y:303})"), 'Small target changed before press'
        display.send(frame((780, 380, 930, 430)))
        await page.wait_for_function('dark(925,400)')
        assert await page.evaluate('s.changed(before)')
        assert await page.evaluate("""async () => {
          const after = s.fingerprint();
          return !s.changed(after) && await stale({kind:'key', key:'Control+a'}) &&
            await stale({kind:'type', text:'stale'}) && await stale({kind:'drag',x:80,y:50,x2:100,y2:80});
        }"""), 'Reading the live screen must never authorize input on an old capture'
        assert not events, events
        await page.evaluate("""async () => {
          s.capture();
          await s.input({kind:'click',x:603,y:303});
        }""")
        # A double click must not hit a new window opened by its first click.
        assert await page.evaluate("""async () => {
          const result = s.input({kind:'double_click', x:603, y:303}).catch(err => err.code);
          s.element.getContext('2d').fillRect(650, 350, 400, 200);
          return await result === 'partial';
        }"""), 'A partially dispatched action must not be automatically retried'
        # Force an interruption *inside* a synchronous chord, before the next
        # key is sent. The pressed modifier must still be released.
        assert await page.evaluate("""async () => {
          s.capture();
          const stop = new AbortController();
          const send = WebSocket.prototype.send;
          WebSocket.prototype.send = function(data) {
            send.call(this, data);
            if (JSON.parse(data).down) stop.abort();
          };
          try {
            await s.input({kind:'key', key:'Control+Shift+a'}, stop.signal);
            return false;
          } catch (err) {
            return err.name === 'AbortError';
          } finally {
            WebSocket.prototype.send = send;
          }
        }""")
        assert await page.evaluate("""async () => {
          s.capture();
          s.element.width = 1000;
          return stale({kind:'key',key:'Enter'});
        }""")
        assert await page.evaluate("""() => {
          const context = s.element.getContext('2d');
          for (const width of [640, 1280, 1920, 3840]) {
            s.element.width = width;
            s.element.height = width * 9 / 16;
            context.fillStyle = '#eee';
            context.fillRect(0, 0, width, s.element.height);
            const blank = s.fingerprint();
            context.fillStyle = 'black';
            context.fillRect(210, 200, 2, 20);
            if (s.changed(blank)) return false;
            const typing = s.fingerprint();
            context.fillRect(100, 100, 16, 16);
            if (!s.changed(typing)) return false;
          }
          return true;
        }"""), 'Distinguish a blinking caret from a small changed icon at different resolutions'
    await page.close()
    assert not errors, errors
    if terminal:
        assert events == [], events
    else:
        assert [(e['op'], e['down']) for e in events[:4]] == [('button', True), ('button', False)] * 2, events
        assert events[4:] == [dict(op='key', key='ctrl', down=down) for down in (True, False)], events


async def main():
    app = web.Application()
    app.router.add_static('/ui/', WEB)
    async with TestServer(app) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel='chrome')
        for terminal in (False, True):
            await check(browser, server, terminal)
            print('xterm' if terminal else 'VM', 'live changes and stale input OK')
        await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
