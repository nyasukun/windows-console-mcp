"""Authenticated MCP over HTTPS (SSE and Streamable HTTP) and browser debugging."""
import argparse
import re
from hmac import compare_digest
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path
from urllib.parse import parse_qs

import aiohttp
import grpc
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse

from service import create_session, manager
from endpoint_access import browser_debug_path, chrome_client
from stream_utils import until_closed
import endpoint_media as media
from sse_connection import SSE_NETWORKS, publish_sse_connection, sse_authority


SSH_FORWARD_HOST = '127.0.0.1:16084'


class ConsoleSessions(Server):
    """Give each HTTP session its own screen stream, subscriptions and cleanup."""

    async def run(self, read_stream, write_stream, initialization_options, **kwargs):
        # create_session supplies the same initialization options as stdio and
        # legacy SSE, including resource subscriptions for the live screen.
        await create_session()(read_stream, write_stream)


def application(address, port, token):
    # SSH forwards the TLS stream unchanged, including the client's local Host.
    hosts = [f'{address.ip}:{port}', SSH_FORWARD_HOST]
    security = TransportSecuritySettings(
        allowed_hosts=hosts, allowed_origins=[f'https://{host}' for host in hosts])
    transport = SseServerTransport('/messages/', security_settings=security)
    lan = address.network
    authorization = b'Bearer ' + token
    http = StreamableHTTPSessionManager(ConsoleSessions('Windows VM Console'), security_settings=security)
    lifecycle = Starlette(lifespan=lambda _: http.run())

    async def proxy_cdp(scope, receive, send):
        match = re.fullmatch(r'/cdp/([0-9a-f]{12})(/devtools/browser/[a-fA-F0-9-]+)', scope['path'])
        accepted = False
        disconnected = False
        try:
            if not match:
                return
            endpoint_id, path = match.groups()
            if (await receive())['type'] != 'websocket.connect':
                return
            async with chrome_client(manager, endpoint_id) as client:
                if path != await browser_debug_path(client):
                    return
                async with client.ws_connect(path, max_msg_size=128 * 1024**2) as chrome:
                    await send({'type': 'websocket.accept'})
                    accepted = True

                    async def forward_to_chrome():
                        nonlocal disconnected
                        while True:
                            message = await receive()
                            if message['type'] == 'websocket.disconnect':
                                disconnected = True
                                return
                            if message.get('text') is not None:
                                await chrome.send_str(message['text'])

                    async def forward_to_agent():
                        async for message in chrome:
                            if message.type == aiohttp.WSMsgType.TEXT:
                                await send({'type': 'websocket.send', 'text': message.data})

                    await until_closed(forward_to_agent, forward_to_chrome)
        except (ValueError, KeyError, OSError, aiohttp.ClientError, TimeoutError):
            pass
        finally:
            if not disconnected:
                await send({'type': 'websocket.close', 'code': 1000 if accepted else 1008})

    async def proxy_media(scope, receive, send):
        match = re.fullmatch(r'/media/([0-9a-f]{12})/(speaker|microphone|camera)', scope['path'])
        disconnected = False
        accepted = False
        close_code = 1008

        async def incoming():
            nonlocal disconnected
            while True:
                event = await receive()
                if event['type'] == 'websocket.disconnect':
                    disconnected = True
                    return
                if event.get('bytes') is None:
                    raise ValueError('Send binary frames')
                yield event['bytes']

        async def accept():
            nonlocal accepted
            await send({'type': 'websocket.accept'})
            accepted = True

        async def send_pcm(data):
            await send({'type': 'websocket.send', 'bytes': data})

        try:
            if not match or (await receive())['type'] != 'websocket.connect':
                return
            endpoint_id, channel = match.groups()
            query = parse_qs(scope.get('query_string', b'').decode('ascii'), keep_blank_values=True)
            await media.serve(manager, endpoint_id, channel, facing=query.get('facing', [None])[0],
                              tab_id=query.get('tab_id', [None])[0],
                              site_origin=query.get('site_origin', [None])[0], accept=accept,
                              incoming=incoming, send=send_pcm)
            close_code = 1000
        except ValueError as exc:
            if not accepted and 'websocket.http.response' in scope.get('extensions', {}):
                disconnected = True
                await PlainTextResponse(str(exc), status_code=503)(scope, receive, send)
        except (OSError, grpc.RpcError, aiohttp.ClientError, TimeoutError):
            pass
        finally:
            if not disconnected:
                await send({'type': 'websocket.close', 'code': close_code})

    async def app(scope, receive, send):
        if scope['type'] == 'lifespan':
            return await lifecycle(scope, receive, send)
        if scope['type'] not in ('http', 'websocket'):
            return
        headers = Headers(scope=scope)
        host = headers.get('host')
        origin = headers.get('origin')
        allowed_host = (IPv4Address(scope['client'][0]) in lan and host in hosts
                        and origin in (None, f'https://{host}'))
        allowed_token = compare_digest(headers.get('authorization', '').encode('latin-1'), authorization)
        if scope['type'] == 'websocket':
            if allowed_host and allowed_token:
                proxy = proxy_media if scope['path'].startswith('/media/') else proxy_cdp
                await proxy(scope, receive, send)
            else:
                await send({'type': 'websocket.close', 'code': 1008})
            return
        if not allowed_host:
            response = PlainTextResponse('Forbidden', status_code=403)
        elif not allowed_token:
            response = PlainTextResponse('Unauthorized', status_code=401,
                                         headers={'WWW-Authenticate': 'Bearer'})
        elif scope['path'] in ('/mcp', '/sse'):
            session_authority = sse_authority.set(host)
            try:
                # Keep old URLs valid when an OpenCode update switches from
                # GET /sse to a Streamable HTTP initialize POST on the same URL.
                if scope['path'] == '/sse' and scope['method'] == 'GET' and 'mcp-session-id' not in headers:
                    async with transport.connect_sse(scope, receive, send) as streams:
                        await create_session()(*streams)
                else:
                    await http.handle_request(scope, receive, send)
            finally:
                sse_authority.reset(session_authority)
            return
        elif scope['path'] == '/messages/' and scope['method'] == 'POST':
            await transport.handle_post_message(scope, receive, send)
            return
        else:
            response = PlainTextResponse('Not found', status_code=404)
        await response(scope, receive, send)

    return app


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bind', required=True, type=IPv4Interface, help='IPv4 address and LAN prefix')
    parser.add_argument('--port', type=int, default=6084)
    parser.add_argument('--token-file', required=True, type=Path)
    parser.add_argument('--cert', required=True)
    parser.add_argument('--key', required=True)
    args = parser.parse_args()
    if not any(args.bind.network.subnet_of(block) for block in SSE_NETWORKS):
        parser.error('--bind must be inside a private IPv4 or loopback subnet')
    token = args.token_file.read_bytes().strip()
    if len(token) < 32 or not token.isascii() or any(byte <= 32 or byte >= 127 for byte in token):
        parser.error('Use a random ASCII bearer token of at least 32 characters')
    url = f'https://{args.bind.ip}:{args.port}/sse'
    with publish_sse_connection(url, args.token_file, token, cert_file=args.cert):
        uvicorn.run(application(args.bind, args.port, token), host=str(args.bind.ip), port=args.port,
                    ssl_certfile=args.cert, ssl_keyfile=args.key, proxy_headers=False,
                    access_log=False, lifespan='on', ws='websockets-sansio',
                    ws_max_size=32 * 1024**2, timeout_graceful_shutdown=5)


if __name__ == '__main__':
    main()
