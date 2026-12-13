import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))

import hermes_bridge
from hermes import agentmail


class AgentMailKeys(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, AGENTMAIL_API_KEY='fixture-parent'))
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.requests = []
        self.replies = []
        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=lambda **options:
                                      client(transport=httpx.MockTransport(self.upstream), **options)))

    def upstream(self, request):
        self.assertEqual(str(request.url.copy_with(query=None)), agentmail.KEYS_URL)
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    async def test_all_pages_before_one_create_and_scoped_metadata_only(self):
        old = {'api_key_id': 'old', 'name': 'signed', 'type': 'public_key', 'public_key': {'x': 'private'}}
        self.replies.extend([
            httpx.Response(200, json={'api_keys': [], 'next_page_token': 'more+/='}),
            httpx.Response(200, json={'api_keys': [old]}),
            httpx.Response(200, json={'api_key_id': 'new', 'api_key': 'fixture-child', 'name': agentmail.KEY_NAME,
                                      'permissions': {'api_key_read': True, 'message_read': False}}),
        ])
        await agentmail.manage(self.root, 'create')
        self.assertEqual([req.method for req in self.requests], ['GET', 'GET', 'POST'])
        self.assertEqual(self.requests[1].url.params.get('page_token'), 'more+/=')
        self.assertTrue(all(req.headers['Authorization'] == 'Bearer fixture-parent' for req in self.requests))
        self.assertEqual(json.loads(self.requests[-1].content),
                         {'name': agentmail.KEY_NAME, 'permissions': {'api_key_read': True}})
        report = self.output.getvalue()
        self.assertNotIn('fixture-', report)
        self.assertNotIn('private', report)
        before, after = map(json.loads, report.splitlines())
        self.assertEqual(before['api_keys'][0]['api_key_id'], 'old')
        self.assertEqual(after['created']['api_key_id'], 'new')
        path = self.root / 'agentmail.json'
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(path.read_text())['key'], 'fixture-child')

        task = hermes_bridge.scoped_mcp(Mock(), [], [], [])
        self.assertNotIn('agentmail_list_api_keys', [tool.name for tool in await task.list_tools()])
        agentmail.register(task, self.root)
        self.replies.append(httpx.Response(200, json={'api_keys': [
            {'api_key_id': 'new', 'api_key': 'fixture-child', 'prefix': 'private-prefix'},
        ]}))
        result = await task.call_tool('agentmail_list_api_keys', {})
        self.assertEqual(self.requests[-1].headers['Authorization'], 'Bearer fixture-child')
        self.assertIn('new', str(result))
        self.assertNotIn('fixture-child', str(result))
        self.assertNotIn('private-prefix', str(result))

    async def test_list_does_not_issue_a_key(self):
        self.replies.append(httpx.Response(200, json={'api_keys': []}))
        await agentmail.manage(self.root, 'list')
        self.assertEqual([req.method for req in self.requests], ['GET'])
        self.assertEqual(json.loads(self.output.getvalue()), {'api_keys': []})
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_incomplete_listing_fails_before_creation(self):
        self.replies.extend([httpx.Response(200, json={'api_keys': [], 'next_page_token': 'same'}) for _ in range(2)])
        with self.assertRaises(ValueError):
            await agentmail.manage(self.root, 'create')
        self.assertEqual([req.method for req in self.requests], ['GET', 'GET'])
        self.assertFalse((self.root / 'agentmail.pending').exists())

    async def test_rejection_redacts_body_and_ambiguous_failure_blocks_duplicate(self):
        empty_page = httpx.Response(200, json={'api_keys': []})
        self.replies.extend([empty_page, httpx.Response(403, text='sensitive'), empty_page,
                             httpx.ReadTimeout('sensitive'), empty_page])
        with self.assertRaisesRegex(RuntimeError, '403') as rejected:
            await agentmail.manage(self.root, 'create')
        self.assertNotIn('sensitive', str(rejected.exception))
        with self.assertRaisesRegex(RuntimeError, 'POST') as timeout:
            await agentmail.manage(self.root, 'create')
        self.assertNotIn('sensitive', str(timeout.exception))
        with self.assertRaisesRegex(RuntimeError, 'pending'):
            await agentmail.manage(self.root, 'create')
        self.assertEqual([req.method for req in self.requests], ['GET', 'POST', 'GET', 'POST', 'GET'])

    async def test_missing_environment_key_stops_locally(self):
        os.environ.pop('AGENTMAIL_API_KEY')
        with self.assertRaisesRegex(ValueError, 'AGENTMAIL_API_KEY'):
            await agentmail.manage(self.root, 'create')
        self.assertEqual(self.requests, [])
        self.assertEqual(list(self.root.iterdir()), [])

    async def test_unexpected_grants_preserve_secret_without_enabling_it(self):
        self.replies.extend([
            httpx.Response(200, json={'api_keys': []}),
            httpx.Response(200, json={'api_key_id': 'wrong', 'api_key': 'unexpected-secret',
                                      'permissions': {'message_read': True, 'api_key_read': True}}),
        ])
        with self.assertRaises(RuntimeError):
            await agentmail.manage(self.root, 'create')
        self.assertFalse((self.root / 'agentmail.json').exists())
        self.assertEqual(json.loads((self.root / 'agentmail.pending').read_text())['key'], 'unexpected-secret')
        self.assertNotIn('unexpected-secret', self.output.getvalue())
