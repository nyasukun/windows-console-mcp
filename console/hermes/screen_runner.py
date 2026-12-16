"""Keep one isolated Hermes gateway warm for the lifetime of a console screen."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
from pathlib import Path
import shutil
import tempfile
import uuid

import hermes_bridge


async def finish(operation):
    """Retain ownership of a Docker process through request shutdown."""
    task = asyncio.create_task(operation)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


class ScreenAgent:
    def __init__(self, directory, model):
        self.directory = directory
        self.model = model
        self.process = None
        self.lock = asyncio.Lock()

    async def spawn(self):
        self.name = 'windows-console-screen-' + uuid.uuid4().hex
        command = hermes_bridge.container_command(self.name, None, self.directory)
        self.process = await asyncio.create_subprocess_exec(
            *command, '--screen', self.model, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=1024 * 1024)

    async def start(self):
        await finish(self.spawn())
        async with asyncio.timeout(45):
            if await self.process.stdout.readline() != b'ready\n':
                raise RuntimeError('Hermes の画面セッションを開始できません。')

    async def ask(self, prompt, image):
        async with self.lock:
            try:
                if self.process is None or self.process.returncode is not None:
                    await self.start()
                async with asyncio.timeout(180):
                    request = json.dumps({'prompt': prompt, 'image': image}, ensure_ascii=False).encode()
                    self.process.stdin.write(request + b'\n')
                    await self.process.stdin.drain()
                    answer = json.loads(await self.process.stdout.readline())
                    if not isinstance(answer, str) or not answer.strip():
                        raise RuntimeError('Hermes から回答を取得できません。')
                    return answer.strip()
            except asyncio.CancelledError:
                await finish(self.interrupt())
                raise
            except TimeoutError:
                await self.stop()
                raise
            except (RuntimeError, OSError, ValueError):
                await self.stop()
                raise RuntimeError('Hermes から回答を取得できません。') from None

    async def interrupt(self):
        # Drain a racing final answer. An unacknowledged stop is never allowed
        # to leave accepted work running in a reused gateway.
        if self.process is not None:
            with suppress(OSError, TimeoutError, ValueError):
                async with asyncio.timeout(2):
                    self.process.stdin.write(b'stop\n')
                    await self.process.stdin.drain()
                    while line := await self.process.stdout.readline():
                        if line == b'stopped\n':
                            return
            await self.stop()

    async def stop(self):
        await finish(self.remove())

    async def remove(self):
        process, self.process = self.process, None
        if process is None or process.returncode is not None:
            return
        process.stdin.close()
        remove = await asyncio.create_subprocess_exec(
            'docker', 'rm', '-f', self.name, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        with suppress(TimeoutError):
            async with asyncio.timeout(8):
                await remove.wait()
                await process.wait()
        if process.returncode is None:
            process.kill()
            await process.wait()


@asynccontextmanager
async def open_agent(provider, mcp):
    with tempfile.TemporaryDirectory(prefix='wc-screen-', dir='/tmp') as path:
        directory = Path(path)
        for filename in ('sandbox.py', 'screen_guest.py'):
            shutil.copyfile(Path(__file__).with_name(filename), directory / filename)
        async with hermes_bridge.private_bridge(directory, provider, mcp):
            agent = ScreenAgent(directory, provider.model)
            try:
                await agent.start()
                yield agent
            finally:
                await agent.stop()
