"""Install a staged APK in a managed Android container."""
import asyncio
import fcntl
from contextlib import suppress

from endpoint_access import service_socket
import transfers

MAX_BYTES = 512 * 1024**2


def validate(name, size=None):
    transfers.filename(name)
    if not name.lower().endswith('.apk'):
        raise ValueError('.apk ファイルを指定してください')
    if size is not None and (type(size) is not int or not 0 < size <= MAX_BYTES):
        raise ValueError('APKは空でない512 MiB以下のファイルを指定してください')


def transfer_store(manager, endpoint_id, vm_id=None):
    if vm_id is not None:
        raise ValueError('vm_idとendpoint_idはどちらか一方を指定してください')
    manager.endpoint(endpoint_id, 'android')
    return manager.endpoint_dir(endpoint_id) / 'apk-transfers'


def transfer_status(transfer_id, store):
    data = transfers.describe(transfer_id, store=store)
    data.pop('url', None)
    return data


async def install(manager, endpoint_id, name, source, size, replace=False):
    validate(name, size)
    if type(replace) is not bool:
        raise ValueError('既存アプリを更新するか指定してください')
    service_socket(manager, endpoint_id, 'android')
    directory = manager.endpoint_dir(endpoint_id)
    with (directory / 'apk-install.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError('このAndroid端末で別のAPKをインストール中です') from exc
        source.seek(0)
        process = await asyncio.create_subprocess_exec(
            'docker', 'exec', '-i', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
            manager.endpoint_name(endpoint_id), 'adb', 'shell', '-T', 'pm', 'install',
            '-r' if replace else '-R', '-S', str(size), '--', '-', stdin=source,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), 300)
        except TimeoutError as exc:
            raise RuntimeError('Androidへのインストールがタイムアウトしました') from exc
        finally:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        output = stdout.decode(errors='replace').strip()
        if process.returncode or output.splitlines()[-1:] != ['Success']:
            lines = (stderr.decode(errors='replace').strip() or output).splitlines()
            detail = '\n'.join(lines[:2]) or 'Androidの起動状態を確認してください'
            raise RuntimeError('APKのインストールに失敗しました · ' + detail)
    return {'installed': True, 'endpoint_id': endpoint_id, 'filename': name, 'bytes': size, 'replace': replace}
