"""Check on-surface replies and guides in Chrome without connecting a guest."""
import asyncio
from pathlib import Path

from aiohttp import web
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

WEB = Path(__file__).resolve().parents[1] / 'web'


async def check(page):
    errors = []
    page.on('pageerror', errors.append)
    await page.clock.install()
    await page.set_content("""
        <link rel="stylesheet" href="/ui/hermes_screen.css">
        <style>
          * {box-sizing:border-box}
          #stage {position:fixed; inset:48px 16px 16px; overflow:auto}
          #frame {width:1500px; height:900px; overflow:hidden}
          #display {transform:scale(1.5); transform-origin:top left}
          #hermes-screen {height:110px}
        </style>
        <main id="stage">
          <div id="frame"><div id="display"><canvas width="1000" height="600"></canvas></div></div>
        </main>
        <aside id="hermes-screen"></aside>
    """)
    await page.evaluate("""async () => {
      const {annotations} = await import('/ui/hermes_annotations.js');
      window.canvas = document.querySelector('canvas');
      window.original = canvas.toDataURL();
      window.guides = annotations(canvas);
      window.mark = data => guides.show(data, {width:500, height:300});
      stage.scrollTo(430, 250);
      mark({kind:'circle', x:220, y:140, x2:260, y2:160});
      mark({kind:'line', x:260, y:160, x2:333, y2:160});
      mark({kind:'pointer', x:333, y:160, label:'ここ'});
      guides.answer('こちらが保存ボタンです。');
    }""")
    layer = page.locator('#hermes-annotations')
    reply = layer.locator('.screen-answer')
    await expect(reply).to_have_text('こちらが保存ボタンです。')
    # Capture is half the source resolution. Zoom and scroll affect both axes.
    circle = await layer.locator('ellipse').evaluate('el => el.getBoundingClientRect().toJSON()')
    assert abs(circle['x'] - (16 + 220 * 3 - 430)) < 1 and abs(circle['width'] - 120) < 1
    assert abs(circle['y'] - (48 + 140 * 3 - 250)) < 1 and abs(circle['height'] - 60) < 1
    line = await layer.locator('line').evaluate('el => el.getBoundingClientRect().toJSON()')
    assert abs(line['x'] - (circle['x'] + 120)) < 1 and abs(line['width'] - 219) < 1
    dot = await layer.locator('.screen-pointer').bounding_box()
    assert abs(dot['x'] + dot['width'] / 2 - (16 + 333 * 3 - 430)) < 1
    assert abs(dot['y'] + dot['height'] / 2 - (48 + 160 * 3 - 250)) < 1
    bubble = await reply.bounding_box()
    assert bubble['x'] < dot['x'] < bubble['x'] + bubble['width']
    assert abs(bubble['y'] - dot['y']) < 100
    assert await reply.evaluate("""node => {
      const r = node.getBoundingClientRect();
      const label = document.querySelector('.screen-label').getBoundingClientRect();
      return (r.bottom <= label.top || r.top >= label.bottom) &&
        document.elementFromPoint(r.x + 5, r.y + 5) === canvas && canvas.toDataURL() === original;
    }""")

    # Moving a zoomed viewport must not leave the response off-screen.
    await page.evaluate('stage.scrollTo(550, 322)')
    await page.wait_for_function("""() => {
      const r = document.querySelector('.screen-answer').getBoundingClientRect();
      return r.left >= 16 && r.top >= 48 && r.right < innerWidth - 16 && r.bottom < 285;
    }""", timeout=1500)
    await page.evaluate('stage.scrollTo(0, 0)')
    # The pointer is outside the viewport. Don't pin its label to an unrelated
    # control. Keep the text response visible at the top until it expires.
    label = layer.locator('.screen-label')
    await expect(label).to_be_hidden(timeout=1500)
    bubble = await reply.bounding_box()
    assert abs(bubble['x'] + bubble['width'] / 2 - 420) < 1 and 48 <= bubble['y'] < 70
    await page.evaluate('stage.scrollTo(430, 250)')
    await expect(label).to_be_visible(timeout=1500)

    # A new target under either edge moves the dock, accounting for the
    # canvas zoom and scroll. The arrow's tip determines its target.
    hud = page.locator('#hermes-screen')
    await page.evaluate("""() => {
      guides.clear();
      mark({kind:'box', x:240, y:242, x2:320, y2:268});
    }""")
    assert (await hud.bounding_box())['y'] < 48
    await page.evaluate("""() => {
      mark({kind:'arrow', x:280, y:260, x2:280, y2:95});
    }""")
    assert (await hud.bounding_box())['y'] > 500
    await page.evaluate("mark({kind:'pointer', x:280, y:255})")
    assert (await hud.bounding_box())['y'] < 48
    # A manual ↕ overrides auto-placement through layout/answer updates.
    await hud.evaluate("el => el.classList.toggle('at-top')")
    await page.evaluate("""() => {
      guides.answer('選択してください。');
      window.dispatchEvent(new Event('resize'));
    }""")
    await page.clock.fast_forward(100)
    assert (await hud.bounding_box())['y'] > 500
    await page.evaluate("mark({kind:'pointer', x:280, y:255})")
    assert (await hud.bounding_box())['y'] < 48
    # No useful opposite edge exists if a mark spans both positions.
    await page.evaluate("mark({kind:'box', x:255, y:90, x2:285, y2:260})")
    await page.clock.fast_forward(100)
    assert (await hud.bounding_box())['y'] < 48
    await hud.evaluate("el => el.classList.remove('at-top')")

    await page.evaluate("""() => {
      guides.clear();
      stage.scrollTo(0, 0);
      frame.style.cssText = 'width:100%;height:100%;display:grid;place-items:center';
      display.style.cssText = 'transform:none';
      canvas.style.cssText = 'width:320px;height:400px;object-fit:contain;display:block';
      mark({kind:'pointer', x:0, y:0});
      guides.answer('画面の左上です。');
    }""")
    canvas = await page.locator('canvas').bounding_box()
    dot = await layer.locator('.screen-pointer').bounding_box()
    assert abs(dot['x'] + dot['width'] / 2 - canvas['x']) < 1
    assert abs(dot['y'] + dot['height'] / 2 - (canvas['y'] + 104)) < 1
    await page.evaluate("""() => {
      guides.clear();
      guides.answer('接続しました。');
      guides.answer('<b>保存しました。</b>'.repeat(30));
    }""")
    await expect(reply).to_have_count(1)
    assert await reply.locator('b').count() == 0
    # Keep clipped text out of the padding where a fourth line would peek out.
    assert await reply.evaluate('node => node.scrollHeight === node.clientHeight')
    bubble = await reply.bounding_box()
    assert bubble['width'] <= 320 and bubble['height'] < 100
    assert canvas['y'] + 104 <= bubble['y'] < canvas['y'] + 130

    await page.evaluate("""() => {
      canvas.style.height = '192px';
      frame.style.placeItems = 'start center';
      guides.answer('選択しました。');
      document.querySelector('#hermes-screen').classList.add('at-top');
    }""")
    await page.wait_for_function("""() => {
      const r = document.querySelector('.screen-answer').getBoundingClientRect();
      return r.top >= document.querySelector('#hermes-screen').getBoundingClientRect().bottom &&
        r.bottom <= canvas.getBoundingClientRect().bottom &&
        r.bottom >= canvas.getBoundingClientRect().bottom - 10;
    }""", timeout=1500)
    # An arrow points at its tip, including at the extreme right, with a
    # caption and reply in the available area under the top-mounted controls.
    await page.evaluate("""() => {
      guides.clear();
      mark({kind:'box', x:420, y:146, x2:499, y2:205});
      mark({kind:'arrow', x:260, y:50, x2:496, y2:175, label:'更新'});
      guides.answer('ここで再読み込みできます。');
    }""")
    await expect(layer.locator('path')).to_have_count(2)
    canvas = await page.locator('canvas').bounding_box()
    hud = await page.locator('#hermes-screen').bounding_box()
    bubble = await reply.bounding_box()
    arrow_label = await label.bounding_box()
    assert bubble['y'] >= hud['y'] + hud['height']
    assert bubble['x'] >= canvas['x'] and bubble['x'] + bubble['width'] <= canvas['x'] + canvas['width']
    assert abs(arrow_label['x'] + arrow_label['width'] - (canvas['x'] + canvas['width'] - 8)) < 1
    assert bubble['y'] + bubble['height'] <= canvas['y'] + canvas['height']
    assert (bubble['y'] + bubble['height'] <= arrow_label['y'] or
            bubble['y'] >= arrow_label['y'] + arrow_label['height'] or
            bubble['x'] + bubble['width'] <= arrow_label['x'])
    await page.clock.fast_forward(26000)
    await expect(layer).to_be_hidden()
    await expect(reply).to_have_count(0)
    await page.evaluate('guides.close()')
    await expect(layer).to_have_count(0)
    assert not errors, errors


async def main():
    app = web.Application()
    app.router.add_static('/ui/', WEB)
    async with TestServer(app) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel='chrome')
        page = await browser.new_page(viewport={'width': 840, 'height': 640})
        await page.route('**/test', lambda r: r.fulfill(content_type='text/html', body='<!doctype html>'))
        await page.goto(str(server.make_url('/test')))
        await check(page)
        await browser.close()
        print('Chrome overlay, clipping, coordinates, HUD and cleanup OK')


if __name__ == '__main__':
    asyncio.run(main())
