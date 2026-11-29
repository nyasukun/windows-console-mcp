"""Feed one isolated V4L2 loopback camera, with a black default frame."""
import asyncio
import fcntl
import io
import os
import stat
import struct
import sys
from pathlib import Path

from PIL import Image, ImageOps


SIZE = (640, 480)
BLACK = bytes(SIZE[0] * SIZE[1] * 3)
MAX_JPEG = 256 * 1024
VIDIOC_QUERYCAP = 0x80685600
V4L2_CAP_VIDEO_CAPTURE = 1


def capture_ready(device):
    with open(device, 'rb', buffering=0) as camera:
        capabilities = fcntl.ioctl(camera.fileno(), VIDIOC_QUERYCAP, bytes(104))
    device_caps = struct.unpack_from('=I', capabilities, 88)[0]
    return bool(device_caps & V4L2_CAP_VIDEO_CAPTURE)


async def main(device, sock):
    latest = BLACK
    last = 0
    owner = None
    loop = asyncio.get_running_loop()

    async def receive(reader, writer):
        nonlocal owner, latest, last
        if owner is not None:
            owner.close()
        owner = writer
        try:
            while owner is writer:
                size = int.from_bytes(await reader.readexactly(4), 'big')
                if not 0 < size <= MAX_JPEG:
                    return
                data = await reader.readexactly(size)
                if owner is not writer:
                    return
                with Image.open(io.BytesIO(data), formats=['JPEG']) as source:
                    if not 0 < source.width <= 1280 or not 0 < source.height <= 960:
                        return
                    latest = ImageOps.pad(source.convert('RGB'), SIZE).tobytes()
                    last = loop.time()
        except (OSError, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            if owner is writer:
                latest = BLACK
                owner = None
            writer.close()
            await writer.wait_closed()

    ffmpeg = await asyncio.create_subprocess_exec(
        'ffmpeg', '-nostdin', '-loglevel', 'error', '-f', 'rawvideo', '-pixel_format', 'rgb24',
        '-video_size', '640x480', '-framerate', '15', '-i', 'pipe:0',
        '-pix_fmt', 'yuyv422', '-threads', '1', '-f', 'v4l2', device,
        stdin=asyncio.subprocess.PIPE,
    )
    try:
        if sock.exists() and not stat.S_ISSOCK(sock.lstat().st_mode):
            raise RuntimeError('Invalid virtual camera socket path')
        sock.unlink(missing_ok=True)
        # Exclusive loopback devices become visible as cameras after FFmpeg opens the output.
        for _ in range(30):
            ffmpeg.stdin.write(BLACK)
            await ffmpeg.stdin.drain()
            if capture_ready(device):
                break
            await asyncio.sleep(1 / 15)
        else:
            raise RuntimeError('The virtual camera failed to initialize')
        server = await asyncio.start_unix_server(receive, path=sock)
        os.chown(sock, int(os.environ['ENDPOINT_UID']), int(os.environ['ENDPOINT_GID']))
        sock.chmod(0o600)
        async with server:
            while True:
                ffmpeg.stdin.write(latest if loop.time() - last < .5 else BLACK)
                await ffmpeg.stdin.drain()
                await asyncio.sleep(1 / 15)
    finally:
        sock.unlink(missing_ok=True)
        if ffmpeg.returncode is None:
            ffmpeg.terminate()
            await ffmpeg.wait()


if __name__ == '__main__':
    device = sys.argv[1] if len(sys.argv) > 1 else '/dev/video0'
    sock = Path(sys.argv[2] if len(sys.argv) > 2 else '/endpoint/socket/camera.sock')
    asyncio.run(main(device, sock))
