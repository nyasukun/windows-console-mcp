"""Run a Hermes task with an isolated workspace, scoped MCP and fixed provider egress."""
import asyncio
import inspect
import json
import os
import re
import shutil
import socket
import stat
import tempfile
import uuid
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from functools import wraps
from pathlib import Path

import httpx
import uvicorn
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Mount, Route

from control_config import ROOT, SERVICE_STATE, legacy_lock

IMAGE = ('nousresearch/hermes-agent:v0.23.6@'
         'sha256:0baca7f8fc79c3cac0b06d3537e8d2e98b5ee1283f2d7d73a763d42cabfa579b')
PROVIDERS = {'openai': 'https://api.openai.com/v1', 'openrouter': 'https://openrouter.ai/api/v1'}
STATE = SERVICE_STATE / 'hermes'
MODEL_ROUTES = {'chat/completions', 'responses'}
NETWORK_SAFE_TOOLS = {
    'vm_status', 'vm_logs', 'container_logs', 'vm_start', 'vm_stop', 'container_start', 'container_stop',
    'console_screen', 'android_screen', 'browser_screen', 'browser_tabs',
}
DEVICE_TOOLS = NETWORK_SAFE_TOOLS | {
    'console_pointer', 'console_drag', 'console_keys',
    'console_text', 'console_open_terminal', 'console_cli', 'console_copy_selection',
    'android_input', 'android_swipe', 'browser_new_tab', 'browser_close_tab', 'browser_navigate',
    'browser_input', 'browser_history', 'browser_selection',
    'linux_exec', 'linux_tmux_sessions', 'linux_tmux_create', 'linux_tmux_capture', 'linux_tmux_send',
}
MAX_MODEL_BODY = 32 * 1024 * 1024


@dataclass(frozen=True)
class Provider:
    name: str
    key: str = field(repr=False)
    model: str

    def __post_init__(self):
        if (self.name not in PROVIDERS or not self.key or not self.key.isascii() or
                not self.key.isprintable() or ' ' in self.key or
                not re.fullmatch(r'[A-Za-z0-9_./:@-]{1,160}', self.model)):
            raise ValueError('OpenAI または OpenRouter のモデルIDとAPIキーを確認してください')

    @property
    def origin(self):
        return PROVIDERS[self.name]

    @classmethod
    def load(cls, path):
        if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError('Hermes のプロバイダー設定は所有者だけが読めるようにしてください')
        return cls(**json.loads(path.read_text()))


def scoped_mcp(manager, tools, vm_ids, endpoint_ids):
    groups = {'vm_id': frozenset(vm_ids), 'endpoint_id': frozenset(endpoint_ids)}
    getters = {'vm_id': manager.vm, 'endpoint_id': manager.endpoint}
    mcp = FastMCP('Windows Console selected devices', stateless_http=True, json_response=True,
                  streamable_http_path='/')

    def scope(tool, signature, key):
        @wraps(tool)
        async def invoke(*args, **kwargs):
            values = signature.bind(*args, **kwargs).arguments
            ident = values.get(key)
            if ident not in groups[key]:
                raise ValueError('Select an explicit device in the task scope')
            item = await asyncio.to_thread(getters[key], ident)
            if item.get('legacy_container'):
                raise ValueError('Legacy VM access is outside the managed-device scope')
            if tool.__name__ not in NETWORK_SAFE_TOOLS and (item.get('internet_enabled') or item.get('topology_id')):
                raise ValueError('Device control requires an isolated managed device without NAT or a topology')
            return await tool(*args, **kwargs)

        return invoke

    @mcp.tool()
    async def selected_devices() -> dict:
        """List only the IDs selected by the caller for this task."""
        return {'vm_ids': sorted(groups['vm_id']), 'endpoint_ids': sorted(groups['endpoint_id'])}

    for tool in tools:
        if tool.__name__ not in DEVICE_TOOLS:
            continue
        signature = inspect.signature(tool)
        key = next((name for name, ids in groups.items() if ids and name in signature.parameters), None)
        if key:
            mcp.add_tool(scope(tool, signature, key))
    return mcp


def provider_routes(provider, client):
    async def models(_request):
        return JSONResponse({'object': 'list', 'data': [{'id': provider.model, 'object': 'model'}]})

    async def complete(request):
        operation = request.path_params['operation']
        if operation not in MODEL_ROUTES:
            return JSONResponse({'error': 'Unknown inference operation'}, status_code=404)
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_MODEL_BODY:
                return JSONResponse({'error': 'Inference request is too large'}, status_code=413)
            body.extend(chunk)
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict) or payload.get('model') != provider.model:
                raise ValueError
        except ValueError:
            return JSONResponse({'error': 'Use the configured model'}, status_code=400)
        # Forward only inference JSON to the configured vendor. Never forward a caller's
        # host, credentials, proxy headers or redirects.
        try:
            outgoing = client.build_request('POST', provider.origin + '/' + operation, json=payload,
                                            headers={'Authorization': 'Bearer ' + provider.key})
            response = await client.send(outgoing, stream=True)
        except httpx.HTTPError:
            return JSONResponse({'error': 'Inference provider is unavailable'}, status_code=502)
        if not response.is_success:
            await response.aclose()
            code = response.status_code if 400 <= response.status_code < 600 else 502
            return JSONResponse({'error': {'message': f'Inference provider returned HTTP {code}'}},
                                status_code=code)

        async def chunks():
            try:
                async for data in response.aiter_bytes():
                    yield data
            finally:
                await response.aclose()

        return StreamingResponse(chunks(), media_type=response.headers.get('content-type', 'application/json'))

    return [Route('/provider/v1/models', models),
            Route('/provider/v1/{operation:path}', complete, methods=['POST'])]


@asynccontextmanager
async def private_bridge(directory, provider, mcp):
    async with httpx.AsyncClient(timeout=httpx.Timeout(120, connect=10), trust_env=False) as client:
        app = Starlette(routes=[Mount('/mcp', mcp.streamable_http_app()), *provider_routes(provider, client)],
                        lifespan=lambda _: mcp.session_manager.run())
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            address = directory / 'bridge.sock'
            listener.bind(str(address))
            address.chmod(0o600)
            listener.listen()
            server = uvicorn.Server(uvicorn.Config(app, access_log=False, proxy_headers=False, log_level='warning',
                                                   timeout_graceful_shutdown=2))

            # An MCP client owns this process's signals. Uvicorn's serve() is intended
            # for standalone processes, so use its startup and main loop directly.
            server.config.load()
            server.lifespan = server.config.lifespan_class(server.config)
            await server.startup(sockets=[listener])
            if not server.started:
                raise RuntimeError('Hermes のプライベート接続を開始できません')
            try:
                yield
            finally:
                await server.shutdown()


def container_command(name, workspace, directory):
    uid, gid = os.getuid(), os.getgid()
    return ['docker', 'run', '--rm', '-i', '--pull=never', '--name', name, '--network', 'none',
            '--user', f'{uid}:{gid}', '--init', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--read-only', '--pids-limit', '128', '--memory', '2g',
            '--tmpfs', '/tmp:size=512m,mode=1777', '--tmpfs', f'/opt/data:size=256m,mode=700,uid={uid},gid={gid}',
            '--mount', f'source={workspace},target=/workspace,type=bind',
            '--mount', f'source={directory},target=/run/windows-console,type=bind,readonly',
            '--workdir', '/workspace', '-e', 'HOME=/opt/data', '-e', 'UV_CACHE_DIR=/tmp/uv-cache',
            '--entrypoint', '/opt/hermes/.venv/bin/python', IMAGE,
            '/run/windows-console/sandbox.py']


async def run_task(manager, tools, prompt, vm_ids, endpoint_ids, timeout_seconds):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt.encode('utf-8')) > 32000:
        raise ValueError('Hermes の指示を UTF-8 で32,000バイトまで指定してください')
    if type(timeout_seconds) is not int or not 10 <= timeout_seconds <= 900:
        raise ValueError('Hermes の実行時間は10〜900秒で指定してください')
    for ids, getter in ((vm_ids, manager.vm), (endpoint_ids, manager.endpoint)):
        if len(ids) > 16 or any(not re.fullmatch('[0-9a-f]{12}', ident) for ident in ids):
            raise ValueError('管理対象のIDを各16件まで指定してください')
        for ident in set(ids):
            await asyncio.to_thread(getter, ident)
    try:
        provider = Provider.load(STATE / 'provider.json')
    except FileNotFoundError:
        raise ValueError('ホストで console/hermes/setup.sh を実行してください') from None
    workspace = STATE.absolute() / 'workspace'
    if not workspace.is_dir() or workspace.is_symlink():
        raise ValueError('Hermes の作業ディレクトリをセットアップしてください')
    request = json.dumps({'model': provider.model, 'prompt': prompt}, ensure_ascii=False).encode()
    mcp = scoped_mcp(manager, tools, vm_ids, endpoint_ids)
    name = 'windows-console-hermes-' + uuid.uuid4().hex
    with legacy_lock(STATE), tempfile.TemporaryDirectory(prefix='wc-hermes-', dir='/tmp') as path:
        directory = Path(path)
        shutil.copyfile(ROOT / 'hermes/sandbox.py', directory / 'sandbox.py')
        async with private_bridge(directory, provider, mcp):
            process = await asyncio.create_subprocess_exec(*container_command(name, workspace, directory),
                        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE)
            try:
                async with asyncio.timeout(timeout_seconds):
                    stdout, stderr = await process.communicate(request)
            finally:
                if process.returncode is None:
                    cleanup = await asyncio.create_subprocess_exec('docker', 'rm', '-f', name,
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    with suppress(TimeoutError):
                        await asyncio.wait_for(cleanup.wait(), 10)
                    if process.returncode is None:
                        process.kill()
                    await process.wait()
    if process.returncode:
        if b'No such image' in stderr or b'Unable to find image' in stderr:
            raise RuntimeError('Hermes イメージがありません。ホストで console/hermes/setup.sh を実行してください')
        raise RuntimeError(f'Hermes の実行に失敗しました · 終了コード {process.returncode}')
    return {'response': stdout.decode(errors='replace')[-65536:].strip()}
