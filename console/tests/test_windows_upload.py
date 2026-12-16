"""Browser and MCP delivery through a temporary VM's real guest HTTP socket."""
import asyncio
import base64
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from aiohttp import ClientSession, UnixConnector
from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import server
import transfers
from vm_manager import VMManager


class WindowsUpload(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = VMManager(state=root / 'state', media=root, legacy_state=root / 'legacy')
        (root / 'fixture.iso').touch()
        template = self.manager.save_template('Windows', 'fixture.iso', 2, 4096, 64)
        self.ident = self.manager.create_vm('Desktop', template['id'])['id']
        self.other = self.manager.create_vm('Other', template['id'])['id']
        self.state = self.manager.vm_dir(self.ident)
        self.state.mkdir(parents=True)
        (self.state / 'qmp.sock').touch()
        self.store = self.state / 'transfers'
        self.received = []
        self.bridge_error = None
        self.nic = self.enterContext(patch.object(server.Monitor, 'command', return_value=[
            {'name': 'transfernic', 'type': 'child<e1000e>'}]))
        self.enterContext(patch.object(self.manager, 'docker', side_effect=AssertionError('no Docker')))
        await self.enterAsyncContext(await asyncio.start_unix_server(
            self.guest, path=self.state / 'console-text.sock'))
        app = server.create_app(self.manager)
        app.cleanup_ctx.remove(server.admin_site)
        self.browser = await self.enterAsyncContext(TestClient(TestServer(app)))
        self.admin = await self.enterAsyncContext(TestClient(TestServer(server.private_app(app))))
        self.url = f'/api/vms/{self.ident}/files'
        self.delivery = f'/vms/{self.ident}/control/transfer-deliver'
        self.headers = {'Origin': str(self.browser.make_url('/').origin()),
                        'Content-Type': 'application/octet-stream'}

    async def guest(self, reader, writer):
        try:
            message = json.loads(await reader.readline())
            request = json.loads(base64.b64decode(message['data']))
            reply = {'id': message['id'], 'ok': False, 'error': self.bridge_error}
            if not self.bridge_error:
                writer.write(json.dumps({'id': message['id'], 'pending': True}).encode() + b'\n')
                await writer.drain()
                connector = UnixConnector(path=str(self.state / 'transfer-http.sock'))
                async with ClientSession(connector=connector) as client, client.get(request['url']) as response:
                    self.received.append((message['op'], request, response.status, await response.read()))
                path = 'C:\\Users\\Test\\Downloads\\' + request['name']
                reply.update(ok=True, data=base64.b64encode(path.encode()).decode())
            writer.write(json.dumps(reply).encode() + b'\n')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def test_streams_large_and_empty_files_then_revokes_guest_url(self):
        for name, content in [('日本語 #1.bin', b'01234' * 320000), ('empty', b'')]:
            response = await self.browser.post(self.url, params={'filename': name}, headers=self.headers, data=io.BytesIO(content))
            self.assertEqual(response.status, 200, await response.text())
            saved = await response.json()
            self.assertEqual(saved, {'name': name, 'size': len(content), 'path': 'C:\\Users\\Test\\Downloads\\' + name})
            op, request, status, body = self.received[-1]
            self.assertEqual((op, status), ('download', 200))
            self.assertEqual(body, content)
            self.assertEqual((request['name'], request['size']), (name, len(content)))
            self.assertRegex(request['url'], r'^http://10\.77\.0\.4/f/[0-9a-f]{48}$')
            self.assertEqual(list(self.store.iterdir()), [])

    async def test_rejects_external_origins_invalid_filenames_and_stopped_vm(self):
        for origin in ('', 'https://example.org'):
            response = await self.browser.post(self.url, params={'filename': 'a'},
                                               headers={'Origin': origin}, data=b'x')
            self.assertEqual(response.status, 403)
        for name in ('', '../file', 'a\\b', 'file:stream', 'LPT1.txt', 'aux', 'CON .tmp',
                     'foo*', 'a.', 'a ', 'a\x00b', '💾' * 128):
            with self.subTest(name=name):
                response = await self.browser.post(self.url, params={'filename': name},
                                                   headers=self.headers, data=b'x')
                self.assertEqual(response.status, 400, await response.text())
        response = await self.browser.post(f'/api/vms/{self.other}/files?filename=x', headers=self.headers, data=b'x')
        self.assertEqual(response.status, 409)
        self.assertFalse(self.store.exists())
        self.assertFalse(self.received)

    async def test_rejects_missing_guest_nic_and_outdated_helper_and_cleans_up(self):
        self.nic.return_value = []
        response = await self.browser.post(self.url + '?filename=x', headers=self.headers, data=b'x')
        self.assertEqual(response.status, 409)
        self.nic.return_value = [{'name': 'transfernic', 'type': 'child<e1000e>'}]
        self.bridge_error = 'Unsupported operation'
        response = await self.browser.post(self.url + '?filename=x', headers=self.headers, data=b'x')
        self.assertIn('install.cmd', (await response.json())['error'])
        self.assertNotEqual(response.status, 200)
        self.assertFalse(list(self.store.glob('*')))

    async def test_disk_space_and_vm_replacement_leave_no_staging(self):
        with patch('windows_upload.shutil.disk_usage') as disk:
            disk.return_value.free = 0
            response = await self.browser.post(self.url + '?filename=x', headers=self.headers, data=b'x')
            self.assertEqual(response.status, 507)
            self.assertFalse(self.store.exists())
        publish = transfers.publish

        def restart(*args, **kwargs):
            publish(*args, **kwargs)
            (self.state / 'qmp.sock').rename(self.state / 'old.sock')
            (self.state / 'qmp.sock').touch()

        with patch.object(transfers, 'publish', side_effect=restart):
            response = await self.browser.post(self.url + '?filename=x', headers=self.headers, data=b'x')
            self.assertEqual(response.status, 409)
        self.assertFalse(self.received)
        self.assertFalse(list(self.store.glob('*')))

    async def test_rejects_wrong_direction_reserved_name_and_busy_slot(self):
        incoming = transfers.create('from_vm', store=self.store)
        reserved = transfers.create('to_vm', 'COM¹.txt', 0, store=self.store)
        transfers.publish(reserved, store=self.store)
        for token in (incoming, reserved):
            response = await self.admin.post(self.delivery, json={'transfer_id': token})
            self.assertEqual(response.status, 503)
        with transfers.locked(reserved, exclusive=True, store=self.store):
            response = await self.admin.post(self.delivery, json={'transfer_id': reserved})
            self.assertEqual(response.status, 503)
        self.assertFalse(self.received)

    async def test_mcp_requires_published_vm_specific_slot_and_preserves_it(self):
        token = transfers.create('to_vm', 'note.txt', 2, store=self.store)
        transfers.write_chunk(token, 0, 'aGk=', store=self.store)
        payload = {'transfer_id': token}
        response = await self.admin.post(self.delivery, json=payload)
        self.assertGreaterEqual(response.status, 400)
        self.assertFalse(self.received)
        transfers.publish(token, store=self.store)
        wrong_vm = self.delivery.replace(self.ident, self.other)
        response = await self.admin.post(wrong_vm, json=payload)
        self.assertGreaterEqual(response.status, 400)
        self.assertFalse(self.received)
        response = await self.admin.post(self.delivery, json=payload)
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual((await response.json())['path'], 'C:\\Users\\Test\\Downloads\\note.txt')
        self.assertEqual(self.received[0][-1], b'hi')
        self.assertTrue(transfers.describe(token, store=self.store)['ready'])
        transfers.discard(token, store=self.store)
