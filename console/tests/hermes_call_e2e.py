"""Temporary authenticated HTTPS MCP fixture for native Hermes chat and calls."""
import asyncio
from contextlib import asynccontextmanager
from ipaddress import IPv4Interface
import json
import logging
from pathlib import Path
import socket
import ssl
import sys
from unittest.mock import patch

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / 'console'), str(ROOT / 'console/mcp')]
import sse
import sse_connection
from console.tests.test_published_mcp import make_certificate

TOKEN = b'temporary-local-mcp-token-for-hermes-browser-fixture'


@asynccontextmanager
async def published_fixture(state, upstream):
    calls = []
    token = TOKEN
    cert_file, key_file = make_certificate(state)
    token_file = state / 'mcp-token'
    token_file.write_bytes(token + b'\n')
    token_file.chmod(0o600)
    address = IPv4Interface('127.0.0.1/8')
    with socket.socket() as listener:
        listener.bind((str(address.ip), 0))
        port = listener.getsockname()[1]
        app = sse.application(address, port, token)

        async def tracked_app(scope, receive, send):
            body = bytearray()

            async def tracked_receive():
                message = await receive()
                if scope.get('path') == '/messages/' and message['type'] == 'http.request':
                    body.extend(message.get('body', b''))
                    if not message.get('more_body'):
                        request = json.loads(body)
                        if request.get('method') == 'tools/call':
                            calls.append(request['params'])
                return message

            await app(scope, tracked_receive, send)

        server = uvicorn.Server(uvicorn.Config(tracked_app, log_level='warning', access_log=False, lifespan='off',
                                               ssl_certfile=cert_file, ssl_keyfile=key_file, proxy_headers=False))
        server.config.load()
        server.lifespan = server.config.lifespan_class(server.config)
        await server.startup(sockets=[listener])
        url = f'https://{address.ip}:{port}/sse'

        # Only the authenticated, pinned TLS client may reach a real socket.
        # Every inference and voice request goes to the in-process fixture.
        client = httpx.AsyncClient
        transport = httpx.MockTransport(upstream)

        def client_factory(**kwargs):
            if isinstance(kwargs.get('verify'), ssl.SSLContext):
                assert kwargs['headers']['Authorization'] == 'Bearer ' + token.decode()
                assert kwargs['headers']['Host'] == f'{address.ip}:{port}'
                return client(**kwargs)
            return client(transport=transport, **kwargs)

        try:
            with (patch.object(sse_connection, 'SERVICE_STATE', state / 'publication'),
                  sse_connection.publish_sse_connection(url, token_file, token, cert_file=cert_file),
                  patch.object(httpx, 'AsyncClient', side_effect=client_factory)):
                yield calls
        finally:
            await server.shutdown()


if __name__ == '__main__':
    # Keep the previous call test command running the native Talk to Hermes path.
    from console.tests.hermes_webapp_e2e import main
    logging.disable(logging.INFO)
    asyncio.run(main())
