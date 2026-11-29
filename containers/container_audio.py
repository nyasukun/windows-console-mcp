"""Bridge raw PCM between the private container PulseAudio and its owner."""
import asyncio
import os
from contextlib import suppress
from pathlib import Path

from relay import pipe

DIRECTORY = Path('/endpoint/socket')


async def bridge(reader, writer, *, speaker):
    selection = ['--record', '--device=remote_speaker.monitor'] if speaker else ['--playback', '--device=remote_mic']
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            'pacat', '--raw', '--format=s16le', '--rate=48000', '--channels=1',
            '--latency-msec=60', *selection,
            stdin=asyncio.subprocess.DEVNULL if speaker else asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE if speaker else asyncio.subprocess.DEVNULL,
        )
        if speaker:
            tasks = [asyncio.create_task(pipe(process.stdout, writer)), asyncio.create_task(reader.read(1))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        else:
            await pipe(reader, process.stdin)
    except (ConnectionError, OSError):
        pass
    finally:
        if process is not None and process.returncode is None:
            with suppress(ProcessLookupError):
                process.terminate()
            await process.wait()
        writer.close()
        with suppress(ConnectionError):
            await writer.wait_closed()


async def main():
    servers = []
    try:
        for channel in ('speaker', 'microphone'):
            path = DIRECTORY / (channel + '.sock')
            path.unlink(missing_ok=True)
            server = await asyncio.start_unix_server(
                lambda reader, writer, speaker=channel == 'speaker': bridge(reader, writer, speaker=speaker), path=path)
            servers.append(server)
            os.chown(path, int(os.environ['ENDPOINT_UID']), int(os.environ['ENDPOINT_GID']))
            path.chmod(0o600)
        await asyncio.gather(*(server.serve_forever() for server in servers))
    finally:
        for server in servers:
            server.close()


if __name__ == '__main__':
    asyncio.run(main())
