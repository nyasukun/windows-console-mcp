"""Exercise the floating Hermes Webapp launcher against an isolated console in Chrome."""
import asyncio
from contextlib import asynccontextmanager
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from aiohttp.test_utils import TestServer
from mcp.shared.memory import create_connected_server_and_client_session
from PIL import Image
from playwright.async_api import async_playwright, expect

CONSOLE = Path(__file__).resolve().parents[1]
INSTANCE = 'c' * 32
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
import hermes_bridge
import service
from server import admin_site, create_app
from vm_manager import VMManager


@asynccontextmanager
async def local_mcp():
    async with create_connected_server_and_client_session(service.create_mcp()[0]) as session:
        yield session


async def mock_webapp(context, server, launches):
    # Serve the embedded document and the optional new tab on a distinct origin.
    url = f'http://hermes-{"a" * 32}.localhost:{server.port}/webapp/launch'

    async def launch(route):
        request = route.request
        launches.append(request)
        headers = {'X-Hermes-Instance': INSTANCE}
        if request.headers.get('x-hermes-instance') == INSTANCE:
            await route.fulfill(status=204, headers=headers)
            return
        await route.fulfill(headers=headers, json={'url': url + '#ticket=' + 'b' * 43})

    await context.route('**/api/hermes/webapp*', launch)
    await context.route(url, lambda route: route.fulfill(
        content_type='text/html', body='<textarea></textarea><script>document.querySelector("textarea").focus()</script>'))


def webapp_field(page):
    return page.frame_locator('#hermes-frame').locator('textarea')


async def check_preload(page, launches):
    # Even a fully loaded, focus-seeking child must not claim the current guest.
    await expect(webapp_field(page)).to_be_attached()
    await expect(page.locator('#hermes-panel')).to_be_hidden()
    await expect(page.locator('#hermes-frame')).to_be_hidden()
    request, = [item for item in launches if item.frame == page.main_frame]
    assert request.method == 'POST' and not urlsplit(request.url).query
    assert request.headers.get('x-hermes-preload') == '1'
    assert 'x-hermes-instance' not in request.headers
    identity = request.post_data_json
    assert set(identity) == {'profile_id', 'thread_id'} and all(identity.values())
    return identity


async def reveal(page, action, identity, vm_id=None):
    async with page.expect_response('**/api/hermes/webapp*') as activation:
        await action()
    response = await activation.value
    request = response.request
    assert response.status == 204 and request.method == 'POST'
    assert request.headers.get('x-hermes-instance') == INSTANCE
    assert 'x-hermes-preload' not in request.headers
    assert request.post_data_json == identity
    query = parse_qs(urlsplit(request.url).query)
    assert query == ({'vm_id': [vm_id]} if vm_id else {}), query
    await expect(webapp_field(page)).to_be_visible()


async def check_hover(page, launches):
    launcher = page.locator('#hermes-launcher')
    panel = page.locator('#hermes-panel')
    field = webapp_field(page)
    await expect(launcher).to_be_visible()
    refresh = page.locator('#refresh')
    await refresh.focus()
    identity = await check_preload(page, launches)
    await expect(refresh).to_be_focused()
    await reveal(page, launcher.hover, identity)
    assert await field.evaluate("() => document.featurePolicy.allowsFeature('microphone')")
    await expect(page.locator('#hermes-webapp')).to_be_visible()
    await expect(page.locator('#hermes-context')).to_have_text('VM 管理')
    await expect(refresh).to_be_focused()
    await page.mouse.move(10, 10)
    await expect(panel).to_be_hidden()
    await expect(refresh).to_be_focused()

    await reveal(page, launcher.click, identity)
    await page.mouse.move(10, 10)
    await page.wait_for_timeout(550)  # A pinned Webapp outlives the hover timeout.
    await expect(panel).to_be_visible()
    assert page.context.pages == [page]
    await field.fill('下書き')
    await page.locator('#hermes-minimize').click()
    await expect(panel).to_be_hidden()
    await reveal(page, launcher.click, identity)
    await expect(field).to_have_value('下書き')
    assert page.context.pages == [page]

    before = len(launches)
    async with page.context.expect_page() as popup:
        await page.locator('#hermes-webapp').click()
    tab = await popup.value
    await expect(tab.locator('textarea')).to_be_visible()
    assert await tab.evaluate('window.opener === null')
    assert urlsplit(tab.url).fragment == 'ticket=' + 'b' * 43
    assert len(launches) == before + 1
    request = launches[-1]
    assert request.method == 'POST' and not urlsplit(request.url).query
    assert request.post_data_json == identity
    assert 'x-hermes-preload' not in request.headers and 'x-hermes-instance' not in request.headers
    await tab.close()
    await page.bring_to_front()
    if await panel.is_visible():
        await page.locator('#hermes-minimize').click()
    return identity


async def center(launcher):
    box = await launcher.bounding_box()
    return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2


async def flick(page, launcher, x, y):
    await launcher.hover()
    await page.mouse.down()
    await page.mouse.move(x, y, steps=4)
    await page.mouse.up()
    # Observe the trajectory and the resting point, without assuming a frame rate.
    return await launcher.evaluate('''el => new Promise(resolve => {
        const start = performance.now(), samples = [];
        function sample() {
            const rect = el.getBoundingClientRect(), elapsed = performance.now() - start;
            samples.push([elapsed, rect.x + rect.width / 2, rect.y + rect.height / 2]);
            if (elapsed < 400) requestAnimationFrame(sample);
            else resolve(samples);
        }
        sample();
    })''')


async def check_drag(page, launches, identity):
    launcher = page.locator('#hermes-launcher')
    panel = page.locator('#hermes-panel')
    await reveal(page, launcher.hover, identity)
    before = len(launches)
    await page.mouse.down()
    await page.mouse.move(450, 330, steps=8)
    await page.wait_for_timeout(160)  # Pause before release to place it precisely.
    await page.mouse.up()
    await page.wait_for_timeout(320)
    await expect(panel).to_be_hidden()
    x, y = await center(launcher)
    assert abs(x - 450) <= 2 and abs(y - 330) <= 2, (x, y)

    samples = await flick(page, launcher, 690, 330)
    _, end, _ = samples[-1]
    assert 690 < end <= 763 and samples[0][1] < end, samples
    assert all(689 <= x <= end + 1 and abs(y - 330) <= 2 for _, x, y in samples), samples
    assert all(abs(x - end) <= 1 for t, x, _ in samples if t >= 300), samples
    await expect(panel).to_be_hidden()

    await page.emulate_media(reduced_motion='reduce')
    samples = await flick(page, launcher, 1200, 635)
    assert all(abs(x - 1200) <= 2 and abs(y - 635) <= 2 for _, x, y in samples), samples
    await expect(panel).to_be_hidden()
    assert len(launches) == before, 'Dragging should not change the active target'
    await page.mouse.move(10, 10)
    await launcher.hover()
    await expect(panel).to_be_visible()
    await expect(panel).to_be_in_viewport(ratio=1)
    await page.set_viewport_size({'width': 440, 'height': 580})
    await expect(launcher).to_be_in_viewport(ratio=1)
    await expect(panel).to_be_in_viewport(ratio=1)
    await page.locator('#hermes-webapp').press('Escape')
    await expect(panel).to_be_hidden()

    # Short viewports need a side panel or compact controls to keep the launcher usable.
    for width, height in ((660, 320), (568, 320), (390, 390), (320, 320)):
        await page.set_viewport_size({'width': width, 'height': height})
        await flick(page, launcher, width / 2, height / 2)
        await page.mouse.move(10, 10)
        await launcher.hover()
        await expect(panel).to_be_in_viewport(ratio=1)
        await expect(page.locator('#hermes-webapp')).to_be_in_viewport(ratio=1)
        await expect(page.locator('#hermes-context')).to_be_in_viewport(ratio=1)
        await expect(page.locator('#hermes-frame')).to_be_in_viewport(ratio=1)
        button, preview = await launcher.bounding_box(), await panel.bounding_box()
        x, y = await center(launcher)
        assert abs(x - width / 2) <= 2 and abs(y - height / 2) <= 2, (x, y)
        assert (preview['x'] + preview['width'] <= button['x'] or
                button['x'] + button['width'] <= preview['x'] or
                preview['y'] + preview['height'] <= button['y'] or
                button['y'] + button['height'] <= preview['y']), (button, preview)
        await page.locator('#hermes-webapp').press('Escape')
        await expect(panel).to_be_hidden()


async def check_mobile(mobile, url, vm_id, launches):
    # The console uses the temporary inventory record only. No guest or log stream is needed.
    await mobile.route_web_socket('**/console/input', lambda ws: None)
    await mobile.route_web_socket('**/logs', lambda ws: None)
    await mobile.goto(url)
    launcher = mobile.locator('#hermes-launcher')
    await expect(launcher).to_be_visible()
    identity = await check_preload(mobile, launches)
    x, y = await center(launcher)
    touch = await mobile.context.new_cdp_session(mobile)
    await touch.send('Input.dispatchTouchEvent', {'type': 'touchStart', 'touchPoints': [{'x': x, 'y': y}]})
    await touch.send('Input.dispatchTouchEvent', {'type': 'touchMove', 'touchPoints': [{'x': 160, 'y': 430}]})
    await mobile.wait_for_timeout(160)
    await touch.send('Input.dispatchTouchEvent', {'type': 'touchEnd', 'touchPoints': []})
    await touch.detach()
    await expect(mobile.locator('#hermes-panel')).to_be_hidden()
    x, y = await center(launcher)
    assert abs(x - 160) <= 2 and abs(y - 430) <= 2, (x, y)
    assert len(launches) == 1, 'Touch dragging should leave the preload inactive'
    await reveal(mobile, launcher.tap, identity, vm_id)
    await expect(mobile.locator('#hermes-frame')).to_be_in_viewport(ratio=1)
    assert mobile.context.pages == [mobile]
    await mobile.locator('#hermes-minimize').tap()
    await expect(mobile.locator('#hermes-panel')).to_be_hidden()


async def check_guest_input(page, url, vm_id, launches):
    guest_input = asyncio.Queue()
    released = asyncio.Event()
    load_widget = asyncio.Event()
    frame = BytesIO()
    Image.new('RGB', (32, 24)).save(frame, 'PNG')

    def input_socket(ws):
        def record(message):
            event = json.loads(message)
            if event['op'] in ('key', 'type', 'paste', 'copy'):
                guest_input.put_nowait(event)
            elif event['op'] == 'release':
                released.set()

        ws.on_message(record)
        ws.send(json.dumps({'ready': True, 'display': 'frames'}))

    async def delay_widget(route):
        await load_widget.wait()
        await route.continue_()

    async def guest_key(key):
        await page.keyboard.press(key)
        for down in (True, False):
            assert await asyncio.wait_for(guest_input.get(), 5) == {'op': 'key', 'key': key, 'down': down}

    async def click_field():
        # Frame-local coordinates can appear stable before the parent stops moving.
        await panel.evaluate('el => Promise.all(el.getAnimations().map(animation => animation.finished))')
        await field.click()
        await expect(field).to_be_focused()

    await page.route_web_socket('**/console/input', input_socket)
    await page.route_web_socket('**/logs', lambda ws: None)
    await page.route_web_socket('**/console/display-frames', lambda ws: ws.send(frame.getvalue()))
    await page.route('**/ui/hermes_widget.html', delay_widget)
    await page.goto(url, wait_until='commit')
    ime = page.locator('#ime')
    try:
        await expect(page.locator('#status')).to_have_text('接続済み')
        await expect(page.locator('#hermes-widget')).to_have_count(0)
        await page.locator('#surface').focus()
        await expect(ime).to_be_focused()
        await guest_key('a')
    finally:
        load_widget.set()

    launcher = page.locator('#hermes-launcher')
    panel = page.locator('#hermes-panel')
    field = webapp_field(page)
    identity = await check_preload(page, launches)
    await expect(ime).to_be_focused()
    await reveal(page, launcher.hover, identity, vm_id)
    await expect(ime).to_be_focused()
    await guest_key('b')

    await expect(page.locator('#hermes-context')).to_have_text('Chat PC')
    webapp = page.locator('#hermes-webapp')
    await page.keyboard.down('Control')
    assert await asyncio.wait_for(guest_input.get(), 5) == {'op': 'key', 'key': 'ctrl', 'down': True}
    released.clear()
    await webapp.focus()
    await asyncio.wait_for(released.wait(), 5)
    await page.keyboard.up('Control')
    await page.keyboard.press('Control+Alt+Home')
    await expect(webapp).to_be_focused()
    await page.keyboard.press('Escape')
    await expect(panel).to_be_hidden()
    await expect(ime).to_be_focused()
    await guest_key('c')

    keyboard = await page.context.new_cdp_session(page)
    await keyboard.send('Input.imeSetComposition', dict(text='かな', selectionStart=2, selectionEnd=2))
    await expect(ime).to_have_value('かな')
    await reveal(page, launcher.click, identity, vm_id)
    await click_field()
    await ime.dispatch_event('compositionend', {'data': '古いゲスト入力'})
    await keyboard.detach()
    await page.keyboard.type('browser text')
    await page.keyboard.press('Control+Alt+Home')
    await expect(field).to_have_value('browser text')
    await expect(field).to_be_focused()
    await page.locator('#hermes-minimize').click()
    await expect(panel).to_be_hidden()
    await expect(ime).to_be_focused()
    # The same socket delivers in order, so a stale commit or leaked key would arrive first.
    await guest_key('d')

    # Clicking straight into the preview moves focus across origins without a
    # pointerdown in the parent document. Closing must still restore guest input.
    await reveal(page, launcher.hover, identity, vm_id)
    await expect(ime).to_be_focused()
    await click_field()
    await page.locator('#hermes-minimize').click()
    await expect(ime).to_be_focused()
    await guest_key('e')
    return identity


async def main():
    with tempfile.TemporaryDirectory(prefix='hermes-launcher-') as tmp:
        state = Path(tmp)
        manager = VMManager(state=state / 'managed', media=state, legacy_state=state / 'legacy')
        (state / 'fixture.iso').touch()
        template = manager.save_template('Windows 11', 'fixture.iso', 4, 8192, 64)
        vm_id = manager.create_vm('Chat PC', template['id'])['id']
        launches, mobile_launches, errors = [], [], []

        with (patch.object(hermes_bridge, 'STATE', state), patch.object(service, 'manager', manager),
              patch.object(manager, 'statuses', return_value={}),
              patch.object(manager, 'docker', side_effect=AssertionError('unexpected Docker operation'))):
            app = create_app(manager)
            app.cleanup_ctx.remove(admin_site)
            async with TestServer(app) as server, async_playwright() as playwright:
                url = str(server.make_url(f'/vms/{vm_id}/console/'))
                browser = await playwright.chromium.launch(channel='chrome')
                context = await browser.new_context()
                context.set_default_timeout(5000)
                await mock_webapp(context, server, launches)
                page = await context.new_page()
                page.on('pageerror', errors.append)
                await page.goto(str(server.make_url('/vms/')))
                identity = await check_hover(page, launches)
                await check_drag(page, launches, identity)
                assert context.pages == [page]

                guest = await context.new_page()
                guest.on('pageerror', errors.append)
                # A new console targets its own guest but reuses this browser's Webapp context.
                guest_identity = await check_guest_input(guest, url, vm_id, launches)
                assert guest_identity == identity
                await context.close()

                mobile = await browser.new_page(viewport={'width': 390, 'height': 844}, is_mobile=True, has_touch=True)
                mobile.set_default_timeout(5000)
                mobile.on('pageerror', errors.append)
                await mock_webapp(mobile.context, server, mobile_launches)
                await check_mobile(mobile, url, vm_id, mobile_launches)
                await browser.close()
                assert not errors, errors
                print('Hermes Webapp launcher, hover, drag, Windows input and mobile context OK')


if __name__ == '__main__':
    asyncio.run(main())
