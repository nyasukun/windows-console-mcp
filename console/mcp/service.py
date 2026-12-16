"""stdio MCP tools for managed VMs and the existing Windows console."""
import asyncio
import errno
import os
import shutil
import socket
import sys
import time
import uuid
from contextlib import asynccontextmanager, contextmanager, suppress
from pathlib import Path
from typing import Annotated, Literal

import aiohttp
from mcp.server.fastmcp import FastMCP, Image
from pydantic import Field

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import transfers
from live import StreamTarget, install as install_live_stream
import hermes_bridge
from hermes import mailbox, training
from control_config import CONTROL, LEGACY_CONTROL, KEYS, ROOT, SERVICE_STATE, STATE, configured_port, legacy_lock, store_port, validate_port
from setup_media import build_setup_iso
from vm_manager import VMManager
import endpoint_access
import linux_tmux
import android_access
import android_apk
import endpoint_media
from endpoint_walkthrough import endpoint_scope
import browser_extensions as browser_extensions_api
from sse_connection import wss_base

VM = os.environ.get('WINDOWS_CONSOLE_VM', 'windows11-vm-clean')
UNIT = 'windows-html-console.service'
PROJECT = ROOT.parent
SELECTION = STATE / 'selected-install.iso'
Coord = Annotated[int, Field(ge=0, le=32767)]
tools = []


def export_tool(func):
    tools.append(func)
    return func


async def host(*argv, timeout=30):
    process = await asyncio.create_subprocess_exec(
        *argv, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode:
        raise RuntimeError(stderr.decode(errors='replace').strip() or f'{argv[0]} failed')
    return stdout.decode().strip()


async def container_state():
    return await host('docker', 'inspect', '--format', '{{.State.Status}}', VM)


@contextmanager
def management_lock():
    with legacy_lock(STATE):
        yield


def connection():
    path = CONTROL if CONTROL.exists() else LEGACY_CONTROL
    return aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=str(path)),
                                 timeout=aiohttp.ClientTimeout(total=25))


def target_id(vm_id=None):
    if vm_id is not None:
        manager.vm(vm_id)
        return vm_id
    vms = [vm for vm in manager.read()['vms'].values() if not vm.get('deleting')]
    if not vms or any(vm.get('legacy_container') for vm in vms):
        return None  # The historical no-id tools select the imported VM.
    if len(vms) == 1:
        return vms[0]['id']
    raise ValueError('Supply a VM id from vm_inventory')


def target_path(vm_id):
    return f'/vms/{vm_id}' if vm_id else ''


def managed_target(vm_id=None):
    ident = target_id(vm_id)
    if ident and not manager.vm(ident).get('legacy_container'):
        return ident
    return None


async def control(op, *, vm_id=None, **body):
    path = '' if op == 'health' else target_path(target_id(vm_id))
    # The Windows helper acknowledges receipt first, then streams the staged file.
    options = {'timeout': aiohttp.ClientTimeout(total=1850)} if op == 'transfer-deliver' else {}
    async with connection() as session:
        async with session.post('http://localhost' + path + '/control/' + op, json=body, **options) as response:
            if not response.ok:
                raise RuntimeError(await response.text())
            if op == 'screen':
                return await response.read()
            return await response.json()


def endpoint_walkthrough_path(vm_id, endpoint_id, tab_id):
    if endpoint_id is None:
        if tab_id is not None:
            raise ValueError('Chromeのタブにはendpoint_idも指定してください')
        return None
    if vm_id is not None:
        raise ValueError('vm_idとendpoint_idはどちらか一方を指定してください')
    manager.endpoint(endpoint_id, 'browser' if tab_id is not None else 'android')
    if tab_id is not None:
        endpoint_access.tab_path(tab_id)
    return endpoint_scope(endpoint_id, tab_id)

async def endpoint_walkthrough(path, action, **body):
    async with connection() as session:
        async with session.post('http://localhost' + path + '/walkthrough/' + action, json=body) as response:
            if not response.ok:
                raise RuntimeError(await response.text())
            return await response.json()


async def report_demo_move(endpoint_id, tab_id, x, y):
    # Input is also available over stdio with the web console stopped.
    with suppress(aiohttp.ClientError, OSError, RuntimeError, TimeoutError):
        async with asyncio.timeout(1):
            await endpoint_walkthrough(endpoint_scope(endpoint_id, tab_id), 'move', x=x, y=y)


@asynccontextmanager
async def console_input(vm_id=None):
    path = target_path(target_id(vm_id))
    async with connection() as session:
        async with session.ws_connect('http://localhost' + path + '/input', max_msg_size=400000) as ws:
            if not (await ws.receive_json(timeout=8)).get('ready'):
                raise RuntimeError('Console did not become ready')

            async def send(op, **args):
                ident = uuid.uuid4().hex
                await ws.send_json(dict(id=ident, op=op, **args))
                async with asyncio.timeout(23):
                    while True:
                        reply = await ws.receive_json()
                        if reply.get('id') == ident:
                            if 'error' in reply:
                                raise RuntimeError(reply['error'])
                            return reply.get('result')
            yield send


async def chord(send, keys):
    for key in keys:
        await send('key', key=key, down=True)
    for key in reversed(keys):
        await send('key', key=key, down=False)


@export_tool
async def vm_status(vm_id: str | None = None) -> dict:
    """Get container and QEMU state for the VM id from vm_inventory."""
    ident = target_id(vm_id)
    if ident:
        vm = manager.vm(ident)
        statuses = await asyncio.to_thread(manager.statuses)
        state = statuses.get(manager.vm_container(vm), 'stopped')
        result = {'vm': vm['name'], 'vm_id': ident, 'container': state}
    else:
        state = await container_state()
        result = {'vm': VM, 'container': state}
    if state == 'running':
        try:
            result['qemu'] = await control('status', vm_id=ident)
        except (aiohttp.ClientError, OSError, RuntimeError, TimeoutError) as exc:
            result['qemu_error'] = str(exc) or 'Monitor timed out'
    return result


async def wait_for_vm(target, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = await container_state()
        if target == 'exited' and state == target:
            return
        if target == 'running' and state == target:
            try:
                if (await control('status'))['running']:
                    return
            except (aiohttp.ClientError, OSError, RuntimeError, TimeoutError):
                pass
        await asyncio.sleep(0.5)
    raise RuntimeError(f'Timed out waiting for {target}. Check vm_status and the console.')


async def change_power(action, state, timeout_seconds):
    if state not in ('running', 'exited', 'created'):
        raise RuntimeError(f'Unsupported current container state: {state}')
    if action == 'restart' or (action == 'start' and state != 'running'):
        await asyncio.to_thread(build_setup_iso, STATE)
    if action != 'start' and state == 'running':
        await control('powerdown')
        await wait_for_vm('exited', timeout_seconds)
        state = 'exited'
    if action != 'shutdown':
        if state != 'running':
            await host('docker', 'start', VM)
        await wait_for_vm('running', timeout_seconds)


TimeoutSeconds = Annotated[int, Field(ge=5, le=180)]


@export_tool
async def vm_power(action: Literal['start', 'shutdown', 'restart'],
                   timeout_seconds: TimeoutSeconds = 60, vm_id: str | None = None) -> dict:
    """Start the VM or request ACPI shutdown. Restart starts after confirmed shutdown.
    Windows may require a user to close applications. Timeouts do not force a stop.
    """
    ident = target_id(vm_id)
    if ident:
        if action != 'start':
            await asyncio.to_thread(manager.stop_vm, ident, False, timeout_seconds)
        if action != 'shutdown':
            await asyncio.to_thread(manager.start_vm, ident)
        return await vm_status(ident)
    with management_lock():
        await change_power(action, await container_state(), timeout_seconds)
        return await vm_status()


def running_internet_enabled(pid):
    try:
        args = Path(f'/proc/{pid}/cmdline').read_bytes().split(b'\0')
    except OSError:
        return None
    for flag, spec in zip(args, args[1:]):
        if flag != b'-netdev':
            continue
        options = spec.split(b',')
        if options[0] == b'user' and b'id=transfernet' in options:
            restriction = next((option for option in options if option.startswith(b'restrict=')),
                               b'restrict=off')
            return {b'restrict=off': True, b'restrict=on': False}.get(restriction)
    return None


@export_tool
async def vm_internet_status(vm_id: str | None = None) -> dict:
    """Report the running VM's outbound NAT setting and the saved setting for its next boot.
    A null current_enabled indicates the VM is stopped or its configuration could not be read.
    """
    if ident := managed_target(vm_id):
        return await asyncio.to_thread(manager.internet_status, ident)
    state, pid = (await host('docker', 'inspect', '--format', '{{.State.Status}} {{.State.Pid}}', VM)).split()
    current = running_internet_enabled(int(pid)) if state == 'running' else None
    next_boot = (STATE / 'internet-enabled').is_file()
    return {'container': state, 'current_enabled': current, 'next_boot_enabled': next_boot,
            'restart_required': state == 'running' and current != next_boot}


@export_tool
async def vm_set_internet(enabled: bool, apply_now: bool = False,
                          timeout_seconds: TimeoutSeconds = 60, vm_id: str | None = None) -> dict:
    """Enable or disable outbound IPv4 NAT. Saves the setting for the next start.
    apply_now gracefully restarts a running VM only if needed. A stopped VM stays stopped.
    If restart fails, the saved choice remains pending. File transfer remains available.
    """
    if ident := managed_target(vm_id):
        await asyncio.to_thread(manager.set_internet, ident, enabled)
        info = await vm_internet_status(ident)
        if apply_now and info['restart_required']:
            await vm_power('restart', timeout_seconds, ident)
            info = await vm_internet_status(ident)
        return info
    with management_lock():
        info = await vm_internet_status()
        state = info['container']
        if state not in ('running', 'exited', 'created'):
            raise RuntimeError(f'Unsupported current container state: {state}')
        marker = STATE / 'internet-enabled'
        if enabled:
            marker.touch(mode=0o600, exist_ok=True)
        else:
            marker.unlink(missing_ok=True)
        if apply_now and state == 'running' and info['current_enabled'] != enabled:
            await change_power('restart', state, timeout_seconds)
            info = await vm_internet_status()
            if info['current_enabled'] != enabled:
                raise RuntimeError('The VM restarted, but the requested internet setting could not be verified')
            return info
        return dict(info, next_boot_enabled=enabled,
                    restart_required=state == 'running' and info['current_enabled'] != enabled)


def catalog(state=None):
    files = {}
    media = PROJECT if state is None else manager.media
    for prefix, directory in [('workspace', media), ('guest-tools', state or STATE)]:
        for path in sorted(directory.glob('*')):
            if manager.is_iso(path):
                files[f'{prefix}/{path.name}'] = path
    return files


def next_medium(selection=None):
    selection = selection or SELECTION
    if selection.is_symlink():
        return '/vm-clean/' + os.readlink(selection)
    return '/media/windows11.iso'


@export_tool
async def list_images(vm_id: str | None = None) -> dict:
    """List selectable installation and tools ISOs with current and next-boot media."""
    ident = managed_target(vm_id)
    state = manager.vm_dir(ident) if ident else None
    selection = state / 'selected-install.iso' if state else SELECTION
    result = {'images': [{'id': key, 'bytes': path.stat().st_size}
                         for key, path in catalog(state).items()], 'next_boot': next_medium(selection)}
    power = (await vm_status(ident))['container'] if ident else await container_state()
    current = (await control('medium', vm_id=ident))['path'] if power == 'running' else None
    result['current'] = result['next_boot'] if current == '/vm-clean/selected-install.iso' else current
    return result


def stage_iso(path, staged):
    if staged.exists():
        if staged.samefile(path):
            return
        source = path.stat()
        copy = staged.stat()
        if source.st_dev != copy.st_dev and (source.st_size, source.st_mtime_ns) == (copy.st_size, copy.st_mtime_ns):
            return
        raise RuntimeError('Staged ISO differs from the workspace ISO')
    try:
        os.link(path, staged)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        # Keep the selected, read-only ISO available across container recreation.
        temp = staged.with_name('.media-' + uuid.uuid4().hex)
        try:
            shutil.copy2(path, temp)
            temp.replace(staged)
        finally:
            temp.unlink(missing_ok=True)


@export_tool
async def select_image(image_id: str, vm_id: str | None = None) -> dict:
    """Mount a listed ISO on the installation CD drive and select it for subsequent starts."""
    ident = managed_target(vm_id)
    state = manager.vm_dir(ident) if ident else STATE
    selection = state / 'selected-install.iso' if ident else SELECTION
    with manager.edit() if ident else management_lock():
        path = catalog(state if ident else None).get(image_id)
        if path is None:
            raise ValueError('Use an image id from list_images')
        power = (await vm_status(ident))['container'] if ident else await container_state()
        if power not in ('running', 'exited', 'created', 'stopped'):
            raise RuntimeError(f'Unsupported current container state: {power}')
        if image_id.startswith('workspace/'):
            directory = state / 'media'
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            staged = directory / path.name
            await asyncio.to_thread(stage_iso, path, staged)
            path = staged
        relative = path.relative_to(state)
        selected = '/vm-clean/' + str(relative)
        previous = selection.readlink() if selection.is_symlink() else None
        if previous is None and selection.exists():
            raise RuntimeError('Selection path is occupied')
        temp = state / ('.selected-' + uuid.uuid4().hex)
        try:
            temp.symlink_to(relative)
            os.replace(temp, selection)
            if power == 'running':
                try:
                    await control('mount', vm_id=ident, path=selected)
                except BaseException:
                    if previous is None:
                        selection.unlink()
                    else:
                        temp.symlink_to(previous)
                        os.replace(temp, selection)
                    raise
        finally:
            temp.unlink(missing_ok=True)
        return {'image_id': image_id, 'next_boot': selected,
                'current': (await control('medium', vm_id=ident))['path'] if power == 'running' else None}


@export_tool
async def console_screen(vm_id: str | None = None) -> Image:
    """Capture the current guest framebuffer at native resolution as a PNG."""
    return Image(data=await control('screen', vm_id=vm_id), format='png')


@export_tool
async def console_demo_show(x: Coord, y: Coord, text: str,
                            duration_seconds: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 5,
                            pointer_x: Coord | None = None, pointer_y: Coord | None = None, vm_id: str | None = None,
                            endpoint_id: str | None = None, tab_id: str | None = None) -> dict:
    """Show a timed walkthrough in the browser console. x/y anchor the caption's top-left.
    All coordinates use 0..32767. The highlighted pointer follows console mouse input.
    Set both pointer coordinates to point elsewhere without moving the guest mouse.
    Otherwise use the last console pointer or the caption anchor. Empty text shows only the pointer.
    Replaces the previous step. The countdown starts when the server accepts the step.
    Select an Android endpoint_id or a Chrome endpoint_id and tab_id. Windows uses vm_id.
    """
    if (pointer_x is None) != (pointer_y is None):
        raise ValueError('Supply both pointer coordinates together')
    step = dict(x=x, y=y, text=text, duration_seconds=duration_seconds, pointer_x=pointer_x, pointer_y=pointer_y)
    if path := endpoint_walkthrough_path(vm_id, endpoint_id, tab_id):
        return await endpoint_walkthrough(path, 'show', **step)
    return await control('demo-show', vm_id=vm_id, **step)


@export_tool
async def console_demo_clear(vm_id: str | None = None, endpoint_id: str | None = None,
                             tab_id: str | None = None) -> dict:
    """Dismiss the caption and pointer on a Windows VM, Android endpoint or Chrome tab."""
    if path := endpoint_walkthrough_path(vm_id, endpoint_id, tab_id):
        return await endpoint_walkthrough(path, 'clear')
    return await control('demo-clear', vm_id=vm_id)


@export_tool
async def console_pointer(x: Coord, y: Coord,
                          action: Literal['move', 'click', 'double_click', 'wheel_up', 'wheel_down']='move',
                          button: Literal['left', 'middle', 'right']='left', vm_id: str | None = None) -> str:
    """Move the absolute tablet or act at x/y. Both axes use 0..32767 edge-to-edge."""
    async with console_input(vm_id) as send:
        await send('move', x=x, y=y)
        if action.startswith('wheel'):
            await send('wheel', delta=-1 if action == 'wheel_up' else 1)
        elif action in ('click', 'double_click'):
            number = ('left', 'middle', 'right').index(button)
            for _ in range(2 if action == 'double_click' else 1):
                for down in (True, False):
                    await send('button', x=x, y=y, button=number, down=down)
    return 'Pointer events acknowledged'


@export_tool
async def console_drag(start_x: Coord, start_y: Coord, end_x: Coord, end_y: Coord, vm_id: str | None = None) -> str:
    """Drag with the left mouse button between two absolute tablet positions (0..32767)."""
    async with console_input(vm_id) as send:
        await send('button', x=start_x, y=start_y, button=0, down=True)
        for step in range(1, 9):
            await send('move', x=round(start_x + (end_x-start_x)*step/8),
                       y=round(start_y + (end_y-start_y)*step/8))
        await send('button', x=end_x, y=end_y, button=0, down=False)
    return 'Drag acknowledged'


@export_tool
async def console_keys(keys: Annotated[list[str], Field(min_length=1, max_length=8)], vm_id: str | None = None) -> str:
    """Press and release a QEMU key chord, e.g. ["ctrl","a"], ["meta_l","r"], ["ret"]."""
    if len(set(keys)) != len(keys) or any(key not in KEYS for key in keys):
        raise ValueError('Use distinct supported QEMU key names')
    async with console_input(vm_id) as send:
        await chord(send, keys)
    return 'Key events acknowledged'


@export_tool
async def console_text(text: str, method: Literal['type','paste']='type', vm_id: str | None = None) -> str:
    """Enter Unicode at the Windows focus using the signed-in user's COM1 helper.
    Paste updates the guest clipboard. Limit 64 KiB UTF-8.
    """
    if len(text.encode()) > 65536:
        raise ValueError('Text exceeds 64 KiB')
    async with console_input(vm_id) as send:
        await send(method, text=text)
    return 'Text acknowledged by Windows'


@export_tool
async def console_copy_selection(vm_id: str | None = None) -> str:
    """Copy the selected text in the guest and return it via the console bridge."""
    async with console_input(vm_id) as send:
        return await send('copy')


@export_tool
async def console_clipboard_read(vm_id: str | None = None) -> dict:
    """Read plain text from the signed-in Windows user's clipboard without sending Ctrl+C.
    Returns an empty string if there is no text. Limit 64 KiB UTF-8.
    """
    return await control('clipboard-read', vm_id=vm_id)


@export_tool
async def console_clipboard_write(text: str, vm_id: str | None = None) -> dict:
    """Replace the signed-in Windows user's clipboard text without pasting it.
    Pass an empty string to clear the clipboard. Limit 64 KiB UTF-8.
    """
    if len(text.encode()) > 65536:
        raise ValueError('Text exceeds 64 KiB')
    return await control('clipboard-write', vm_id=vm_id, text=text)


@export_tool
async def console_open_terminal(shell: Literal['powershell', 'cmd']='powershell', vm_id: str | None = None) -> str:
    """Open a visible guest shell via Windows Run. Check console_screen for readiness."""
    async with console_input(vm_id) as send:
        await chord(send, ['meta_l', 'r'])
        await asyncio.sleep(0.5)
        await send('type', text=shell + '.exe')
        await chord(send, ['ret'])
    return 'Terminal launch submitted'


@export_tool
async def console_cli(line: str, vm_id: str | None = None) -> str:
    """Type one command and press Enter in the focused guest terminal.
    Inspect console_screen for output, or select output and call console_copy_selection.
    """
    if not line or any(ord(c) < 32 for c in line) or len(line.encode()) > 65536:
        raise ValueError('Use one nonempty command line of at most 64 KiB')
    async with console_input(vm_id) as send:
        await send('type', text=line)
        await chord(send, ['ret'])
    return 'Command submitted to the focused guest terminal'


@export_tool
async def console_settings() -> dict:
    """Read the configured port, live port, service state and SSH forwarding arguments."""
    port = configured_port()
    active = await host('systemctl', '--user', 'show', UNIT, '-p', 'ActiveState', '--value')
    try:
        live = (await control('health'))['port']
    except (aiohttp.ClientError, OSError, RuntimeError, TimeoutError):
        live = None
    return {'host':'127.0.0.1', 'configured_port':port, 'live_port':live, 'service':active,
            'url':f'http://127.0.0.1:{port}/vms/', 'ssh_forward':f'-L {port}:127.0.0.1:{port}'}


async def restart_console(port):
    await host('systemctl', '--user', 'restart', UNIT, timeout=100)
    async with asyncio.timeout(15):
        while True:
            try:
                if (await control('health'))['port'] == port:
                    async with aiohttp.ClientSession() as session:
                        async with session.get(f'http://127.0.0.1:{port}/') as response:
                            response.raise_for_status()
                            return
            except (aiohttp.ClientError, OSError, RuntimeError):
                pass
            await asyncio.sleep(.2)


@export_tool
async def configure_console(port: Annotated[int, Field(ge=1024, le=65535)]) -> dict:
    """Set the loopback HTTP port and apply it. Browser clients reconnect after a change."""
    validate_port(port)
    SERVICE_STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with legacy_lock(SERVICE_STATE):
        old = configured_port()
        info = await console_settings()
        if info['live_port'] == port and old == port:
            return info
        if info['live_port'] != port:
            with socket.socket() as probe:
                probe.bind(('127.0.0.1', port))
        store_port(port)
        try:
            await restart_console(port)
        except BaseException:
            store_port(old)
            await restart_console(old)
            raise
        return await console_settings()


def transfer_scope(vm_id, token=None):
    if token is not None and vm_id is None and transfers.directory(token).is_dir():
        return None, {}, transfers.GUEST_HOST
    ident = managed_target(vm_id)
    if ident is None:
        return None, {}, transfers.GUEST_HOST
    vm = manager.vm(ident)
    return ident, {'store': manager.vm_dir(ident) / 'transfers'}, manager.transfer_network(vm)[1]


async def prepare_file_server(ident=None):
    if ident:
        with manager.edit():
            vm = manager.vm(ident)
            states = await asyncio.to_thread(manager.statuses)
            power = states.get(manager.vm_container(vm), 'stopped')
            if power not in ('running', 'created', 'exited', 'stopped'):
                raise RuntimeError(f'Cannot prepare transfer in VM state: {power}')
            return await control('transfer-server', vm_id=ident, attach=power == 'running')
    with management_lock():
        power = await container_state()
        if power not in ('running', 'created', 'exited'):
            raise RuntimeError(f'Cannot prepare transfer in VM state: {power}')
        return await control('transfer-server', attach=power == 'running')


@export_tool
async def file_begin_download(filename: str, size: Annotated[int, Field(ge=0)],
                              vm_id: str | None = None) -> dict:
    """Begin MCP client -> VM transfer. Retain the VM id when calling the chunk tools."""
    ident, scope, host = transfer_scope(vm_id)
    with manager.edit() if ident else management_lock():
        if ident:
            manager.vm(ident)
        token = await asyncio.to_thread(transfers.create, 'to_vm', filename, size, **scope)
        return transfers.describe(token, host=host, **scope)


@export_tool
async def file_write_chunk(transfer_id: str, offset: Annotated[int, Field(ge=0)],
                           data_base64: str, vm_id: str | None = None,
                           endpoint_id: str | None = None) -> dict:
    """Append up to max_chunk raw bytes encoded as base64. For an APK transfer, pass endpoint_id."""
    if endpoint_id is not None:
        scope = {'store': android_apk.transfer_store(manager, endpoint_id, vm_id)}
    else:
        _, scope, _ = transfer_scope(vm_id, transfer_id)
    return await asyncio.to_thread(transfers.write_chunk, transfer_id, offset, data_base64, **scope)


@export_tool
async def file_publish(transfer_id: str, vm_id: str | None = None) -> dict:
    """Finish staging and return a guest-only URL. Use file_deliver to save it directly in Windows."""
    ident, scope, host = transfer_scope(vm_id, transfer_id)
    await asyncio.to_thread(transfers.publish, transfer_id, **scope)
    network = await prepare_file_server(ident)
    return dict(transfers.describe(transfer_id, host=host, **scope), **network)


@export_tool
async def file_deliver(transfer_id: str, vm_id: str | None = None) -> dict:
    """Save a file_publish transfer to the signed-in Windows user's Downloads with the guest helper.
    Use the same vm_id. Returns the actual path after saving. Repeating creates a separate copy.
    Use file_discard to free the staging slot after successful delivery.
    """
    return await control('transfer-deliver', vm_id=vm_id, transfer_id=transfer_id)


@export_tool
async def file_request_upload(vm_id: str | None = None) -> dict:
    """Open the returned URL in the VM browser to choose a file for Windows -> MCP.
    Once file_status shows ready, read with file_read_chunk and clean up with file_discard.
    """
    ident, scope, host = transfer_scope(vm_id)
    network = await prepare_file_server(ident)
    with manager.edit() if ident else management_lock():
        if ident:
            manager.vm(ident)
        token = await asyncio.to_thread(transfers.create, 'from_vm', **scope)
        return dict(transfers.describe(token, host=host, **scope), **network)


@export_tool
async def file_status(transfer_id: str, vm_id: str | None = None, endpoint_id: str | None = None) -> dict:
    """Get progress for a VM transfer or an APK transfer on the specified Android endpoint."""
    if endpoint_id is not None:
        store = android_apk.transfer_store(manager, endpoint_id, vm_id)
        return await asyncio.to_thread(android_apk.transfer_status, transfer_id, store)
    _, scope, host = transfer_scope(vm_id, transfer_id)
    return await asyncio.to_thread(transfers.describe, transfer_id, host=host, **scope)


@export_tool
async def file_read_chunk(transfer_id: str, offset: Annotated[int, Field(ge=0)],
                          length: Annotated[int, Field(gt=0, le=transfers.CHUNK)] = 49152,
                          vm_id: str | None = None) -> dict:
    """Read uploaded bytes as base64. Continue from next_offset until eof."""
    _, scope, _ = transfer_scope(vm_id, transfer_id)
    return await asyncio.to_thread(transfers.read_chunk, transfer_id, offset, length, **scope)


@export_tool
async def file_discard(transfer_id: str, vm_id: str | None = None, endpoint_id: str | None = None) -> dict:
    """Remove staged VM transfer or Android APK bytes from the console host."""
    if endpoint_id is not None:
        scope = {'store': android_apk.transfer_store(manager, endpoint_id, vm_id)}
    else:
        _, scope, _ = transfer_scope(vm_id, transfer_id)
    await asyncio.to_thread(transfers.discard, transfer_id, **scope)
    return {'removed': True}


manager = VMManager()


@export_tool
async def vm_inventory() -> dict:
    """List Windows VMs, Chrome/Linux/Android containers, templates, installation ISO IDs and network topologies."""
    return await asyncio.to_thread(manager.overview)

@export_tool
async def vm_iso_register(source: str) -> dict:
    """Register an ISO from an explicitly supplied absolute path on the VM host."""
    return await asyncio.to_thread(manager.register_iso, source)


@export_tool
async def vm_iso_rename(image_id: str, name: str) -> dict:
    """Change an installation ISO's display name while preserving its ID."""
    return await asyncio.to_thread(manager.rename_iso, image_id, name)


@export_tool
async def vm_iso_delete(image_id: str) -> dict:
    """Delete an unused installation ISO file from the host's ISO library."""
    return await asyncio.to_thread(manager.delete_iso, image_id)


@export_tool
async def vm_template_save(name: str, image_id: str, vcpus: int, ram_mib: int, disk_gib: int,
                           template_id: str | None = None) -> dict:
    """Create a VM template, or update it by ID. Existing VMs retain their original settings."""
    return await asyncio.to_thread(manager.save_template, name, image_id, vcpus, ram_mib, disk_gib, template_id)


@export_tool
async def vm_template_delete(template_id: str) -> dict:
    """Delete a template from future selection. VMs created from it are retained."""
    return await asyncio.to_thread(manager.delete_template, template_id)


@export_tool
async def vm_create(name: str, template_id: str, topology_id: str | None = None,
                    segment: str | None = None, internet_enabled: bool = False,
                    username: str | None = None, template_revision: str | None = None) -> dict:
    """Create a stopped VM. A topology and its segment CIDR attach a NIC.

    Set username only when a passwordless local administrator is wanted during Windows setup.
    Provide template_revision to reject changes to the reviewed template.
    """
    return await asyncio.to_thread(manager.create_vm, name, template_id, topology_id, segment, internet_enabled,
                                   username=username, template_revision=template_revision)


@export_tool
async def vm_start(vm_id: str) -> dict:
    """Start a managed VM. The initial start creates its disk and boots the selected installer."""
    return await asyncio.to_thread(manager.start_vm, vm_id)


@export_tool
async def vm_stop(vm_id: str, force: bool = False, timeout_seconds: TimeoutSeconds = 60) -> dict:
    """Request ACPI shutdown and wait. Set force to true to cut power immediately."""
    return await asyncio.to_thread(manager.stop_vm, vm_id, force, timeout_seconds)


@export_tool
async def vm_delete(vm_id: str, force: bool = False) -> dict:
    """Permanently delete a VM and its disk. Force cuts power and deletes a running VM."""
    return await asyncio.to_thread(manager.delete_vm, vm_id, force)


@export_tool
async def vm_set_network(vm_id: str, topology_id: str | None = None, segment: str | None = None) -> dict:
    """Connect a stopped VM to a segment by CIDR, or disconnect it by omitting topology and segment."""
    return await asyncio.to_thread(manager.set_vm_network, vm_id, topology_id, segment)


@export_tool
async def vm_topology_save(name: str, segments: list[str], proxy: bool = False,
                           topology_id: str | None = None) -> dict:
    """Create or edit a router topology with private IPv4 CIDRs and optional transparent TCP proxy."""
    return await asyncio.to_thread(manager.save_topology, name, segments, proxy, topology_id)


@export_tool
async def vm_topology_delete(topology_id: str) -> dict:
    """Delete a topology after disconnecting its VMs and containers."""
    return await asyncio.to_thread(manager.delete_topology, topology_id)


@export_tool
async def vm_topology_dns_save(topology_id: str, records: list[dict[str, str]] | None) -> dict:
    """Configure A records ({name, address}) for a topology. Use null to disable its DNS service."""
    return await asyncio.to_thread(manager.set_topology_dns, topology_id, records)


@export_tool
async def vm_topology_power(topology_id: str, running: bool) -> dict:
    """Start or stop the topology's router, DNS and optional transparent proxy."""
    return await asyncio.to_thread(manager.power_topology, topology_id, running)


@export_tool
async def container_create(name: str, kind: Literal['browser', 'linux', 'android'],
                           topology_id: str | None = None, segment: str | None = None,
                           internet_enabled: bool = False, gpu_enabled: bool = False) -> dict:
    """Create a Chrome, Linux or Android container entry, optionally connected to a topology CIDR."""
    return await asyncio.to_thread(manager.create_endpoint, name, kind, topology_id, segment, internet_enabled,
                                   gpu_enabled)


@export_tool
async def container_set_gpu(endpoint_id: str, enabled: bool) -> dict:
    """Enable or disable NVIDIA acceleration for a stopped Chrome container."""
    return await asyncio.to_thread(manager.set_endpoint_gpu, endpoint_id, enabled)


@export_tool
async def container_set_internet(endpoint_id: str, enabled: bool) -> dict:
    """Allow or disable individual NAT on a stopped container without a topology."""
    return await asyncio.to_thread(manager.set_endpoint_internet, endpoint_id, enabled)


@export_tool
async def container_prepare_project(endpoint_id: str) -> dict:
    """Create editable compose.yaml and Dockerfile on the VM host and return their paths."""
    return await asyncio.to_thread(manager.prepare_endpoint_project, endpoint_id)


@export_tool
async def container_apply_project(endpoint_id: str) -> dict:
    """Rebuild a stopped endpoint from its Compose project. Persistent home/profile data is kept."""
    return await asyncio.to_thread(manager.apply_endpoint_project, endpoint_id)


@export_tool
async def container_set_network(endpoint_id: str, topology_id: str | None = None,
                                segment: str | None = None) -> dict:
    """Move a stopped Chrome, Linux or Android container to a segment, or disconnect it."""
    return await asyncio.to_thread(manager.set_endpoint_network, endpoint_id, topology_id, segment)


@export_tool
async def container_start(endpoint_id: str) -> dict:
    """Start an Android, Chrome or Linux container by its ID from vm_inventory."""
    return await asyncio.to_thread(manager.start_endpoint, endpoint_id)


@export_tool
async def container_stop(endpoint_id: str) -> dict:
    """Stop a container while retaining its data."""
    return await asyncio.to_thread(manager.stop_endpoint, endpoint_id)


@export_tool
async def vm_logs(vm_id: str, lines: int = 80) -> str:
    """Read recent Windows VM startup and runtime logs, even while its display is unavailable."""
    return await asyncio.to_thread(manager.session_logs, 'vms', vm_id, lines)


@export_tool
async def container_logs(endpoint_id: str, lines: int = 80) -> str:
    """Read recent startup and runtime logs for Chrome, Linux or Android, even before the console connects."""
    return await asyncio.to_thread(manager.session_logs, 'endpoints', endpoint_id, lines)


@export_tool
async def container_delete(endpoint_id: str) -> dict:
    """Permanently delete a stopped container and its data."""
    return await asyncio.to_thread(manager.delete_endpoint, endpoint_id)


@export_tool
async def android_apk_begin(endpoint_id: str, filename: str,
                            size: Annotated[int, Field(gt=0, le=android_apk.MAX_BYTES)]) -> dict:
    """Stage one APK for Android. Send its bytes with file_write_chunk and the same endpoint_id."""
    android_apk.validate(filename, size)
    store = android_apk.transfer_store(manager, endpoint_id)
    ident = await asyncio.to_thread(transfers.create, 'to_vm', filename, size, store=store)
    return android_apk.transfer_status(ident, store)


@export_tool
async def android_install_apk(endpoint_id: str, transfer_id: str, replace: bool = False) -> dict:
    """Install the completed APK transfer. Set replace=true to update an existing app. Discard the transfer afterwards."""
    store = android_apk.transfer_store(manager, endpoint_id)
    await asyncio.to_thread(transfers.publish, transfer_id, store=store)
    with transfers.locked(transfer_id, store=store) as (slot, info), (slot / 'payload').open('rb') as apk:
        return await android_apk.install(manager, endpoint_id, info['name'], apk, info['size'], replace)


@export_tool
async def android_screen(endpoint_id: str) -> Image:
    """Capture the Android guest display as a PNG."""
    async with android_access.connect(manager, endpoint_id) as device:
        screenshot = await device.screenshot()
        return Image(data=screenshot.image, format='png')


@export_tool
async def android_input(endpoint_id: str, event: dict) -> dict:
    """Send an Android key, tap at native screenshot coordinates, or insert UTF-8 text in the focused field.
    Use {"key":"WakeUp"} before interacting with a sleeping display. Power toggles it. WakeUp leaves
    authentication to the user. A screenshot can show the last frame even while Android is asleep.
    """
    async with android_access.connect(manager, endpoint_id) as device:
        if set(event) == {'x', 'y'}:
            await device.event(dict(event, pressed=True), touch_id=9)
            await device.event(dict(event, pressed=False), touch_id=9)
        elif set(event) in ({'key'}, {'text'}):
            await device.event(event)
        else:
            raise ValueError('キー、タップ座標、テキストのいずれかを指定してください')
    if set(event) == {'x', 'y'}:
        await report_demo_move(endpoint_id, None, event['x'], event['y'])
    return {'sent': True}


@export_tool
async def android_swipe(endpoint_id: str, start_x: int, start_y: int,
                        end_x: int, end_y: int, duration_ms: int = 300) -> dict:
    """Swipe between two Android screen coordinates in 50 to 2000 milliseconds."""
    if not 50 <= duration_ms <= 2000 or any(not 0 <= coord <= 4096 for coord in (start_x, start_y, end_x, end_y)):
        raise ValueError('スワイプの座標と時間を確認してください')
    steps = max(2, duration_ms // 25)
    point = {'x': start_x, 'y': start_y, 'pressed': True}
    async with android_access.connect(manager, endpoint_id) as device:
        await device.event(point, touch_id=9)
        try:
            for step in range(1, steps + 1):
                await asyncio.sleep(duration_ms / steps / 1000)
                point.update(x=round(start_x + (end_x - start_x) * step / steps),
                             y=round(start_y + (end_y - start_y) * step / steps))
                await device.event(point, touch_id=9)
        finally:
            await device.event(dict(point, pressed=False), touch_id=9)
    await report_demo_move(endpoint_id, None, end_x, end_y)
    return {'sent': True}


@export_tool
async def container_media(endpoint_id: str) -> dict:
    """Discover speaker output and microphone/camera input. Open the binary WSS URLs with the SSE bearer token. For Chrome mic/camera, append ?tab_id=<ID from browser_tabs> to grant the tab's current site permission for the stream."""
    return await asyncio.to_thread(lambda: endpoint_media.describe(manager, endpoint_id, wss_base()))


@export_tool
async def browser_tabs(endpoint_id: str) -> list[dict]:
    """List the IDs, URLs and titles of the Chrome tabs."""
    return await endpoint_access.tabs(manager, endpoint_id)


@export_tool
async def browser_new_tab(endpoint_id: str, url: str = 'about:blank') -> dict:
    """Open a Chrome tab at HTTP(S), chrome://extensions/, or a chrome-extension:// URL."""
    return await endpoint_access.new_tab(manager, endpoint_id, url)


@export_tool
async def browser_close_tab(endpoint_id: str, tab_id: str) -> dict:
    """Close a Chrome tab."""
    return await endpoint_access.close_tab(manager, endpoint_id, tab_id)


@export_tool
async def browser_navigate(endpoint_id: str, tab_id: str, url: str) -> dict:
    """Navigate to HTTP(S), chrome://extensions/, or a chrome-extension:// URL."""
    return await endpoint_access.navigate(manager, endpoint_id, tab_id, url)


@export_tool
async def browser_history(endpoint_id: str, tab_id: str,
                          action: Literal['back', 'forward', 'reload'] | None = None) -> dict:
    """Check a tab's history controls, or go back, go forward, or reload the current page."""
    return await endpoint_access.navigation_history(manager, endpoint_id, tab_id, action)


@export_tool
async def browser_screen(endpoint_id: str, tab_id: str) -> Image:
    """Capture the Chrome tab as a PNG."""
    return Image(data=await endpoint_access.capture(manager, endpoint_id, tab_id), format='png')


@export_tool
async def browser_input(endpoint_id: str, tab_id: str, event: dict) -> dict:
    """Send text ({type: text, text}), mouse or keyboard input to a Chrome tab."""
    result = await endpoint_access.send_input(manager, endpoint_id, tab_id, event)
    if event['type'] in ('mouseMoved', 'mousePressed', 'mouseReleased', 'mouseWheel'):
        await report_demo_move(endpoint_id, tab_id, event['x'], event['y'])
    return result


@export_tool
async def browser_import_session(endpoint_id: str, tab_id: str, origin: str, data: dict) -> dict:
    """Import user-supplied cookies, localStorage and sessionStorage into the tab's current origin."""
    return await endpoint_access.import_session(manager, endpoint_id, tab_id, origin, data)


@export_tool
async def browser_selection(endpoint_id: str, tab_id: str) -> dict:
    """Read the currently selected text in a Chrome tab, including regular text fields."""
    return await endpoint_access.selection(manager, endpoint_id, tab_id)


@export_tool
async def browser_playwright_connection(endpoint_id: str) -> dict:
    """Return the authenticated WSS endpoint for Playwright chromium.connect_over_cdp. Use the same bearer token as SSE."""
    async with endpoint_access.chrome_client(manager, endpoint_id) as client:
        path = await endpoint_access.browser_debug_path(client)
    base = await asyncio.to_thread(wss_base)
    if not base:
        raise ValueError('Start the authenticated LAN SSE service to connect Playwright')
    return {'cdp_url': f'{base}/cdp/{endpoint_id}{path}',
            'transport': 'cdp', 'authorization': 'Use the configured MCP SSE Bearer token'}


@export_tool
async def browser_devtools(endpoint_id: str, tab_id: str, method: str, params: dict | None = None) -> dict:
    """Send a Chrome DevTools Protocol command to a tab. Use browser_playwright_connection for persistent CDP sessions."""
    async with endpoint_access.devtools(manager, endpoint_id, tab_id) as browser:
        return await browser.call(method, params or {})


@export_tool
async def browser_extensions(endpoint_id: str) -> list[dict]:
    """List unpacked extensions, with the Chrome extension ID, version and enabled state."""
    return await browser_extensions_api.list_installed(manager, endpoint_id)


@export_tool
async def browser_extension_install(endpoint_id: str, zip_base64: str, extension_id: str | None = None) -> dict:
    """Install a Manifest V3 ZIP. Supply an existing extension_id to replace its source and reload."""
    archive = browser_extensions_api.decode_zip(zip_base64)
    return await browser_extensions_api.install(manager, endpoint_id, archive, extension_id)


@export_tool
async def browser_extension_source(endpoint_id: str, extension_id: str, path: str | None = None) -> dict:
    """List source files of a managed extension or read a UTF-8 source file by its relative path."""
    return await browser_extensions_api.source(manager, endpoint_id, extension_id, path)


@export_tool
async def browser_extension_edit(endpoint_id: str, extension_id: str, changes: dict[str, str | None]) -> dict:
    """Edit UTF-8 source files by relative path and reload. A null value removes a file."""
    return await browser_extensions_api.edit_source(manager, endpoint_id, extension_id, changes)


@export_tool
async def browser_extension_activate(endpoint_id: str, extension_id: str, tab_id: str) -> dict:
    """Trigger the extension's toolbar action on the specified Chrome tab."""
    return await browser_extensions_api.activate(manager, endpoint_id, extension_id, tab_id)


@export_tool
async def browser_extension_developer_mode(endpoint_id: str, tab_id: str, enabled: bool) -> dict:
    """Toggle Developer mode in the chrome://extensions tab of this profile."""
    return await endpoint_access.extension_developer_mode(manager, endpoint_id, tab_id, enabled)


@export_tool
async def browser_extension_remove(endpoint_id: str, extension_id: str) -> dict:
    """Uninstall a managed extension and remove the source uploaded for it."""
    return await browser_extensions_api.remove(manager, endpoint_id, extension_id)


@export_tool
async def linux_exec(endpoint_id: str, command: str, timeout: int = 30) -> dict:
    """Execute a command over SSH in the managed Linux container and return stdout, stderr and exit status."""
    return await endpoint_access.linux_exec(manager, endpoint_id, command, timeout)


@export_tool
async def linux_tmux_sessions(endpoint_id: str) -> dict:
    """List the Linux endpoint's tmux sessions shared with the Web SSH tabs. Ensure default exists."""
    return await linux_tmux.sessions(manager, endpoint_id)


@export_tool
async def linux_tmux_create(endpoint_id: str, session: str) -> dict:
    """Create a detached tmux session visible as a Web SSH tab."""
    return await linux_tmux.create(manager, endpoint_id, session)


@export_tool
async def linux_tmux_capture(endpoint_id: str, session: str = 'default', lines: int = 200) -> dict:
    """Read the active tmux pane in the named session, including recent scrollback."""
    return await linux_tmux.capture(manager, endpoint_id, session, lines)


@export_tool
async def linux_tmux_send(endpoint_id: str, text: str = '', session: str = 'default', enter: bool = False) -> dict:
    """Paste literal one-line input in the active tmux pane and optionally press Enter."""
    return await linux_tmux.send(manager, endpoint_id, session, text, enter)


@export_tool
async def hermes_run(prompt: str, vm_ids: list[str] | None = None,
                     endpoint_ids: list[str] | None = None, timeout_seconds: int = 420,
                     agentmail_keys: bool = False) -> dict:
    """Run a separate Hermes task with the shared console skill and only the selected devices.
    No browser history or current screen is inherited. Set agentmail_keys to allow AgentMail key metadata.
    """
    return await hermes_bridge.run_task(manager, tools, prompt, vm_ids or [], endpoint_ids or [], timeout_seconds,
                                        agentmail_keys=agentmail_keys)


@export_tool
async def hermes_inspect() -> dict:
    """Inspect the shared Hermes console skill, revision, rollback availability, image and model IDs.
    Use hermes_evaluate for a simulated trial, then hermes_train to apply reviewed guidance.
    """
    return await asyncio.to_thread(training.inspect_skill, hermes_bridge.STATE)


@export_tool
async def hermes_evaluate(prompt: str, expected_tool: str | None = None, guidance: str | None = None,
                          expected_arguments: dict | None = None) -> dict:
    """Test the current skill or preview additional guidance with the configured inference model.
    Uses a synthetic inventory. Reports simulated actions without changing devices or saving guidance.
    Set expected_tool and optionally expected_arguments to match a subset of the tool's input fields.
    """
    from hermes.evaluation import evaluate

    skill = await asyncio.to_thread(training.preview, hermes_bridge.STATE, guidance)
    catalog, _ = create_mcp()
    return await evaluate(await catalog.list_tools(), prompt, skill, expected_tool,
                          expected_arguments=expected_arguments)


async def update_hermes_skill(expected_revision, guidance=None, *, rollback=False):
    state = hermes_bridge.STATE
    result = await asyncio.to_thread(training.update, state, expected_revision, guidance, rollback=rollback)
    if result.get('refresh_pending') or not (state / 'webapp').is_dir():
        return result
    # The Webapp and MCP run in different processes. Hermes owns the prompt
    # cache and applies a refresh on the next turn, preserving active sessions.
    try:
        ids = await host('docker', 'ps', '--filter', 'label=' + training.webapp_label(state), '--quiet')
    except (OSError, RuntimeError, TimeoutError):
        result['refresh_pending'] = True
        return result
    refreshed = await asyncio.gather(*(
        host('docker', 'exec', ident, '/opt/hermes/bin/hermes', 'sessions', 'refresh-prompts')
        for ident in ids.splitlines()
    ), return_exceptions=True)
    if any(isinstance(item, BaseException) for item in refreshed):
        result['refresh_pending'] = True
    return result


@export_tool
async def hermes_train(guidance: str, expected_revision: str) -> dict:
    """Append approved guidance for Hermes tasks, chat and delegated voice requests on their next turn.
    Pass the revision from hermes_inspect. Use reviewed plain text and never include secrets.
    If refresh_pending is true the change was saved but a Webapp may need a restart. Do not repeat it.
    """
    return await update_hermes_skill(expected_revision, guidance)


@export_tool
async def hermes_rollback(expected_revision: str) -> dict:
    """Undo the last shared console skill change using the current revision from hermes_inspect.
    If refresh_pending is true the undo was saved but a Webapp may need a restart. Do not repeat it.
    """
    return await update_hermes_skill(expected_revision, rollback=True)


def stream_target(vm_id, endpoint_id=None, tab_id=None):
    if path := endpoint_walkthrough_path(vm_id, endpoint_id, tab_id):
        return StreamTarget(path, endpoint_id=endpoint_id, tab_id=tab_id)
    ident = target_id(vm_id)
    regular = managed_target(ident)
    # A no-ID request uses the legacy control route even after the VM has been imported.
    selected = ident
    if selected is None:
        selected = next((vm['id'] for vm in manager.read()['vms'].values()
                         if vm.get('legacy_container') and not vm.get('deleting')), None)
    return StreamTarget(target_path(ident), manager.vm_dir(regular) if regular else None, vm_id=selected)


def create_mcp():
    mcp = FastMCP('Windows VM Console')
    for tool in tools:
        mcp.add_tool(tool)
    mailbox.register(mcp, hermes_bridge.STATE)
    return mcp, install_live_stream(mcp, connection, stream_target)


def create_session():
    return create_mcp()[1]


if __name__ == '__main__':
    asyncio.run(create_session()())
