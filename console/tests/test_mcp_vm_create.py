import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
import service


class VMCreationTool(unittest.IsolatedAsyncioTestCase):
    async def test_optional_review_fields_reach_manager_through_mcp(self):
        server = FastMCP('VM creation test')
        server.add_tool(service.vm_create)
        args = {'name': 'Demo', 'template_id': 'test-template'}
        with patch.object(service.manager, 'create_vm', return_value={'id': 'test-vm'}) as create:
            await server.call_tool('vm_create', args)
            create.assert_called_once_with('Demo', 'test-template', None, None, False,
                                           username=None, template_revision=None)
            create.reset_mock()
            await server.call_tool('vm_create', dict(args, username='LUNA', template_revision='a' * 64))
            create.assert_called_once_with('Demo', 'test-template', None, None, False,
                                           username='LUNA', template_revision='a' * 64)
