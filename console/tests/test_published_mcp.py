"""Exercise the published MCP connector against disposable TLS servers."""
import datetime
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import unittest
from unittest.mock import patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from mcp.server.fastmcp import FastMCP
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse, RedirectResponse
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import sse_connection


def make_certificate(directory, address='127.0.0.1'):
    private = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Disposable MCP fixture')])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(private.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=1))
            .not_valid_after(now + datetime.timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(IPv4Address(address))]), critical=False)
            .sign(private, hashes.SHA256()))
    cert_file, key_file = directory / 'public.pem', directory / 'private.pem'
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(private.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
    return cert_file, key_file


class PublishedMcp(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(sse_connection, 'SERVICE_STATE', self.root / 'published'))
        self.token = b'temporary-test-bearer-token-for-tls-connection'
        self.token_file = self.root / 'token'
        self.token_file.write_bytes(self.token + b'\n')
        self.calls = []

    async def start_service(self, *, address='127.0.0.1', redirect=None):
        cert_file, key_file = make_certificate(self.root, address)
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
        mcp = FastMCP('disposable TLS fixture')

        @mcp.tool()
        def sample_tool() -> str:
            return 'fixture'

        delegate = mcp.sse_app()

        async def app(scope, receive, send):
            headers = Headers(scope=scope)
            path = scope['path']
            self.calls.append((scope['method'], path, headers.get('authorization')))
            if headers.get('authorization', '') != 'Bearer ' + self.token.decode():
                await PlainTextResponse('Unauthorized', status_code=401)(scope, receive, send)
            elif redirect and path == '/sse':
                await RedirectResponse(redirect, status_code=307)(scope, receive, send)
            else:
                await delegate(scope, receive, send)

        server = uvicorn.Server(uvicorn.Config(app, log_level='warning', access_log=False, lifespan='off',
                                               ssl_certfile=cert_file, ssl_keyfile=key_file))
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup(sockets=[listener])
        self.addAsyncCleanup(server.shutdown)
        url = f'https://127.0.0.1:{port}/sse'
        self.enterContext(sse_connection.publish_sse_connection(url, self.token_file, self.token, cert_file=cert_file))
        return url, cert_file

    async def test_initialized_session_uses_publication_without_exposing_cert_path(self):
        url, cert_file = await self.start_service()
        connection = json.loads((sse_connection.SERVICE_STATE / 'sse-connection.json').read_text())
        self.assertEqual(connection['cert_file'], str(cert_file))
        self.assertNotIn(self.token.decode(), json.dumps(connection))
        self.assertEqual(sse_connection.sse_connection(), {'url': url})
        self.assertEqual(sse_connection.sse_connection(reveal=True), {'url': url, 'token': self.token.decode()})
        with patch.dict(os.environ, {'HTTPS_PROXY': 'http://127.0.0.1:1', 'NO_PROXY': ''}):
            async with sse_connection.published_mcp() as session:
                self.assertEqual([tool.name for tool in (await session.list_tools()).tools], ['sample_tool'])
        self.assertEqual(self.calls[0][:2], ('GET', '/sse'))
        self.assertTrue(all(request[2] == 'Bearer ' + self.token.decode() for request in self.calls))

    async def test_rejects_same_origin_redirect(self):
        await self.start_service(redirect='/moved')
        with self.assertRaisesRegex(RuntimeError, 'MCP SSE') as failed:
            async with sse_connection.published_mcp():
                self.fail('followed redirect')
        self.assertNotIn(self.token.decode(), str(failed.exception))
        self.assertEqual([(method, path) for method, path, _ in self.calls], [('GET', '/sse')])

    async def test_checks_certificate_identity(self):
        await self.start_service(address='127.0.0.2')
        with self.assertRaisesRegex(RuntimeError, 'MCP SSE'):
            async with sse_connection.published_mcp():
                self.fail('accepted the wrong certificate identity')
        self.assertEqual(self.calls, [])

    async def test_checks_token_hash_before_connecting(self):
        await self.start_service()
        self.token_file.write_bytes(b'changed-credential-for-fixture-only')
        with self.assertRaisesRegex(RuntimeError, 'MCP SSE') as failed:
            async with sse_connection.published_mcp():
                self.fail('accepted a changed token')
        self.assertNotIn('changed-credential', str(failed.exception))
        self.assertEqual(self.calls, [])

    async def test_checks_certificate_hash_before_connecting(self):
        _, cert_file = await self.start_service()
        cert_file.write_bytes(cert_file.read_bytes() + b'\n')
        with self.assertRaisesRegex(RuntimeError, 'MCP SSE'):
            async with sse_connection.published_mcp():
                self.fail('accepted a changed certificate file')
        self.assertEqual(self.calls, [])

    async def test_no_download_for_missing_invalid_or_inactive_certificate(self):
        url = 'https://127.0.0.1:6084/sse'
        cert, key = make_certificate(self.root)
        for path in (None, key):
            with (self.subTest(path=path),
                  sse_connection.publish_sse_connection(url, self.token_file, self.token, cert_file=path)):
                self.assertIsNone(sse_connection.sse_certificate())
        with sse_connection.publish_sse_connection(url, self.token_file, self.token, cert_file=cert):
            with patch.object(os, 'kill', side_effect=ProcessLookupError):
                self.assertIsNone(sse_connection.sse_certificate())
            cert.unlink()
            self.assertIsNone(sse_connection.sse_certificate())

    async def test_preserves_caller_exception(self):
        await self.start_service()
        reason = ValueError('caller error')
        with self.assertRaises(ValueError) as failed:
            async with sse_connection.published_mcp() as session:
                await session.list_tools()
                raise reason
        self.assertIs(failed.exception, reason)

    async def test_rejects_non_lan_publication(self):
        cert_file, _ = make_certificate(self.root)
        for url in ('http://127.0.0.1:6084/sse', 'https://192.0.2.1:6084/sse', 'https://localhost:6084/sse'):
            with (self.subTest(url=url), patch.object(sse_connection, 'sse_client') as connect,
                  sse_connection.publish_sse_connection(url, self.token_file, self.token, cert_file=cert_file)):
                with self.assertRaisesRegex(RuntimeError, 'MCP SSE'):
                    async with sse_connection.published_mcp():
                        self.fail('accepted a disallowed address')
                connect.assert_not_called()
