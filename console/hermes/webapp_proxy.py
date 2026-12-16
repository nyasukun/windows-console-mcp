"""Serve each native Webapp on the console port with its own browser origin."""
import asyncio
from contextlib import suppress

from aiohttp import ClientError, ClientSession, ClientTimeout, DummyCookieJar, UnixConnector, WSMsgType, web
from multidict import CIMultiDict
from yarl import URL

from hermes.webapp import PROFILES, pinned_socket

HOP = {'connection', 'keep-alive', 'proxy-authenticate', 'proxy-authorization',
       'te', 'trailer', 'transfer-encoding', 'upgrade'}


def headers_without_hops(headers, *, outgoing):
    drop = HOP | {item.strip().lower() for value in headers.getall('Connection', []) for item in value.split(',')}
    if outgoing:
        drop.update({'host', 'origin', 'referer', 'cookie', 'forwarded', 'x-real-ip',
                     'content-encoding', 'content-length'})
    else:
        drop.add('set-cookie')
    return CIMultiDict((name, value) for name, value in headers.items()
                        if name.lower() not in drop and not name.lower().startswith(('x-forwarded-', 'sec-websocket-')))


async def relay(source, destination):
    async for message in source:
        if message.type == WSMsgType.TEXT:
            await destination.send_str(message.data)
        elif message.type == WSMsgType.BINARY:
            await destination.send_bytes(message.data)


async def websocket(request, client, url, headers):
    protocols = [p.strip() for p in request.headers.get('Sec-WebSocket-Protocol', '').split(',') if p.strip()]
    async with client.ws_connect(url, headers=headers, protocols=protocols, max_msg_size=32 << 20) as upstream:
        browser = web.WebSocketResponse(protocols=[upstream.protocol] if upstream.protocol else [],
                                        max_msg_size=32 << 20)
        await browser.prepare(request)
        tasks = [asyncio.create_task(relay(browser, upstream)), asyncio.create_task(relay(upstream, browser))]
        try:
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            with suppress(ConnectionError):
                await browser.close(code=upstream.close_code or 1000)
        return browser


def embedded_page(request, response, headers, parent):
    # Only the two native UI documents may be framed, only on the console
    # which issued this profile's ticket. Preserve script nonces and hashes.
    if (request.path not in ('/webapp/launch', '/') or request.method != 'GET'
            or response.status != 200 or response.content_type != 'text/html'):
        return
    headers['Cache-Control'] = 'no-store'
    headers.add('Vary', 'Sec-Fetch-Dest')
    if request.headers.get('Sec-Fetch-Dest') != 'iframe':
        return
    policy = headers.get('Content-Security-Policy', '')
    if parent and "frame-ancestors 'none'" in policy:
        headers['Content-Security-Policy'] = policy.replace("frame-ancestors 'none'", f'frame-ancestors {parent}')


async def http(request, client, url, headers, parent):
    data = request.content.iter_chunked(65536) if request.can_read_body else None
    async with client.request(request.method, url, headers=headers, data=data, allow_redirects=False) as upstream:
        outgoing = headers_without_hops(upstream.headers, outgoing=False)
        embedded_page(request, upstream, outgoing, parent)
        if location := outgoing.get('Location'):
            if location.startswith(str(url.origin()) + '/'):
                outgoing['Location'] = location[len(str(url.origin())):]
        reply = web.StreamResponse(status=upstream.status, headers=outgoing)
        await reply.prepare(request)
        async for chunk in upstream.content.iter_any():
            await reply.write(chunk)
        return reply


@web.middleware
async def proxy(request, handler):
    # Match only running profiles. A Webapp origin must never fall through to
    # the console's files, sockets or management APIs, even on a missing path.
    if len(request.headers.getall('Host', [])) != 1:
        raise web.HTTPForbidden()
    if not request.host.partition(':')[0].endswith('.localhost'):
        return await handler(request)
    port = request.transport.get_extra_info('sockname')[1]
    suffix = f':{port}' if port != 80 else ''
    profile = next((p for p in request.app[PROFILES].values() if request.host == p.hostname + suffix), None)
    if not profile or not profile.task or profile.task.done() or not profile.ui:
        raise web.HTTPForbidden()
    parent = getattr(profile, 'origin', None)
    if parent not in {f'http://{host}{suffix}' for host in ('127.0.0.1', 'localhost', '[::1]')}:
        parent = None
    upgrade = request.headers.get('Upgrade', '').lower() == 'websocket'
    origins = request.headers.getall('Origin', [])
    if origins or upgrade or request.method not in ('GET', 'HEAD'):
        if origins != [f'{request.scheme}://{request.host}']:
            raise web.HTTPForbidden()
    # The gateway checks Host and Origin against its own loopback listener.
    # Only translate them after verifying the browser's actual origin above.
    origin = f'http://127.0.0.1:{profile.port}'
    if not request.raw_path.startswith('/'):
        raise web.HTTPBadRequest()
    url = URL(origin + request.raw_path, encoded=True)
    headers = headers_without_hops(request.headers, outgoing=True)
    if origins:
        headers['Origin'] = origin
    try:
        with pinned_socket(profile.ui / 'web.sock') as path:
            async with ClientSession(connector=UnixConnector(path=path), cookie_jar=DummyCookieJar(),
                                     auto_decompress=False, timeout=ClientTimeout(total=None, sock_connect=5),
                                     skip_auto_headers={'Accept-Encoding', 'Content-Type'}) as client:
                if upgrade:
                    return await websocket(request, client, url, headers)
                return await http(request, client, url, headers, parent)
    except (ClientError, OSError, TimeoutError):
        raise web.HTTPBadGateway(text='Hermes Web アプリに接続できません。') from None
