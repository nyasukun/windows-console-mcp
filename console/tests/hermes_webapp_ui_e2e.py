"""Check native launcher behavior in Chrome against an isolated same-port Webapp fixture."""
import asyncio
from pathlib import Path
import re
from urllib.parse import urlsplit

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1] / 'web'
VM = '012345abcdef'
HOST = 'hermes-' + 'b' * 32 + '.localhost'
INSTANCE = 'c' * 32


async def main():
    calls, errors, unexpected = [], [], []
    failure = '<b>起動できませんでした</b>'
    ready = asyncio.Event()
    ready.set()

    async def launch(request):
        preload = request.headers.get('X-Hermes-Preload')
        instance = request.headers.get('X-Hermes-Instance')
        calls.append((dict(request.query), await request.json(), preload, instance))
        if preload:
            await asyncio.wait_for(ready.wait(), 10)
        if result == 'error':
            return web.json_response({'error': failure}, status=503)
        headers = {'X-Hermes-Instance': INSTANCE}
        if instance == INSTANCE:
            return web.Response(status=204, headers=headers)
        return web.json_response({'url': result}, headers=headers)

    async def page_html(request):
        return web.FileResponse(WEB / pages[request.path])

    async def opened(request):
        if request.host != f'{HOST}:{server.port}':
            raise web.HTTPForbidden()
        return web.Response(text='opened<input aria-label="Message Hermes">', content_type='text/html')

    app = web.Application()
    pages = {'/hermes/': 'hermes.html', '/vms/': 'manager.html', f'/vms/{VM}/console/': 'index.html'}
    app.router.add_static('/ui/', WEB)
    for path in pages:
        app.router.add_get(path, page_html)
    app.router.add_post('/api/hermes/webapp', launch)
    app.router.add_get('/webapp/launch', opened)
    async with TestServer(app) as server, async_playwright() as playwright:
        result = url = f'http://{HOST}:{server.port}/webapp/launch#ticket=' + 'a' * 43
        browser = await playwright.chromium.launch(channel='chrome')
        context = await browser.new_context(viewport={'width': 320, 'height': 568})
        context.set_default_timeout(5000)

        async def local_only(route):
            if route.request.url.startswith((f'http://127.0.0.1:{server.port}/', f'http://{HOST}:{server.port}/')):
                await route.continue_()
            else:
                unexpected.append(route.request.url)
                await route.abort()

        await context.route('**/*', local_only)
        await context.expose_function('recordMediaRequest', lambda: unexpected.append('getUserMedia'))
        await context.add_init_script('''
            if (navigator.mediaDevices) navigator.mediaDevices.getUserMedia = async () => {
                await recordMediaRequest();
                throw Error("Unexpected media request");
            };
        ''')
        page = await context.new_page()
        page.on('pageerror', errors.append)
        panel = page.locator('#hermes-panel')
        launcher = page.locator('#hermes-launcher')
        frame = page.locator('#hermes-frame')
        editor = page.frame_locator('#hermes-frame').get_by_role('textbox', name='Message Hermes', include_hidden=True)
        await page.route(re.compile(r'/ui/(app|manager)\.js$'), lambda r: r.fulfill(
            content_type='text/javascript', body=''))
        await page.route('**/session', lambda r: r.fulfill(json=dict(id=VM, name='東京 PC')))

        async def open_tab(selector, expected='opened', *, keyboard=False):
            before = len(calls)
            async with context.expect_page() as popup:
                button = page.locator(selector)
                if keyboard:
                    await button.press('Enter')
                else:
                    await button.click()
            tab = await popup.value
            await expect(tab.locator('body')).to_have_text(expected)
            assert await tab.evaluate('window.opener === null')
            # Returning to a visible panel may also refresh its active target.
            (launch,) = [c for c in calls[before:] if c[2:] == (None, None)]
            if expected == 'opened':
                assert tab.url == url
                assert await tab.evaluate('isSecureContext')
            await tab.close()
            await page.bring_to_front()
            return launch[:2]

        async def preloaded(path):
            before = len(calls)
            await page.goto(str(server.make_url(path)))
            await expect(editor).to_be_attached()
            await expect(panel).to_be_hidden()
            await expect(frame).to_be_hidden()
            assert calls[before:] == [({}, payload, '1', None)]
            assert context.pages == [page] and not unexpected
            await editor.evaluate("e => e.dataset.preloaded = 'yes'")

        def target_update(response):
            return response.status == 204 and urlsplit(response.url).path == '/api/hermes/webapp'

        await page.goto(str(server.make_url('/hermes/')))
        assert not calls
        query, payload = await open_tab('#hermes-webapp-open', keyboard=True)
        assert not query and set(payload) == {'profile_id', 'thread_id'}
        assert all(re.fullmatch('[0-9a-f]{32}', value) for value in payload.values())
        await preloaded('/vms/')
        assert await open_tab('#hermes-webapp-open') == (query, payload)
        async with page.expect_response(target_update):
            await page.locator('#hermes-call').press('Enter')
        await expect(panel).to_be_visible()
        await expect(frame).to_have_attribute('title', 'Hermes Web アプリ')
        await expect(editor).to_be_visible()
        await expect(editor).to_have_attribute('data-preloaded', 'yes')
        assert context.pages == [page] and calls[-1] == (query, payload, None, INSTANCE)
        # The native editor keeps its own origin, and minimizing keeps the unsent draft.
        assert await frame.evaluate('node => node.contentDocument === null')
        assert 'microphone http://' + HOST + ':' + str(server.port) in await frame.get_attribute('allow')
        await editor.fill('下書き')
        await page.locator('#hermes-minimize').click()
        await expect(panel).to_be_hidden()
        async with page.expect_response(target_update):
            await launcher.click()
        await expect(editor).to_be_visible()
        await expect(editor).to_have_value('下書き')
        assert context.pages == [page]
        await expect(page.locator('#hermes-input, #hermes-reset, #hermes-voice, #hermes-dialog')).to_have_count(0)

        vm_path = f'/vms/{VM}/console/'
        await preloaded(vm_path)
        # Reconnecting a minimized VM must not take over the active device.
        async with page.expect_response(target_update):
            await page.evaluate("window.dispatchEvent(new Event('online'))")
        assert calls[-1] == ({}, payload, '1', INSTANCE)
        await expect(panel).to_be_hidden()
        async with page.expect_response(target_update):
            await launcher.hover()
        await expect(panel).to_be_visible()
        await expect(page.locator('#hermes-context')).to_contain_text('東京 PC')
        await expect(editor).to_be_visible()
        await expect(editor).to_have_attribute('data-preloaded', 'yes')
        assert context.pages == [page] and calls[-1] == ({'vm_id': VM}, payload, None, INSTANCE)
        await expect(page.locator('#hermes-webapp')).to_be_in_viewport(ratio=1)
        assert await open_tab('#hermes-webapp') == ({'vm_id': VM}, payload)

        # Reveal while the background request is pending. Reuse the single launch
        # and deliver the VM context as soon as the instance becomes known.
        ready.clear()
        before = len(calls)
        try:
            async with page.expect_request('**/api/hermes/webapp'):
                await page.goto(str(server.make_url(vm_path)), wait_until='commit')
            await launcher.click()
            await expect(panel).to_be_visible()
            async with page.expect_response(target_update):
                ready.set()
            await expect(editor).to_be_visible()
            assert calls[before:] == [({}, payload, '1', None), ({'vm_id': VM}, payload, None, INSTANCE)]
            assert context.pages == [page]
        finally:
            ready.set()

        result = 'error'
        async with page.expect_response('**/api/hermes/webapp') as preload:
            await page.goto(str(server.make_url('/vms/')))
        assert (await preload.value).status == 503 and calls[-1] == ({}, payload, '1', None)
        await expect(panel).to_be_hidden()
        assert context.pages == [page]
        await launcher.click()
        await expect(page.locator('#hermes-webapp-error')).to_have_text(failure)
        await expect(panel.locator('b')).to_have_count(0)
        result = url
        await page.locator('#hermes-retry').click()
        await expect(editor).to_be_visible()
        await expect(page.locator('#hermes-webapp-error')).to_be_hidden()
        assert context.pages == [page]

        result = 'error'
        await page.goto(str(server.make_url('/hermes/')))
        alert = page.locator('#hermes-webapp-open-error')
        await open_tab('#hermes-webapp-open', failure)
        await expect(alert).to_have_text(failure)
        await expect(alert.locator('b')).to_have_count(0)

        # A syntactically valid launch ticket must still stay on the console's port.
        for result in (url.replace(f':{server.port}/', ':8766/'), url.replace(HOST, 'example.invalid')):
            await open_tab('#hermes-webapp-open', re.compile('Hermes Web アプリを起動できませんでした'))
        before = len(calls)
        await page.evaluate('window.open = () => null')
        await page.locator('#hermes-webapp-open').click()
        await expect(alert).to_contain_text('ポップアップ')
        assert len(calls) == before
        assert not unexpected and not errors, (unexpected, errors)
        await browser.close()
        print('Hermes Webapp preload, early click, chat, draft, VM, same port, opener isolation and errors OK')


if __name__ == '__main__':
    asyncio.run(main())
