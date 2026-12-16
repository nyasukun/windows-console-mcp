import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes import mailbox


class Mailbox(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory())) / 'hermes'
        self.path = self.state / 'agentmail-mail.json'
        self.requests = []
        self.response = httpx.Response(200, json={'messages': []})
        self.responses = []

        def handle(request):
            self.requests.append(request)
            if self.responses:
                return self.responses.pop(0)
            if isinstance(self.response, Exception):
                raise self.response
            return self.response

        client = httpx.AsyncClient
        self.enterContext(patch.object(httpx, 'AsyncClient', side_effect=lambda **kw:
                                      client(transport=httpx.MockTransport(handle), **kw)))

    async def test_setup_checks_read_access_without_sending_or_replacing_on_failure(self):
        await mailbox.configure(self.state, 'me+test@agentmail.to', 'am_local')
        self.assertEqual(len(self.requests), 1)
        req = self.requests[0]
        self.assertEqual(req.method, 'GET')
        self.assertEqual(req.url.path, '/v0/inboxes/me+test@agentmail.to/messages')
        self.assertEqual(req.url.params['limit'], '1')
        self.assertEqual(req.headers['authorization'], 'Bearer am_local')
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        saved = self.path.read_bytes()
        self.assertEqual(json.loads(saved), {'inbox_id': 'me+test@agentmail.to', 'key': 'am_local'})
        for bad in [httpx.Response(403, text='private'), httpx.ReadTimeout('private'),
                    httpx.Response(200, json={'error': 'private'})]:
            self.response = bad
            with self.assertRaises((RuntimeError, ValueError)) as error:
                await mailbox.configure(self.state, 'next@agentmail.to', 'am_new')
            self.assertNotIn('private', str(error.exception))
            self.assertNotIn('am_new', str(error.exception))
            self.assertEqual(self.path.read_bytes(), saved)
        self.assertEqual(list(self.state.iterdir()), [self.path])

    async def test_invalid_config_and_management_keys_are_never_used_for_mail(self):
        self.state.mkdir()
        (self.state / 'agentmail.json').write_text('{"key":"management"}')
        for inbox in ('', 'some/../other', 'a@example.org\nb@example.org', 'x@other.org/../abc'):
            with self.assertRaises(ValueError):
                await mailbox.configure(self.state, inbox, 'am_local')
        self.assertFalse(mailbox.status(self.state)['configured'])
        self.path.write_text('{"inbox_id":"me@agentmail.to","key":"wrong"}')
        self.path.chmod(0o644)
        with self.assertRaises(ValueError):
            mailbox.load(self.state)
        self.assertEqual(self.requests, [])

    async def test_safe_paths_results_and_retry_token(self):
        box = mailbox.Mailbox('demo@agentmail.to', 'am_local')
        for ident in ['.', '..', '', 'bad\nheader']:
            with self.assertRaises(ValueError):
                await box.get_message(ident)
        for invalid in ['two@example.org,other@example.org', 'a@example.org\r\nBcc:b@example.org']:
            with self.assertRaises(ValueError):
                await box.send_message([invalid], 'test', 'body')
        with self.assertRaises(ValueError):
            await box.send_message(['user@example.org'], 'bad\nheader', 'test')
        with self.assertRaises(ValueError):
            await box.reply_to_message('msg', 'test', 'bad key')
        self.assertEqual(self.requests, [])
        result = {'message_id': 'one', 'thread_id': 'thread'}
        self.response = httpx.Response(200, json={**result, 'api_key': 'secret'})
        self.assertEqual(await box.reply_to_message('<a+b@test>', 'body', 'request-123'), result)
        request = self.requests[0]
        self.assertIn(b'/messages/%3Ca%2Bb%40test%3E/reply', request.url.raw_path)
        self.assertEqual(request.headers['Idempotency-Key'], 'request-123')
        self.response = httpx.ReadTimeout('secret')
        with self.assertRaisesRegex(RuntimeError, '送信済み'):
            await box.send_message(['user@example.org'], '件名', '本文')
        self.assertEqual(len(self.requests), 2)

    async def test_list_omits_body_and_get_does_not_forward_arbitrary_fields(self):
        box = mailbox.Mailbox('demo@agentmail.to', 'am_local')
        message = {'message_id': '<x>', 'subject': 'test', 'text': 'body', 'headers': {'secret': 'private'}}
        self.response = httpx.Response(200, json={'messages': [message], 'api_key': 'secret'})
        page = await box.list_messages(2)
        self.assertEqual(page['messages'], [{'message_id': '<x>', 'subject': 'test'}])
        self.response = httpx.Response(200, json=message)
        detail = await box.get_message('<x>')
        self.assertNotIn('headers', detail)
        self.assertEqual(detail['text'], 'body')

    async def test_sync_follows_pages_validates_read_access_and_preserves_sender(self):
        sender, other = 'first@example.org', 'second@example.org'
        await mailbox.configure(self.state, sender, 'am_local')
        self.assertEqual(mailbox.status(self.state)['inbox_ids'], [sender])
        self.responses = [
            httpx.Response(200, json={'inboxes': [{'inbox_id': other}], 'next_page_token': 'more+/='}),
            httpx.Response(200, json={'inboxes': [{'inbox_id': sender}, {'inbox_id': other}]}),
        ]
        self.assertEqual(await mailbox.sync_inboxes(self.state), [sender, other])
        self.assertEqual(self.requests[1].url.path, '/v0/inboxes')
        self.assertEqual(self.requests[2].url.params['page_token'], 'more+/=')
        self.assertCountEqual([r.url.path for r in self.requests[3:]], [
            f'/v0/inboxes/{sender}/messages', f'/v0/inboxes/{other}/messages'])
        self.assertTrue(all(r.method == 'GET' for r in self.requests))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.path.read_text()),
                         {'key': 'am_local', 'inbox_id': sender, 'read_inboxes': [other]})
        self.assertEqual(mailbox.status(self.state)['inbox_ids'], [sender, other])

    async def test_sync_never_publishes_a_partial_or_unverified_list(self):
        await mailbox.configure(self.state, 'me@example.org', 'am_local')
        before = self.path.read_bytes()
        first = httpx.Response(200, json={'inboxes': [{'inbox_id': 'me@example.org'},
                                                       {'inbox_id': 'second@example.org'}]})
        repeated = httpx.Response(200, json={'inboxes': [], 'next_page_token': 'loop'})
        denied = httpx.Response(403, text='private')
        for responses in ([denied], [first, self.response, denied], [repeated, repeated],
                          [httpx.Response(200, json={'inboxes': [{'inbox_id': 'bogus'}]})],
                          [httpx.Response(200, json={'inboxes': [{'inbox_id': 'not-me@example.org'}]})]):
            self.responses = responses
            with self.assertRaises((RuntimeError, ValueError)) as error:
                await mailbox.sync_inboxes(self.state)
            self.assertNotIn('private', str(error.exception))
            self.assertEqual(self.path.read_bytes(), before)

    async def test_one_unavailable_inbox_is_reported_without_hiding_other_mail(self):
        box = mailbox.Mailbox('a@example.org', 'am_local', ['b@example.org'])
        self.responses = [
            httpx.Response(200, json={'messages': [{'message_id': 'one'}]}),
            httpx.Response(403, text='private'),
        ]
        page = await box.list_all_messages()
        self.assertEqual(page['count'], 1)
        self.assertEqual(page['messages'][0]['inbox_id'], 'a@example.org')
        self.assertIn('403', page['inboxes'][1]['error'])
        self.assertNotIn('private', str(page))
