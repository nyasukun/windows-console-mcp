"""Exercise the public MCP tools and the selected VM's private HTTP relay together."""
import base64
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import aiohttp
from aiohttp import web
from mcp.shared.memory import create_connected_server_and_client_session

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
import server
import service
from vm_manager import VMManager


class FileExchange(unittest.IsolatedAsyncioTestCase):
    async def test_round_trip_through_selected_vm(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manager = VMManager(state=root / 'state', media=root, legacy_state=root / 'legacy')
        (root / 'fixture.iso').touch()
        template = manager.save_template('Windows', 'fixture.iso', 2, 4096, 64)
        vm = manager.create_vm('Desktop', template['id'])['id']
        other = manager.create_vm('Other', template['id'])['id']
        state = manager.vm_dir(vm)
        running = {}
        for ident in (vm, other):
            manager.vm_dir(ident).mkdir(parents=True)
            (manager.vm_dir(ident) / 'qmp.sock').touch()
            running[manager.vm_container(manager.vm(ident))] = 'running'
        self.enterContext(patch.object(service, 'manager', manager))
        self.enterContext(patch.object(manager, 'statuses', return_value=running))
        self.enterContext(patch.object(server.Monitor, 'command', return_value=[
            {'name': 'transfernic', 'type': 'child<e1000e>'}]))
        control = root / 'control.sock'
        self.enterContext(patch.object(service, 'CONTROL', control))
        runner = web.AppRunner(server.private_app(server.create_app(manager)))
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.UnixSite(runner, str(control)).start()
        connector = aiohttp.UnixConnector(path=str(state / 'transfer-http.sock'))
        guest = await self.enterAsyncContext(aiohttp.ClientSession(connector=connector))
        name = '資料 №1.bin'
        data = bytes(range(256)) * 256
        saved = []

        async def bridge(op, message, vm_state, check_socket):
            self.assertEqual((op, vm_state), ('download', state))
            request = json.loads(message)
            async with guest.get(request['url']) as response:
                response.raise_for_status()
                saved.append(await response.read())
            return 'C:\\Users\\Test\\Downloads\\' + request['name']

        self.enterContext(patch.object(server, 'text_bridge', bridge))
        async with create_connected_server_and_client_session(service.create_mcp()[0]) as client:
            async def call(tool, **args):
                result = await client.call_tool(tool, dict(vm_id=vm, **args))
                self.assertFalse(result.isError, result.content[0].text)
                return json.loads(result.content[0].text)

            token = (await call('file_begin_download', filename=name, size=len(data)))['transfer_id']
            await call('file_write_chunk', transfer_id=token, offset=0, data_base64=base64.b64encode(data).decode())
            await call('file_publish', transfer_id=token)
            wrong = await client.call_tool('file_deliver', dict(vm_id=other, transfer_id=token))
            self.assertTrue(wrong.isError)
            self.assertIn('Unknown transfer', wrong.content[0].text)
            self.assertEqual(saved, [])
            result = await call('file_deliver', transfer_id=token)
            self.assertEqual(result['path'], 'C:\\Users\\Test\\Downloads\\' + name)
            self.assertEqual(saved, [data])
            await call('file_discard', transfer_id=token)

            upload = await call('file_request_upload')
            token = upload['transfer_id']
            form = aiohttp.FormData(quote_fields=False)
            form.add_field('file', saved[0], filename=name)
            async with guest.post(upload['url'], data=form) as response:
                self.assertEqual(response.status, 200, await response.text())
            status = await call('file_status', transfer_id=token)
            self.assertTrue(status['ready'])
            self.assertEqual(status['name'], name)
            received = bytearray()
            while True:
                chunk = await call('file_read_chunk', transfer_id=token, offset=len(received))
                received.extend(base64.b64decode(chunk['data_base64'], validate=True))
                if chunk['eof']:
                    break
            self.assertEqual(received, data)
            await call('file_discard', transfer_id=token)
            async with guest.get(upload['url']) as response:
                self.assertEqual(response.status, 404)
