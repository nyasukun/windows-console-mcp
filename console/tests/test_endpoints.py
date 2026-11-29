import io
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
import server


class AndroidDisplay(unittest.IsolatedAsyncioTestCase):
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
