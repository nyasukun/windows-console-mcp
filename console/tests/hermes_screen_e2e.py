"""Full direct console path. Only the remote display, Live peer and inference vendor are fixtures."""
import asyncio
import base64
from io import BytesIO
import json
import logging
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch
from urllib.parse import urlsplit

import httpx
from aiohttp.test_utils import TestServer
from PIL import Image
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
from console.tests.hermes_chat_e2e import mock_webapp
from console.tests.hermes_e2e import model_reply
from console.tests.hermes_webapp_e2e import VOICE_PEER
import hermes_bridge
from server import admin_site, create_app
from vm_manager import VMManager


def picture(color):
    output = BytesIO()
    Image.new('RGB', (640, 360), color).save(output, 'PNG')
    return output.getvalue()


async def main():
    requests, events, errors = [], [], []
    waiting = asyncio.Event()
    release = asyncio.Event()
    tabs = [dict(id=c * 32, title=c, url='about:blank') for c in 'AB']

    remote = None
    observing = asyncio.Event()
    middle = asyncio.Event()
    stale = asyncio.Event()

    def display(ws):
        nonlocal remote
        if urlsplit(ws.url).path.endswith('/logs'):
            return
        def record(data):
            event = json.loads(data)
            if event['type'] == 'mouseReleased':
                ws.send(picture('blue'))
            if event['type'] not in ('resize', 'mouseMoved', 'mouseWheel'):
                events.append(event)
        ws.on_message(record)
        remote = ws
        ws.send(picture('red'))

    async def upstream(request):
        payload = json.loads(request.content)
        if request.url.path == '/v1/live/sessions':
            assert request.headers['authorization'] == 'Bearer voice-fixture'
            assert payload['session']['delegation'] == {'type': 'client'}
            assert payload['session']['client']['data_channel']['allowed_client_events'] == ['session.close']
            answer = await page.evaluate(VOICE_PEER, payload['transport']['sdp'])
            return httpx.Response(201, json={'transport': {'sdp': answer}})
        assert request.url.host == 'openrouter.ai'
        entries = payload['messages']
        user = next(m['content'] for m in entries if m['role'] == 'user')
        body = next(p['text'] for p in user if p['type'] == 'text')
        prompt, _ = json.JSONDecoder().raw_decode(body[body.index('{"instructions"'):])
        question = prompt['request']
        results = [m['content'] for m in entries if m['role'] == 'tool']
        def color(parts):
            url = next(p['image_url']['url'] for p in parts if p['type'] == 'image_url')
            with Image.open(BytesIO(base64.b64decode(url.split(',', 1)[1]))) as img:
                return img.getpixel((80, 50))
        def action(name, **args):
            full = next(t['function']['name'] for t in payload['tools'] if t['function']['name'].endswith('__' + name))
            return model_reply(payload, {'tool_calls': [{
                'index': 0, 'id': 'call' + str(len(results)), 'type': 'function',
                'function': {'name': full, 'arguments': json.dumps(dict(turn=prompt['turn'], **args))}}]})
        if not results:
            requests.append(prompt)
        if question == '場所は？':
            assert color(user)[0] > 240 and not prompt['control']
            if not results:
                return action('screen_mark', kind='box', x=80, y=60, x2=240, y2=140, label='ここを選択')
            if len(results) == 1:
                return action('screen_mark', kind='pointer', x=160, y=90)
            return model_reply(payload, {'content': '左上の項目です。'})
        if question == '選択':
            assert prompt['control'] and prompt['recent_turns'][-1]['hermes'] == '左上の項目です。'
            if not results:
                return action('screen_input', kind='click', x=160, y=90)
            assert color(results[-1])[2] > 240
            return model_reply(payload, {'content': '選択しました。'})
        if question.startswith('Read my'):
            assert question.endswith('context again') and color(user)[2] > 240
            return model_reply(payload, {'content': 'Android context verified.'})
        if question == '変化を確認':
            if color(user)[2] > 240:
                observing.set()
                await stale.wait()
                return action('screen_input', kind='click', x=200, y=100)
            if color(user)[0] > 240:
                middle.set()
                await stale.wait()
                return model_reply(payload, {'content': '赤です。'})
            assert color(user)[1] > 240
            return model_reply(payload, {'content': '緑です。'})
        if question == '待機':
            waiting.set()
            await release.wait()
            return action('screen_input', kind='key', key='Enter')
        assert question == '左に訂正' and prompt['interrupted'] == '待機'
        return model_reply(payload, {'content': '訂正しました。'})

    with tempfile.TemporaryDirectory(prefix='screen-e2e-') as path:
        state = Path(path)
        manager = VMManager(state=state / 'managed', media=state, legacy_state=state / 'legacy')
        ident = manager.create_endpoint('Test Chrome', 'browser')['id']
        (state / 'gpt-live.json').write_text(json.dumps(dict(key='voice-fixture')))
        (state / 'gpt-live.json').chmod(0o600)
        provider = hermes_bridge.Provider('openrouter', 'fixture', 'openai/gpt-6.2-sol')
        client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)
        with (patch.object(hermes_bridge, 'STATE', state),
              patch.object(hermes_bridge, 'inference_provider', return_value=provider),
              patch.object(httpx, 'AsyncClient', side_effect=lambda **kw: client(transport=transport, **kw))):
            app = create_app(manager)
            app.cleanup_ctx.remove(admin_site)
            async with TestServer(app) as server, async_playwright() as pw:
                browser = await pw.chromium.launch(channel='chrome', args=[
                    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'])
                context = await browser.new_context()
                await mock_webapp(context, server, [])
                page = await context.new_page()
                page.on('pageerror', errors.append)
                await page.route('**/walkthrough', lambda r: r.fulfill(status=204))
                await page.route('**/browser/tabs', lambda r: r.fulfill(json=tabs))
                await page.route('**/browser/tabs/*/history', lambda r: r.fulfill(json={}))
                await page.route_web_socket('**/api/endpoints/**', display)
                await page.goto(str(server.make_url(f'/endpoints/{ident}/console/')))
                await expect(page.locator('#page-frame')).to_be_visible()
                button = page.locator('#hermes-screen-open')
                await expect(button).to_be_visible(timeout=3000)
                await button.click()
                await expect(page.locator('#hermes-panel')).to_be_hidden()
                query = page.locator('#hermes-screen-query')
                await expect(query).to_be_enabled(timeout=50000)
                assert not requests
                async def ask(text):
                    await query.fill(text)
                    await query.press('Enter')
                answer = page.locator('#hermes-annotations .screen-answer')
                await ask('場所は？')
                # A cold gateway has its own startup deadline. The queued
                # request must work even when submitted before it is ready.
                await expect(page.locator('#hermes-screen-connection')).to_have_text('共有中', timeout=50000)
                await expect(answer).to_have_text('左上の項目です。', timeout=30000)
                overlay = page.locator('#hermes-annotations')
                await expect(overlay).to_contain_text('ここを選択')
                mark = overlay.locator('.screen-pointer')
                await expect(mark).to_be_visible()
                bounds = await page.locator('#page-frame').bounding_box()
                dot = await mark.bounding_box()
                assert abs(dot['x'] + dot['width']/2 - (bounds['x'] + bounds['width']/4)) < 2
                assert abs(dot['y'] + dot['height']/2 - (bounds['y'] + bounds['height']/4)) < 2
                assert not events
                await page.locator('#hermes-screen-control').check()
                await ask('選択')
                await expect(answer).to_have_text('選択しました。', timeout=30000)
                down, up = events
                assert down['x'] == 160 and down['y'] == 90 and up['type'] == 'mouseReleased'
                mic = page.locator('#hermes-screen-mic')
                await mic.click()
                async with asyncio.timeout(35):
                    await page.wait_for_function('!!window.voiceReady')
                    await page.evaluate('async () => (await window.voiceReady.promise)()')
                    await expect(answer).to_have_text('Android context verified.', timeout=25000)
                    assert not await page.evaluate('''Promise.race([voiceReply.promise.then(() => true),
                        new Promise(r => setTimeout(() => r(false), 150))])''')
                # Intervening before a spoken command settles must discard it too.
                await page.evaluate("sendVoiceEvent({type:'session.input_transcript.delta', delta:'ここを押して'})")
                await expect(page.locator('#hermes-screen-spoken')).to_have_text('ここを押して')
                await page.locator('#page-frame').dispatch_event('wheel', {'deltaY': 5})
                await expect(page.locator('#hermes-screen-control')).not_to_be_checked(timeout=1000)
                await page.wait_for_timeout(1800)
                assert len(requests) == 3
                await mic.click()
                await page.locator('#hermes-screen-control').check()
                await ask('変化を確認')
                await asyncio.wait_for(observing.wait(), 20)
                remote.send(picture('red'))
                await asyncio.wait_for(middle.wait(), 25)
                remote.send(picture('lime'))
                await expect(answer).to_have_text('緑です。', timeout=25000)
                stale.set()
                assert events == [down, up]
                remote.send(picture('blue'))
                await expect(answer).to_have_count(0, timeout=1000)
                await ask('待機')
                await asyncio.wait_for(waiting.wait(), 20)
                await ask('左に訂正')
                release.set()
                await expect(answer).to_have_text('訂正しました。', timeout=50000)
                assert events == [down, up]
                await ask('待機')
                await page.keyboard.press('Escape')
                await expect(page.locator('#hermes-screen-control')).not_to_be_checked()
                await expect(page.locator('#hermes-screen-stop')).to_be_disabled()
                await page.locator('#hermes-screen-control').check()
                await page.evaluate("window.dispatchEvent(new Event('blur'))")
                await expect(page.locator('#hermes-screen-control')).not_to_be_checked()
                await page.get_by_role('tab').nth(1).click()
                await expect(page.locator('#hermes-screen')).to_be_hidden()
                await expect(overlay).to_be_hidden()
                await expect(page.locator('#hermes-panel')).to_be_hidden()
                assert not errors, errors
                await browser.close()
                print('Direct screen: visual question, annotation, click, new pixels, voice, correction and tab isolation OK')


if __name__ == '__main__':
    logging.disable(logging.INFO)
    asyncio.run(main())
