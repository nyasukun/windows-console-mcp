"""Exercise a real Chrome WebRTC call and isolated Hermes with local API fixtures."""
import asyncio
from contextlib import asynccontextmanager
from ipaddress import IPv4Interface
import json
from pathlib import Path
import socket
import ssl
import sys
import tempfile
from urllib.parse import urlsplit
from unittest.mock import patch

import httpx
from aiohttp.test_utils import TestServer
from playwright.async_api import async_playwright, expect
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
import hermes_bridge
import service
import sse
import sse_connection
from server import admin_site, create_app
from control_config import legacy_lock
from vm_manager import VMManager, template_fingerprint
from console.tests.hermes_e2e import model_reply
from console.tests.test_published_mcp import make_certificate

PEER = """
async sdp => {
  const peer = new RTCPeerConnection();
  window.mockLivePeer = peer;
  const context = new AudioContext();
  await context.resume();
  const destination = context.createMediaStreamDestination();
  const oscillator = context.createOscillator();
  const gain = context.createGain();
  gain.gain.value = 0;
  oscillator.connect(gain);
  gain.connect(destination);
  oscillator.start();
  peer.ondatachannel = ({channel}) => {
    const send = event => channel.send(JSON.stringify(event));
    window.sendLive = send;
    channel.onopen = () => {
      send({type:'session.started'});
      send({type:'session.input_transcript.delta', delta:'おはよう', start_ms:1, end_ms:100});
      send({type:'session.delegation.created', delegation:{id:'task_42',target:'client'},offset_ms:6100});
      setTimeout(() => send({type:'session.input_transcript.delta', delta:'日本語で挨拶して',
                             start_ms:5100, end_ms:6050}), 650);
    };
    channel.onmessage = ({data}) => {
      const event = JSON.parse(data);
      if (event.type === 'session.close') {
        window.mockLiveClosed = true;
        send({type:'session.closed'});
      } else if (event.type === 'session.commentary.append') {
        window.mockLiveResult = event;
        send({type:'session.output_transcript.delta',delta:event.content,start_ms:120,end_ms:150});
      }
    };
  };
  await peer.setRemoteDescription({type: 'offer',sdp});
  peer.addTrack(destination.stream.getAudioTracks()[0], destination.stream);
  await peer.setLocalDescription(await peer.createAnswer());
  await new Promise(resolve => {
    if (peer.iceGatheringState === 'complete') return resolve();
    const listener = () => {
      if (peer.iceGatheringState !== 'complete') return;
      peer.removeEventListener('icegatheringstatechange', listener);
      resolve();
    };
    peer.addEventListener('icegatheringstatechange', listener);
  });
  return peer.localDescription.sdp;
}
"""


@asynccontextmanager
async def published_fixture(state, token, calls):
    cert_file, key_file = make_certificate(state)
    token_file = state / 'mcp-token'
    token_file.write_bytes(token + b'\n')
    token_file.chmod(0o600)
    address = IPv4Interface('127.0.0.1/8')
    with socket.socket() as listener:
        listener.bind((str(address.ip), 0))
        port = listener.getsockname()[1]
        app = sse.application(address, port, token)

        async def tracked_app(scope, receive, send):
            body = bytearray()

            async def tracked_receive():
                message = await receive()
                if scope.get('path') == '/messages/' and message['type'] == 'http.request':
                    body.extend(message.get('body', b''))
                    if not message.get('more_body'):
                        request = json.loads(body)
                        if request.get('method') == 'tools/call':
                            calls.append(request['params'])
                return message

            await app(scope, tracked_receive, send)

        server = uvicorn.Server(uvicorn.Config(tracked_app, log_level='warning', access_log=False, lifespan='off',
                                               ssl_certfile=cert_file, ssl_keyfile=key_file, proxy_headers=False))
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup(sockets=[listener])
        url = f'https://{address.ip}:{port}/sse'
        try:
            with sse_connection.publish_sse_connection(url, token_file, token, cert_file=cert_file):
                yield
        finally:
            await server.shutdown()


def tool_reply(payload, name, arguments):
    return model_reply(payload, {'tool_calls': [{'index': 0, 'id': 'fixture_' + name, 'type': 'function',
                      'function': {'name': name, 'arguments': json.dumps(arguments)}}]})


async def main():
    with tempfile.TemporaryDirectory(prefix='hermes-live-browser-') as tmp:
        state = Path(tmp)
        for filename, settings in {
            'provider.json': dict(name='openrouter', key='test-inference-key', model='fixture/model'),
            'gpt-live.json': dict(key='test-live-key', model='gpt-live-1.1'),
        }.items():
            path = state / filename
            path.write_text(json.dumps(settings))
            path.chmod(0o600)

        manager = VMManager(state=state / 'managed', media=state, legacy_state=state / 'legacy')
        (state / 'fixture.iso').touch()
        template = manager.save_template('Windows 11', 'fixture.iso', 4, 8192, 64)
        sse_token = b'temporary-local-mcp-token-for-hermes-browser-fixture'
        mcp, _ = service.create_mcp()
        expected_tools = {tool.name for tool in await mcp.list_tools()} | {'list_resources', 'read_resource'}
        outbound, mcp_calls, browser_creates = [], [], []

        async def upstream(request):
            payload = json.loads(request.content)
            outbound.append((request.url.host, request.url.path, payload))
            if request.url.path == '/v1/live/sessions':
                assert request.url.host == 'api.openai.com', request.url
                assert request.headers['Authorization'] == 'Bearer test-live-key'
                assert payload['session']['model'] == 'gpt-live-1.1'
                assert payload['session']['delegation']['type'] == 'client'
                assert 'test-inference-key' not in request.content.decode()
                answer = await page.evaluate(PEER, payload['transport']['sdp'])
                return httpx.Response(201, json={'session': {'id': 'live_test'}, 'transport': {'type':'webrtc','sdp':answer}})
            assert request.url.host == 'openrouter.ai', request.url
            assert request.url.path == '/api/v1/chat/completions', request.url
            assert request.headers['Authorization'] == 'Bearer test-inference-key'
            assert payload['model'] == 'fixture/model'
            messages = '\n'.join(str(message.get('content') or '') for message in payload['messages'])
            assert '"windows-console" skill preloaded' in messages
            assert 'Wait for UI confirmation' in messages
            assert sse_token.decode() not in messages
            if '日本語で挨拶して' not in messages:
                return model_reply(payload, {'content': 'stale transcript'})
            names = [t['function']['name'] for t in payload.get('tools', [])]
            assert {n.split('__')[-1] for n in names} == expected_tools, names
            if 'パスワードは無し' in messages:
                assert 'Windows Console' in messages and 'L U N A' in messages and 'Luna PC' in messages
                assert 'こんにちは、Hermesです。' in messages
                results = [m['content'] for m in payload['messages'] if m['role'] == 'tool']
                if not results:
                    inventory = next(n for n in names if n.endswith('__vm_inventory'))
                    return tool_reply(payload, inventory, {})
                assert template['id'] in results[0] and template['name'] in results[0], results
                if len(results) == 1:
                    create = next(n for n in names if n.endswith('__vm_create'))
                    return tool_reply(payload, create, {'name': 'Luna PC', 'template_id': template['id'],
                                                        'username': 'LUNA'})
                assert 'awaiting_user_review' in results[1], results
                assert not manager.read()['vms']
                return model_reply(payload, {'content': '作成内容を確認してください。'})
            return model_reply(payload, {'content':'こんにちは、Hermesです。'})

        client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)

        def client_factory(**kwargs):
            if isinstance(kwargs.get('verify'), ssl.SSLContext):
                assert kwargs['headers']['Authorization'] == 'Bearer ' + sse_token.decode()
                return client(**kwargs)
            return client(transport=transport, **kwargs)

        with (legacy_lock(state), patch.object(hermes_bridge, 'STATE', state),
              patch.object(service, 'manager', manager), patch.object(manager, 'statuses', return_value={}),
              patch.object(sse_connection, 'SERVICE_STATE', state / 'publication'),
              patch.object(httpx, 'AsyncClient', side_effect=client_factory)):
            app = create_app(manager)
            app.cleanup_ctx.remove(admin_site)
            async with (published_fixture(state, sse_token, mcp_calls), TestServer(app) as server,
                        async_playwright() as playwright):
                browser = await playwright.chromium.launch(channel='chrome', args=[
                    '--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'])
                page = await browser.new_page()
                page.on('pageerror', lambda error: print('PAGE ERROR:', error))

                def track_browser_create(request):
                    if request.method == 'POST' and urlsplit(request.url).path == '/api/vms':
                        browser_creates.append(request.url)

                page.on('request', track_browser_create)
                await page.goto(str(server.make_url('/vms/')))
                await page.get_by_role('button', name='Hermes と通話').click()
                await page.get_by_role('button', name='通話を開始').click()
                await page.wait_for_function('window.mockLiveResult !== undefined', timeout=100000)
                await expect(page.get_by_role('log')).to_contain_text('こんにちは、Hermesです。')
                await page.wait_for_function("mockLiveResult.delegation_id === 'task_42'")
                await page.wait_for_function("document.querySelector('#hermes-audio').srcObject?.getAudioTracks().length === 1")
                await page.evaluate('''() => {
                  sendLive({type:'session.input_transcript.delta', delta:'新しくWindowsマシンを作ってほしいです。VM名は Luna PC。', start_ms:7000, end_ms:8000});
                  sendLive({type:'session.delegation.created', delegation:{id:'vm',target:'client'},offset_ms:8350});
                  sendLive({type:'session.output_transcript.delta', delta:'確認しますね。', start_ms:8350,end_ms:8700});
                  setTimeout(() => sendLive({type:'session.input_transcript.delta', delta:'ユーザー名はルナ、L U N A、で、パスワードは無し', start_ms:8001, end_ms:9800}), 1050);
                }''')
                await expect(page.locator('#hermes-vm-draft')).to_be_visible(timeout=100000)
                await expect(page.locator('#hermes-vm-name')).to_have_value('Luna PC')
                await expect(page.locator('#hermes-vm-username')).to_have_value('LUNA')
                await expect(page.locator('#hermes-vm-template')).to_have_value(template['id'])
                assert [call['name'] for call in mcp_calls] == ['vm_inventory', 'vm_inventory'], mcp_calls
                assert not manager.read()['vms']
                await page.locator('#hermes-vm-name').fill('Voice test')
                await page.locator('#hermes-vm-create').click()
                await page.wait_for_function("mockLiveResult.delegation_id === null && mockLiveResult.content.includes('Voice test')")
                vm, = manager.read()['vms'].values()
                assert vm['username'] == 'LUNA' and vm['name'] == 'Voice test' and not vm.get('internet_enabled')
                assert not manager.vm_dir(vm['id']).exists()
                assert not browser_creates, browser_creates
                assert [call['name'] for call in mcp_calls] == ['vm_inventory', 'vm_inventory', 'vm_create'], mcp_calls
                assert {'name': 'Voice test', 'username': 'LUNA', 'template_id': template['id'],
                        'template_revision': template_fingerprint(template)}.items() <= mcp_calls[-1]['arguments'].items()
                await expect(page.locator('#hermes-vm-draft')).to_be_hidden()
                await page.get_by_role('button', name='通話を終了').click()
                await page.wait_for_function("window.mockLiveClosed === true")
                await page.wait_for_function("document.querySelector('#hermes-audio').srcObject === null")
                assert [(host, path) for host, path, _ in outbound] == [
                    ('api.openai.com','/v1/live/sessions'), *[('openrouter.ai','/api/v1/chat/completions')] * 4
                ], outbound
                await page.get_by_role('button', name='通話を開始').click()
                await expect(page.get_by_role('log')).to_be_empty()
                await page.get_by_role('button', name='通話を終了').click()
                await browser.close()
                print('Chrome WebRTC, Hermes v1.0.3, and confirmed VM creation over authenticated HTTPS MCP OK')

if __name__ == '__main__':
    asyncio.run(main())
