import sys
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from mcp.shared.memory import create_connected_server_and_client_session

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]

import service
from hermes.webapp_tools import WebappTools
from vm_manager import template_fingerprint


class WebappRelay(unittest.IsolatedAsyncioTestCase):
    @asynccontextmanager
    async def connect(self):
        self.context = Mock(return_value={'current_endpoint_id': 'a' * 12, 'recent_turns': [{'caller': '続けて'}]})
        self.propose = Mock(return_value='http://127.0.0.1:6083/vms/#review-demo')
        self.template = dict(id='demo', image_id='iso', name='Windows', vcpus=2, ram_mib=4096, disk_gib=64)
        with patch.object(service, 'manager') as self.manager:
            self.manager.overview.return_value = dict(images=[{'id': 'iso'}], templates=[self.template])
            async with (
                create_connected_server_and_client_session(service.create_mcp()[0]) as published,
                create_connected_server_and_client_session(WebappTools(published, self.context, self.propose)) as client,
            ):
                yield published, client

    async def test_context_is_local_and_current_while_inventory_is_relayed(self):
        async with self.connect() as (published, client):
            upstream = {t.name for t in (await published.list_tools()).tools}
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertEqual(set(tools) - upstream, {'windows_console_context'})
            self.assertTrue(upstream <= tools.keys())
            self.assertTrue(tools['windows_console_context'].annotations.readOnlyHint)
            self.assertIn('review_url', tools['vm_create'].description)
            for context in (self.context.return_value, {'current_vm_id': 'b' * 12, 'recent_turns': []}):
                self.context.return_value = context
                reply = await client.call_tool('windows_console_context', {})
                self.assertEqual(reply.structuredContent, context)
            self.manager.overview.assert_not_called()
            inventory = await client.call_tool('vm_inventory', {})
            self.assertFalse(inventory.isError)
            self.assertEqual(inventory, await published.call_tool('vm_inventory', {}))

    async def test_vm_create_returns_only_a_human_review_link_and_summary(self):
        async with self.connect() as (_, client):
            reply = await client.call_tool('vm_create', dict(name='Test', template_id='demo', username='L U N A'))
            self.assertFalse(reply.isError, reply.content)
            data = reply.structuredContent
            self.assertEqual(data['status'], 'awaiting_user_review')
            self.assertEqual(data['review_url'], self.propose.return_value)
            self.assertTrue(data['instruction'])
            self.assertNotIn('templates', data)
            self.propose.assert_called_once()
            draft, = self.propose.call_args.args
            self.assertEqual(draft['username'], 'LUNA')
            self.assertEqual(draft['templates'][0]['revision'], template_fingerprint(self.template))
            self.manager.create_vm.assert_not_called()

    async def test_invalid_drafts_and_failed_callbacks_do_not_create_or_expose_secrets(self):
        async with self.connect() as (_, client):
            invalid = await client.call_tool('vm_create', dict(name='Test', template_id='missing'))
            self.assertTrue(invalid.isError)
            self.propose.assert_not_called()
            self.context.side_effect = self.propose.side_effect = RuntimeError('private fixture')
            for tool, args in [('windows_console_context', {}), ('vm_create', dict(name='Test', template_id='demo'))]:
                result = await client.call_tool(tool, args)
                self.assertTrue(result.isError)
                self.assertNotIn('private fixture', str(result.content))
            self.manager.create_vm.assert_not_called()
