"""Install and edit unpacked extensions within a managed Chrome profile."""
import asyncio
import base64
import binascii
import fcntl
import io
import json
import re
import shutil
import stat
import tempfile
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from endpoint_access import action_tab_target, service_socket

MAX_ZIP = 8 * 1024 * 1024
EXT_ROOT = PurePosixPath('/endpoint/home/extensions')


def extension_id(value):
    if not isinstance(value, str) or not re.fullmatch('[a-p]{32}', value):
        raise ValueError('拡張機能のIDが無効です')
    return value


async def command(manager, endpoint_id, method, **params):
    socket = service_socket(manager, endpoint_id, 'browser').with_name('ext.sock')
    if not socket.is_socket():
        raise ValueError('拡張機能を利用するにはChromeコンテナを更新して再起動してください')
    async with asyncio.timeout(25):
        reader, writer = await asyncio.open_unix_connection(socket, limit=1024 * 1024)
        try:
            writer.write(json.dumps({'method': 'Extensions.' + method, 'params': params}).encode() + b'\n')
            await writer.drain()
            result = json.loads(await reader.readline())
        finally:
            writer.close()
            await writer.wait_closed()
    if 'error' in result:
        raise ValueError(result['error']['message'])
    return result['result']


def public(item):
    return {key: item[key] for key in ('id', 'name', 'version', 'enabled')}


async def list_installed(manager, endpoint_id):
    installed = (await command(manager, endpoint_id, 'getExtensions'))['extensions']
    root = manager.endpoint_dir(endpoint_id) / 'home/extensions'
    result = []
    for item in installed:
        entry = public(item)
        path = PurePosixPath(item['path'])
        if entry['enabled'] and path.parent == EXT_ROOT:
            try:
                manifest = json.loads(await asyncio.to_thread(read_file, root / path.name, 'manifest.json'))
                popup = urlsplit(manifest.get('action', {}).get('default_popup', ''))
                if popup.path and not (popup.scheme or popup.netloc):
                    entry['popup_url'] = 'chrome-extension://' + entry['id'] + '/' + popup.geturl().lstrip('/')
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        result.append(entry)
    return result


async def details(manager, endpoint_id, ident):
    extension_id(ident)
    for item in (await command(manager, endpoint_id, 'getExtensions'))['extensions']:
        if item['id'] == ident:
            path = PurePosixPath(item['path'])
            if path.parent != EXT_ROOT:
                raise ValueError('管理対象のZIPから導入した拡張機能を指定してください')
            return item, path.name
    raise ValueError('拡張機能が見つかりません')


def decode_zip(value):
    if not isinstance(value, str) or len(value) > ((MAX_ZIP + 2) // 3) * 4:
        raise ValueError('ZIPは8 MiBまでです')
    try:
        return base64.b64decode(value, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError('ZIPをBase64で指定してください') from exc


def unpack(data, target):
    if len(data) > MAX_ZIP:
        raise ValueError('ZIPは8 MiBまでです')
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zipped:
            items = [(PurePosixPath(item.filename), item) for item in zipped.infolist()]
            if len(items) > 4096 or sum(item.file_size for _, item in items) > 32 * 1024**2:
                raise ValueError('展開後は4096ファイル、32 MiBまでです')
            if any(not path.parts or path.is_absolute() or '..' in path.parts or '\\' in item.filename
                   or stat.S_ISLNK(item.external_attr >> 16) for path, item in items):
                raise ValueError('ZIPのファイルパスが無効です')
            files = [(path, item) for path, item in items if not item.is_dir()]
            prefix = next((path.parent for path, _ in files if path == PurePosixPath('manifest.json')), None)
            if prefix is None:
                roots = {path.parts[0] for path, _ in files}
                if len(roots) == 1:
                    prefix = PurePosixPath(next(iter(roots)))
            if prefix is None or not any(path == prefix / 'manifest.json' for path, _ in files):
                raise ValueError('ZIPのルートにmanifest.jsonを入れてください')
            for path, item in files:
                output = target / path.relative_to(prefix)
                output.parent.mkdir(parents=True, exist_ok=True)
                with zipped.open(item) as source, output.open('xb') as destination:
                    shutil.copyfileobj(source, destination)
            manifest = json.loads((target / 'manifest.json').read_text())
            if not isinstance(manifest, dict) or manifest.get('manifest_version') != 3:
                raise ValueError('Manifest V3の拡張機能を指定してください')
    except (zipfile.BadZipFile, RuntimeError, FileExistsError, NotADirectoryError) as exc:
        raise ValueError('有効な拡張機能のZIPを指定してください') from exc


@asynccontextmanager
async def edit(manager, endpoint_id):
    manager.endpoint(endpoint_id, 'browser')
    home = manager.endpoint_dir(endpoint_id) / 'home'
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (home / '.extensions.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('別の拡張機能操作が実行中です') from exc
        directory = home / 'extensions'
        directory.mkdir(mode=0o700, exist_ok=True)
        yield directory


async def apply_source(manager, endpoint_id, ident, populate):
    async with edit(manager, endpoint_id) as root:
        old, name = await details(manager, endpoint_id, ident) if ident else (None, None)
        with tempfile.TemporaryDirectory(prefix='.stage-', dir=root) as directory:
            stage = Path(directory) / 'source'
            await asyncio.to_thread(populate, root / name if name else None, stage)
            if name is None:
                name = Path(tempfile.mkdtemp(prefix='ext-', dir=root)).name
            destination = root / name
            backup = Path(directory) / 'previous'
            destination.rename(backup)
            stage.rename(destination)
            path = str(EXT_ROOT / name)
            try:
                result = await command(manager, endpoint_id, 'loadUnpacked', path=path)
                if old and result['id'] != ident:
                    await command(manager, endpoint_id, 'uninstall', id=result['id'])
                    raise ValueError('更新前の拡張機能と同じmanifestのkeyを使用してください')
            except BaseException:
                destination.rename(stage)
                if old:
                    backup.rename(destination)
                    try:
                        await command(manager, endpoint_id, 'loadUnpacked', path=path)
                    except (ValueError, OSError, TimeoutError):
                        pass
                raise
        return {'id': result['id']}


async def install(manager, endpoint_id, data, ident=None):
    def populate(previous, stage):
        stage.mkdir()
        unpack(data, stage)

    return await apply_source(manager, endpoint_id, ident, populate)


async def edit_source(manager, endpoint_id, ident, changes):
    if not isinstance(changes, dict) or not changes or len(changes) > 32:
        raise ValueError('変更は1〜32ファイルで指定してください')
    if any(value is not None and (not isinstance(value, str) or len(value.encode()) > 256 * 1024)
           for value in changes.values()):
        raise ValueError('変更するファイルはUTF-8で256 KiBまでです')

    def populate(previous, stage):
        shutil.copytree(previous, stage)
        for name, content in changes.items():
            if not isinstance(name, str):
                raise ValueError('相対パスでファイル名を指定してください')
            path = PurePosixPath(name)
            if not path.parts or path.is_absolute() or '..' in path.parts or '\\' in name:
                raise ValueError('相対パスでファイル名を指定してください')
            target = (stage / path).resolve()
            if not target.is_relative_to(stage.resolve()):
                raise ValueError('拡張機能内のファイルを指定してください')
            if content is None:
                target.unlink(missing_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding='utf-8')

    extension_id(ident)
    return await apply_source(manager, endpoint_id, ident, populate)


def read_file(root, path):
    source = (root / path).resolve()
    if not source.is_relative_to(root.resolve()) or not source.is_file():
        raise ValueError('拡張機能内のファイルを指定してください')
    with source.open('rb') as file:
        data = file.read(256 * 1024 + 1)
    if len(data) > 256 * 1024:
        raise ValueError('ファイルの読み取りは256 KiBまでです')
    return data.decode('utf-8')


async def source(manager, endpoint_id, ident, path=None):
    async with edit(manager, endpoint_id) as root:
        _, name = await details(manager, endpoint_id, ident)
        folder = root / name
        if path is not None:
            return {'path': path, 'text': await asyncio.to_thread(read_file, folder, path)}
        return {'files': sorted(str(file.relative_to(folder)) for file in folder.rglob('*') if file.is_file())}


async def activate(manager, endpoint_id, ident, tab_id):
    extension_id(ident)
    target = await action_tab_target(manager, endpoint_id, tab_id)
    await command(manager, endpoint_id, 'triggerAction', id=ident, targetId=target)
    return {'triggered': True}


async def remove(manager, endpoint_id, ident):
    async with edit(manager, endpoint_id) as root:
        _, name = await details(manager, endpoint_id, ident)
        await command(manager, endpoint_id, 'uninstall', id=ident)
        await asyncio.to_thread(shutil.rmtree, root / name, ignore_errors=True)
        return {'id': ident}
