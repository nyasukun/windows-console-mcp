"""Container-only entry point for a one-shot Hermes task."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import sys

BRIDGE = '/run/windows-console/bridge.sock'
HERMES_HOME = Path('/opt/data')


async def forward(reader, writer):
    try:
        upstream, other = await asyncio.open_unix_connection(BRIDGE)
    except OSError:
        writer.close()
        return

    async def copy(source, destination):
        while data := await source.read(65536):
            destination.write(data)
            await destination.drain()
        if destination.can_write_eof():
            destination.write_eof()

    tasks = [asyncio.create_task(copy(reader, other)), asyncio.create_task(copy(upstream, writer))]
    try:
        await asyncio.gather(*tasks)
    except OSError:
        pass
    finally:
        for task in tasks:
            task.cancel()
        other.close()
        writer.close()


async def run(request):
    server = await asyncio.start_server(forward, '127.0.0.1', 0)
    async with server:
        base = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
        config = {
            'model': {'provider': 'custom', 'default': request['model'], 'base_url': base + '/provider/v1',
                      'api_key': 'windows-console-local', 'api_mode': 'chat_completions'},
            'terminal': {'backend': 'local', 'cwd': '/workspace'},
            'tools': {'tool_search': {'enabled': 'off'}},
            'mcp_servers': {'windows_console': {'url': base + '/mcp/', 'transport': 'streamable-http'}},
        }
        (HERMES_HOME / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
        env = dict(os.environ, OPENAI_BASE_URL=base + '/provider/v1', OPENAI_API_KEY='windows-console-local',
                   HERMES_WRITE_SAFE_ROOT='/opt/data:/workspace')
        agent = await asyncio.create_subprocess_exec('/opt/hermes/bin/hermes', 'chat', '--format', 'stream-json',
            '--toolsets', 'terminal,file,windows_console', '--query-file', '-', env=env,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=1024 * 1024)
        try:
            agent.stdin.write(request['prompt'].encode('utf-8'))
            await agent.stdin.drain()
            agent.stdin.close()
            async for line in agent.stdout:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if event.get('type') == 'result':
                    print(event.get('text', ''), flush=True)
                    # The detached Hermes gateway can keep the CLI pipe open. Exiting the
                    # one-shot container tears down the gateway and closes its sockets.
                    os._exit(event['exit_code'])
            return await agent.wait() or 1
        finally:
            if agent.returncode is None:
                with suppress(ProcessLookupError):
                    agent.terminate()


if __name__ == '__main__':
    raise SystemExit(asyncio.run(run(json.load(sys.stdin))))
