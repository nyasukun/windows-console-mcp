"""Real Docker/Chrome/SSH/DNS browser workflow."""
import asyncio
import base64
import io
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote
from xml.etree import ElementTree

import pycdlib
import uvicorn
import websockets
from aiohttp import web
from aiohttp.test_utils import TestServer
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from PIL import Image
from playwright.async_api import Error as PlaywrightError, async_playwright, expect
from pydantic import AnyUrl

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
import endpoint_access
import server
from qmp import Monitor
from vm_manager import VMManager


TONE = struct.pack('<960h', *(int(10000 * math.sin(2 * math.pi * i / 48)) for i in range(960)))


@unittest.skipUnless(os.environ.get('WINDOWS_CONTAINERS_E2E') == '1',
                     'set WINDOWS_CONTAINERS_E2E=1 after building all three images')
class ContainerE2E(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='wce-')))
        media = root
        if self._testMethodName == 'test_chrome_reaches_windows_http_across_segments':
            media = Path(os.environ['WINDOWS_E2E_ISO']).resolve(strict=True).parent
        self.manager = VMManager(state=root / 'state', media=media, legacy_state=root / 'legacy')
        self.addAsyncCleanup(asyncio.to_thread, self.cleanup_containers)
        app = server.create_app(self.manager)
        app.cleanup_ctx.remove(server.admin_site)
        site = await self.enterAsyncContext(TestServer(app))
        self.base = str(site.make_url('/')).rstrip('/')
        self.app = app
        self.service_state = root / 'service'
        self.service_state.mkdir()
        chrome = await self.enterAsyncContext(async_playwright())
        browser = await chrome.chromium.launch(executable_path=os.getenv('WINDOWS_E2E_CHROME')
                                                or shutil.which('google-chrome'))
        self.addAsyncCleanup(browser.close)
        self.page = await browser.new_page(viewport={'width': 1440, 'height': 1200})
        self.page.set_default_timeout(12000)
        self.page.on('dialog', lambda dialog: dialog.accept())
        params = StdioServerParameters(command=sys.executable, args=[str(CONSOLE / 'mcp/service.py')],
                                       env=dict(os.environ, WINDOWS_MANAGER_STATE=str(self.manager.state),
                                                WINDOWS_MANAGER_ISO_DIR=str(media),
                                                WINDOWS_CONSOLE_SERVICE_STATE=str(self.service_state)))
        # Keep MCP's anyio contexts in one task across setup, calls and cleanup.
        ready = asyncio.get_running_loop().create_future()
        finish = asyncio.Event()

        async def mcp_session():
            async with stdio_client(params) as streams, ClientSession(*streams) as client:
                await client.initialize()
                ready.set_result(client)
                await finish.wait()

        task = asyncio.create_task(mcp_session())

        async def close_mcp():
            finish.set()
            await task

        self.addAsyncCleanup(close_mcp)
        self.mcp = await asyncio.wait_for(ready, 10)

    def cleanup_containers(self):
        inventory = self.manager.read()
        for item in inventory['endpoints'].values():
            self.manager.stop_endpoint(item['id'])
        for vm in inventory['vms'].values():
            self.manager.delete_vm(vm['id'], force=True)
        for topology in inventory['topologies'].values():
            self.manager.set_topology_dns(topology['id'], None)
        for item in inventory['endpoints'].values():
            self.manager.delete_endpoint(item['id'])
        for topology in inventory['topologies'].values():
            self.manager.delete_topology(topology['id'])

    async def tool(self, tool_name, **args):
        answer = await self.mcp.call_tool(tool_name, args)
        self.assertFalse(answer.isError, answer.content)
        if answer.content and answer.content[0].type == 'image':
            return base64.b64decode(answer.content[0].data)
        if answer.structuredContent is not None:
            return answer.structuredContent.get('result', answer.structuredContent)
        return json.loads(answer.content[0].text) if answer.content else []

    async def connect_ui(self, name, kind, topology=None, segment=None, internet=False):
        page = self.page
        await page.goto(self.base + '/vms/')
        await page.get_by_role('button', name='コンテナを作成').click()
        dialog = page.get_by_role('dialog', name='コンテナを作成')
        await dialog.get_by_label('コンテナ名').fill(name)
        await dialog.get_by_label('種類').select_option(kind)
        if topology:
            await dialog.get_by_label('トポロジ', exact=True).select_option(topology)
            await dialog.get_by_label('セグメント', exact=True).select_option(segment)
        elif internet:
            await dialog.get_by_label('インターネット接続を有効にする（個別NAT）').check()
        await dialog.get_by_role('button', name='作成', exact=True).click()
        await expect(dialog).not_to_be_visible()
        return next(item for item in (await self.tool('vm_inventory'))['endpoints'] if item['name'] == name)

    def card(self, name):
        return self.page.locator('#endpoints .card').filter(has_text=name)

    async def verify_endpoint_walkthrough(self, kind):
        runner = web.AppRunner(server.private_app(self.app), shutdown_timeout=1)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, str(self.service_state / 'console-admin.sock')).start()
        item = await self.tool('container_create', name='Walkthrough fixture', kind=kind)
        endpoint_id = item['id']
        await self.tool('container_start', endpoint_id=endpoint_id)
        target = {'endpoint_id': endpoint_id}
        if kind == 'browser':
            first = (await self.tool('browser_tabs', endpoint_id=endpoint_id))[0]
            target['tab_id'] = first['id']
            second = await self.tool('browser_new_tab', endpoint_id=endpoint_id)
            for name, tab in (('First demo tab', first), ('Second demo tab', second)):
                await self.tool('browser_devtools', endpoint_id=endpoint_id, tab_id=tab['id'],
                                method='Runtime.evaluate', params={'expression': f'document.title = {json.dumps(name)}'})
        page = self.page
        await page.goto(self.base + f'/endpoints/{endpoint_id}/console/')
        if kind == 'browser':
            await page.get_by_role('tab', name='First demo tab').click()
        await expect(page.locator('#page-frame, #android-frame')).to_be_visible(timeout=45000)
        title = 'デモの説明'
        await self.tool('console_demo_show', **target, x=2000, y=2000, text=title,
                        pointer_x=10000, pointer_y=12000, duration_seconds=20)
        caption = page.get_by_text(title, exact=True)
        await expect(caption).to_be_visible()
        cursor = page.locator('#demo-pointer')
        initial = await cursor.evaluate('(element) => element.style.left')
        if kind == 'browser':
            await self.tool('browser_input', **target, event={'type': 'mouseMoved', 'x': 20, 'y': 25})
        else:
            await self.tool('android_input', **target, event={'x': 20, 'y': 25})
        await page.wait_for_function('(initial) => document.querySelector("#demo-pointer").style.left !== initial', arg=initial)

        opened = await self.tool('console_stream_open', **target, views='both', max_width=480)
        async def read_frame(name):
            answer = await self.mcp.read_resource(AnyUrl(opened['views'][name]['frame_uri']))
            return base64.b64decode(answer.contents[0].blob)
        try:
            bare, demo = await read_frame('bare'), await read_frame('demo')
            self.assertTrue(bare.startswith(b'\xff\xd8') and demo.startswith(b'\xff\xd8'))
            self.assertNotEqual(bare, demo)
            if kind == 'browser':
                await page.get_by_role('tab', name='Second demo tab').click()
                await expect(caption).to_be_hidden()
                await page.get_by_role('tab', name='First demo tab').click()
                await expect(caption).to_be_visible()
            await self.tool('console_demo_clear', **target)
            await expect(caption).to_be_hidden()
        finally:
            await self.tool('console_stream_close', stream_id=opened['stream_id'])

    async def test_chrome_walkthrough_and_demo_stream(self):
        await self.verify_endpoint_walkthrough('browser')

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_walkthrough_and_demo_stream(self):
        await self.verify_endpoint_walkthrough('android')

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_apk_install_from_web_and_mcp(self):
        item = await self.tool('container_create', name='APK fixture', kind='android')
        endpoint_id = item['id']
        await self.tool('container_start', endpoint_id=endpoint_id)
        adb = ('docker', 'exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
               self.manager.endpoint_name(endpoint_id), 'adb')

        async def android(*args, timeout=25):
            return await asyncio.to_thread(subprocess.check_output, (*adb, *args), timeout=timeout)

        await android('wait-for-device', timeout=50)
        async with asyncio.timeout(45):
            while (await android('shell', 'getprop', 'sys.boot_completed')).strip() != b'1':
                await asyncio.sleep(.5)
        package = 'test.windowsconsole.apkinstall'
        build = r"""
            work=$(mktemp -d)
            cat > "$work/AndroidManifest.xml" <<'MANIFEST'
            <manifest xmlns:android="http://schemas.android.com/apk/res/android" package="test.windowsconsole.apkinstall">
              <uses-sdk android:minSdkVersion="24" android:targetSdkVersion="34" />
              <application android:hasCode="false" android:label="Console APK fixture" />
            </manifest>
            MANIFEST
            tools=/opt/android/build-tools/36.0.0
            "$tools/aapt" package -f -M "$work/AndroidManifest.xml" -I /opt/android/platforms/android-34/android.jar \
                -F "$work/unsigned.apk"
            keytool -genkeypair -keystore "$work/test.p12" -storepass test-only -keypass test-only \
                -keyalg RSA -alias fixture -dname "CN=APK test fixture" >/dev/null 2>&1
            "$tools/apksigner" sign --ks "$work/test.p12" --ks-pass pass:test-only \
                --out "$work/fixture.apk" "$work/unsigned.apk"
            cat "$work/fixture.apk"
        """
        # Keep the heredoc delimiter at column zero after removing Python indentation.
        from textwrap import dedent
        apk = await asyncio.to_thread(subprocess.check_output, (*adb[:-1], 'sh', '-ec', dedent(build)), timeout=40)
        page = self.page
        await page.goto(self.base + '/vms/')
        await self.card(item['name']).get_by_role('button', name='APKをインストール').click()
        dialog = page.get_by_role('dialog', name='APKをインストール')
        await dialog.get_by_label('APKファイル').set_input_files(
            {'name': 'fixture.apk', 'mimeType': 'application/vnd.android.package-archive', 'buffer': apk})
        await expect(dialog.get_by_label('既存アプリを更新する')).not_to_be_checked()
        await dialog.get_by_role('button', name='インストール', exact=True).click()
        await expect(dialog.get_by_role('status')).to_have_text('インストールしました', timeout=25000)
        await dialog.get_by_role('button', name='閉じる').click()
        await page.goto(self.base + f'/endpoints/{endpoint_id}/console/')
        await page.get_by_role('button', name='APKをインストール').click()
        await expect(dialog).to_be_visible()
        await dialog.get_by_role('button', name='閉じる').click()

        target = {'endpoint_id': endpoint_id}
        prepared = await self.tool('android_apk_begin', **target, filename='fixture.apk', size=len(apk))
        transfer_id = prepared['transfer_id']
        for offset in range(0, len(apk), prepared['max_chunk']):
            block = apk[offset:offset + prepared['max_chunk']]
            await self.tool('file_write_chunk', **target, transfer_id=transfer_id, offset=offset,
                            data_base64=base64.b64encode(block).decode())
        result = await self.mcp.call_tool('android_install_apk', dict(target, transfer_id=transfer_id))
        self.assertTrue(result.isError, result.content)
        self.assertIn('ALREADY_EXISTS', result.content[0].text)
        result = await self.tool('android_install_apk', **target, transfer_id=transfer_id, replace=True)
        self.assertTrue(result['installed'])
        await self.tool('file_discard', **target, transfer_id=transfer_id)
        self.assertTrue((await android('shell', 'pm', 'path', package)).startswith(b'package:'))

    async def test_shared_console_actions_and_context_for_all_devices(self):
        (self.manager.media / 'fixture.iso').touch()
        template = await self.tool('vm_template_save', name='Fixture', image_id='fixture.iso',
                                   vcpus=2, ram_mib=4096, disk_gib=40)
        vm = await self.tool('vm_create', name='Windows fixture', template_id=template['id'])
        devices = [('vms', vm)]
        for kind in ('browser', 'android', 'linux'):
            devices.append(('endpoints', await self.tool('container_create', name=kind + ' fixture', kind=kind)))
        for resource, item in devices:
            ident = item['id']
            await self.page.goto(self.base + f'/{resource}/{ident}/console/')
            await expect(self.page.locator('[data-session-name]')).to_have_text(item['name'])
            toolbar = self.page.get_by_role('group', name='共通のコンソール操作')
            for label in ('全画面', '再接続', 'ログ', 'AIエージェントで操作'):
                await expect(toolbar.get_by_role('button', name=label, exact=True)).to_be_visible()
            await toolbar.get_by_role('button', name='AIエージェントで操作').click()
            await expect(self.page.locator('#agent-target')).to_contain_text(ident)
            await self.page.locator('#agent-guide').get_by_role('button', name='閉じる', exact=True).click()
            await toolbar.get_by_role('button', name='ログ', exact=True).click()
            await expect(self.page.get_by_role('dialog', name='ログ', exact=True)).to_be_visible()
            await self.page.get_by_role('dialog', name='ログ', exact=True).get_by_role('button', name='閉じる').click()
            await toolbar.get_by_role('link', name='VM・コンテナ管理').click()
            card = self.page.locator(f'#device-{resource}-{ident}')
            await expect(card).to_be_focused()
        names = {tool.name for tool in (await self.mcp.list_tools()).tools}
        self.assertTrue({'vm_logs', 'container_logs'} <= names)

    async def test_terminal_tmux_tabs_share_mcp_sessions(self):
        item = await self.tool('container_create', name='tmux fixture', kind='linux')
        endpoint_id = item['id']
        await self.tool('container_start', endpoint_id=endpoint_id)
        page = self.page
        await page.goto(self.base + f'/endpoints/{endpoint_id}/console/')
        default = page.get_by_role('tab', name='default', exact=True)
        await expect(default).to_have_attribute('aria-selected', 'true')
        await expect(page.locator('#status')).to_have_text('SSH 接続済み')
        await page.keyboard.type("export TMUX_TAB_TEST=retained")
        await page.keyboard.press('Enter')
        await page.get_by_role('button', name='新しいセッション').click()
        second = page.get_by_role('tab', name='session-1')
        await expect(second).to_have_attribute('aria-selected', 'true')
        await expect(page.locator('#status')).to_have_text('SSH 接続済み')
        await page.keyboard.press('Control+b')
        await page.keyboard.press('c')
        for _ in range(15):
            windows = await self.tool('linux_exec', endpoint_id=endpoint_id,
                                      command="tmux list-windows -t '=session-1' -F '#{window_index}'")
            if len(windows['stdout'].splitlines()) == 2:
                break
            await asyncio.sleep(.15)
        self.assertEqual(windows['stdout'].splitlines(), ['0', '1'])
        await default.click()
        await expect(default).to_have_attribute('aria-selected', 'true')
        await second.click()
        await expect(second).to_have_attribute('aria-selected', 'true')
        sessions = await self.tool('linux_tmux_sessions', endpoint_id=endpoint_id)
        self.assertEqual(sessions['sessions'], ['default', 'session-1'])
        self.assertTrue(sessions['available'])
        await self.tool('linux_tmux_create', endpoint_id=endpoint_id, session='agent')
        await page.reload()
        await expect(page.get_by_role('tab', name='agent')).to_be_visible()
        await expect(default).to_have_attribute('aria-selected', 'true')
        await expect(page.locator('#status')).to_have_text('SSH 接続済み')
        await self.tool('linux_tmux_send', endpoint_id=endpoint_id, session='default',
                        text='printf "state-%s\\n" "$TMUX_TAB_TEST"', enter=True)
        for _ in range(20):
            screen = await self.tool('linux_tmux_capture', endpoint_id=endpoint_id, session='default')
            if 'state-retained' in screen['text']:
                break
            await asyncio.sleep(.15)
        self.assertIn('state-retained', screen['text'])

    @unittest.skipUnless(os.getenv('WINDOWS_CHROME_GPU_E2E') == '1', 'requires an NVIDIA GPU and drivers')
    async def test_chrome_nvidia_webgl_and_console(self):
        item = await self.tool('container_create', name='NVIDIA Chrome fixture', kind='browser', gpu_enabled=True)
        endpoint_id = item['id']
        await self.page.goto(self.base + '/vms/')
        card = self.card(item['name'])
        await expect(card.get_by_text('NVIDIA GPUを使用')).to_be_visible()
        await card.get_by_role('button', name='起動して開く').click()
        try:
            await self.page.wait_for_url(self.base + f'/endpoints/{endpoint_id}/console/', timeout=30000)
        except PlaywrightError:
            self.fail(await self.tool('container_logs', endpoint_id=endpoint_id, lines=60))
        tab = (await self.tool('browser_tabs', endpoint_id=endpoint_id))[0]
        data = await self.tool('browser_devtools', endpoint_id=endpoint_id, tab_id=tab['id'],
                               method='Runtime.evaluate', params={'expression': """(() => {
            const gl = document.createElement('canvas').getContext('webgl2');
            const ext = gl?.getExtension('WEBGL_debug_renderer_info');
            return ext && gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
        })()"""})
        self.assertIn('NVIDIA', data['result']['value'])
        self.assertNotIn('SwiftShader', data['result']['value'])
        await expect(self.page.locator('#page-frame')).to_be_visible()

    async def test_startup_logs_follow_until_ssh_is_ready(self):
        item = await self.connect_ui('Slow SSH fixture', 'linux')
        project = await self.tool('container_prepare_project', endpoint_id=item['id'])
        Path(project['compose']).write_text("""
services:
  endpoint:
    image: windows-console-linux:local
    command:
      - sh
      - -ec
      - |
        echo 'Preparing test SSH'
        sleep 2
        echo 'Opening test SSH'
        sleep 2
        exec python3 /opt/console/relay.py 22 /usr/sbin/sshd -D -e -f /endpoint/ssh/sshd_config
""")
        await self.tool('container_apply_project', endpoint_id=item['id'])
        direct = await self.page.context.browser.new_page()
        self.addAsyncCleanup(direct.close)
        await direct.goto(self.base + f'/endpoints/{item["id"]}/console/')
        await self.card(item['name']).get_by_role('button', name='起動して開く').click()
        dialog = self.page.get_by_role('dialog', name='起動ログ')
        await expect(dialog.get_by_text('Preparing test SSH', exact=False)).to_be_visible()
        await expect(direct.locator('#startup-log')).to_contain_text('Preparing test SSH')
        await expect(dialog.get_by_text('Opening test SSH', exact=False)).to_be_visible()
        await self.page.wait_for_url(self.base + f'/endpoints/{item["id"]}/console/')
        await expect(self.page.locator('#status')).to_have_text('SSH 接続済み')
        self.assertIn('Opening test SSH', await self.tool('container_logs', endpoint_id=item['id']))
        await expect(direct.locator('#status')).to_have_text('SSH 接続済み')
        await expect(direct.locator('#startup-log')).to_be_hidden()
        await direct.close()

    async def test_failed_start_keeps_container_logs_visible(self):
        item = await self.connect_ui('Failed SSH fixture', 'linux')
        project = await self.tool('container_prepare_project', endpoint_id=item['id'])
        Path(project['compose']).write_text("""
services:
  endpoint:
    image: windows-console-linux:local
    command: [sh, -c, 'echo "SSH fixture failed to start"; exit 3']
""")
        await self.tool('container_apply_project', endpoint_id=item['id'])
        await self.card(item['name']).get_by_role('button', name='起動', exact=True).click()
        dialog = self.page.get_by_role('dialog', name='起動ログ')
        await expect(dialog.get_by_role('button', name='閉じる')).to_be_enabled()
        await expect(dialog.locator('pre')).to_contain_text('SSH fixture failed to start')

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_individual_nat_resolves_domains(self):
        item = await self.tool('container_create', name='Android NAT fixture', kind='android', internet_enabled=True)
        await self.verify_android_dns(item, '127.0.0.11', 'example.com')

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_topology_resolves_custom_domains(self):
        segment = '10.97.10.0/28'
        topology = await self.tool('vm_topology_save', name='Android DNS fixture', segments=[segment])
        topology_id = topology['id']
        host = 'android-peer.endpoint.test'
        await self.tool('vm_topology_dns_save', topology_id=topology_id,
                        records=[{'name': host, 'address': '10.97.10.2'}])
        item = await self.tool('container_create', name='Android topology fixture', kind='android',
                               topology_id=topology_id, segment=segment)
        await self.verify_android_dns(item, '10.97.10.1', host, expected='10.97.10.2')

    async def verify_android_dns(self, item, resolver, host, expected=None):
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        name = self.manager.endpoint_name(ident)
        config = await asyncio.to_thread(self.manager.docker, 'exec', name, 'cat', '/etc/resolv.conf')
        self.assertIn('nameserver ' + resolver, config.splitlines())
        self.assertIn('Generated by Docker Engine', config)
        processes = await asyncio.to_thread(self.manager.docker, 'exec', name, 'ps', '-eo', 'args')
        launcher = next(line for line in processes.splitlines() if line.startswith('/opt/android/emulator/qemu/'))
        self.assertNotIn('-dns-server', launcher)
        adb = ('exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr', name, 'adb')
        await asyncio.to_thread(self.manager.docker, *adb, 'wait-for-device', timeout=45)
        async with asyncio.timeout(45):
            while True:
                output = await asyncio.to_thread(self.manager.docker, *adb, 'shell',
                    f'ping -c1 -W2 {host} 2>&1; true', timeout=12)
                if output.startswith(f'PING {host} ('):
                    if expected:
                        self.assertIn(f'({expected})', output.splitlines()[0])
                    return
                await asyncio.sleep(2)

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_japanese_ime_commits_in_guest(self):
        item = await self.tool('container_create', name='Android IME fixture', kind='android')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        adb = ('exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
               self.manager.endpoint_name(ident), 'adb')

        async def android(*args, timeout=25):
            return await asyncio.to_thread(self.manager.docker, *adb, *args, timeout=timeout)

        async def elements():
            xml = await android('shell', 'uiautomator dump /data/local/tmp/ime.xml >/dev/null; cat /data/local/tmp/ime.xml')
            return list(ElementTree.fromstring(xml).iter('node'))

        await android('wait-for-device', timeout=50)
        async with asyncio.timeout(45):
            while await android('shell', 'getprop', 'sys.boot_completed') != '1':
                await asyncio.sleep(.5)
        await android('shell', 'input', 'keyevent', '82')
        await android('shell', 'am', 'start', '-W', '-a', 'android.settings.WIFI_SETTINGS')
        nodes = await elements()
        add_network = next((node for node in nodes if node.get('text') == 'Add network'), None)
        self.assertIsNotNone(add_network, [node.get('text') for node in nodes if node.get('text')])
        x1, y1, x2, y2 = map(int, re.findall(r'\d+', add_network.get('bounds')))
        await android('shell', 'input', 'tap', str((x1 + x2) // 2), str((y1 + y2) // 2))
        focused = next((node for node in await elements() if node.get('class') == 'android.widget.EditText'), None)
        self.assertIsNotNone(focused)
        x1, y1, x2, y2 = map(int, re.findall(r'\d+', focused.get('bounds')))
        page = self.page
        dimensions = None

        def receive(payload):
            nonlocal dimensions
            if isinstance(payload, str) and 'width' in (message := json.loads(payload)):
                dimensions = message

        page.on('websocket', lambda ws: ws.on('framereceived', receive)
                if ws.url.endswith('/android/display') else None)
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        canvas = page.locator('#android-frame')
        await expect(canvas).to_be_visible()
        bounds = await canvas.bounding_box()
        await canvas.click(position={
            'x': (x1 + x2) / 2 * bounds['width'] / dimensions['width'],
            'y': (y1 + y2) / 2 * bounds['height'] / dimensions['height'],
        })
        input_box = page.locator('#android-input')
        await expect(input_box).to_be_focused()
        english = 'Hello 123!'
        await page.keyboard.type(english)
        cdp = await page.context.new_cdp_session(page)
        text = '今日の日本語'
        await cdp.send('Input.imeSetComposition', {'text': 'きょうのにほんご', 'selectionStart': 8, 'selectionEnd': 8})
        await expect(input_box).to_have_class(re.compile(r'\bpreedit\b'))
        await cdp.send('Input.insertText', {'text': text})
        for _ in range(5):
            nodes = await elements()
            values = [node.get('text') for node in nodes if node.get('class') == 'android.widget.EditText']
            if english + text in values:
                break
            await asyncio.sleep(.25)
        else:
            self.fail(f'Android did not receive the English and Japanese text: {values}')

    async def test_android_wake_before_first_frame_and_swipe_between_frames(self):
        item = self.manager.create_endpoint('Android input fixture', 'android')
        page = self.page
        actions = asyncio.Queue()
        connected = asyncio.get_running_loop().create_future()

        def display(ws):
            def record(data):
                event = json.loads(data)
                if 'op' not in event:
                    actions.put_nowait(event)
            ws.on_message(record)
            connected.set_result(ws)

        await page.route_web_socket('**/android/display', display)
        await page.goto(self.base + f'/endpoints/{item["id"]}/console/')
        ws = await asyncio.wait_for(connected, 5)
        await expect(page.locator('#android-frame')).to_be_hidden()
        await page.locator('#android-wake').click()
        self.assertEqual(await asyncio.wait_for(actions.get(), 2), {'key': 'WakeUp'})

        frame = io.BytesIO()
        Image.new('RGB', (150, 300)).save(frame, 'PNG')
        ws.send(json.dumps(dict(width=150, height=300, rotation=0)))
        ws.send(frame.getvalue())
        canvas = page.locator('#android-frame')
        await expect(canvas).to_be_visible()
        box = await canvas.bounding_box()
        await page.mouse.move(box['x'] + 75, box['y'] + 258)
        await page.mouse.down()
        # Hold the animation callback until the gesture has ended.
        await page.evaluate('''() => {
            const callbacks = [];
            const original = window.requestAnimationFrame;
            window.requestAnimationFrame = cb => callbacks.push(cb);
            window.flushFrames = () => {
                window.requestAnimationFrame = original;
                callbacks.forEach(cb => cb(performance.now()));
            };
        }''')
        await page.mouse.move(box['x'] + 75, box['y'] + 62)
        await page.mouse.up()
        await page.evaluate('flushFrames()')
        for y, pressed in [(258, True), (62, True), (62, False)]:
            self.assertEqual(await asyncio.wait_for(actions.get(), 2), {'x': 75, 'y': y, 'pressed': pressed})

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_console_wakes_sleeping_guest(self):
        item = await self.tool('container_create', name='Android wake fixture', kind='android')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        adb = ('exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
               self.manager.endpoint_name(ident), 'adb')

        async def android(*args, timeout=15):
            return await asyncio.to_thread(self.manager.docker, *adb, *args, timeout=timeout)

        async def wakefulness():
            output = await android('shell', 'dumpsys', 'power')
            match = re.search(r'(?m)^\s*mWakefulness=(\w+)', output)
            return match[1] if match else None

        async def wait_for_power(*states):
            state = None
            try:
                async with asyncio.timeout(15):
                    while (state := await wakefulness()) not in states:
                        await asyncio.sleep(.2)
            except TimeoutError:
                self.fail(f'Expected Android wakefulness {states}, found {state!r}')

        async def sleep_guest():
            await android('shell', 'input', 'keyevent', 'KEYCODE_SLEEP')
            await wait_for_power('Asleep', 'Dozing')

        await android('wait-for-device', timeout=50)
        async with asyncio.timeout(45):
            while await android('shell', 'getprop', 'sys.boot_completed') != '1':
                await asyncio.sleep(.5)
        await android('shell', 'settings', 'put', 'system', 'screen_off_timeout', '300000')

        await sleep_guest()
        page = self.page
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        await expect(page.locator('#android-frame')).to_be_visible(timeout=45000)
        await wait_for_power('Awake')
        wake = page.locator('#android-wake')
        asleep = page.locator('#android-sleep')
        await expect(wake).to_be_visible()
        await expect(asleep).to_be_hidden()

        await wake.click()
        # Wait long enough for a mistaken power toggle to reach the guest.
        deadline = asyncio.get_running_loop().time() + 2
        while asyncio.get_running_loop().time() < deadline:
            self.assertEqual(await wakefulness(), 'Awake')
            await asyncio.sleep(.2)

        await sleep_guest()
        await expect(asleep).to_be_visible()
        await expect(wake).to_be_visible()
        await wake.click()
        await wait_for_power('Awake')
        await expect(asleep).to_be_hidden()
        await expect(wake).to_be_visible()

        await sleep_guest()
        await expect(asleep).to_be_visible()
        await self.tool('android_input', endpoint_id=ident, event={'key': 'WakeUp'})
        await wait_for_power('Awake')
        await expect(asleep).to_be_hidden()

    @unittest.skipUnless(os.getenv('WINDOWS_ANDROID_E2E') == '1', 'requires the NVIDIA Android image')
    async def test_android_management_screen_and_input(self):
        item = await self.connect_ui('Android fixture', 'android')
        await self.tool('container_start', endpoint_id=item['id'])
        sent = []

        def record_touch(payload):
            if isinstance(payload, str) and 'pressed' in (event := json.loads(payload)):
                sent.append(event)

        def track_socket(ws):
            if ws.url.endswith('/android/display'):
                ws.on('framesent', record_touch)

        self.page.on('websocket', track_socket)
        await self.page.goto(self.base + f'/endpoints/{item["id"]}/console/')
        await expect(self.page.get_by_role('button', name='ホーム', exact=True)).to_be_visible()
        canvas = self.page.locator('#android-frame')
        await expect(canvas).to_be_visible(timeout=45000)
        bounds = await canvas.bounding_box()
        await self.page.mouse.move(bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 2)
        await self.page.mouse.down()
        await self.page.mouse.move(bounds['x'] + bounds['width'] / 2, bounds['y'] + bounds['height'] / 3, steps=5)
        await self.page.mouse.up()
        async with asyncio.timeout(3):
            while not sent or sent[-1]['pressed'] is not False:
                await asyncio.sleep(.02)
        self.assertGreaterEqual(len(sent), 3)
        self.assertTrue(sent[0]['pressed'])
        self.assertFalse(sent[-1]['pressed'])
        self.assertTrue(all(type(event['x']) is int and type(event['y']) is int
                            and event['x'] >= 0 and event['y'] >= 0 for event in sent))
        start = sent[0]['x'], sent[0]['y']
        self.assertTrue(any(event['pressed'] and (event['x'], event['y']) != start for event in sent[1:-1]), sent)
        await expect(self.page.locator('#status')).to_have_text('接続済み')
        self.assertTrue(await self.page.evaluate('''
            document.querySelector('#android-frame').getBoundingClientRect().right <=
            document.querySelector('.device-controls').getBoundingClientRect().left
        '''))
        await self.page.get_by_role('button', name='履歴', exact=True).click()
        await self.tool('android_input', endpoint_id=item['id'], event={'key': 'GoHome'})
        await self.tool('android_swipe', endpoint_id=item['id'], start_x=450, start_y=1200,
                        end_x=450, end_y=600, duration_ms=200)
        picture = await self.tool('android_screen', endpoint_id=item['id'])
        self.assertTrue(picture.startswith(b'\x89PNG\r\n\x1a\n'))
        formats = await self.tool('container_media', endpoint_id=item['id'])
        self.assertEqual(formats['channels']['speaker']['encoding'], 'pcm_s16le')

        adb = ('docker', 'exec', '-i', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
               self.manager.endpoint_name(item['id']), 'adb')

        async def android(*args, data=None):
            process = await asyncio.create_subprocess_exec(
                *adb, *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(data), 20)
            self.assertEqual(process.returncode, 0, (stdout, stderr))
            return stdout

        await android('root')
        await android('wait-for-device')
        surface = await android('shell', 'dumpsys SurfaceFlinger')
        self.assertRegex(surface, rb'(?m)^GLES:.*NVIDIA')
        sound = io.BytesIO()
        with wave.open(sound, 'wb') as wav:
            wav.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
            wav.writeframes(TONE * 100)
        await android('shell', 'cat > /data/local/tmp/console-tone.wav', data=sound.getvalue())
        url = self.base.replace('http://', 'ws://') + f'/api/endpoints/{item["id"]}/media/'
        async with websockets.connect(url + 'speaker', origin=self.base) as stream:
            playing = asyncio.create_task(android('shell', 'tinyplay /data/local/tmp/console-tone.wav'))
            try:
                async with asyncio.timeout(10):
                    while not any(await stream.recv()):
                        pass
            finally:
                await playing

        async with websockets.connect(url + 'microphone', origin=self.base) as stream:
            for _ in range(25):
                await stream.send(TONE)
                await asyncio.sleep(.02)
            recording = asyncio.create_task(android('shell',
                'tinycap /data/local/tmp/console-mic.wav -D 0 -d 0 -c 1 -r 48000 -b 16 -T 3'))
            try:
                for _ in range(160):
                    await stream.send(TONE)
                    await asyncio.sleep(.02)
            finally:
                await recording
        with wave.open(io.BytesIO(await android('exec-out', 'cat /data/local/tmp/console-mic.wav')), 'rb') as wav:
            pcm = wav.readframes(wav.getnframes())
        self.assertGreater(max(abs(sample) for sample, in struct.iter_unpack('<h', pcm)), 1000)

    async def test_chrome_media_carries_guest_audio_and_microphone(self):
        item = await self.tool('container_create', name='Media fixture', kind='browser')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        media = await self.tool('container_media', endpoint_id=ident)
        self.assertTrue(media['channels']['speaker']['available'])
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            container = self.manager.endpoint_name(ident)
            await asyncio.to_thread(self.manager.docker, 'exec', '-d', container, 'python3', '-m', 'http.server',
                                    '8020', '--bind', '127.0.0.1', '--directory', '/opt/console')
            # getUserMedia requires a trustworthy origin in the guest Chrome as well.
            origin = 'http://127.0.0.1:8020'
            async with asyncio.timeout(5):
                while (await remote.call('Page.navigate', {'url': origin})).get('errorText'):
                    await asyncio.sleep(.1)
                while (await remote.call('Runtime.evaluate', {'expression': 'location.origin'}))['result'].get('value') != origin:
                    await asyncio.sleep(.1)
            base = self.base.replace('http://', 'ws://') + f'/api/endpoints/{ident}'
            display = await self.enterAsyncContext(websockets.connect(
                base + '/browser/display/' + tab['id'], origin=self.base))
            await display.send(json.dumps({'type': 'media-permission', 'id': 1, 'enabled': True,
                                           'channel': 'microphone', 'origin': origin}))
            async with asyncio.timeout(5):
                while isinstance(reply := await display.recv(), bytes):
                    pass
            self.assertEqual(json.loads(reply), {'permission': 1, 'error': None})
            await remote.call('Runtime.evaluate', {'userGesture': True, 'expression': '''
                window.testAudio = new AudioContext();
                window.oscillator = testAudio.createOscillator();
                oscillator.connect(testAudio.destination);
                oscillator.start();
            '''})
            await self.page.goto(self.base + f'/endpoints/{ident}/console/')
            await self.page.get_by_text('音声・カメラ', exact=True).click()
            speaker = self.page.get_by_role('button', name='スピーカー', exact=True)
            await speaker.click()
            await expect(speaker).to_have_attribute('aria-pressed', 'true')
            await speaker.click()
            setup = await remote.call('Runtime.evaluate', {'userGesture': True, 'awaitPromise': True, 'expression': '''
                navigator.mediaDevices.getUserMedia({audio: {
                    echoCancellation: false, noiseSuppression: false, autoGainControl: false
                }}).then(stream => {
                    window.testMicrophone = stream;
                    window.inputAudio = new AudioContext();
                    window.analyser = inputAudio.createAnalyser();
                    const silent = inputAudio.createGain();
                    silent.gain.value = 0.01;
                    inputAudio.createMediaStreamSource(stream).connect(analyser).connect(silent).connect(inputAudio.destination);
                    return stream.getAudioTracks()[0].label;
                })
            '''})
            self.assertNotIn('exceptionDetails', setup, setup)
            url = self.base.replace('http://', 'ws://') + f'/api/endpoints/{ident}/media/speaker'
            async with websockets.connect(url, origin=self.base) as stream:
                async with asyncio.timeout(15):
                    while True:
                        frame = await stream.recv()
                        self.assertIsInstance(frame, bytes)
                        self.assertEqual(len(frame), 1920)
                        if any(frame):
                            break
            audio_url = url.removesuffix('speaker') + 'microphone'
            async with websockets.connect(audio_url, origin=self.base) as stream:
                await remote.call('Runtime.evaluate', {'expression': 'oscillator.stop()'})
                async with asyncio.timeout(10):
                    for index in range(240):
                        await stream.send(TONE)
                        await asyncio.sleep(.02)
                        if index % 20 or index < 60:
                            continue
                        result = await remote.call('Runtime.evaluate', {'returnByValue': True, 'expression': '''(() => {
                            const bins = new Float32Array(analyser.frequencyBinCount);
                            analyser.getFloatFrequencyData(bins);
                            const tone = Math.round(1000 * analyser.fftSize / inputAudio.sampleRate);
                            const max = Math.max(...bins);
                            return {level: Math.max(-150, ...bins.slice(tone - 1, tone + 2)),
                                    time: inputAudio.currentTime, max: Math.max(-150, max),
                                    peak: bins.indexOf(max), state: inputAudio.state};
                        })()'''})
                        self.assertNotIn('exceptionDetails', result, result)
                        signal = result['result']['value']
                        if signal['level'] > -50:
                            break
                    else:
                        details = await asyncio.to_thread(self.manager.docker, 'exec', container, 'pactl',
                                                          'list', 'short', 'source-outputs')
                        self.fail(f'Chrome did not record the injected 1 kHz tone: {signal}\n{details}')

    @unittest.skipUnless(os.getenv('WINDOWS_CHROME_CAMERA_DEVICE'), 'requires a free V4L2 loopback camera')
    async def test_chrome_camera_receives_web_console_video(self):
        item = await self.tool('container_create', name='Chrome camera fixture', kind='browser')
        ident = item['id']
        (self.manager.state / 'camera-devices.json').write_text(
            json.dumps({ident: os.environ['WINDOWS_CHROME_CAMERA_DEVICE']}))
        await self.tool('container_start', endpoint_id=ident)
        container = self.manager.endpoint_name(ident)
        await asyncio.to_thread(self.manager.docker, 'exec', '-d', container, 'python3', '-m', 'http.server',
                                '8020', '--bind', '127.0.0.1', '--directory', '/opt/console')
        origin = 'http://127.0.0.1:8020'
        page = self.page
        await page.add_init_script('''
            navigator.mediaDevices.getUserMedia = async () => {
                const canvas = document.createElement('canvas');
                canvas.width = 640;
                canvas.height = 480;
                const ctx = canvas.getContext('2d');
                ctx.fillStyle = 'lime';
                const paint = () => ctx.fillRect(0, 0, canvas.width, canvas.height);
                paint();
                setInterval(paint, 60);
                return canvas.captureStream(15);
            };
        ''')
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        address = page.locator('#address')
        await address.fill(origin)
        await address.press('Enter')
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            async with asyncio.timeout(8):
                while (await remote.call('Runtime.evaluate', {'expression': 'location.origin'}))['result'].get('value') != origin:
                    await asyncio.sleep(.1)
            await page.get_by_text('音声・カメラ', exact=True).click()
            camera = page.get_by_role('button', name='カメラ', exact=True)
            await camera.click()
            await expect(camera).to_have_attribute('aria-pressed', 'true')
            pixels = await remote.call('Runtime.evaluate', {'awaitPromise': True, 'returnByValue': True, 'expression': '''
                (async () => {
                    const video = document.createElement('video');
                    video.srcObject = await navigator.mediaDevices.getUserMedia({video: true});
                    await video.play();
                    await new Promise(resolve => video.requestVideoFrameCallback(resolve));
                    const canvas = document.createElement('canvas');
                    canvas.width = canvas.height = 1;
                    const ctx = canvas.getContext('2d');
                    ctx.drawImage(video, 0, 0, 1, 1);
                    video.srcObject.getTracks().forEach(track => track.stop());
                    return [...ctx.getImageData(0, 0, 1, 1).data];
                })()
            '''})
            self.assertNotIn('exceptionDetails', pixels, pixels)
            red, green, blue, _ = pixels['result']['value']
            self.assertTrue(green > 200 and red < 30 and blue < 30, pixels)

            async def permission_states():
                result = await remote.call('Runtime.evaluate', {'awaitPromise': True, 'returnByValue': True,
                    'expression': "Promise.all(['camera', 'microphone'].map(name => navigator.permissions.query({name}).then(p => p.state)))"})
                return result['result']['value']

            async with self.mcp_websockets() as (base, token):
                headers = {'Authorization': 'Bearer ' + token}
                sse_url = base.replace('ws://', 'http://') + '/sse'
                async with sse_client(sse_url, headers=headers) as streams, ClientSession(*streams) as session:
                    await session.initialize()
                    tools = {tool.name for tool in (await session.list_tools()).tools}
                    self.assertIn('container_media', tools)
                    answer = await session.call_tool('container_media', {'endpoint_id': ident})
                    self.assertFalse(answer.isError, answer.content)
                    channels = (answer.structuredContent or json.loads(answer.content[0].text))['channels']
                    authority = base.replace('ws://', 'wss://')
                    self.assertEqual(channels['camera']['url'], f'{authority}/media/{ident}/camera')
                    answer = await session.call_tool('browser_playwright_connection', {'endpoint_id': ident})
                    self.assertFalse(answer.isError, answer.content)
                    cdp = answer.structuredContent or json.loads(answer.content[0].text)
                    self.assertTrue(cdp['cdp_url'].startswith(f'{authority}/cdp/{ident}/'))
                media_url = base + f'/media/{ident}'
                with self.assertRaises(websockets.InvalidStatus) as busy:
                    async with websockets.connect(media_url + f'/camera?tab_id={tab["id"]}', additional_headers=headers):
                        self.fail('The camera accepted a second writer')
                self.assertEqual(busy.exception.response.status_code, 503)
                self.assertIn('使用中', busy.exception.response.body.decode())
                async with websockets.connect(media_url + f'/microphone?tab_id={tab["id"]}', additional_headers=headers):
                    self.assertEqual(await permission_states(), ['granted', 'granted'])
                async with asyncio.timeout(5):
                    while await permission_states() != ['granted', 'prompt']:
                        await asyncio.sleep(.05)
            await camera.click()
            async with asyncio.timeout(5):
                while await permission_states() != ['prompt', 'prompt']:
                    await asyncio.sleep(.05)

    async def test_browser_camera_stream_sends_jpeg_and_stops(self):
        item = await self.tool('container_create', name='Camera fixture', kind='android')
        ident = item['id']
        directory = self.manager.endpoint_dir(ident) / 'socket'
        directory.mkdir(parents=True)
        received = {face: asyncio.Queue(maxsize=1) for face in ('front', 'back')}
        disconnected = {face: asyncio.Event() for face in received}

        async def camera(face, reader, writer):
            sent = False
            try:
                while True:
                    size = int.from_bytes(await reader.readexactly(4), 'big')
                    frame = await reader.readexactly(size)
                    if not sent:
                        sent = True
                        received[face].put_nowait(frame)
            except asyncio.IncompleteReadError:
                if sent:
                    disconnected[face].set()
            finally:
                writer.close()
                await writer.wait_closed()

        def controller(reader, writer):
            writer.close()

        async with (await asyncio.start_unix_server(controller, path=directory / 'service.sock'),
                    await asyncio.start_unix_server(lambda r, w: camera('front', r, w),
                                                    path=directory / 'camera-front.sock'),
                    await asyncio.start_unix_server(lambda r, w: camera('back', r, w),
                                                    path=directory / 'camera-back.sock')):
            async with async_playwright() as playwright:
                chrome = await playwright.chromium.launch(executable_path=os.getenv('WINDOWS_E2E_CHROME')
                    or shutil.which('google-chrome'), args=['--use-fake-device-for-media-stream'])
                try:
                    page = await chrome.new_page(permissions=['camera'])
                    await page.add_init_script('''
                        navigator.mediaDevices.getUserMedia = async () => {
                            const canvas = document.createElement('canvas');
                            canvas.width = 960;
                            canvas.height = 480;
                            const ctx = canvas.getContext('2d');
                            const paint = () => {
                                for (const [color, x, width] of [['red', 0, 160], ['lime', 160, 640], ['blue', 800, 160]]) {
                                    ctx.fillStyle = color;
                                    ctx.fillRect(x, 0, width, 480);
                                }
                            };
                            paint();
                            setInterval(paint, 65);
                            return canvas.captureStream(15);
                        };
                    ''')
                    await page.goto(self.base + f'/endpoints/{ident}/console/')
                    await page.get_by_text('音声・カメラ', exact=True).click()
                    button = page.get_by_role('button', name='カメラ', exact=True)
                    destination = page.get_by_label('カメラの送信先')
                    for face, expected in [('front', ('front',)), ('back', ('back',)), ('both', ('front', 'back'))]:
                        await destination.select_option(face)
                        await button.click()
                        await expect(button).to_have_attribute('aria-pressed', 'true')
                        await expect(page.get_by_label('送信中のカメラ映像')).to_be_visible()
                        for lens in expected:
                            disconnected[lens].clear()
                            frame = await asyncio.wait_for(received[lens].get(), 8)
                            self.assertTrue(frame.startswith(b'\xff\xd8'))
                            self.assertLess(len(frame), 256 * 1024)
                            with Image.open(io.BytesIO(frame)) as image:
                                self.assertEqual(image.size, (640, 480))
                                for x in (5, 320, 635):
                                    red, green, blue = image.getpixel((x, 240))
                                    self.assertTrue(green > 230 and red < 25 and blue < 25, (x, red, green, blue))
                        await button.click()
                        for lens in expected:
                            await asyncio.wait_for(disconnected[lens].wait(), 5)
                        for lens in received.keys() - set(expected):
                            self.assertTrue(received[lens].empty())
                finally:
                    await chrome.close()
            async with self.mcp_websockets() as (base, token):
                url = base + f'/media/{ident}/camera?facing=back'
                with self.assertRaises(websockets.InvalidStatus) as rejected:
                    async with websockets.connect(url):
                        self.fail('Camera accepted a connection without the MCP bearer token')
                self.assertEqual(rejected.exception.response.status_code, 403)
                async with websockets.connect(url, additional_headers={'Authorization': 'Bearer ' + token}) as ws:
                    await ws.send(frame)
                    self.assertEqual(await asyncio.wait_for(received['back'].get(), 5), frame)
                    self.assertTrue(received['front'].empty())

    async def test_chrome_navigation_controls_use_tab_history(self):
        item = await self.tool('container_create', name='Navigation fixture', kind='browser')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        page = self.page
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        back = page.get_by_role('button', name='戻る', exact=True)
        forward = page.get_by_role('button', name='進む', exact=True)
        reload = page.get_by_role('button', name='再読み込み', exact=True)
        await expect(reload).to_be_enabled()
        await expect(back).to_be_disabled()
        await expect(forward).to_be_disabled()
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            for title in ('First page', 'Second page'):
                await remote.call('Page.navigate', {'url': 'data:text/html,' + quote(f'<title>{title}</title>')})
                await expect(page.get_by_role('tab', name=title, exact=True)).to_be_visible()
            await back.click()
            await expect(page.get_by_role('tab', name='First page', exact=True)).to_be_visible()
            await forward.click()
            await expect(page.get_by_role('tab', name='Second page', exact=True)).to_be_visible()
            await expect(forward).to_be_disabled()
            await remote.call('Runtime.evaluate', {'expression': 'document.title = "Before reload"'})
            await expect(page.get_by_role('tab', name='Before reload', exact=True)).to_be_visible()
            await reload.click()
            await expect(page.get_by_role('tab', name='Second page', exact=True)).to_be_visible()
            self.assertEqual(await self.tool('browser_history', endpoint_id=ident, tab_id=tab['id']),
                             {'back': True, 'forward': False})
            await page.get_by_role('button', name='新しいタブ', exact=True).click()
            original_tab = page.get_by_role('tab', name='Second page', exact=True)
            await expect(original_tab).to_have_attribute('aria-selected', 'false')
            await expect(back).to_be_disabled()
            await expect(forward).to_be_disabled()
            await original_tab.click()
            await expect(back).to_be_enabled()

    async def test_chrome_dropdown_in_screencast(self):
        item = await self.tool('container_create', name='Dropdown fixture', kind='browser')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        fixture = """
            <title>Dropdown</title>
            <select style="position:absolute;left:40px;top:40px;height:32px">
              <option>First</option><option disabled>Disabled option with a long label</option>
              <option style="background:rgb(0,180,70)">Third</option>
            </select>
            <script>
              for (const type of ['input', 'change']) {
                document.querySelector('select').addEventListener(type, event => {
                  if (event.isTrusted) document.title += ' ' + type + '-' + event.target.value;
                });
              }
            </script>
        """
        page = self.page
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            await remote.call('Page.navigate', {'url': 'data:text/html,' + quote(fixture)})
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        frame = page.locator('#page-frame')
        await expect(frame).to_be_visible(timeout=20000)
        await page.wait_for_function('document.querySelector("#page-frame").width === innerWidth')
        # A native popup can be open in Chrome yet missing from the actual JPEG stream.
        # Locate the third option in the viewer's pixels, not via the guest DOM.
        find_option = """() => {
            const ctx = document.querySelector('#page-frame').getContext('2d');
            const pixels = ctx.getImageData(190, 74, 1, 150).data;
            for (let i = 0; i < pixels.length; i += 4) {
                if (pixels[i] < 50 && pixels[i + 1] > 140 && pixels[i + 2] < 110) return 74 + i / 4 + 6;
            }
        }"""

        async def choose_third():
            await frame.click(position={'x': 190, 'y': 55})
            option_y = await page.wait_for_function(find_option, timeout=5000)
            await frame.click(position={'x': 190, 'y': await option_y.json_value()})

        selected = page.get_by_role('tab', name='Dropdown input-Third change-Third', exact=True)
        await choose_third()
        await expect(selected).to_be_visible()

        # Also cover future documents in the same display session and cancellation.
        await page.get_by_role('button', name='再読み込み', exact=True).click()
        await expect(page.get_by_role('tab', name='Dropdown', exact=True)).to_be_visible()
        await frame.click(position={'x': 190, 'y': 55})
        await page.wait_for_function(find_option, timeout=5000)
        await page.keyboard.press('Escape')
        await page.wait_for_function(f'() => !({find_option})()', timeout=5000)
        await page.keyboard.press('Alt+ArrowDown')
        await page.wait_for_function(find_option, timeout=5000)
        await page.keyboard.press('ArrowDown')
        await page.keyboard.press('Enter')
        await expect(selected).to_be_visible()

        # A sandboxed frame can have its own renderer and DevTools session.
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            await remote.call('Runtime.evaluate', {'expression': """
                const form = document.createElement('iframe');
                form.sandbox = 'allow-scripts';
                form.style.cssText = 'position:fixed;inset:0;border:0;height:300px';
                const select = document.querySelector('select');
                select.setAttribute('onchange', "parent.postMessage(this.value, '*')");
                form.srcdoc = select.outerHTML;
                form.onload = () => document.title = 'Embedded form';
                window.onmessage = event => {
                    if (event.source === form.contentWindow) document.title = 'Embedded ' + event.data;
                };
                document.body.replaceChildren(form);
            """})
        await expect(page.get_by_role('tab', name='Embedded form', exact=True)).to_be_visible()
        await choose_third()
        await expect(page.get_by_role('tab', name='Embedded Third', exact=True)).to_be_visible()

    async def test_chrome_japanese_ime_commits_once(self):
        item = await self.tool('container_create', name='Japanese IME fixture', kind='browser')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        fixture = '<title>IME fixture</title><textarea style="margin:40px;width:400px;height:80px"></textarea>'
        page = self.page
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as remote:
            await remote.call('Page.navigate', {'url': 'data:text/html,' + quote(fixture)})
            await page.goto(self.base + f'/endpoints/{ident}/console/')
            frame = page.locator('#page-frame')
            await expect(frame).to_be_visible(timeout=20000)
            await frame.click(position={'x': 70, 'y': 65})
            input_box = page.locator('#page-input')
            await expect(input_box).to_be_focused()
            self.assertTrue(await input_box.evaluate("""input => input.dispatchEvent(new KeyboardEvent(
                'keydown', {key:'Process', code:'KeyN', keyCode:229, cancelable:true, bubbles:true}
            ))"""), 'The initiating IME key must reach the local input method')
            local = await page.context.new_cdp_session(page)

            async def remote_text():
                return (await remote.call('Runtime.evaluate', {
                    'expression': 'document.querySelector("textarea").value', 'returnByValue': True
                }))['result']['value']

            text = '日本語を入力'
            for expected in (text, text * 2):
                await local.send('Input.imeSetComposition', {'text': 'にほんごをにゅうりょく',
                                                            'selectionStart': 10, 'selectionEnd': 10})
                await expect(input_box).to_have_class(re.compile(r'\bpreedit\b'))
                self.assertEqual(await remote_text(), expected[:-len(text)])
                await local.send('Input.imeSetComposition', {'text': text, 'selectionStart': 6, 'selectionEnd': 6})
                await local.send('Input.insertText', {'text': text})
                async with asyncio.timeout(5):
                    while await remote_text() != expected:
                        await asyncio.sleep(.05)
            await local.send('Input.imeSetComposition', {'text': 'とりけし', 'selectionStart': 4, 'selectionEnd': 4})
            await local.send('Input.imeSetComposition', {'text': '', 'selectionStart': 0, 'selectionEnd': 0})
            await page.keyboard.type('!')
            async with asyncio.timeout(5):
                while await remote_text() != text * 2 + '!':
                    await asyncio.sleep(.05)

    async def test_chrome_selection_and_extensions(self):
        item = await self.tool('container_create', name='Extension fixture', kind='browser')
        ident = item['id']
        await self.tool('container_start', endpoint_id=ident)
        page = self.page
        await page.context.grant_permissions(['clipboard-read', 'clipboard-write'])
        tab = (await self.tool('browser_tabs', endpoint_id=ident))[0]
        fixture_html = """
            <title>Selection fixture</title>
            <body style="margin:0">
              <pre style="font:20px monospace;margin:50px 0 0 50px">SELECTED-TEXT</pre>
              <pre style="font:20px monospace;margin:20px 0 0 50px">SECOND WORD</pre>
              <textarea style="display:block;margin:20px 0 0 50px">FIELD TEXT</textarea>
              <script>document.addEventListener('selectionchange', () => {
                document.title = getSelection().toString() || 'Selection fixture';
              });</script>
            </body>
        """
        async with endpoint_access.devtools(self.manager, ident, tab['id']) as browser:
            await browser.call('Page.navigate', {'url': 'data:text/html,' + quote(fixture_html)})
        await page.goto(self.base + f'/endpoints/{ident}/console/')
        frame = page.locator('#page-frame')
        await expect(frame).to_be_visible(timeout=20000)
        await page.wait_for_function('document.querySelector("#page-frame").width === innerWidth')
        bounds = await frame.bounding_box()
        await page.mouse.move(bounds['x'] + 51, bounds['y'] + 63)
        await page.mouse.down()
        await page.mouse.move(bounds['x'] + 205, bounds['y'] + 63, steps=8)
        await page.mouse.up()
        await expect(page.get_by_role('tab', name='SELECTED-TEXT', exact=True)).to_be_visible()
        self.assertEqual(await self.tool('browser_selection', endpoint_id=ident, tab_id=tab['id']),
                         {'text': 'SELECTED-TEXT'})
        await page.evaluate('navigator.clipboard.writeText("")')
        await page.get_by_role('button', name='選択テキストをコピー').click()
        await page.wait_for_function('async () => await navigator.clipboard.readText() === "SELECTED-TEXT"', timeout=5000)
        # Reproduce a final move that is coalesced into the mouseup position.
        await frame.dispatch_event('mousedown', {'button': 0, 'buttons': 1, 'detail': 1,
                                   'clientX': bounds['x'] + 51, 'clientY': bounds['y'] + 106})
        await frame.dispatch_event('mouseup', {'button': 0, 'buttons': 0, 'detail': 1,
                                   'clientX': bounds['x'] + 187, 'clientY': bounds['y'] + 106})
        await expect(page.get_by_role('tab', name='SECOND WORD', exact=True)).to_be_visible()
        await page.mouse.dblclick(bounds['x'] + 73, bounds['y'] + 106)
        await expect(page.get_by_role('tab', name='SECOND', exact=True)).to_be_visible()
        await page.keyboard.press('Control+c')
        await page.wait_for_function('async () => await navigator.clipboard.readText() === "SECOND"', timeout=5000)
        await page.mouse.click(bounds['x'] + 78, bounds['y'] + 145)
        await page.keyboard.press('Meta+a')
        await page.keyboard.press('Meta+c')
        await page.wait_for_function('async () => await navigator.clipboard.readText() === "FIELD TEXT"', timeout=5000)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'fixture.zip'
            with zipfile.ZipFile(path, 'w') as archive:
                archive.writestr('manifest.json', json.dumps({
                    'manifest_version': 3, 'name': 'Console extension fixture', 'version': '1.0',
                    'action': {'default_popup': 'popup.html'},
                }))
                archive.writestr('popup.html', '<title>Extension popup fixture</title><p>Loaded</p>')
            await page.get_by_role('button', name='拡張機能', exact=True).click()
            await page.get_by_label('拡張機能のZIP').set_input_files(path)
            await page.get_by_role('button', name='インストール', exact=True).click()
            dialog = page.get_by_role('dialog', name='拡張機能')
            await expect(dialog.get_by_text('Console extension fixture', exact=True)).to_be_visible()
            await dialog.get_by_role('button', name='管理ページを開く').click()
            await expect(page.get_by_role('textbox', name='アドレス')).to_have_value('chrome://extensions/')
            managed = next(tab for tab in await self.tool('browser_tabs', endpoint_id=ident)
                           if tab['url'] == 'chrome://extensions/')
            self.assertEqual(await self.tool('browser_extension_developer_mode', endpoint_id=ident,
                                             tab_id=managed['id'], enabled=True), {'enabled': True})
            extensions = await self.tool('browser_extensions', endpoint_id=ident)
            fixture = next(ext for ext in extensions if ext['name'] == 'Console extension fixture')
            await page.get_by_role('button', name='拡張機能', exact=True).click()
            await dialog.get_by_role('button', name='拡張機能を開く').click()
            await expect(page.get_by_role('tab', name='Extension popup fixture')).to_be_visible()
            source = await self.tool('browser_extension_source', endpoint_id=ident,
                                     extension_id=fixture['id'], path='popup.html')
            self.assertIn('Loaded', source['text'])
            self.assertEqual(await self.tool('browser_extension_edit', endpoint_id=ident,
                extension_id=fixture['id'], changes={'popup.html': '<title>Edited extension</title><p>Updated</p>'}),
                {'id': fixture['id']})
            await self.tool('container_stop', endpoint_id=ident)
            await self.tool('container_start', endpoint_id=ident)
            async with asyncio.timeout(5):
                while not (installed := await self.tool('browser_extensions', endpoint_id=ident)):
                    await asyncio.sleep(.2)
            self.assertEqual(installed[0]['id'], fixture['id'])
            await self.verify_playwright_connection(ident, fixture['popup_url'])
            await self.tool('browser_extension_remove', endpoint_id=ident, extension_id=fixture['id'])
            self.assertEqual(await self.tool('browser_extensions', endpoint_id=ident), [])

    @asynccontextmanager
    async def mcp_websockets(self):
        from ipaddress import IPv4Interface
        sys.path.insert(0, str(CONSOLE / 'mcp'))
        import sse
        import service

        token = 'fixture-bearer-token-for-browser-access'
        with (socket.socket() as listener, patch.object(sse, 'manager', self.manager),
              patch.object(service, 'manager', self.manager)):
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
            app = sse.application(IPv4Interface('127.0.0.1/32'), port, token.encode())
            proxy = uvicorn.Server(uvicorn.Config(app, lifespan='off', ws='websockets-sansio',
                                                  log_level='error', timeout_graceful_shutdown=2))
            task = asyncio.create_task(proxy.serve(sockets=[listener]))
            try:
                async with asyncio.timeout(10):
                    while not proxy.started:
                        await asyncio.sleep(.02)
                yield f'ws://127.0.0.1:{port}', token
            finally:
                proxy.should_exit = True
                await task

    async def verify_playwright_connection(self, endpoint_id, popup_url):
        async with self.mcp_websockets() as (base, token):
            async with endpoint_access.chrome_client(self.manager, endpoint_id) as client:
                path = await endpoint_access.browser_debug_path(client)
            url = f'{base}/cdp/{endpoint_id}{path}'
            async with async_playwright() as playwright:
                with self.assertRaisesRegex(PlaywrightError, '403'):
                    await playwright.chromium.connect_over_cdp(url)
                browser = await playwright.chromium.connect_over_cdp(
                    url, headers={'Authorization': 'Bearer ' + token})
                try:
                    remote = await browser.contexts[0].new_page()
                    await remote.goto(popup_url)
                    await expect(remote.get_by_text('Updated', exact=True)).to_be_visible()
                    await remote.close()
                finally:
                    await browser.close()

    async def test_chrome_viewport_follows_console_window(self):
        item = await self.tool('container_create', name='Viewport fixture', kind='browser')
        await self.tool('container_start', endpoint_id=item['id'])
        page = self.page
        await page.goto(self.base + f"/endpoints/{item['id']}/console/")
        await expect(page.locator('#status')).to_have_text('接続済み', timeout=20000)
        tab = (await self.tool('browser_tabs', endpoint_id=item['id']))[0]
        async with endpoint_access.devtools(self.manager, item['id'], tab['id']) as browser:
            await browser.call('Runtime.evaluate', {'expression': """
                const button = document.createElement('button');
                button.style.cssText = 'position:fixed;right:6px;bottom:6px';
                button.textContent = 'Click';
                button.onclick = () => { document.title = [innerWidth, innerHeight].join('×'); };
                document.body.append(button);
            """})
        view = page.locator('#browser-view')
        frame = page.locator('#page-frame')
        # Keep the draggable launcher clear of the bottom-right test button on narrow screens.
        await page.locator('#hermes-launcher').drag_to(frame, target_position={'x': 80, 'y': 80})
        for width, height in ((1600, 1050), (450, 700)):
            await page.set_viewport_size({'width': width, 'height': height})
            dimensions = await view.evaluate('view => [view.clientWidth, view.clientHeight]')
            await page.wait_for_function(
                '([w,h]) => { const img = document.querySelector("#page-frame"); '
                'return img.width === w && img.height === h; }', arg=dimensions, timeout=5000)
            await frame.click(position={'x': dimensions[0] - 20, 'y': dimensions[1] - 15})
            await expect(page.get_by_role('tab', name='×'.join(map(str, dimensions)))).to_be_visible()

    async def test_web_chrome_ssh_dns_and_mcp(self):
        page = self.page
        segments = ['10.95.1.0/28', '10.95.2.0/28']
        topology = await self.tool('vm_topology_save', name='DNS lab', segments=segments)
        ident = topology['id']
        linux = await self.connect_ui('Linux fixture', 'linux')
        browser = await self.connect_ui('Chrome fixture', 'browser', ident, segments[1])
        lid, bid = linux['id'], browser['id']
        board = page.get_by_role('region', name='DNS lab', exact=True)
        segment = board.get_by_role('region', name=segments[0], exact=True)
        self.assertEqual(browser['segment'], segments[1])
        await self.card('Linux fixture').get_by_text('Linux fixture', exact=True).drag_to(
            segment.get_by_role('heading', name=segments[0]))
        await expect(segment.get_by_text('Linux fixture')).to_be_visible()
        linux = next(item for item in (await self.tool('vm_inventory'))['endpoints'] if item['id'] == lid)
        await board.get_by_role('button', name='DNS 設定').click()
        editor = page.get_by_role('dialog', name='DNS lab の DNS 設定')
        await editor.get_by_label('DNS を有効にする').check()
        await editor.get_by_role('button', name='レコードを追加').click()
        await editor.get_by_label('ドメイン名').fill('app.endpoint.test')
        await editor.get_by_label('接続先 IPv4').fill(linux['address'])
        await editor.get_by_role('button', name='保存', exact=True).click()
        await expect(editor).not_to_be_visible()
        await board.get_by_role('button', name='ネットワークを起動').click()
        await expect(board.get_by_text('稼働中 · 1 件')).to_be_visible(timeout=20000)

        await self.card('Linux fixture').get_by_role('button', name='起動して開く').click()
        await expect(page.locator('#status')).to_have_text('SSH 接続済み', timeout=30000)
        await page.keyboard.type("printf '%s\n' terminal-through-ssh > /root/web-terminal.txt")
        await page.keyboard.press('Enter')
        result = await self.tool('linux_exec', endpoint_id=lid,
                                 command='for x in 1 2 3 4 5; do [ -f /root/web-terminal.txt ] && break; sleep 1; done; cat /root/web-terminal.txt')
        self.assertEqual(result['stdout'], 'terminal-through-ssh\n')
        result = await self.tool('linux_exec', endpoint_id=lid, command='getent ahostsv4 app.endpoint.test')
        self.assertIn(linux['address'], result['stdout'])

        await page.get_by_role('link', name='VM・コンテナ管理').click()
        await self.card('Linux fixture').get_by_role('button', name='停止').click()
        await expect(self.card('Linux fixture').get_by_role('button', name='起動して開く')).to_be_visible()
        await self.tool('container_start', endpoint_id=lid)
        result = await self.tool('linux_exec', endpoint_id=lid, command='cat /root/web-terminal.txt')
        self.assertEqual(result['stdout'], 'terminal-through-ssh\n')
        html = ('<title>Linux DNS page</title><input autofocus oninput="document.title=this.value">'
                '<script>if(document.cookie.includes("example=session") && localStorage.test==="local"'
                ' && sessionStorage.test==="tab") document.title="Imported browser session";</script>')
        await self.tool('linux_exec', endpoint_id=lid, command=f"printf '%s' '{html}' >/tmp/index.html")
        await asyncio.to_thread(self.manager.docker, 'exec', '-d', self.manager.endpoint_name(lid),
                                'python3', '-m', 'http.server', '8080', '--directory', '/tmp')
        await self.tool('linux_exec', endpoint_id=lid,
                        command='curl --retry 4 --retry-connrefused -fsS http://127.0.0.1:8080/')

        await self.card('Chrome fixture').get_by_role('button', name='起動して開く').click()
        await expect(page.locator('#status')).to_have_text('接続済み', timeout=30000)
        await page.get_by_role('button', name='新しいタブ').click()
        await expect(page.get_by_role('tab')).to_have_count(2)
        await page.get_by_role('textbox', name='アドレス').fill('http://app.endpoint.test:8080/')
        await page.get_by_role('button', name='開く', exact=True).click()
        await expect(page.get_by_role('tab', name='Linux DNS page')).to_be_visible()
        await page.locator('#page-input').focus()
        await page.keyboard.type('browser-through-dns')
        await expect(page.get_by_role('tab', name='browser-through-dns')).to_be_visible()
        tabs = await self.tool('browser_tabs', endpoint_id=bid)
        selected = next(tab for tab in tabs if tab['title'] == 'browser-through-dns')
        image = await self.tool('browser_screen', endpoint_id=bid, tab_id=selected['id'])
        self.assertTrue(image.startswith(b'\x89PNG\r\n\x1a\n'))
        await page.get_by_role('button',name='セッションを取り込む').click()
        imported = page.get_by_role('dialog',name='セッションを取り込む')
        await expect(imported.get_by_label('取り込み先のオリジン')).to_have_value('http://app.endpoint.test:8080')
        await imported.get_by_label('セッションデータ（JSON）').fill(json.dumps({
            'cookies': [{'name': 'example', 'value': 'session'}],
            'localStorage': {'test': 'local'},
            'sessionStorage': {'test': 'tab'},
        }))
        await imported.get_by_role('button',name='取り込む',exact=True).click()
        await expect(imported).not_to_be_visible()
        await expect(page.get_by_text('取り込み完了', exact=True)).to_be_visible()
        await page.get_by_role('button', name='開く', exact=True).click()
        await expect(page.get_by_role('tab', name='Imported browser session')).to_be_visible()
        extra = await self.tool('browser_new_tab', endpoint_id=bid)
        origin = 'http://app.endpoint.test:8080'
        await self.tool('browser_navigate', endpoint_id=bid, tab_id=extra['id'], url=origin + '/')
        await expect(page.get_by_role('tab', name='Linux DNS page')).to_be_visible()
        self.assertEqual(await self.tool('browser_import_session', endpoint_id=bid, tab_id=extra['id'],
                         origin=origin, data={'sessionStorage': {'test': 'tab'}}),
                         {'cookies': 0, 'localStorage': 0, 'sessionStorage': 1})
        await self.tool('browser_close_tab', endpoint_id=bid, tab_id=extra['id'])

    async def test_standalone_nat_and_compose_preserve_home(self):
        item = await self.connect_ui('Standalone fixture', 'linux', internet=True)
        ident = item['id']
        self.assertTrue(item['internet_enabled'])
        await self.tool('container_start', endpoint_id=ident)
        connected = await self.tool('linux_exec', endpoint_id=ident,
            command='printf kept >/root/existing.txt; ip route show default')
        self.assertIn('default via ', connected['stdout'])
        await self.tool('container_stop', endpoint_id=ident)
        await self.page.get_by_role('button', name='更新').click()
        await self.card('Standalone fixture').get_by_role('button', name='インターネット設定').click()
        await self.page.get_by_label('インターネット接続を有効にする（個別NAT）').uncheck()
        await self.page.get_by_role('button',name='保存',exact=True).click()
        await expect(self.card('Standalone fixture').get_by_text('外部接続なし',exact=False)).to_be_visible()
        # Starting after the toggle keeps the same container and changes its network.
        await self.tool('container_start', endpoint_id=ident)
        disconnected = await self.tool('linux_exec', endpoint_id=ident, command='ip route show default; cat /root/existing.txt')
        self.assertEqual(disconnected['stdout'], 'kept')
        await self.tool('container_stop', endpoint_id=ident)
        files = await self.tool('container_prepare_project', endpoint_id=ident)
        with Path(files['dockerfile']).open('a') as file:
            file.write('RUN printf compiled >/opt/e2e-dockerfile\n')
        with Path(files['compose']).open('a') as file:
            file.write('    environment:\n      E2E_COMPOSE: configured\n')
        await self.card('Standalone fixture').get_by_role('button', name='Compose / Dockerfile').click()
        await self.page.get_by_role('button',name='ビルドして適用').click()
        await expect(self.page.get_by_role('dialog')).not_to_be_visible(timeout=60000)
        await self.tool('container_start', endpoint_id=ident)
        result = await self.tool('linux_exec', endpoint_id=ident,
                                 command='cat /opt/e2e-dockerfile /root/existing.txt')
        self.assertEqual(result['stdout'], 'compiledkept')
        compose_env = await asyncio.to_thread(self.manager.docker, 'exec', self.manager.endpoint_name(ident),
                                              'printenv', 'E2E_COMPOSE')
        self.assertEqual(compose_env.strip(), 'configured')

    @unittest.skipUnless(os.getenv('WINDOWS_E2E_ISO') and os.getenv('WINDOWS_E2E_WINHTTP'),
                         'set WINDOWS_E2E_ISO and WINDOWS_E2E_WINHTTP for the Windows PE fixture')
    async def test_chrome_reaches_windows_http_across_segments(self):
        segments = ['10.96.1.0/28', '10.96.2.0/28']
        topology = await self.tool('vm_topology_save', name='Windows lab', segments=segments)
        tid = topology['id']
        linux = await self.tool('container_create', name='Linux', kind='linux', topology_id=tid, segment=segments[1])
        chrome = await self.tool('container_create', name='Chrome', kind='browser', topology_id=tid, segment=segments[1])
        await self.tool('vm_topology_dns_save', topology_id=tid,
                        records=[{'name': 'linux-peer.endpoint.test', 'address': linux['address']}])
        installer = Path(os.environ['WINDOWS_E2E_ISO']).resolve(strict=True)
        template = await self.tool('vm_template_save', name='WinPE', image_id=installer.name,
                                   vcpus=4, ram_mib=4096, disk_gib=40)
        vm = await self.tool('vm_create', name='Windows HTTP fixture', template_id=template['id'],
                             topology_id=tid, segment=segments[0])
        vm_id = vm['id']
        with patch('vm_manager.build_setup_iso', self.windows_fixture_iso):
            await asyncio.to_thread(self.manager.start_vm, vm_id)
        monitor = Monitor(path=self.manager.vm_dir(vm_id) / 'manage.sock')
        try:
            for _ in range(15):
                await monitor.command('human-monitor-command', {'command-line': 'sendkey ret'})
                await asyncio.sleep(.35)
        finally:
            monitor.close()
        router = self.manager.name('router', tid)
        # Launch the browser while Windows PE is starting.
        await self.tool('container_start', endpoint_id=chrome['id'])
        async with asyncio.timeout(120):
            while True:
                leases = await asyncio.to_thread(self.manager.docker, 'exec', router, 'sh', '-c',
                                                  'cat /tmp/dnsmasq.leases 2>/dev/null || true')
                if leases.strip():
                    address = leases.splitlines()[0].split()[2]
                    try:
                        output = await asyncio.to_thread(self.manager.docker, 'exec',
                            self.manager.endpoint_name(chrome['id']), 'curl', '--max-time', '2',
                            '-fsS', f'http://{address}:8080/')
                    except RuntimeError:
                        pass
                    else:
                        if 'Windows HTTP fixture' in output:
                            break
                await asyncio.sleep(2)
        page = self.page
        await page.goto(self.base + f"/endpoints/{chrome['id']}/console/")
        await expect(page.locator('#status')).to_have_text('接続済み', timeout=20000)
        await page.get_by_role('textbox', name='アドレス').fill(f'http://{address}:8080/')
        await page.get_by_role('button', name='開く', exact=True).click()
        await expect(page.get_by_role('tab', name='Windows HTTP fixture ' + linux['address'])).to_be_visible()

    @staticmethod
    def windows_fixture_iso(state, username=None):
        directory = state / 'setup'
        directory.mkdir(parents=True, exist_ok=True)
        reply = directory / 'Autounattend.xml'
        reply.write_text(
            '<unattend xmlns="urn:schemas-microsoft-com:unattend" '
            'xmlns:wcm="http://schemas.microsoft.com/WMIConfig/2002/State">'
            '<settings pass="windowsPE"><component name="Microsoft-Windows-Setup" '
            'processorArchitecture="amd64" publicKeyToken="31bf3856ad364e35" language="neutral" '
            'versionScope="nonSxS"><RunSynchronous><RunSynchronousCommand wcm:action="add">'
            '<Order>1</Order><Path>wpeutil InitializeNetwork</Path></RunSynchronousCommand>'
            '<RunSynchronousCommand wcm:action="add"><Order>2</Order>'
            '<Path>wpeutil DisableFirewall</Path></RunSynchronousCommand>'
            '<RunSynchronousCommand wcm:action="add"><Order>3</Order>'
            '<Path>cmd /c for %i in (D E F G H) do @if exist %i:\\WINHTTP.EXE start "" %i:\\WINHTTP.EXE</Path>'
            '</RunSynchronousCommand></RunSynchronous></component></settings></unattend>'
        )
        iso = pycdlib.PyCdlib()
        iso.new(interchange_level=3, joliet=3, vol_ident='WINDOWS_TEST')
        try:
            iso.add_file(str(reply), iso_path='/AUTOUNATTEND.XML;1', joliet_path='/Autounattend.xml')
            iso.add_file(os.environ['WINDOWS_E2E_WINHTTP'], iso_path='/WINHTTP.EXE;1', joliet_path='/WINHTTP.EXE')
            iso.write(str(directory / 'console-tools.iso'))
        finally:
            iso.close()


if __name__ == '__main__':
    unittest.main()
