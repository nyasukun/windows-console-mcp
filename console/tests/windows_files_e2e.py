"""Windows file drops and the file picker in Chrome, with a local mock guest."""
import asyncio
from io import BytesIO
import json
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1] / 'web'
VM = '012345abcdef'
FIRST = '領収書 #1+&%.txt'


async def drag(page, target, action, files, *, folder=False):
    return await page.locator(target).evaluate("""(node, {action, files, folder}) => {
        const transfer = new DataTransfer();
        for (const [name, content] of files) transfer.items.add(new File([content], name, {type: 'text/plain'}));
        if (!files.length) transfer.setData('text/plain', 'text');
        const event = new DragEvent(action, {dataTransfer: transfer, bubbles: true, cancelable: true});
        // An in-memory DataTransfer cannot contain a real directory entry.
        const original = DataTransferItem.prototype.webkitGetAsEntry;
        try {
            if (folder) DataTransferItem.prototype.webkitGetAsEntry = () => ({isDirectory: true, name: files[0][0]});
            node.dispatchEvent(event);
        } finally {
            DataTransferItem.prototype.webkitGetAsEntry = original;
        }
        return event.defaultPrevented;
    }""", dict(action=action, files=files, folder=folder))


async def main():
    uploads, errors = [], []
    acknowledge = asyncio.Event()
    identify = asyncio.Event()

    async def session(route):
        await identify.wait()
        await route.fulfill(json={'id': VM, 'name': '東京 PC'})

    async def upload(request):
        name = request.query['filename']
        uploads.append((name, request.content_type, await request.read()))
        if name == FIRST:
            await asyncio.wait_for(acknowledge.wait(), 10)
        if name == 'bad.txt':
            return web.json_response({'error': '保存できません <b>再確認</b>'}, status=409)
        if name == 'missing.txt':
            return web.json_response({})
        path = 'C:\\Users\\Demo\\Downloads\\' + name
        return web.json_response(dict(name=name, size=request.content_length, path=path))

    async def index(request):
        return web.FileResponse(WEB / 'index.html')

    app = web.Application()
    app.router.add_get(f'/vms/{VM}/console/', index)
    app.router.add_static('/ui/', WEB)
    app.router.add_post(f'/api/vms/{VM}/files', upload)
    frame = BytesIO()
    Image.new('RGB', (32, 24)).save(frame, 'PNG')
    async with TestServer(app) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel='chrome')
        page = await browser.new_page()
        page.set_default_timeout(5000)
        page.on('pageerror', errors.append)
        await page.route('**/spice/main.js', lambda r: r.fulfill(
            content_type='application/javascript', body='export class SpiceMainConn {}'))
        await page.route('**/console/walkthrough', lambda r: r.fulfill(status=204))
        await page.route('**/session', session)
        await page.route_web_socket('**/console/input', lambda ws: ws.send(json.dumps({'ready': True, 'display': 'frames'})))
        await page.route_web_socket('**/console/display-frames', lambda ws: ws.send(frame.getvalue()))
        await page.route_web_socket('**/logs', lambda ws: None)
        await page.goto(str(server.make_url(f'/vms/{VM}/console/')))
        await expect(page.locator('#status')).to_have_text('接続済み')
        picker = page.get_by_role('button', name='ファイルを送信', exact=True)
        await expect(picker).to_be_visible()
        drop = page.locator('#windows-files-drop')
        panel = page.locator('#windows-files-panel')
        rows = page.locator('#windows-files-list > li')
        files = [[FIRST, '確認'], ['bad.txt', 'bad'], ['empty.bin', '']]
        assert not await drag(page, '#stage', 'dragover', [])
        for target in ('.session-bar', '#hermes-launcher'):
            assert await drag(page, target, 'dragover', files)
            await expect(drop).to_be_hidden()
            assert await drag(page, target, 'drop', files)
        assert not uploads
        assert await drag(page, '#surface', 'dragover', files)
        await expect(drop).to_be_visible()
        await expect(drop).to_contain_text(VM)
        identify.set()
        await expect(page.locator('[data-session-name]')).to_have_text('東京 PC')
        await expect(drop).to_contain_text('東京 PC')
        await expect(drop).to_contain_text('ダウンロード')
        assert (await drop.bounding_box())['y'] >= (await page.locator('#stage').bounding_box())['y']
        await page.locator('#surface').dispatch_event('dragleave')
        await expect(drop).to_be_hidden()
        assert await drag(page, '#surface', 'dragover', files)
        assert await drag(page, '#surface', 'drop', files)
        await expect(drop).to_be_hidden()
        try:
            await expect(rows.nth(0)).to_have_attribute('data-state', 'waiting')
            await expect(rows.nth(0).locator('progress')).to_be_visible()
            await expect(rows.nth(1)).to_have_attribute('data-state', 'queued')
            assert uploads == [(FIRST, 'application/octet-stream', '確認'.encode())]
        finally:
            acknowledge.set()
        await expect(rows.nth(2)).to_have_attribute('data-state', 'done')
        await expect(rows.nth(0)).to_contain_text('C:\\Users\\Demo\\Downloads\\' + FIRST)
        await expect(rows.nth(0).locator('progress')).to_be_hidden()
        await expect(rows.nth(1)).to_have_attribute('data-state', 'error')
        await expect(rows.nth(1)).to_contain_text('<b>再確認</b>')
        await expect(rows.nth(1).locator('b')).to_have_count(0)
        await expect(rows.nth(2)).to_contain_text('0 B')
        assert uploads[1:] == [('bad.txt', 'application/octet-stream', b'bad'),
                               ('empty.bin', 'application/octet-stream', b'')]
        await page.locator('#windows-files-close').click()
        await expect(panel).to_be_hidden()
        assert await drag(page, '#stage', 'drop', [['資料', '']], folder=True)
        await expect(panel).to_contain_text('フォルダー')
        assert len(uploads) == 3
        await page.locator('#windows-files-close').click()
        await page.set_viewport_size({'width': 390, 'height': 844})
        async with page.expect_file_chooser() as chooser:
            await picker.click()
        dialog = await chooser.value
        assert dialog.is_multiple()
        await dialog.set_files([dict(name='missing.txt', mimeType='text/plain', buffer=b'x'),
                                dict(name='テスト.bin', mimeType='application/octet-stream', buffer=b'\x00\xff')])
        await expect(rows.nth(0)).to_have_attribute('data-state', 'error')
        await expect(rows.nth(1)).to_have_attribute('data-state', 'done')
        assert uploads[-1] == ('テスト.bin', 'application/octet-stream', b'\x00\xff')
        await expect(panel).to_be_in_viewport(ratio=1)
        assert not errors, errors
        await browser.close()
        print('Windows file drops, guest acknowledgement, queue, errors and file picker OK')


if __name__ == '__main__':
    asyncio.run(main())
