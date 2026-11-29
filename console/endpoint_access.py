"""Private Chrome and SSH clients shared by the browser UI and MCP."""
import asyncio
import base64
import json
import logging
import re
import socket
from contextlib import asynccontextmanager
from urllib.parse import quote, urlsplit

import aiohttp
import asyncssh

logging.getLogger('asyncssh').setLevel(logging.WARNING)


def service_socket(manager, endpoint_id, kind):
    manager.endpoint(endpoint_id, kind)
    path = manager.endpoint_dir(endpoint_id) / 'socket/service.sock'
    if not path.is_socket():
        raise ValueError('先にコンテナを起動してください')
    return path


def page_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme == 'chrome' and parsed.netloc == 'extensions' and parsed.path in ('', '/')
            or parsed.scheme == 'chrome-extension' and re.fullmatch('[a-p]{32}', parsed.netloc)):
        return url
    if (url != 'about:blank' and (parsed.scheme not in ('http', 'https') or not parsed.hostname
                                  or parsed.username is not None or parsed.password is not None)):
        raise ValueError('HTTP または HTTPS のURLを指定してください')
    return url


def tab_path(tab_id):
    if not re.fullmatch(r'[a-fA-F0-9]{32}', tab_id):
        raise ValueError('一覧にあるタブIDを指定してください')
    return tab_id


@asynccontextmanager
async def chrome_client(manager, endpoint_id):
    path = service_socket(manager, endpoint_id, 'browser')
    async with aiohttp.ClientSession('http://localhost', connector=aiohttp.UnixConnector(path=str(path)),
                                     timeout=aiohttp.ClientTimeout(total=12)) as client:
        yield client


def tab_data(raw):
    return {'id': raw['id'], 'title': raw['title'], 'url': raw['url']}


async def tabs(manager, endpoint_id):
    async with chrome_client(manager, endpoint_id) as client:
        async with client.get('/json/list', raise_for_status=True) as response:
            return [tab_data(item) for item in await response.json() if item['type'] == 'page']


async def new_tab(manager, endpoint_id, url='about:blank'):
    async with chrome_client(manager, endpoint_id) as client:
        async with client.put('/json/new?' + quote(page_url(url), safe=''), raise_for_status=True) as response:
            return tab_data(await response.json())


async def close_tab(manager, endpoint_id, tab_id):
    async with chrome_client(manager, endpoint_id) as client:
        async with client.get('/json/close/' + tab_path(tab_id), raise_for_status=True):
            return {'closed': tab_id}


class DevTools:
    def __init__(self, websocket):
        self.websocket = websocket
        self.sequence = 0

    async def send(self, name, params, *, session=None):
        self.sequence += 1
        identifier = self.sequence
        message = {'id': identifier, 'method': name, 'params': params}
        if session is not None:
            message['sessionId'] = session
        await self.websocket.send_json(message)
        return identifier

    async def call(self, name, params, *, session=None, events=None):
        identifier = await self.send(name, params, session=session)
        async with asyncio.timeout(10):
            async for event in self.websocket:
                if event.type != aiohttp.WSMsgType.TEXT:
                    continue
                answer = event.json()
                if answer.get('id') == identifier:
                    if 'error' in answer:
                        raise ValueError(answer['error']['message'])
                    return answer['result']
                if events is not None and answer.get('sessionId') == session and 'method' in answer:
                    events.append(answer)
        raise OSError('Chromeから応答がありません')


@asynccontextmanager
async def devtools(manager, endpoint_id, tab_id, activate=False):
    tab_path(tab_id)
    async with chrome_client(manager, endpoint_id) as client:
        if activate:
            async with client.get('/json/activate/' + tab_id, raise_for_status=True):
                pass
        async with client.ws_connect('/devtools/page/' + tab_id, max_msg_size=8 * 1024 * 1024) as ws:
            yield DevTools(ws)


@asynccontextmanager
async def media_permission(manager, endpoint_id, tab_id, channel, origin=None):
    tab_path(tab_id)
    socket_path = manager.endpoint_dir(endpoint_id) / 'socket/ext.sock'
    if not socket_path.is_socket():
        raise ValueError('Chromeのデバイス連携を利用するにはコンテナを更新して再起動してください')
    reader, writer = await asyncio.open_unix_connection(socket_path)
    try:
        params = {'tab_id': tab_id, 'channel': channel}
        if origin is not None:
            params['origin'] = origin
        async with asyncio.timeout(10):
            writer.write(json.dumps({'method': 'Media.lease', 'params': params}).encode() + b'\n')
            await writer.drain()
            result = json.loads(await reader.readline())
        if 'error' in result:
            raise ValueError(result['error']['message'])
        try:
            yield
        finally:
            # Wait for Chrome to clear the permission before handing the device to another client.
            try:
                async with asyncio.timeout(6):
                    writer.write_eof()
                    await reader.read()
            except (TimeoutError, OSError):
                pass
    finally:
        writer.close()
        await writer.wait_closed()


async def navigate(manager, endpoint_id, tab_id, url):
    url = page_url(url)
    async with devtools(manager, endpoint_id, tab_id, activate=True) as browser:
        result = await browser.call('Page.navigate', {'url': url})
    if result.get('errorText'):
        raise ValueError('Chrome: ' + result['errorText'])
    return {'url': url, 'tab_id': tab_id}


async def navigation_history(manager, endpoint_id, tab_id, action=None):
    if action not in (None, 'back', 'forward', 'reload'):
        raise ValueError('戻る、進む、再読み込みのいずれかを指定してください')
    async with devtools(manager, endpoint_id, tab_id) as browser:
        if action == 'reload':
            await browser.call('Page.reload', {})
            return {'applied': True}
        history = await browser.call('Page.getNavigationHistory', {})
        entries, index = history['entries'], history['currentIndex']
        if action is None:
            return {'back': index > 0, 'forward': index + 1 < len(entries)}
        destination = index + (-1 if action == 'back' else 1)
        if not 0 <= destination < len(entries):
            return {'applied': False}
        await browser.call('Page.navigateToHistoryEntry', {'entryId': entries[destination]['id']})
        return {'applied': True}


async def capture(manager, endpoint_id, tab_id):
    async with devtools(manager, endpoint_id, tab_id, activate=True) as browser:
        result = await browser.call('Page.captureScreenshot', {'format': 'png'})
    return base64.b64decode(result['data'])


async def selection(manager, endpoint_id, tab_id):
    async with devtools(manager, endpoint_id, tab_id) as browser:
        result = await browser.call('Runtime.evaluate', {'expression': """(() => {
            let documentInFocus = document;
            let active = documentInFocus.activeElement;
            while (active) {
                if (active.shadowRoot?.activeElement) active = active.shadowRoot.activeElement;
                else if (active.contentDocument) {
                    documentInFocus = active.contentDocument;
                    active = documentInFocus.activeElement;
                } else break;
            }
            if (active?.type === 'password') return '';
            if (typeof active?.selectionStart === 'number') {
                return active.value.slice(active.selectionStart, active.selectionEnd).slice(0, 65536);
            }
            return (documentInFocus.getSelection()?.toString() || '').slice(0, 65536);
        })()""", 'returnByValue': True})
    return {'text': result['result'].get('value', '')}


async def browser_debug_path(client):
    async with client.get('/json/version', raise_for_status=True) as response:
        path = urlsplit((await response.json())['webSocketDebuggerUrl']).path
    if not re.fullmatch(r'/devtools/browser/[a-fA-F0-9-]+', path):
        raise ValueError('Chromeのデバッグ接続先が無効です')
    return path


async def action_tab_target(manager, endpoint_id, page_id):
    tab_path(page_id)
    async with chrome_client(manager, endpoint_id) as client:
        async with client.ws_connect(await browser_debug_path(client)) as websocket:
            browser = DevTools(websocket)
            results = await browser.call('Target.getTargets', {'filter': [{'type': 'tab'}]})
            for tab in results['targetInfos']:
                ident = tab['targetId']
                attached = await browser.call('Target.attachToTarget', {'targetId': ident, 'flatten': True})
                session = attached['sessionId']
                events = []
                try:
                    await browser.call('Target.setAutoAttach', {
                        'autoAttach': True, 'waitForDebuggerOnStart': False, 'flatten': True,
                        'filter': [{'type': 'page'}],
                    }, session=session, events=events)
                    found = any(event['method'] == 'Target.attachedToTarget'
                                and event['params']['targetInfo']['targetId'] == page_id for event in events)
                finally:
                    await browser.call('Target.detachFromTarget', {'sessionId': session})
                if found:
                    await browser.call('Target.activateTarget', {'targetId': page_id})
                    return ident
    raise ValueError('このページを表示しているChromeタブが見つかりません')

async def extension_developer_mode(manager, endpoint_id, tab_id, enabled):
    if type(enabled) is not bool:
        raise ValueError('開発者モードの有効・無効を指定してください')
    async with devtools(manager, endpoint_id, tab_id) as browser:
        mode = json.dumps(enabled)
        result = await browser.call('Runtime.evaluate', {'expression': f"""(async () => {{
            if (location.origin !== 'chrome://extensions') return false;
            await chrome.developerPrivate.updateProfileConfiguration({{inDeveloperMode: {mode}}});
            return true;
        }})()""", 'awaitPromise': True, 'returnByValue': True})
    if result.get('exceptionDetails') or result['result'].get('value') is not True:
        raise ValueError('対象タブでchrome://extensionsを開いてください')
    return {'enabled': enabled}


def browser_event(event):
    """Map UI / MCP input to the supported DevTools input methods."""
    if not isinstance(event, dict):
        raise ValueError('入力はオブジェクトで指定してください')
    operation = event.get('type')
    if operation == 'text':
        text = event.get('text')
        if not isinstance(text, str) or len(text) > 4096:
            raise ValueError('入力は4096文字までです')
        return 'Input.insertText', {'text': text}
    if operation in ('mouseMoved', 'mousePressed', 'mouseReleased', 'mouseWheel'):
        data = {key: event[key] for key in ('x', 'y', 'deltaX', 'deltaY') if key in event}
        if (not {'x', 'y'} <= data.keys() or
                any(type(value) not in (int, float) or abs(value) > 32768 or value != value for value in data.values())):
            raise ValueError('無効なポインター座標です')
        button = event.get('button', 'none')
        if button not in ('none', 'left', 'middle', 'right'):
            raise ValueError('無効なマウスボタンです')
        params = dict(
            data, type=operation, button=button,
            buttons=bounded_int(event, 'buttons', 0, 7),
            modifiers=bounded_int(event, 'modifiers', 0, 15),
        )
        if operation in ('mousePressed', 'mouseReleased'):
            params['clickCount'] = bounded_int(event, 'clickCount', 1, 3)
        return 'Input.dispatchMouseEvent', params
    if operation in ('rawKeyDown', 'keyUp'):
        key, code = event.get('key'), event.get('code')
        if not isinstance(key, str) or not isinstance(code, str) or max(len(key), len(code)) > 48:
            raise ValueError('無効なキーです')
        return 'Input.dispatchKeyEvent', {'type': operation, 'key': key, 'code': code,
                                          'windowsVirtualKeyCode': bounded_int(event, 'keyCode', 0, 255),
                                          'modifiers': bounded_int(event, 'modifiers', 0, 15)}
    raise ValueError('未対応の入力操作です')


def bounded_int(data, key, default, limit):
    value = data.get(key, default)
    if type(value) is not int or not 0 <= value <= limit:
        raise ValueError(f'{key} は 0〜{limit} の整数で指定してください')
    return value


async def send_input(manager, endpoint_id, tab_id, event):
    command, params = browser_event(event)
    async with devtools(manager, endpoint_id, tab_id) as browser:
        await browser.call(command, params)
    return {'sent': True}


def normalize_origin(value):
    if not isinstance(value, str):
        raise ValueError('取り込み先のHTTP(S)オリジンを指定してください')
    parsed = urlsplit(page_url(value))
    if parsed.path not in ('', '/') or parsed.query or parsed.fragment or not parsed.hostname:
        raise ValueError('取り込み先にはURLのオリジン部分を指定してください')
    host = parsed.hostname.encode('idna').decode('ascii')
    if ':' in host:
        host = f'[{host}]'
    port = parsed.port
    default = 443 if parsed.scheme == 'https' else 80
    return f'{parsed.scheme}://{host}' + (f':{port}' if port is not None and port != default else '')


def session_import_values(origin, data):
    if (not isinstance(data, dict) or set(data) - {'cookies', 'localStorage', 'sessionStorage'}
            or len(json.dumps(data, ensure_ascii=False).encode()) > 65536):
        raise ValueError('セッションデータを64 KiBまでのJSONオブジェクトで指定してください')
    host = urlsplit(origin).hostname
    cookies = data.get('cookies', [])
    if not isinstance(cookies, list) or len(cookies) > 100:
        raise ValueError('cookiesは100件までの配列で指定してください')
    entries = []
    for cookie in cookies:
        if not isinstance(cookie, dict) or not all(isinstance(cookie.get(name), str) for name in ('name', 'value')):
            raise ValueError('Cookieにはnameとvalueを指定してください')
        entry = {'name': cookie['name'], 'value': cookie['value'], 'url': origin + '/'}
        if 'domain' in cookie:
            domain = cookie['domain']
            if not isinstance(domain, str) or domain.lower().lstrip('.') != host:
                raise ValueError('Cookieのドメインは取り込み先のホストと一致させてください')
            if cookie.get('hostOnly') is not True:
                entry['domain'] = domain
        if 'path' in cookie:
            if not isinstance(cookie['path'], str) or not cookie['path'].startswith('/'):
                raise ValueError('Cookieのpathには / で始まるパスを指定してください')
            entry['path'] = cookie['path']
        for key in ('secure', 'httpOnly'):
            if key in cookie:
                if type(cookie[key]) is not bool:
                    raise ValueError('CookieのsecureとhttpOnlyにはtrueまたはfalseを指定してください')
                entry[key] = cookie[key]
        if 'sameSite' in cookie:
            site = cookie['sameSite']
            mapped = {'unspecified': None, 'no_restriction': 'None', 'none': 'None',
                      'lax': 'Lax', 'strict': 'Strict'}
            if not isinstance(site, str) or site.lower() not in mapped:
                raise ValueError('CookieのsameSiteにはStrict、LaxまたはNoneを指定してください')
            if mapped[site.lower()] is not None:
                entry['sameSite'] = mapped[site.lower()]
        expires = cookie.get('expires', cookie.get('expirationDate'))
        if expires is not None:
            if type(expires) not in (int, float) or not -1 <= expires <= 253402300799:
                raise ValueError('Cookieの有効期限はUNIX時刻（秒）を指定してください')
            entry['expires'] = expires
        entries.append(entry)
    local = data.get('localStorage', {})
    session = data.get('sessionStorage', {})
    for values in (local, session):
        if not isinstance(values, dict) or not all(isinstance(value, str) for value in values.values()):
            raise ValueError('Web Storageは文字列の値を持つオブジェクトで指定してください')
    return entries, local, session


async def import_session(manager, endpoint_id, tab_id, origin, data):
    origin = normalize_origin(origin)
    cookies, local, session = session_import_values(origin, data)
    async with devtools(manager, endpoint_id, tab_id) as browser:
        frame = (await browser.call('Page.getFrameTree', {}))['frameTree']['frame']
        if frame.get('securityOrigin') != origin:
            raise ValueError('指定したオリジンのページを先に対象タブで開いてください')
        try:
            if local or session:
                world = await browser.call('Page.createIsolatedWorld', {'frameId': frame['id'],
                                                                        'worldName': 'windows-console-session-import'})
                payload = json.dumps(json.dumps([origin, local, session], ensure_ascii=True))
                expression = ('(([origin, local, session]) => {'
                              'if (location.origin !== origin) return false;'
                              'for (const [key, value] of Object.entries(local)) localStorage.setItem(key, value);'
                              'for (const [key, value] of Object.entries(session)) sessionStorage.setItem(key, value);'
                              'return true;'
                              f'}})(JSON.parse({payload}))')
                result = await browser.call('Runtime.evaluate', {'expression': expression,
                    'contextId': world['executionContextId'], 'returnByValue': True})
                if result.get('exceptionDetails') or result['result'].get('value') is not True:
                    raise ValueError('Web Storageに書き込めません')
            if cookies:
                await browser.call('Network.setCookies', {'cookies': cookies})
        except (ValueError, KeyError):
            raise ValueError('セッションデータを取り込めません。対象タブとJSONの形式を確認してください') from None
    return {'cookies': len(cookies), 'localStorage': len(local), 'sessionStorage': len(session)}


@asynccontextmanager
async def linux_ssh(manager, endpoint_id):
    path = service_socket(manager, endpoint_id, 'linux')
    keys = manager.endpoint_dir(endpoint_id) / 'ssh'
    host_key = asyncssh.read_public_key(keys / 'server.pub')
    with socket.socket(socket.AF_UNIX) as sock:
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, str(path))
        async with asyncssh.connect('endpoint', sock=sock, config=None, username='root',
                                    known_hosts=([host_key], [], []), client_keys=[keys / 'client'],
                                    agent_path=None, connect_timeout=8) as connection:
            yield connection


async def linux_exec(manager, endpoint_id, command, timeout=30):
    if not isinstance(command, str) or not command.strip() or '\0' in command or len(command) > 4096:
        raise ValueError('コマンドを4096文字まで指定してください')
    if type(timeout) is not int or not 1 <= timeout <= 120:
        raise ValueError('タイムアウトを1〜120秒で指定してください')

    async def collect(stream):
        result = bytearray()
        while block := await stream.read(8192):
            result.extend(block)
            if len(result) > 131072:
                raise ValueError('コマンドの出力が128 KiBを超えました')
        return result.decode(errors='replace')

    async with asyncio.timeout(timeout), linux_ssh(manager, endpoint_id) as connection:
        async with connection.create_process(command, encoding=None) as process:
            process.stdin.write_eof()
            output, errors = await asyncio.gather(collect(process.stdout), collect(process.stderr))
            result = await process.wait()
            return {'stdout': output, 'stderr': errors, 'exit_status': result.exit_status}
