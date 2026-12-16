"""Exercise the published mailbox tools with a private fixture and no network."""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import httpx
from mcp.shared.memory import create_connected_server_and_client_session

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]

import hermes_bridge
import service


INBOX = 'test@agentmail.to'
SECOND = 'second@example.org'
KEY = 'am_fixture'
MESSAGE = '<fixture+1@example.org>'


class AgentMailMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hermes_bridge, 'STATE', root))
        self.enterContext(patch.dict(os.environ, AGENTMAIL_API_KEY='am_parent'))
        # The org-key metadata tool's credential must never enable mailbox access.
        org = root / 'agentmail.json'
        org.write_text(json.dumps({'key': 'am_metadata'}))
        org.chmod(0o600)
        self.config = root / 'agentmail-mail.json'
        self.requests = []
        self.responses = []
        self.routes = {}
        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=lambda **options:
                                      client(transport=httpx.MockTransport(self.upstream), **options)))

    def upstream(self, request):
        self.requests.append(request)
        route = (request.url.path, request.url.params.get('page_token'))
        if route in self.routes:
            return httpx.Response(200, json=self.routes[route])
        return self.responses.pop(0)

    def configure(self, mode=0o600, *, read_inboxes=None):
        config = {'key': KEY, 'inbox_id': INBOX}
        if read_inboxes is not None:
            config['read_inboxes'] = read_inboxes
        self.config.write_text(json.dumps(config))
        self.config.chmod(mode)

    def connect(self):
        return create_connected_server_and_client_session(service.create_mcp()[0])

    async def call(self, client, name, *, error=False, **args):
        result = await client.call_tool(name, args)
        serialized = result.model_dump_json()
        self.assertNotIn('Unknown tool:', serialized)
        for secret in (KEY, 'am_parent', 'am_metadata'):
            self.assertNotIn(secret, serialized)
        self.assertEqual(result.isError, error, result.content)
        return result if error else result.structuredContent

    async def test_unconfigured_does_not_fall_back_to_other_credentials(self):
        async with self.connect() as client:
            status = await self.call(client, 'agentmail_status')
            self.assertIs(status['configured'], False)
            await self.call(client, 'agentmail_list_messages', error=True)
            await self.call(client, 'agentmail_send_message', to=['test@example.org'],
                            subject='Fixture', text='Do not send', error=True)
        self.assertEqual(self.requests, [])
        self.assertFalse(self.config.exists())

    async def test_mailbox_requires_private_configuration(self):
        self.configure(mode=0o644)
        async with self.connect() as client:
            await self.call(client, 'agentmail_list_messages', error=True)
        self.assertEqual(self.requests, [])

    async def test_same_session_picks_up_setup_and_removal(self):
        self.responses.append(httpx.Response(200, json={'messages': []}))
        async with self.connect() as client:
            self.assertFalse((await self.call(client, 'agentmail_status'))['configured'])
            self.configure()
            page = await self.call(client, 'agentmail_list_messages')
            self.assertEqual(page['messages'], [])
            self.config.unlink()
            await self.call(client, 'agentmail_list_messages', error=True)
        self.assertEqual([dict(r.url.params) for r in self.requests], [{'limit': '20'}])

    async def test_published_tools_default_to_the_sender_inbox(self):
        self.configure(read_inboxes=[SECOND])
        header = dict(message_id=MESSAGE, thread_id='thread', inbox_id=INBOX, subject='受信テスト')
        sent = dict(message_id='sent', thread_id='new-thread')
        reply = dict(message_id='reply', thread_id='thread')
        outgoing = dict(to=['one@example.org', 'two@example.org'], subject='送信テスト', text='本文')
        self.responses.extend([
            httpx.Response(200, json={'messages': [header], 'next_page_token': 'next+/='}),
            httpx.Response(200, json={**header, 'text': 'こんにちは'}),
            httpx.Response(200, json=sent),
            httpx.Response(200, json=reply),
        ])
        async with self.connect() as client:
            tools = {t.name: t for t in (await client.list_tools()).tools}
            self.assertNotIn('agentmail_list_api_keys', tools)
            for name in ('status', 'list_messages', 'list_all_messages', 'get_message',
                         'send_message', 'reply_to_message'):
                tool = tools['agentmail_' + name]
                properties = tool.inputSchema['properties']
                self.assertTrue({'key', 'api_key'}.isdisjoint(properties))
                self.assertEqual('inbox_id' in properties, name not in ('status', 'list_all_messages'))
                self.assertNotIn('inbox_id', tool.inputSchema.get('required', []))
                self.assertNotIn(KEY, tool.model_dump_json())
                sends_mail = name in ('send_message', 'reply_to_message')
                self.assertIs(tool.annotations.readOnlyHint, not sends_mail)
                if sends_mail:
                    self.assertTrue(tool.annotations.destructiveHint)
                    self.assertFalse(tool.annotations.idempotentHint)
            params = tools['agentmail_list_all_messages'].inputSchema['properties']
            self.assertEqual(params['limit_per_inbox']['default'], 20)
            self.assertNotIn('page_token', params)
            status = await self.call(client, 'agentmail_status')
            self.assertIs(status['configured'], True)
            self.assertEqual(status['inbox_id'], INBOX)
            self.assertEqual(self.requests, [])
            page = await self.call(client, 'agentmail_list_messages', limit=3,
                                   page_token='prev+/=', labels=['inbox', 'unread'])
            self.assertEqual(page['messages'][0]['message_id'], MESSAGE)
            self.assertEqual(page['next_page_token'], 'next+/=')
            message = await self.call(client, 'agentmail_get_message', message_id=MESSAGE)
            self.assertEqual(message['text'], 'こんにちは')
            self.assertEqual(await self.call(client, 'agentmail_send_message', **outgoing), sent)
            self.assertEqual(await self.call(client, 'agentmail_reply_to_message',
                                             message_id=MESSAGE, text='返信'), reply)
        base = f'/v0/inboxes/{INBOX}/messages'
        self.assertEqual([(r.method, r.url.path) for r in self.requests], [
            ('GET', base), ('GET', f'{base}/{MESSAGE}'),
            ('POST', f'{base}/send'), ('POST', f'{base}/{MESSAGE}/reply'),
        ])
        for request in self.requests:
            self.assertEqual((request.url.scheme, request.url.host), ('https', 'api.agentmail.to'))
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)
        listing, _, send, respond = self.requests
        self.assertEqual(listing.url.params['limit'], '3')
        self.assertEqual(listing.url.params['page_token'], 'prev+/=')
        self.assertEqual(listing.url.params.get_list('labels'), ['inbox', 'unread'])
        self.assertEqual(json.loads(send.content), outgoing)
        self.assertEqual(json.loads(respond.content), {'text': '返信'})

    async def test_merged_mail_keeps_duplicate_ids_and_independent_page_tokens(self):
        self.configure(read_inboxes=[SECOND])
        primary = f'/v0/inboxes/{INBOX}/messages'
        secondary = f'/v0/inboxes/{SECOND}/messages'
        token = 'second+/='
        self.routes = {
            (primary, None): {'messages': [
                {'message_id': MESSAGE, 'timestamp': '2026-01-02T00:00:00Z'},
            ], 'next_page_token': 'first'},
            (secondary, None): {'messages': [
                {'message_id': MESSAGE, 'timestamp': '2026-01-03T00:00:00Z'},
                {'message_id': 'old', 'timestamp': '2026-01-01T00:00:00Z'},
            ], 'next_page_token': token},
            (secondary, token): {'messages': [{'message_id': 'older'}]},
            (f'{secondary}/{MESSAGE}', None): {'message_id': MESSAGE, 'inbox_id': SECOND, 'text': 'Second copy'},
        }
        async with self.connect() as client:
            status = await self.call(client, 'agentmail_status')
            self.assertEqual(status['inbox_id'], INBOX)
            self.assertEqual(status['inbox_ids'], [INBOX, SECOND])
            self.assertEqual(self.requests, [])
            merged = await self.call(client, 'agentmail_list_all_messages', limit_per_inbox=2, labels=['unread'])
            self.assertEqual([(m['inbox_id'], m['message_id']) for m in merged['messages']],
                             [(SECOND, MESSAGE), (INBOX, MESSAGE), (SECOND, 'old')])
            self.assertCountEqual(merged['inboxes'], [
                {'inbox_id': INBOX, 'count': 1, 'next_page_token': 'first'},
                {'inbox_id': SECOND, 'count': 2, 'next_page_token': token},
            ])
            self.assertCountEqual([r.url.path for r in self.requests], [primary, secondary])
            for request in self.requests:
                self.assertEqual(dict(request.url.params), {'limit': '2', 'labels': 'unread'})
            second = next(box for box in merged['inboxes'] if box['inbox_id'] == SECOND)
            page = await self.call(client, 'agentmail_list_messages', inbox_id=SECOND,
                                   page_token=second['next_page_token'])
            self.assertEqual(page['messages'][0]['message_id'], 'older')
            message = await self.call(client, 'agentmail_get_message', inbox_id=SECOND, message_id=MESSAGE)
            self.assertEqual(message['text'], 'Second copy')
        self.assertEqual(len(self.requests), 4)
        for request in self.requests:
            self.assertEqual(request.method, 'GET')
            self.assertEqual(request.headers['authorization'], 'Bearer ' + KEY)

    async def test_unconfigured_inbox_rejected_before_request(self):
        self.configure(read_inboxes=[SECOND])
        async with self.connect() as client:
            self.assertTrue((await self.call(client, 'agentmail_status'))['configured'])
            unknown = 'other@example.org'
            await self.call(client, 'agentmail_list_messages', inbox_id=unknown, error=True)
            await self.call(client, 'agentmail_get_message', inbox_id=unknown, message_id=MESSAGE, error=True)
        self.assertEqual(self.requests, [])

    async def test_read_only_inbox_cannot_silently_send_as_primary(self):
        self.configure(read_inboxes=[SECOND])
        async with self.connect() as client:
            await self.call(client, 'agentmail_send_message', inbox_id=SECOND, to=['test@example.org'],
                            subject='Fixture', text='Do not send', error=True)
            await self.call(client, 'agentmail_reply_to_message', inbox_id=SECOND, message_id=MESSAGE,
                            text='Do not send', error=True)
        self.assertEqual(self.requests, [])

    async def test_upstream_rejection_does_not_expose_raw_error_or_retry_send(self):
        self.configure()
        self.responses.append(httpx.Response(403, text='private-error ' + KEY))
        async with self.connect() as client:
            failure = await self.call(client, 'agentmail_send_message', to=['test@example.org'],
                                      subject='Fixture', text='Do not send', error=True)
        self.assertEqual([r.method for r in self.requests], ['POST'])
        self.assertIn('403', failure.content[0].text)
        self.assertNotIn('private-error', failure.model_dump_json())
