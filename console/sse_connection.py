"""Publish the active SSE endpoint and connect to it from the console host."""
import asyncio
import fcntl
import hashlib
from hmac import compare_digest
from ipaddress import IPv4Address, IPv4Network
import json
import os
import ssl
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager, contextmanager
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from mcp import ClientSession
from mcp.client.sse import sse_client

from control_config import SERVICE_STATE


SSE_NETWORKS = tuple(map(IPv4Network, ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16', '127.0.0.0/8')))
MCP_UNAVAILABLE = '公開中の MCP SSE サービスに接続できません。HTTPS 証明書とサービスの状態を確認してください。'


@contextmanager
def publish_sse_connection(url, token_file, token, *, cert_file=None):
    SERVICE_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (SERVICE_STATE / 'sse-connection.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Separate SSE instances may use distinct ports. Show the first one.
            yield
            return
        destination = SERVICE_STATE / 'sse-connection.json'
        with tempfile.NamedTemporaryFile('w', dir=SERVICE_STATE, delete=False) as file:
            try:
                connection = {'url': url, 'pid': os.getpid(), 'token_file': str(token_file.resolve()),
                              'token_hash': hashlib.sha256(token).hexdigest()}
                if cert_file is not None:
                    cert_file = Path(cert_file).resolve()
                    connection.update(cert_file=str(cert_file), cert_hash=hashlib.sha256(cert_file.read_bytes()).hexdigest())
                json.dump(connection, file)
                file.flush()
                os.replace(file.name, destination)
            finally:
                Path(file.name).unlink(missing_ok=True)
        try:
            yield
        finally:
            destination.unlink(missing_ok=True)


def _live_publication():
    try:
        connection = json.loads((SERVICE_STATE / 'sse-connection.json').read_text())
        if type(connection['pid']) is not int or connection['pid'] <= 0:
            return None
        os.kill(connection['pid'], 0)
        return connection
    except (OSError, KeyError, TypeError, json.JSONDecodeError):
        return None


def _verified_token(connection):
    token = Path(connection['token_file']).read_bytes().strip()
    if not compare_digest(hashlib.sha256(token).hexdigest(), connection['token_hash']):
        raise ValueError('トークンが変更されています。SSEサービスを再起動してください。')
    return token.decode('ascii')


def _verified_certificate(connection):
    cert = Path(connection['cert_file']).read_bytes()
    if not compare_digest(hashlib.sha256(cert).hexdigest(), connection['cert_hash']):
        raise ValueError('The published certificate changed')
    return cert


def sse_certificate():
    """Export only the active service's leaf certificate and its DER fingerprint."""
    try:
        connection = _live_publication()
        if connection is None:
            return None
        # The verified PEM file may also contain a private key or a certificate chain.
        leaf = x509.load_pem_x509_certificate(_verified_certificate(connection))
        return leaf.public_bytes(serialization.Encoding.PEM), leaf.fingerprint(hashes.SHA256()).hex()
    except (OSError, KeyError, TypeError, ValueError, OverflowError):
        return None


def sse_connection(reveal=False):
    try:
        connection = _live_publication()
        if connection is None:
            return None
        result = {'url': connection['url']}
        if reveal:
            result['token'] = _verified_token(connection)
        return result
    except (OSError, KeyError, TypeError):
        return None


def _connection_settings():
    connection = _live_publication()
    if connection is None:
        raise ValueError('No active SSE publication')
    url = connection['url']
    address = urlsplit(url)
    ip, port = IPv4Address(address.hostname), address.port
    if (not port or not any(ip in block for block in SSE_NETWORKS)
            or url != f'https://{ip}:{port}/sse'):
        raise ValueError('Invalid SSE endpoint')
    token = _verified_token(connection)
    if len(token) < 32 or any(not 32 < ord(char) < 127 for char in token):
        raise ValueError('Invalid SSE credential')
    cert = _verified_certificate(connection)
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    tls.load_verify_locations(cadata=cert.decode('ascii'))
    tls.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    return url, str(ip), port, token, tls


@asynccontextmanager
async def published_mcp():
    """Yield an initialized MCP session for the active host-side SSE publication."""
    stack = AsyncExitStack()
    finished = False
    try:
        try:
            url, host, port, token, tls = await asyncio.to_thread(_connection_settings)

            async def check_request(request):
                target = request.url
                allowed_route = ((request.method == 'GET' and target.raw_path == b'/sse')
                                 or (request.method == 'POST' and target.path == '/messages/'))
                if ((target.scheme, target.host, target.port or 443) != ('https', host, port)
                        or target.userinfo or not allowed_route):
                    raise RuntimeError(MCP_UNAVAILABLE)

            async def reject_redirect(response):
                # The MCP SDK has its own same-origin redirect handling.
                if response.is_redirect:
                    raise RuntimeError(MCP_UNAVAILABLE)

            def client_factory(**kwargs):
                return httpx.AsyncClient(**kwargs, verify=tls, trust_env=False, follow_redirects=False,
                                         event_hooks={'request': [check_request], 'response': [reject_redirect]})

            async with asyncio.timeout(10):
                streams = await stack.enter_async_context(sse_client(
                    url, headers={'Authorization': 'Bearer ' + token, 'Host': f'{host}:{port}'},
                    httpx_client_factory=client_factory))
                session = await stack.enter_async_context(ClientSession(*streams))
                await session.initialize()
        except Exception:
            raise RuntimeError(MCP_UNAVAILABLE) from None
        yield session
        finished = True
    finally:
        try:
            # Closing without the caller's exception keeps anyio's task groups
            # from wrapping it in an exception group.
            await stack.aclose()
        except Exception:
            if finished:
                raise RuntimeError(MCP_UNAVAILABLE) from None


sse_authority = ContextVar('sse_authority', default=None)


def wss_base():
    if authority := sse_authority.get():
        return f'wss://{authority}'
    if connection := sse_connection():
        return 'wss://' + connection['url'].removeprefix('https://').removesuffix('/sse')
    return None
