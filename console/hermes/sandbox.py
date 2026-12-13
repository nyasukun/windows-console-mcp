"""Container-only entry point for a one-shot Hermes task."""
import asyncio
from contextlib import suppress
import json
import os
from pathlib import Path
import shutil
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
            'tools': {'tool_search': {'enabled': 'off'}},
        }
        config['mcp_servers'] = {'windows_console': {'url': base + '/mcp/', 'transport': 'streamable-http'}}
        if request['voice']:
            config['skills'] = {'inline_shell': False}
            config['platform_toolsets'] = {'cli': ['windows_console']}
            config['mcp_servers']['windows_console']['tools'] = {
                'prompts': False,
            }
            toolsets = ['--toolsets', 'windows_console']
        else:
            config['terminal'] = {'backend': 'local', 'cwd': '/workspace'}
            toolsets = ['--toolsets', 'terminal,file,windows_console']
        skills = []
        if request['voice']:
            # Hermes loads launch skills from the profile before starting inference.
            skill = HERMES_HOME / 'skills' / 'windows-console'
            skill.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(Path(__file__).with_name('SKILL.md'), skill / 'SKILL.md')
            skills = ['--skills', skill.name]
        (HERMES_HOME / 'config.yaml').write_text(json.dumps(config), encoding='utf-8')
        env = dict(os.environ, OPENAI_BASE_URL=base + '/provider/v1', OPENAI_API_KEY='windows-console-local',
                   HERMES_WRITE_SAFE_ROOT='/opt/data:/workspace')
        agent = await asyncio.create_subprocess_exec('/opt/hermes/bin/hermes', 'chat', '--format', 'stream-json',
            *toolsets, *skills, '--query-file', '-', env=env,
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
