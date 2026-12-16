"""Isolated native Hermes Webapp instances for the local console."""
import asyncio
from contextlib import contextmanager
import hashlib
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile
import uuid
from urllib.parse import urlsplit

from aiohttp import web

import hermes_bridge
import sse_connection
from hermes import training
from hermes.webapp_tools import WebappTools
from hermes.webapp_voice import live_model, voice_routes

PROFILES = web.AppKey('hermes_webapps', dict)
SUPERVISOR = web.AppKey('hermes_resident', asyncio.Task)
ROOT = Path(__file__).parent


@contextmanager
def pinned_socket(path):
    # The UI socket directory is writable by the guest. Pin the socket inode
    # before connecting so a guest-created symlink cannot select a host service.
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        if not stat.S_ISSOCK(os.fstat(fd).st_mode):
            raise OSError('Invalid Webapp socket')
        yield f'/proc/self/fd/{fd}'
    finally:
        os.close(fd)


def command(name, home, bridge, ui, port, model, skill):
    return [
        'docker', 'run', '--rm', '--pull=never', '--init', '--name', name,
        '--label', training.webapp_label(hermes_bridge.STATE),
        '--user', f'{os.getuid()}:{os.getgid()}', '--network', 'none', '--read-only',
        '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges', '--pids-limit', '384',
        '--memory', '3g', '--tmpfs', '/tmp:size=512m,mode=1777',
        '--mount', f'type=bind,src={home},dst=/opt/data',
        '--mount', f'type=bind,src={skill},dst=/opt/data/skills/windows-console,readonly',
        '--mount', f'type=bind,src={bridge},dst=/run/windows-console,readonly',
        '--mount', f'type=bind,src={ui},dst=/run/hermes-ui',
        '--env', 'HOME=/opt/data', '--env', 'HERMES_HOME=/opt/data', '--env', 'UV_CACHE_DIR=/tmp/uv-cache',
        '--env', f'WINDOWS_WEBAPP_PORT={port}', '--env', f'WINDOWS_WEBAPP_MODEL={model}',
        '--env', f'WINDOWS_WEBAPP_LIVE_MODEL={live_model()}',
        '--workdir', '/opt/data', '--entrypoint', '/opt/hermes/.venv/bin/python',
        hermes_bridge.IMAGE, '/run/windows-console/webapp_guest.py']


def profile_key(profile_id):
    return hashlib.sha256(profile_id.encode()).hexdigest()


class Profile:
    """One private profile per browser. Native sessions survive console restarts."""

    def __init__(self, digest):
        if not re.fullmatch('[a-f0-9]{64}', digest):
            raise ValueError('Invalid Webapp profile')
        self.hostname = f'hermes-{digest[:32]}.localhost'
        # Private to this container's network namespace. No host TCP listener.
        self.port = 8766
        self.home = (hermes_bridge.STATE / 'webapp' / digest).absolute()
        self.lock = asyncio.Lock()
        self.task = None
        self.instance = uuid.uuid4().hex
        self.review = None
        self.ui = None
        self.origin = self.thread_id = None
        self.context = lambda: {'recent_turns': []}

    def start(self):
        provider = hermes_bridge.inference_provider()
        self.instance = uuid.uuid4().hex
        self.ui = None
        self.task = asyncio.create_task(self.run(provider))
        self.task.add_done_callback(_report_exit)

    def propose(self, draft):
        token = uuid.uuid4().hex
        self.review = (token, self.thread_id, draft)
        return f'{self.origin}/vms/#hermes-review-{token}'

    async def run(self, provider):
        self.home.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.home.is_symlink() or self.home.stat().st_mode & 0o077:
            raise RuntimeError('Invalid Webapp home')
        # Keep the parent of the nested read-only mount writable by Hermes.
        skills = self.home / 'skills'
        skills.mkdir(mode=0o700, exist_ok=True)
        if skills.is_symlink() or (skills / 'windows-console').is_symlink():
            raise RuntimeError('Invalid Webapp skills directory')
        name = 'windows-console-webapp-' + uuid.uuid4().hex
        with tempfile.TemporaryDirectory(prefix='wc-app-', dir='/tmp') as directory:
            root = Path(directory)
            bridge = root / 'bridge'
            self.ui = root / 'ui'
            bridge.mkdir(mode=0o700)
            self.ui.mkdir(mode=0o700)
            for script in ('sandbox.py', 'webapp_guest.py'):
                shutil.copyfile(ROOT / script, bridge / script)
            skill = await asyncio.to_thread(training.webapp_skill, hermes_bridge.STATE)
            async with sse_connection.published_mcp() as session:
                tools = WebappTools(session, lambda: self.context(), self.propose)
                async with hermes_bridge.private_bridge(bridge, provider, tools, extra_routes=voice_routes):
                    process = await asyncio.create_subprocess_exec(
                        *command(name, self.home, bridge, self.ui, self.port, provider.model, skill),
                        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
                    try:
                        await process.wait()
                    finally:
                        if process.returncode is None:
                            stop = await asyncio.create_subprocess_exec(
                                'docker', 'stop', '-t', '5', name, stdout=asyncio.subprocess.DEVNULL,
                                stderr=asyncio.subprocess.DEVNULL)
                            await stop.wait()
                            await process.wait()

    async def ticket(self):
        async with asyncio.timeout(90):
            while not self.task.done():
                if self.ui is None:
                    await asyncio.sleep(.1)
                    continue
                try:
                    with pinned_socket(self.ui / 'launch.sock') as path:
                        reader, writer = await asyncio.open_unix_connection(path)
                    try:
                        link = (await reader.readline()).decode('ascii').strip()
                    finally:
                        writer.close()
                    if link:
                        prefix = f'http://127.0.0.1:{self.port}/webapp/launch#ticket='
                        if not link.startswith(prefix) or not re.fullmatch('[A-Za-z0-9_-]{43}', link[len(prefix):]):
                            raise RuntimeError('Invalid Webapp launch response')
                        return link
                except (FileNotFoundError, ConnectionError):
                    pass
                await asyncio.sleep(.4)
            await self.task
            raise RuntimeError('Webapp exited')

    async def launch(self, origin, thread_id, context, *, instance=None, preload=False):
        async with self.lock:
            starting = self.task is None or self.task.done()
            # A minimized native window still has an authenticated session.
            # Update its target without minting unused launch credentials.
            if not starting and instance == self.instance and origin == self.origin:
                if not preload:
                    self.thread_id, self.context = thread_id, context
                return None
            if starting:
                self.start()
            try:
                url = await self.ticket()
            except BaseException:
                if starting:
                    self.task.cancel()
                    await asyncio.gather(self.task, return_exceptions=True)
                raise
            if not preload or not self.origin:
                self.origin, self.thread_id, self.context = origin, thread_id, context
            console = urlsplit(origin)
            port = f':{console.port}' if console.port else ''
            return f'{console.scheme}://{self.hostname}{port}/webapp/launch#{urlsplit(url).fragment}'


def _report_exit(task):
    if not task.cancelled() and task.exception():
        logging.warning('Hermes Webapp stopped (%s)', type(task.exception()).__name__)


def preferred_profile():
    """Recover the last active profile by directory digest, never by browser credential."""
    root = hermes_bridge.STATE / 'webapp'
    if not root.is_dir() or root.is_symlink():
        return None
    try:
        digest = (root / 'current').read_text(encoding='ascii').strip()
    except FileNotFoundError:
        # Upgrade a single existing profile. Do not guess between several users.
        names = [p.name for p in root.iterdir() if re.fullmatch('[a-f0-9]{64}', p.name)]
        if len(names) != 1:
            return None
        digest = names[0]
    if re.fullmatch('[a-f0-9]{64}', digest):
        home = root / digest
        if home.is_dir() and not home.is_symlink() and not home.stat().st_mode & 0o077:
            return digest
    return None


def remember_profile(profile):
    current = profile.home.parent / 'current'
    try:
        if current.exists() and current.read_text(encoding='ascii').strip() == profile.home.name:
            return
        with tempfile.NamedTemporaryFile('w', dir=current.parent, delete=False) as file:
            file.write(profile.home.name + '\n')
        os.replace(file.name, current)
    except (OSError, UnicodeError):
        logging.warning('Could not save the Hermes Webapp startup profile')


async def maintain_profiles(profiles):
    # Start without a browser, ticket, device selection or microphone. The
    # console must still serve VMs while Docker or the MCP service starts.
    while True:
        try:
            digest = preferred_profile()
            if digest and (digest in profiles or len(profiles) < 4):
                if digest not in profiles:
                    profiles[digest] = Profile(digest)
                profile = profiles[digest]
                async with profile.lock:
                    if not profile.task or profile.task.done():
                        profile.start()
        except (OSError, TypeError, ValueError):
            logging.warning('Cannot start the resident Hermes Webapp yet')
        await asyncio.sleep(15)


async def start_resident(app):
    app[SUPERVISOR] = asyncio.create_task(maintain_profiles(app[PROFILES]))


async def close_profiles(app):
    if supervisor := app.get(SUPERVISOR):
        supervisor.cancel()
        await asyncio.gather(supervisor, return_exceptions=True)
    tasks = [profile.task for profile in app[PROFILES].values() if profile.task]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
