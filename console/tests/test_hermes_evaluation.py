import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes import evaluation


class HermesEvaluation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.provider = object()
        self.get_provider = self.enterContext(patch.object(
            evaluation.hermes_bridge, 'inference_provider', return_value=self.provider))
        self.run = self.enterContext(patch.object(evaluation.hermes_bridge, 'run_voice'))
        self.skill = '---\nname: windows-console\n---\nTest skill'
        published = FastMCP('Fixture')

        @published.tool()
        async def vm_inventory() -> dict:
            self.fail('The source inventory must never be read')

        @published.tool()
        async def vm_create(name: str, template_id: str, username: str | None = None) -> dict:
            """Create a Windows machine."""
            self.fail('The source operation must never be called')

        @published.tool()
        async def console_cli(line: str) -> str:
            self.fail('Console input must never be sent')

        @published.tool()
        async def browser_tabs(endpoint_id: str) -> list[dict]:
            self.fail('A browser must never be queried')

        self.catalog = await published.list_tools()

    async def test_voice_context_and_schema_match_without_live_operations(self):
        transcript = 'Windows を作成して'

        async def infer(provider, prompt, mcp, *, skill):
            self.assertIs(provider, self.provider)
            self.assertEqual(skill, self.skill)
            self.assertTrue(prompt.startswith(evaluation.INSTRUCTIONS))
            self.assertEqual(json.loads(prompt[len(evaluation.INSTRUCTIONS):]), {
                'current_caller': transcript, 'recent_turns': [], 'pending_vm': None, 'previous_live_reply': '',
            })
            async with create_connected_server_and_client_session(mcp) as client:
                self.assertEqual((await client.list_tools()).tools, self.catalog)
                inventory = (await client.call_tool('vm_inventory', {})).structuredContent
                self.assertEqual(inventory['templates'][0]['name'], 'Windows 11')
                self.assertEqual({item['kind'] for item in inventory['endpoints']}, {'linux', 'browser', 'android'})
                result = await client.call_tool('vm_create', {
                    'name': 'private-name', 'template_id': inventory['templates'][0]['id'], 'username': 'private-user',
                })
                self.assertFalse(result.structuredContent['executed'])
                self.assertEqual((await client.call_tool('vm_inventory', {})).structuredContent, inventory)
            return '確認してください。'

        self.run.side_effect = infer
        result = await evaluation.evaluate(self.catalog, transcript, self.skill, 'vm_create')
        self.assertTrue(result['passed'])
        self.assertEqual(result['answer'], '確認してください。')
        self.assertEqual([a['tool'] for a in result['actions']], ['vm_inventory', 'vm_create', 'vm_inventory'])
        self.assertEqual(result['actions'][1]['fields'], ['name', 'template_id', 'username'])
        self.assertNotIn('private-', json.dumps(result))

    async def test_string_and_list_responses_match_published_schemas(self):
        async def infer(provider, prompt, mcp, *, skill):
            async with create_connected_server_and_client_session(mcp) as client:
                command = await client.call_tool('console_cli', {'line': 'private-command'})
                self.assertNotIn('private-command', str(command))
                self.assertFalse(command.isError)
                tabs = await client.call_tool('browser_tabs', {'endpoint_id': '300000000001'})
                self.assertEqual(tabs.structuredContent, {'result': []})
            return '終了'

        self.run.side_effect = infer
        result = await evaluation.evaluate(self.catalog, 'example', self.skill, 'vm_create')
        self.assertFalse(result['passed'])
        self.assertNotIn('private-', json.dumps(result))

    async def test_invalid_attempt_does_not_pass_or_echo_input(self):
        async def infer(provider, prompt, mcp, *, skill):
            with self.assertRaises(ValueError) as error:
                await mcp.call_tool('vm_create', {'name': 'private-name', 'private-field': 'private-value'})
            self.assertNotIn('private-', str(error.exception))
            with self.assertRaises(ValueError):
                await mcp.call_tool('private-unknown', {})
            await mcp.call_tool('console_cli', {'line': 'private-command'})
            return '終了'

        self.run.side_effect = infer
        result = await evaluation.evaluate(self.catalog, 'example', self.skill, 'vm_create')
        self.assertFalse(result['passed'])
        self.assertEqual(result['actions'][0], {'tool': 'vm_create', 'fields': ['name'], 'valid': False})
        self.assertNotIn('private-', json.dumps(result))

    async def test_no_expected_tool_and_no_actions(self):
        self.run.return_value = 'こんにちは'
        result = await evaluation.evaluate(self.catalog, 'こんにちは', self.skill)
        self.assertIsNone(result['passed'])
        self.assertEqual(result['actions'], [])

    async def test_reviewed_vm_arguments_can_be_checked_without_returning_values(self):
        async def infer(provider, prompt, mcp, *, skill):
            reply = await mcp.call_tool('vm_create', {
                'name': 'Demo', 'template_id': '100000000001', 'username': 'L U N A'})
            self.assertEqual(reply['status'], 'awaiting_user_review')
            self.assertFalse(reply['executed'])
            return '確認してください。'

        self.run.side_effect = infer
        for expected, passed in [('LUNA', True), ('wrong', False)]:
            result = await evaluation.evaluate(self.catalog, '発音を確認', self.skill, 'vm_create',
                                               expected_arguments={'username': expected})
            self.assertIs(result['passed'], passed)
            self.assertNotIn(expected, json.dumps(result))
            self.assertNotIn('L U N A', json.dumps(result))

    async def test_invalid_expected_fields_rejected_before_inference(self):
        for tool, fields in [(None, {'name': 'Demo'}), ('vm_create', {'unknown': 'Demo'})]:
            with self.assertRaises(ValueError):
                await evaluation.evaluate(self.catalog, 'example', self.skill, tool, expected_arguments=fields)
        self.get_provider.assert_not_called()

    async def test_bad_inputs_rejected_before_inference(self):
        for prompt, skill, expected in [(' ', self.skill, None), ('test', '', None), ('test', self.skill, 'missing')]:
            with self.assertRaises(ValueError):
                await evaluation.evaluate(self.catalog, prompt, skill, expected)
        self.get_provider.assert_not_called()
        self.run.assert_not_called()
