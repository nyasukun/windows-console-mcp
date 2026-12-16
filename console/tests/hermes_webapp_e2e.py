"""Native Hermes Webapp, real gateway and Chrome, with temporary state and local inference."""
import asyncio
import json
import logging
import re
from pathlib import Path
import sys
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx
from aiohttp import ClientSession
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
import hermes_bridge
import service
import sse_connection
from hermes.voice import object_result
from server import admin_site, create_app
from vm_manager import VMManager, template_fingerprint
from console.tests.hermes_call_e2e import TOKEN, published_fixture
from console.tests.hermes_e2e import model_reply


# Silent WebRTC audio with the same data-channel events as a delegated voice request.
VOICE_PEER = """
async sdp => {
  const peer = window.mockLivePeer = new RTCPeerConnection();
  window.voiceReady = Promise.withResolvers();
  window.voiceReply = Promise.withResolvers();
  window.voiceClosed = Promise.withResolvers();
  peer.ondatachannel = ({channel}) => {
    const send = window.sendVoiceEvent = event => channel.send(JSON.stringify(event));
    channel.onopen = () => {
      send({type: 'session.started', session: {id: 'live_fixture'}});
      window.voiceReady.resolve(() => {
        send({type: 'session.input_transcript.delta', delta: 'Read my Windows Console',
              start_ms: 500, end_ms: 2100});
        send({type: 'session.delegation.created', delegation: {id: 'context_1', target: 'client'}, offset_ms: 2150});
        // The final spoken words can arrive after delegation and a short acknowledgment.
        send({type: 'session.output_transcript.delta', delta: 'Checking.', start_ms: 2150, end_ms: 2300});
        setTimeout(() => send({type: 'session.input_transcript.delta', delta: ' context again',
                               start_ms: 2300, end_ms: 4100}), 450);
      });
    };
    channel.onmessage = ({data}) => {
      const event = JSON.parse(data);
      if (event.type === 'session.commentary.append' && event.delegation_id === 'context_1') {
        if (event.content.includes('Android context verified')) window.voiceReply.resolve();
      } else if (event.type === 'session.close') {
        send({type: 'session.closed', session: {id: 'live_fixture'}});
        window.voiceClosed.resolve();
      }
    };
  };
  await peer.setRemoteDescription({type: 'offer', sdp});
  const stream = new AudioContext().createMediaStreamDestination().stream;
  peer.addTrack(stream.getAudioTracks()[0], stream);
  await peer.setLocalDescription(await peer.createAnswer());
  await new Promise(resolve => {
    const check = () => { if (peer.iceGatheringState === 'complete') resolve(); };
    peer.onicegatheringstatechange = check;
    check();
  });
  return peer.localDescription.sdp;
}
"""


async def check_live(native, instance):
    await native.page.bring_to_front()
    async with native.page.expect_response('**/api/audio/voice-live/session*', timeout=45000) as response:
        await native.get_by_role('button', name='Talk to Hermes', exact=True).click(timeout=10000)
    session = await response.value
    assert session.frame == native
    assert await native.evaluate('window.micRequests > 0')
    assert session.request.method == 'POST' and session.request.post_data_json['engine'] == 'gpt-live'
    assert session.status == 200, session.status
    result = await session.json()
    assert result['ok'] and result['session']['id'] == 'live_fixture'
    assert result['transport']['type'] == 'webrtc' and result['transport']['sdp'].startswith('v=0')
    assert 'test-live-key' not in json.dumps(result)
    async with asyncio.timeout(45):
        await native.evaluate("async () => (await window.voiceReady.promise)()")
        await native.evaluate('window.voiceReply.promise')
        assert await native.evaluate("window.mockLivePeer.connectionState === 'connected'")
    await native.page.locator('#hermes-minimize').click()
    await expect(native.page.locator('#hermes-panel')).to_be_hidden()
    async with native.page.expect_response('**/api/hermes/webapp*') as restored:
        await native.page.locator('#hermes-launcher').click()
    reopened = await restored.value
    assert reopened.status == 204 and reopened.headers['x-hermes-instance'] == instance
    await native.page.locator('#hermes-expand').click()
    assert await native.evaluate("window.mockLivePeer.connectionState === 'connected'")
    await native.get_by_role('button', name='End voice conversation', exact=True).click()
    async with asyncio.timeout(10):
        await native.evaluate('window.voiceClosed.promise')


async def seed_context(server, thread_id, phone):
    async with ClientSession() as client, client.ws_connect(
        server.make_url(f'/api/hermes/chat?endpoint_id={phone}'), origin=str(server.make_url('/').origin())
    ) as socket:
        assert (await socket.receive_json(timeout=5))['type'] == 'ready'
        await socket.send_json(dict(type='delegate', id='seed', thread_id=thread_id,
                                    endpoint_kind='android', transcript='This Android'))
        assert (await socket.receive_json(timeout=5))['content'] == 'Prior console answer'


def request_tool(payload, name, /, **arguments):
    calls = [{'name': 'mcp__windows_console__' + name, 'arguments': arguments}]
    return model_reply(payload, {'tool_calls': [{'index': 0, 'id': 'fixture_' + name, 'type': 'function',
                        'function': {'name': 'tool_call', 'arguments': json.dumps({'calls': calls})}}]})


async def main():
    with tempfile.TemporaryDirectory(prefix='hermes-webapp-') as temp:
        state = Path(temp)
        manager = VMManager(state=state / 'managed', media=state, legacy_state=state / 'legacy')
        model = 'openai/gpt-6.2-sol'
        (state / 'provider.json').write_text(json.dumps(dict(name='openrouter', key='fixture-key', model=model)))
        (state / 'provider.json').chmod(0o600)
        (state / 'gpt-live.json').write_text(json.dumps(dict(key='test-live-key', model='gpt-live-1.1')))
        (state / 'gpt-live.json').chmod(0o600)
        calls = []
        upstream_started = False
        efforts = {'chat': [], 'voice': [], 'auxiliary': []}
        lessons = ('Call the fixture Android phone Cedar.', 'Call the fixture Windows VM Maple.')
        guidance = {'chat': set(), 'voice': set()}
        phone = manager.create_endpoint('Phone', 'android')['id']
        (state / 'fixture.iso').touch()
        template = manager.save_template('Demo', 'fixture.iso', 2, 4096, 64)

        async def upstream(request):
            nonlocal upstream_started
            upstream_started = True
            assert TOKEN not in request.content
            payload = json.loads(request.content)
            if request.url.host == 'api.openai.com':
                assert b'fixture-key' not in request.content
                assert request.method == 'POST' and request.url.path == '/v1/live/sessions'
                assert request.headers['Authorization'] == 'Bearer test-live-key'
                assert payload['session']['model'] == 'gpt-live-1.1'
                assert payload['session']['delegation']['type'] == 'client'
                user, assistant = payload['session']['input']
                assert user['role'] == 'user' and user['content'][0]['type'] == 'input_text'
                assert 'Check this Windows Console' in user['content'][0]['text']
                assert assistant['role'] == 'assistant' and assistant['content'][0]['type'] == 'output_text'
                assert 'Windows Console fixture reply.' in assistant['content'][0]['text']
                assert payload['transport']['type'] == 'webrtc'
                answer = await native.evaluate(VOICE_PEER, payload['transport']['sdp'])
                return httpx.Response(201, json={'session': {'id': 'live_fixture'},
                                                 'transport': {'type': 'webrtc', 'sdp': answer}})
            assert request.url.host == 'openrouter.ai'
            assert request.url.path == '/api/v1/chat/completions' and b'test-live-key' not in request.content
            assert request.headers['Authorization'] == 'Bearer fixture-key' and payload['model'] == model
            names = [tool['function']['name'] for tool in payload.get('tools', [])]
            if not names:
                efforts['auxiliary'].append(payload.get('reasoning_effort'))
            else:
                messages = payload['messages']
                current = max(i for i, entry in enumerate(messages) if entry['role'] == 'user')
                voice = 'Read my Windows Console context again' in messages[current]['content']
                mode = 'voice' if voice else 'chat'
                efforts[mode].append(payload.get('reasoning_effort'))
                instructions = '\n'.join(str(m['content']) for m in messages if m['role'] in ('system', 'developer'))
                guidance[mode].add(tuple(lesson in instructions for lesson in lessons))
                if 'After final rollback' in messages[current]['content']:
                    assert 'Windows Console fixture reply.' in str(messages[:current])
                    return model_reply(payload, {'content': 'Same session verified.'})
                results = [str(m['content']) for m in messages[current:] if m['role'] == 'tool']
                assert 'tool_call' in names
                if not results:
                    return request_tool(payload, 'windows_console_context')
                if voice:
                    assert phone in results[0] and 'Prior console answer' in results[0] and 'Demo PC' in results[0]
                    return model_reply(payload, {'content': 'Android context verified.'})
                if len(results) == 1:
                    return request_tool(payload, 'vm_inventory')
                if len(results) == 2:
                    assert template['id'] in results[1] and 'L U N A' in messages[current]['content']
                    return request_tool(payload, 'vm_create', name='Luna PC', template_id=template['id'], username='LUNA')
                assert 'awaiting_user_review' in results[2]
                calls.append(results)
            return model_reply(payload, {'content': 'Windows Console fixture reply.'})

        with (patch.object(hermes_bridge, 'STATE', state), patch.object(service, 'manager', manager),
              patch.object(manager, 'statuses', return_value={}),
              patch.object(hermes_bridge, 'run_voice', return_value='Prior console answer')):
            app = create_app(manager)
            app.cleanup_ctx.remove(admin_site)
            async with (published_fixture(state, upstream) as mcp_calls, TestServer(app) as server,
                        sse_connection.published_mcp() as coach, async_playwright() as pw):
                async def coaching_tool(name, **arguments):
                    result = object_result(await coach.call_tool(name, arguments))
                    assert not result.get('refresh_pending'), name
                    return result

                browser = await pw.chromium.launch(channel='chrome', args=[
                    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'])
                context = await browser.new_context()
                native_host = rf'hermes-[a-f0-9]{{32}}\.localhost:{server.port}'
                remote = re.compile(rf'^https?://(?!(?:127\.0\.0\.1:{server.port}|{native_host})/)')
                await context.route(remote, lambda route: route.abort())
                # Count actual microphone requests even when Chrome auto-grants the fake device.
                await context.add_init_script("""
                    window.micRequests = 0;
                    const devices = navigator.mediaDevices;
                    if (devices) {
                        const capture = devices.getUserMedia.bind(devices);
                        devices.getUserMedia = options => {
                            if (options?.audio) window.micRequests++;
                            return capture(options);
                        };
                    }
                """)
                page = await context.new_page()
                await page.route_web_socket('**/android/display', lambda ws: None)
                await page.route_web_socket('**/logs', lambda ws: None)
                async with page.expect_response('**/api/hermes/webapp*', timeout=90000) as preload:
                    await page.goto(str(server.make_url(f'/endpoints/{phone}/console/')))
                warm = await preload.value
                assert warm.status == 200 and warm.request.method == 'POST'
                assert warm.url == str(server.make_url('/api/hermes/webapp'))
                assert warm.request.headers.get('x-hermes-preload') == '1'
                instance = warm.headers['x-hermes-instance']
                identity = warm.request.post_data_json
                assert instance and set(identity) == {'profile_id', 'thread_id'}
                assert all(re.fullmatch('[a-f0-9]{32}', value) for value in identity.values())
                thread_id = await page.evaluate("async () => (await import('/ui/hermes_history.js')).threadId")
                assert identity['thread_id'] == thread_id
                frame = page.locator('#hermes-panel #hermes-frame')
                native = await (await frame.element_handle()).content_frame()
                editor = native.locator('[aria-label="Message Hermes"][contenteditable=true]')
                await expect(editor).to_be_attached(timeout=90000)
                await expect(frame).to_be_hidden()
                await expect(page.locator('#hermes-panel')).to_be_hidden()
                assert context.pages == [page] and native.parent_frame == page.main_frame
                assert re.match(rf'^http://{native_host}/', native.url) and 'ticket=' not in native.url
                assert not upstream_started and not mcp_calls
                assert await native.evaluate('window.micRequests === 0')
                loaded_at = await native.evaluate('performance.timeOrigin')
                await seed_context(server, thread_id, phone)
                async with page.expect_response('**/api/hermes/webapp*') as activated:
                    await page.locator('#hermes-launcher').click()
                reveal = await activated.value
                assert reveal.status == 204 and reveal.request.method == 'POST'
                assert reveal.url == str(server.make_url(f'/api/hermes/webapp?endpoint_id={phone}'))
                assert reveal.request.headers['x-hermes-instance'] == instance
                assert 'x-hermes-preload' not in reveal.request.headers
                assert reveal.request.post_data_json == {**identity, 'endpoint_kind': 'android'}
                await expect(frame).to_be_visible()
                await expect(editor).to_be_visible()
                assert context.pages == [page] and await native.evaluate('performance.timeOrigin') == loaded_at
                await native.get_by_text('Welcome to Hermes', exact=True).click(timeout=20000)
                await page.keyboard.press('Escape')
                # The native usage stats prompt is absent in compact layouts.
                decline = native.get_by_role('button', name='No thanks', exact=True)
                if await decline.is_visible():
                    await decline.click()
                # A separate, authenticated operator updates the already running Webapp.
                before = await coaching_tool('hermes_inspect')
                assert before['guidance'] == ''
                first = await coaching_tool('hermes_train', expected_revision=before['revision'], guidance=lessons[0])
                both = await coaching_tool('hermes_train', expected_revision=first['revision'], guidance=lessons[1])
                await editor.click()
                await page.keyboard.insert_text('Check this Windows Console and propose Luna PC. ユーザー名は L U N A。')
                await page.keyboard.press('Enter')
                await expect(native.get_by_text('Windows Console fixture reply.', exact=True).first).to_be_visible(timeout=45000)
                assert guidance['chat'] == {(True, True)}, guidance
                session = urlsplit(native.url).fragment.partition('?')[0]
                assert session.startswith('/') and len(session) > 1
                assert calls and phone in calls[0][0] and 'Prior console answer' in calls[0][0]
                url = re.search(r'http://127[.]0[.]0[.]1:[0-9]+/vms/#hermes-review-[a-f0-9]{32}', calls[0][2])[0]
                assert not manager.read()['vms']
                review = await context.new_page()
                await review.goto(url)
                await expect(review.locator('#hermes-vm-name')).to_have_value('Luna PC')
                await expect(review.locator('#hermes-vm-username')).to_have_value('LUNA')
                await expect(review.locator('#hermes-vm-template')).to_have_value(template['id'])
                expected = ['hermes_inspect', 'hermes_train', 'hermes_train', 'vm_inventory', 'vm_inventory']
                assert [call['name'] for call in mcp_calls] == expected
                assert not manager.read()['vms']
                await review.locator('#hermes-vm-name').fill('Demo PC')
                await review.locator('#hermes-vm-create').click()
                await expect(review.locator('#hermes-messages')).to_contain_text('VM「Demo PC」を作成しました')
                await expect(review.locator('#hermes-vm-draft')).to_be_hidden()
                vm, = manager.read()['vms'].values()
                assert vm['name'] == 'Demo PC' and vm['username'] == 'LUNA' and not vm.get('internet_enabled')
                assert not manager.vm_dir(vm['id']).exists()
                assert [call['name'] for call in mcp_calls] == expected + ['vm_create']
                assert {'name': 'Demo PC', 'username': 'LUNA', 'template_id': template['id'],
                        'template_revision': template_fingerprint(template)}.items() <= mcp_calls[-1]['arguments'].items()
                restored = await coaching_tool('hermes_rollback', expected_revision=both['revision'])
                assert restored['revision'] == first['revision']
                await check_live(native, instance)
                assert guidance['voice'] == {(True, False)}, guidance
                await coaching_tool('hermes_rollback', expected_revision=first['revision'])
                assert await coaching_tool('hermes_inspect') == before
                assert [call['name'] for call in mcp_calls] == expected + [
                    'vm_create', 'hermes_rollback', 'hermes_rollback', 'hermes_inspect']
                guidance['chat'].clear()
                await editor.click()
                await page.keyboard.insert_text('After final rollback, continue this chat.')
                await page.keyboard.press('Enter')
                await expect(native.get_by_text('Same session verified.', exact=True).first).to_be_visible(timeout=45000)
                assert guidance['chat'] == {(False, False)}, guidance
                assert await native.evaluate('performance.timeOrigin') == loaded_at
                # Native calls and title generation request "none", which Sol rejects.
                assert set(efforts['chat']) == {'medium'}, efforts
                assert set(efforts['voice']) == {'low'}, efforts
                assert 'none' not in efforts['auxiliary'], efforts
                embedded_url = urlsplit(native.url)
                assert embedded_url.fragment.partition('?')[0] == session
                async with context.expect_page() as popup:
                    await page.locator('#hermes-webapp').click()
                separate = await popup.value
                await expect(separate.locator('[aria-label="Message Hermes"][contenteditable=true]')).to_be_visible(timeout=45000)
                assert urlsplit(separate.url).netloc == embedded_url.netloc and 'ticket=' not in separate.url
                assert await separate.evaluate('window.opener === null')
                await expect(separate.get_by_text('Windows Console fixture reply.', exact=True).first).to_be_visible(timeout=15000)
                await expect(separate.get_by_text('Android context verified.', exact=True).first).to_be_visible(timeout=15000)
                assert urlsplit(separate.url).fragment.partition('?')[0] == session
                print('Silent preload, embedded chat, live MCP training and rollback, VM review, GPT Live and history OK')
                await browser.close()


if __name__ == '__main__':
    logging.disable(logging.INFO)
    asyncio.run(main())
