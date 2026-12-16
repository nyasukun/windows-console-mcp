"""Check native Hermes launch context and keyboard focus with simulated endpoints."""
import asyncio
from io import BytesIO
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1] / 'web'
ENDPOINTS = {'a' * 12: 'android', 'b' * 12: 'browser', 'c' * 12: 'linux'}
TABS = [dict(id=letter * 32, title=letter, url='about:blank') for letter in ('A', 'B')]
HOST = 'hermes-' + 'd' * 32 + '.localhost'
INSTANCE = 'e' * 32


async def check_endpoint(browser, server, ident, kind):
    page = await browser.new_page()
    page.set_default_timeout(5000)
    errors = []
    page.on('pageerror', errors.append)
    guest = asyncio.Queue()
    terminal = kind == 'linux'
    name = 'テスト ' + kind

    def display(ws):
        if urlsplit(ws.url).path.endswith('/logs'):
            return

        def record(data):
            if isinstance(data, bytes):
                guest.put_nowait(data.decode())
            elif not terminal:
                event = json.loads(data)
                if 'key' in event or 'text' in event:
                    guest.put_nowait(event.get('text', event.get('key')))

        ws.on_message(record)
        if not terminal:
            frame = BytesIO()
            Image.new('RGB', (320, 360)).save(frame, 'PNG')
            if kind == 'android':
                ws.send(json.dumps(dict(width=320, height=360, rotation=0)))
            ws.send(frame.getvalue())

    await page.route('**/session', lambda r: r.fulfill(json=dict(id=ident, kind=kind, name=name)))
    await page.route('**/walkthrough', lambda r: r.fulfill(status=204))
    await page.route('**/browser/tabs', lambda r: r.fulfill(json=TABS))
    await page.route('**/browser/tabs/*/history', lambda r: r.fulfill(json={}))
    await page.route('**/terminal/sessions', lambda r: r.fulfill(json=dict(available=True, sessions=['default', 'work'])))
    await page.route_web_socket('**/api/endpoints/**', display)
    requests = []
    page.on('request', lambda r: requests.append(r) if urlsplit(r.url).path == '/api/hermes/webapp' else None)
    await page.goto(str(server.make_url(f'/endpoints/{ident}/console/')))

    launcher = page.locator('#hermes-launcher')
    panel = page.locator('#hermes-panel')
    editor = page.frame_locator('#hermes-frame').locator('textarea')
    remote = page.locator('.xterm-helper-textarea' if terminal else '.remote-input')
    await expect(launcher).to_be_visible()
    await expect(editor).to_be_attached()
    await expect(panel).to_be_hidden()
    await expect(page.locator('#hermes-frame')).to_be_hidden()
    assert page.context.pages == [page]
    preload, = requests
    assert preload.method == 'POST' and not urlsplit(preload.url).query
    assert preload.headers.get('x-hermes-preload') == '1' and 'x-hermes-instance' not in preload.headers
    identity = preload.post_data_json
    assert set(identity) == {'profile_id', 'thread_id'}
    await editor.evaluate("e => e.dataset.preloaded = 'yes'")
    if not terminal:
        await page.locator('#page-frame, #android-frame').click()
    await expect(remote).to_be_focused()
    async with page.expect_request('**/api/hermes/webapp?*') as sent:
        await launcher.hover()
    await expect(panel).to_be_visible()
    await expect(page.locator('#hermes-context')).to_contain_text(name)
    await expect(editor).to_be_visible()
    await expect(remote).to_be_focused()
    await page.keyboard.press('a')
    assert await asyncio.wait_for(guest.get(), 3) == 'a'

    ime = await page.context.new_cdp_session(page)
    for index in range(1 if kind == 'android' else 2):
        if index:
            await page.get_by_role('tab').nth(1).click()
            if not terminal:
                await page.locator('#page-frame').click()
            await expect(remote).to_be_focused()
        await ime.send('Input.imeSetComposition', dict(text='なか', selectionStart=2, selectionEnd=2))
        # On first use go straight from the guest into the hovered frame.
        # On the next tab/session, clicking the launcher pins the same frame.
        if index:
            async with page.expect_request('**/api/hermes/webapp?*') as sent:
                await launcher.click()
            await expect(editor).to_have_value('draft')
        await expect(editor).to_be_visible()
        assert page.context.pages == [page]
        request = await sent.value
        assert request.method == 'POST'
        assert parse_qs(urlsplit(request.url).query) == {'endpoint_id': [ident]}
        assert request.headers.get('x-hermes-instance') == INSTANCE
        assert 'x-hermes-preload' not in request.headers
        event = request.post_data_json
        assert identity.items() <= event.items()
        assert event['endpoint_kind'] == kind, event
        assert event.get('tab_id') == (TABS[index]['id'] if kind == 'browser' else None), event
        assert event.get('tmux_session') == (['default', 'work'][index] if terminal else None), event
        # The child document is stable even while the parent panel is scaling in.
        await panel.evaluate('e => Promise.all(e.getAnimations().map(a => a.finished))')
        await expect(editor).to_have_attribute('data-preloaded', 'yes')
        await editor.click()
        await expect(editor).to_be_focused()
        await page.keyboard.type('draft')
        await expect(editor).to_have_value('draft' * (index + 1))
        await page.locator('#hermes-minimize').click()
        await expect(panel).to_be_hidden()
        await expect(remote).to_be_focused()
        # A stale IME commit or any leaked keystrokes in the frame would arrive before b.
        await page.keyboard.press('b')
        assert (received := await asyncio.wait_for(guest.get(), 3)) == 'b', (kind, received)

    await ime.detach()
    # Older services can serve the new static assets before the Python
    # process restarts. They do not advertise the direct screen socket.
    await expect(page.locator('#hermes-screen-open')).to_have_count(0, timeout=1000)
    assert not errors, errors
    await page.close()


async def main():
    async def console(request):
        kind = ENDPOINTS[request.match_info['ident']]
        return web.FileResponse(WEB / ('terminal.html' if kind == 'linux' else kind + '.html'))

    async def launch(request):
        await request.read()
        headers = {'X-Hermes-Instance': INSTANCE}
        if request.headers.get('X-Hermes-Instance') == INSTANCE:
            return web.Response(status=204, headers=headers)
        url = f'http://{HOST}:{server.port}/webapp/launch#ticket=' + 't' * 43
        return web.json_response({'url': url}, headers=headers)

    async def opened(request):
        if request.host != f'{HOST}:{server.port}':
            raise web.HTTPForbidden()
        return web.Response(text='<textarea aria-label="Message Hermes"></textarea>', content_type='text/html')

    app = web.Application()
    app.router.add_get('/endpoints/{ident}/console/', console)
    app.router.add_post('/api/hermes/webapp', launch)
    app.router.add_get('/webapp/launch', opened)
    app.router.add_static('/ui/', WEB)
    async with TestServer(app) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel='chrome')
        for ident, kind in ENDPOINTS.items():
            await check_endpoint(browser, server, ident, kind)
            print(f'Hermes {kind} context, keyboard isolation and focus OK')
        await browser.close()


if __name__ == '__main__':
    asyncio.run(main())
