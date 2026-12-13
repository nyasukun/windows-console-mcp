"""Host-side AgentMail organization key management for Windows Console."""
import json
import os

import httpx

from control_config import legacy_lock
from hermes.config import load_private_config, valid_key


KEYS_URL = 'https://api.agentmail.to/v0/api-keys'
KEY_NAME = 'windows-console-hermes'
PUBLIC_FIELDS = ('api_key_id', 'name', 'type', 'created_at', 'expires_at', 'used_at', 'status')


class RequestRejected(RuntimeError):
    """A definitive client error that did not create a new credential."""


def metadata(item):
    if not isinstance(item, dict) or not isinstance(item.get('api_key_id'), str) or not item['api_key_id']:
        raise ValueError('AgentMail のキー ID を確認できません')
    result = {name: item[name] for name in PUBLIC_FIELDS if isinstance(item.get(name), str)}
    result['scope'] = 'organization'
    if item.get('inbox_id'):
        result['scope'] = 'inbox'
    elif item.get('pod_id'):
        result['scope'] = 'pod'
    return result


async def request(client, method, **kwargs):
    try:
        response = await client.request(method, KEYS_URL, **kwargs)
    except httpx.HTTPError:
        raise RuntimeError(f'AgentMail の {method} リクエストが完了しませんでした') from None
    if not response.is_success:
        error = f'AgentMail {method} が HTTP {response.status_code} を返しました'
        if response.status_code in (400, 401, 403, 404, 409, 422, 429):
            raise RequestRejected(error)
        raise RuntimeError(error)
    try:
        data = response.json()
        if not isinstance(data, dict):
            raise ValueError
        return data
    except ValueError:
        raise RuntimeError('AgentMail の応答を読み取れませんでした') from None


async def list_keys(client):
    keys = []
    tokens = set()
    params = {}
    while True:
        page = await request(client, 'GET', params=params)
        if not isinstance(page.get('api_keys'), list):
            raise ValueError('AgentMail のキー一覧を確認できません')
        keys.extend(metadata(item) for item in page['api_keys'])
        token = page.get('next_page_token')
        if token is None or token == '':
            return keys
        if not isinstance(token, str) or token in tokens:
            raise ValueError('AgentMail のページトークンが無効です')
        tokens.add(token)
        params = {'page_token': token}


def api_client(key):
    if not valid_key(key):
        raise ValueError('AgentMail API キーを確認してください')
    return httpx.AsyncClient(headers={'Authorization': 'Bearer ' + key}, timeout=30, trust_env=False,
                             follow_redirects=False)


async def provision(client, state, keys):
    path = state / 'agentmail.json'
    pending = state / 'agentmail.pending'
    if pending.exists():
        raise RuntimeError('前回の発行結果を AgentMail の一覧と agentmail.pending で確認してください')
    if path.exists() or any(k.get('name') == KEY_NAME and k['scope'] == 'organization' for k in keys):
        raise ValueError('AgentMail の既存設定または同名キーがあります。発行を中止しました')
    # Reserve the destination before POST. If the response is lost, keep the
    # reservation so rerunning setup cannot silently mint another key.
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, 'w') as output:
            created = await request(client, 'POST', json={
                'name': KEY_NAME, 'permissions': {'api_key_read': True},
            })
            if not valid_key(created.get('api_key')):
                raise RuntimeError('AgentMail の新しい秘密値を受信できませんでした')
            json.dump({'key': created['api_key'], 'api_key_id': created.get('api_key_id')}, output)
            output.flush()
            os.fsync(output.fileno())
    except RequestRejected:
        pending.unlink()
        raise

    info = metadata(created)
    permissions = created.get('permissions')
    if (info['scope'] != 'organization' or not isinstance(permissions, dict)
            or permissions.get('api_key_read') is not True
            or any(value for name, value in permissions.items() if name != 'api_key_read')):
        raise RuntimeError('発行されたキーの対象または権限が想定外です。agentmail.pending に保存しました')
    pending.rename(path)
    print(json.dumps({'created': info, 'saved_to': str(path)}, ensure_ascii=False))


async def manage(state, operation):
    key = os.environ.get('AGENTMAIL_API_KEY')
    if not valid_key(key):
        raise ValueError('環境変数 AGENTMAIL_API_KEY を設定してください')
    async with api_client(key) as client:
        if operation == 'list':
            print(json.dumps({'api_keys': await list_keys(client)}, ensure_ascii=False))
            return
        if operation != 'create':
            raise ValueError('AgentMail の操作は list または create を指定してください')
        state.mkdir(mode=0o700, parents=True, exist_ok=True)
        with legacy_lock(state, filename='agentmail.lock'):
            keys = await list_keys(client)
            print(json.dumps({'api_keys': keys}, ensure_ascii=False), flush=True)
            await provision(client, state, keys)


def register(mcp, state):
    """Expose metadata only when an individual Hermes invocation opts in."""
    try:
        key = load_private_config(state / 'agentmail.json')['key']
    except (OSError, KeyError, TypeError, ValueError):
        raise ValueError('ホストで AgentMail の設定を確認してください') from None

    @mcp.tool()
    async def agentmail_list_api_keys() -> dict:
        """List AgentMail organization API key metadata without secrets."""
        async with api_client(key) as client:
            return {'api_keys': await list_keys(client)}
