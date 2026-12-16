import asyncio
import io
import json
import sys
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vm_manager import Conflict, VMManager
from endpoint_access import session_import_values
from browser_extensions import unpack
import android_access
import endpoint_media
import endpoint_runtime
import server


class AndroidDisplay(unittest.IsolatedAsyncioTestCase):
    async def test_flushes_latest_wake_frame_when_the_screen_stops_changing(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root)
        ident = manager.create_endpoint('Android fixture', 'android')['id']
        image = android_access.WIRE['Image']
        device = AsyncMock()
        device.screenshot.return_value = image(format=android_access.WIRE['ImageFormat'](width=1080, height=1920))
        closed = asyncio.Event()

        async def frames():
            try:
                # One burst, then a static display. There is no later frame to trigger a flush.
                yield image(image=b'black')
                yield image(image=b'waking')
                yield image(image=b'awake')
                yield image()
                await asyncio.Event().wait()
            finally:
                closed.set()

        @asynccontextmanager
        async def connect(*args):
            device.frames = frames
            yield device

        app = server.create_app(manager)
        app.cleanup_ctx.remove(server.admin_site)
        with patch.object(android_access, 'connect', connect):
            async with TestClient(TestServer(app)) as client:
                origin = str(client.make_url('/')).rstrip('/')
                async with await client.ws_connect(f'/api/endpoints/{ident}/android/display', origin=origin) as ws:
                    self.assertEqual(await ws.receive_json(timeout=2), {'width': 1080, 'height': 1920, 'rotation': 0})
                    self.assertEqual(await ws.receive_bytes(timeout=2), b'black')
                    self.assertEqual(await ws.receive_bytes(timeout=2), b'awake')
                await asyncio.wait_for(closed.wait(), 2)

    async def test_wake_uses_android_wake_only_key_and_preserves_power_toggle(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root)
        ident = manager.create_endpoint('Android fixture', 'android')['id']
        (root / 'android.token').write_text('fixture')
        with (patch.object(android_access, 'service_socket', return_value=root / 'service.sock'),
              patch.object(manager, 'docker') as docker, patch.object(android_access.Android, 'call', new_callable=AsyncMock) as rpc):
            async with android_access.connect(manager, ident) as device:
                await device.event({'key': 'WakeUp'})
                rpc.assert_not_awaited()
                docker.assert_called_once_with('exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
                                               manager.endpoint_name(ident), 'adb', 'shell', 'input', 'keyevent',
                                               'KEYCODE_WAKEUP', timeout=5)
                await device.event({'key': 'Power'})
                self.assertEqual(rpc.await_args.args[3].key, 'Power')
                docker.side_effect = RuntimeError('not ready')
                with self.assertRaisesRegex(ValueError, '画面'):
                    await device.event({'key': 'WakeUp'})
                self.assertEqual(rpc.await_count, 1)

    async def test_power_query_and_wake_work_without_frames(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root)
        ident = manager.create_endpoint('Android fixture', 'android')['id']
        (root / 'android.token').write_text('fixture')
        app = server.create_app(manager)
        app.cleanup_ctx.remove(server.admin_site)

        async def stalled_frames(device):
            await asyncio.Event().wait()
            yield

        with (patch.object(android_access, 'service_socket', return_value=root / 'service.sock'),
              patch.object(android_access.Android, 'frames', stalled_frames),
              patch.object(manager, 'docker') as docker):
            docker.side_effect = ['  mWakefulness=Asleep\n  mWakefulnessChanging=false', '',
                                  'mWakefulness=Awake', RuntimeError('booting'), 'unrecognized']
            async with TestClient(TestServer(app)) as client:
                origin = str(client.make_url('/')).rstrip('/')
                ws = await client.ws_connect(f'/api/endpoints/{ident}/android/display', origin=origin)
                async with ws:
                    self.assertFalse(docker.called)
                    for expected in (False, True, None, None):
                        await ws.send_json({'op': 'display_state'})
                        self.assertEqual(await ws.receive_json(timeout=2), {'awake': expected})
                        if expected is False:
                            await ws.send_json({'key': 'WakeUp'})

    async def test_apk_endpoint_rejects_invalid_filename(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root)
        endpoint = manager.create_endpoint('Android fixture', 'android')
        app = server.create_app(manager)
        app.cleanup_ctx.remove(server.admin_site)
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url('/')).rstrip('/')
            async with client.post(f'/api/endpoints/{endpoint["id"]}/android/apk',
                                   params={'filename': '../test.apk'}, data=b'test',
                                   headers={'Origin': origin, 'Content-Type': 'application/octet-stream'}) as response:
                self.assertEqual(response.status, 400)

    async def test_waits_for_native_geometry_after_empty_startup_screenshot(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root)
        endpoint = manager.create_endpoint('Android fixture', 'android')
        image = android_access.WIRE['Image']
        dimensions = android_access.WIRE['ImageFormat']
        device = AsyncMock()
        device.screenshot.side_effect = [image(), image(format=dimensions(width=1440, height=3040))]

        async def frames():
            frame = image(format=dimensions(width=454, height=960), image=b'frame')
            yield frame
            yield frame

        @asynccontextmanager
        async def connect(*args):
            device.frames = frames
            yield device

        app = server.create_app(manager)
        app.cleanup_ctx.remove(server.admin_site)
        async with TestClient(TestServer(app)) as client:
            origin = str(client.make_url('/')).rstrip('/')
            with patch.object(android_access, 'connect', connect):
                ws = await client.ws_connect(f'/api/endpoints/{endpoint["id"]}/android/display',
                                             origin=origin)
                async with ws:
                    self.assertEqual(await ws.receive_json(timeout=3),
                                     {'width': 1440, 'height': 3040, 'rotation': 0})
                    self.assertEqual(await ws.receive_bytes(timeout=3), b'frame')


class AndroidRestart(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = VMManager(state=root / 'state', media=root)
        self.ident = self.manager.create_endpoint('Android', 'android')['id']
        self.name = self.manager.endpoint_name(self.ident)
        self.driver = '/opt/android-nvidia/libGLX_nvidia.so.0'
        self.hardware = {
            'devices': ['/dev/dri/renderD128:/dev/dri/renderD128', '/dev/dri/card1:/dev/dri/card1'],
            'volumes': [{'type': 'bind', 'source': '/lib/driver.so.2', 'target': self.driver, 'read_only': True}],
            'group_add': ['44', '990'], 'environment': {'ANDROID_NVIDIA_BUS_ID': 'PCI:101:0:0'},
        }
        self.container = {
            'Config': {'Labels': {'windows-console.android-dns': '2'}, 'Env': ['ANDROID_NVIDIA_BUS_ID=PCI:101:0:0']},
            'HostConfig': {'Devices': [{'PathOnHost': path, 'PathInContainer': path}
                                       for path in ('/dev/kvm', '/dev/dri/card2', '/dev/dri/renderD129')],
                           'GroupAdd': ['990', '44'], 'Dns': []},
            'Mounts': [{'Source': '/lib/driver.so.2', 'Destination': self.driver, 'RW': False}],
        }
        self.created = []
        self.containers = {self.name: 'original'}
        self.enterContext(patch.object(self.manager, 'statuses', side_effect=lambda: {
            name: 'exited' for name, owner in self.containers.items() if owner != 'unmanaged'}))
        self.enterContext(patch.object(self.manager, 'docker', side_effect=self.docker))
        self.wait = self.enterContext(patch.object(self.manager, 'wait_container'))
        self.probe = self.enterContext(patch.object(endpoint_runtime, 'nvidia_hardware', return_value=self.hardware))

    def docker(self, *args, **kwargs):
        if args[:2] == ('container', 'inspect'):
            if args[2] == '--format':
                fmt = args[3]
                if 'NetworkSettings.Networks' in fmt:
                    return '{"none": {}}'
                if 'android-dns' in fmt:
                    return '2'
            return json.dumps([self.container])
        if args[0] == 'compose':
            model = json.loads(Path(args[args.index('-f') + 1]).read_text())
            name = model['services']['endpoint']['container_name']
            if name in self.containers:
                raise RuntimeError('name conflict')
            self.created.append(model)
            self.containers[name] = 'replacement'
        elif args[:2] == ('container', 'rename'):
            self.containers[args[3]] = self.containers.pop(args[2])
        elif args[:2] == ('container', 'rm'):
            self.containers.pop(args[2])
        elif args[:2] not in (('container', 'start'), ('container', 'stop')):
            self.fail(args)
        return ''

    def use_current_nodes(self):
        self.container['HostConfig']['Devices'] = [{'PathOnHost': path, 'PathInContainer': path}
            for path in ('/dev/dri/card1', '/dev/dri/renderD128', '/dev/kvm')]

    def test_renumbered_drm_nodes_refresh_container_and_keep_android_volumes(self):
        self.manager.start_endpoint(self.ident)
        self.assertEqual(self.containers, {self.name: 'replacement'})
        model, = self.created
        self.assertCountEqual(model['services']['endpoint']['devices'], [
            '/dev/kvm:/dev/kvm', '/dev/dri/card1:/dev/dri/card1', '/dev/dri/renderD128:/dev/dri/renderD128'])
        self.assertEqual(model['volumes'], {
            'android-data': {'name': self.name + '-android-data'},
            'android-profile': {'name': self.name + '-android-profile'},
        })

    def test_driver_update_with_same_nodes_refreshes_library_mount(self):
        self.use_current_nodes()
        self.container['Mounts'][0]['Source'] = '/lib/driver.so.1'
        self.manager.start_endpoint(self.ident)
        self.assertEqual(self.containers, {self.name: 'replacement'})
        self.assertIn(self.hardware['volumes'][0], self.created[0]['services']['endpoint']['volumes'])

    def test_gpu_refresh_keeps_applied_custom_image_and_settings_without_building_drafts(self):
        with self.manager.edit() as inventory:
            inventory['endpoints'][self.ident]['customized'] = True
            self.manager.save(inventory)
        project = self.manager.prepare_endpoint_project(self.ident)
        Path(project['compose']).write_text('unfinished: [')
        self.container['Image'] = 'sha256:' + 'f' * 64
        self.container['Config'].update(Cmd=['run', 'app'], Env=['MODE=applied', 'ANDROID_NVIDIA_BUS_ID=PCI:8:0:0'])
        self.container['HostConfig'].update(Memory=1073741824, NanoCpus=1500000000)
        self.manager.start_endpoint(self.ident)
        spec = self.created[0]['services']['endpoint']
        self.assertEqual(spec['image'], self.container['Image'])
        self.assertEqual(spec['command'], ['run', 'app'])
        self.assertEqual(spec['environment']['MODE'], 'applied')
        self.assertEqual(spec['environment']['ANDROID_NVIDIA_BUS_ID'], 'PCI:101:0:0')
        self.assertEqual((spec['mem_limit'], spec['cpus']), (1073741824, 1.5))

    def test_unchanged_hardware_in_different_order_reuses_container(self):
        self.use_current_nodes()
        self.manager.start_endpoint(self.ident)
        self.assertEqual(self.containers, {self.name: 'original'})
        self.assertEqual(self.created, [])

    def test_probe_failure_leaves_original_untouched(self):
        self.probe.side_effect = RuntimeError('GPU unavailable')
        with self.assertRaisesRegex(RuntimeError, 'GPU unavailable'):
            self.manager.start_endpoint(self.ident)
        self.assertEqual(self.containers, {self.name: 'original'})

    def test_failed_replacement_restores_previous_container(self):
        self.wait.side_effect = RuntimeError('startup failed')
        with self.assertRaisesRegex(RuntimeError, 'startup failed'):
            self.manager.start_endpoint(self.ident)
        self.assertEqual(len(self.created), 1)
        self.assertEqual(self.containers, {self.name: 'original'})

    def test_unmanaged_name_conflict_does_not_remove_unrelated_container(self):
        self.containers[self.name + '-candidate'] = 'unmanaged'
        with self.assertRaisesRegex(RuntimeError, 'name conflict'):
            self.manager.start_endpoint(self.ident)
        self.assertEqual(self.containers, {self.name: 'original', self.name + '-candidate': 'unmanaged'})

    def test_interrupted_swap_cannot_reuse_the_original_compose_project(self):
        self.containers[self.name + '-previous'] = self.containers.pop(self.name)
        with self.assertRaises(Conflict):
            self.manager.start_endpoint(self.ident)
        self.assertEqual(self.created, [])


class ExtensionArchive(unittest.TestCase):
    def test_rejects_paths_outside_extension_before_extracting(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, 'w') as file:
            file.writestr('manifest.json', '{"manifest_version":3}')
            file.writestr('../outside.txt', 'out of bounds')
        with self.assertRaisesRegex(ValueError, 'ファイルパス'):
            unpack(archive.getvalue(), root)
        self.assertEqual(list(root.iterdir()), [])


class EndpointInventory(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = VMManager(state=self.root / 'state', media=self.root)
        self.docker = self.enterContext(patch.object(self.manager, 'docker', return_value=''))
        self.network = self.manager.save_topology('Office', ['10.93.1.0/28', '10.93.2.0/28'])

    def test_endpoints_allocate_unique_addresses_and_appear_in_inventory(self):
        ident = self.network['id']
        linux = self.manager.create_endpoint('App', 'linux', ident, '10.93.1.0/28')
        browser = self.manager.create_endpoint('Browser', 'browser', ident, '10.93.1.0/28')
        self.assertEqual(linux['address'], '10.93.1.14')
        self.assertEqual(browser['address'], '10.93.1.13')
        self.assertEqual([endpoint['id'] for endpoint in self.manager.overview()['endpoints']],
                         [linux['id'], browser['id']])
        with self.assertRaises(Conflict):
            self.manager.delete_topology(ident)
        moved = self.manager.set_endpoint_network(browser['id'], ident, '10.93.2.0/28')
        self.assertEqual(moved['address'], '10.93.2.14')

    def test_running_chrome_missing_media_can_recommend_image_upgrade(self):
        item = self.manager.create_endpoint('Chrome', 'browser')
        self.docker.side_effect = ['1', '2', '3']
        reason = endpoint_media.unavailable_reason(self.manager, item, 'speaker', running=True)
        self.assertIn('音声対応版', reason)

    def test_dns_accepts_private_segment_addresses_and_protects_named_endpoints(self):
        ident = self.network['id']
        linux = self.manager.create_endpoint('App', 'linux', ident, '10.93.1.0/28')
        record = {'name': 'App.Example.test', 'address': linux['address']}
        updated = self.manager.save_topology('Office', self.network['segments'], topology_id=ident,
                                             dns=[record])
        self.assertEqual(updated['dns'], [dict(record, name='app.example.test')])
        with self.assertRaisesRegex(Conflict, 'app.example.test'):
            self.manager.delete_endpoint(linux['id'])
        with self.assertRaises(ValueError):
            self.manager.save_topology('Office', self.network['segments'], topology_id=ident,
                                       dns=[dict(record, address='1.1.1.1')])

    def test_running_older_router_cannot_allocate_overlapping_container_addresses(self):
        tid = self.network['id']
        item = self.manager.create_endpoint('Chrome', 'browser', tid, self.network['segments'][0])
        vm = {'id': 'old-windows'}
        router = self.manager.name('router', tid)
        with patch.object(self.manager, 'wait_container'):
            with self.assertRaisesRegex(Conflict, '新しいルーター'):
                self.manager.ensure_router(self.network, {router: 'running',
                    self.manager.vm_container(vm): 'running'}, [item, vm])

    def test_standalone_internet_option_is_saved_and_suspended_on_join(self):
        browser = self.manager.create_endpoint('Chrome', 'browser', internet_enabled=True)
        self.assertTrue(browser['internet_enabled'])
        attached = self.manager.set_endpoint_network(
            browser['id'], self.network['id'], self.network['segments'][0])
        self.assertTrue(attached['internet_enabled'])
        with self.assertRaises(Conflict):
            self.manager.set_endpoint_internet(browser['id'], True)
        self.manager.set_endpoint_network(browser['id'])
        self.assertFalse(self.manager.set_endpoint_internet(browser['id'], False)['internet_enabled'])
        with self.assertRaises(ValueError):
            self.manager.create_endpoint('Invalid', 'linux', self.network['id'],
                                         self.network['segments'][0], internet_enabled=True)

    def test_prepare_compose_and_dockerfile_preserves_edits(self):
        endpoint = self.manager.create_endpoint('Customized', 'linux')
        project = self.manager.prepare_endpoint_project(endpoint['id'])
        compose = Path(project['compose'])
        dockerfile = Path(project['dockerfile'])
        self.assertIn('Dockerfile', compose.read_text())
        dockerfile.write_text('FROM windows-console-linux:local\n# custom\n')
        self.manager.prepare_endpoint_project(endpoint['id'])
        self.assertIn('# custom', dockerfile.read_text())

    def test_browser_import_is_bound_to_the_requested_origin(self):
        origin = 'https://example.test'
        cookies, local, session = session_import_values(origin, {
            'cookies': [{'name': 'demo', 'value': 'opaque', 'domain': 'example.test'}],
            'localStorage': {'app': 'value'}, 'sessionStorage': {'tab': 'value'}
        })
        self.assertEqual(cookies[0]['url'], origin + '/')
        self.assertEqual(local, {'app': 'value'})
        self.assertEqual(session, {'tab': 'value'})
        with self.assertRaisesRegex(ValueError, 'ドメイン'):
            session_import_values(origin, {'cookies': [{'name': 'demo', 'value': 'opaque', 'domain': 'other.test'}]})
