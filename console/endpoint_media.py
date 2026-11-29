"""Private media transports shared by the HTML consoles and authenticated MCP WSS."""
import asyncio
import fcntl
import socket
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from subprocess import TimeoutExpired

import grpc

import android_access
import endpoint_access
from endpoint_runtime import camera_devices, image_needs_upgrade
from stream_utils import until_closed

AUDIO_CHUNK = 1920  # 20 ms of 48 kHz mono signed 16-bit little-endian audio.
CAMERA_LIMIT = 256 * 1024
CHANNELS = ('speaker', 'microphone', 'camera')


def endpoint_paths(manager, endpoint_id):
    item = manager.endpoint(endpoint_id)
    if item['kind'] not in ('browser', 'android'):
        raise ValueError('AndroidまたはChromeのコンテナを指定してください')
    return item, manager.endpoint_dir(endpoint_id) / 'socket'


def camera_targets(kind, directory):
    if kind != 'android':
        return {'camera': (directory / 'camera.sock',)} if (directory / 'camera.sock').is_socket() else {}
    targets = {}
    for face in ('front', 'back'):
        if (path := directory / f'camera-{face}.sock').is_socket():
            targets[face] = (path,)
    if not targets and (path := directory / 'camera.sock').is_socket():
        targets['front'] = (path,)
    if len(targets) == 2:
        targets['both'] = targets['front'] + targets['back']
    return targets


def unavailable_reason(manager, item, channel, running):
    if channel == 'camera':
        try:
            configured = camera_devices(manager, item['id'], item['kind'])
        except (OSError, ValueError) as exc:
            return str(exc)
        if not configured:
            return 'ホストの仮想カメラがこの端末に割り当てられていません'
        if running:
            return '仮想カメラの割り当てを反映するには端末を停止して起動してください'
    if not running:
        return '先に端末を起動してください'
    if item['kind'] == 'browser':
        with suppress(RuntimeError, TimeoutExpired):
            if image_needs_upgrade(manager, item, manager.endpoint_name(item['id'])):
                return '音声対応版に更新するには、Chromeコンテナを停止して起動してください'
    return '音声サービスに接続できません。端末の起動ログを確認してください'


def describe(manager, endpoint_id, wss_base=None):
    item, directory = endpoint_paths(manager, endpoint_id)
    running = listens(directory / 'service.sock')
    targets = camera_targets(item['kind'], directory) if running else {}
    audio = {'encoding': 'pcm_s16le', 'sample_rate': 48000, 'channels': 1}
    channels = {
        'speaker': dict(audio, direction='read', available=running and (directory / 'speaker.sock').is_socket()),
        'microphone': dict(audio, direction='write', available=running and (directory / 'microphone.sock').is_socket()),
        'camera': {'encoding': 'jpeg', 'direction': 'write',
                   'available': bool(targets), 'max_frame_bytes': CAMERA_LIMIT},
    }
    for channel, info in channels.items():
        if not info['available']:
            if channel == 'microphone' and not channels['speaker']['available']:
                info['reason'] = channels['speaker']['reason']
            else:
                info['reason'] = unavailable_reason(manager, item, channel, running)
        if wss_base:
            info['url'] = f'{wss_base}/media/{endpoint_id}/{channel}'
    if item['kind'] == 'android':
        camera = channels['camera']
        camera['targets'] = list(targets)
        if wss_base:
            camera['urls'] = {face: camera['url'] + '?facing=' + face for face in targets}
    return {'endpoint_id': endpoint_id, 'channels': channels}


def listens(path):
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(.1)
            client.connect(str(path))
        return True
    except OSError:
        return False


def resolve_channel(manager, endpoint_id, channel, facing, tab_id):
    if channel not in CHANNELS:
        raise ValueError('メディアデバイスを指定してください')
    item, directory = endpoint_paths(manager, endpoint_id)
    kind = item['kind']
    if tab_id is not None and (kind != 'browser' or channel == 'speaker'):
        raise ValueError('Chromeのマイク・カメラに対象タブを指定できます')
    if not listens(directory / 'service.sock'):
        raise ValueError(unavailable_reason(manager, item, channel, False))
    if channel == 'camera':
        targets = camera_targets(kind, directory)
        if not targets:
            raise ValueError(unavailable_reason(manager, item, channel, True))
        if facing is None:
            facing = 'both' if 'both' in targets else next(iter(targets))
        if facing not in targets:
            raise ValueError('選択した送信先の仮想カメラを利用できません')
        return kind, directory, targets[facing]
    path = directory / (channel + '.sock')
    if not path.is_socket():
        raise ValueError(unavailable_reason(manager, item, channel, True))
    return kind, directory, (path,)


@asynccontextmanager
async def writer_lock(directory, channel):
    with (directory / (channel + '.lock')).open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('この入力デバイスは別のセッションが使用中です') from exc
        yield


@asynccontextmanager
async def stream(path):
    reader, writer = await asyncio.open_unix_connection(path)
    try:
        yield reader, writer
    finally:
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


async def send_speaker(reader, send):
    try:
        while True:
            await send(await reader.readexactly(AUDIO_CHUNK))
    except asyncio.IncompleteReadError:
        return


def checked_frame(channel, chunk):
    if channel == 'camera':
        if not 4 <= len(chunk) <= CAMERA_LIMIT or not chunk.startswith(b'\xff\xd8'):
            raise ValueError('カメラの各フレームは256 KiB以下のJPEGで送信してください')
    elif not 2 <= len(chunk) <= AUDIO_CHUNK * 10 or len(chunk) % 2:
        raise ValueError('マイク音声は16ビットPCMで送信してください')
    return chunk


async def serve(manager, endpoint_id, channel, *, facing=None, tab_id=None, site_origin=None,
                accept, incoming, send):
    kind, directory, paths = await asyncio.to_thread(resolve_channel, manager, endpoint_id, channel, facing, tab_id)

    async def drain():
        async for _ in incoming():
            raise ValueError('スピーカーのストリームは読み取り専用です')

    async with AsyncExitStack() as stack:
        if channel != 'speaker':
            await stack.enter_async_context(writer_lock(directory, channel))
        streams = [await stack.enter_async_context(stream(path)) for path in paths]
        if tab_id is not None:
            await stack.enter_async_context(
                endpoint_access.media_permission(manager, endpoint_id, tab_id, channel, site_origin))
        if kind == 'android' and channel == 'microphone':
            android = await stack.enter_async_context(android_access.connect(manager, endpoint_id))
            await android.enable_microphone(True)

            async def disable_microphone():
                with suppress(grpc.RpcError):
                    await android.enable_microphone(False)

            stack.push_async_callback(disable_microphone)
        await accept()
        if channel == 'speaker':
            await until_closed(lambda: send_speaker(streams[0][0], send), drain)
        else:
            async for frame in incoming():
                data = checked_frame(channel, frame)
                chunks = (len(data).to_bytes(4, 'big'), data) if channel == 'camera' else (data,)
                for _, writer in streams:
                    writer.writelines(chunks)
                for _, writer in streams:
                    await writer.drain()
