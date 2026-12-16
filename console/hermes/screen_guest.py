"""Use the native Hermes gateway inside the offline screen worker."""
import asyncio
from contextlib import redirect_stdout, suppress
from pathlib import Path
import json
import os
import sys
import uuid


async def submit(client, request):
    # The host supplies bounded recent dialogue. Never replay another turn's
    # screen, input permission or device capabilities into a new instruction.
    snapshot = await client.rpc('session.create', request_id=uuid.uuid4().hex, source='oneshot',
                                toolsets=['windows_console'])
    sid = snapshot['stored_session_id']
    options = {}
    if request['image']:
        image = await client.rpc('image.attach_bytes', session_id=sid,
                                 content_base64='data:image/jpeg;base64,' + request['image'])
        options['attachments'] = [{'path': image['path'], 'mime': image['mime']}]
    receipt = await client.rpc('prompt.submit', session_id=sid, submission_id=uuid.uuid4().hex,
                               finite=True, text=request['prompt'], **options)
    return sid, receipt['admission_id']


async def reply(client, sid, admission):
    while True:
        event = await client.events.get()
        if isinstance(event, Exception):
            raise event
        params = event.get('params', {})
        if params.get('session_id') != sid:
            continue
        kind, payload = params.get('type'), params.get('payload', {})
        if kind in ('session.replay_gap', 'approval.request', 'clarify.request'):
            raise RuntimeError('Screen conversation blocked')
        if kind == 'message.complete' and (params.get('admission_id') or payload.get('admission_id')) == admission:
            if payload.get('outcome') != 'completed':
                raise RuntimeError('Screen turn failed')
            return payload.get('text') or payload.get('content')


async def watch_parent(reader):
    # Docker can keep stdin open after its attaching process disappears. The
    # private socket vanishes with the request's temporary bridge directory.
    bridge = Path(__file__).with_name('bridge.sock')
    while bridge.is_socket() and not reader.at_eof():
        await asyncio.sleep(1)
    os._exit(0)


async def serve(env):
    os.environ.update(env)
    reader = asyncio.StreamReader(limit=32 * 1024 * 1024)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin.buffer)
    async with asyncio.TaskGroup() as tasks:
        watcher = tasks.create_task(watch_parent(reader))
        try:
            await run(reader)
        finally:
            watcher.cancel()


async def run(reader):
    with redirect_stdout(sys.stderr):
        from hermes_cli.gateway_client import connect_gateway
        async with connect_gateway(sessions_only=True) as client:
            print('ready', file=sys.__stdout__, flush=True)
            pending = None
            while True:
                incoming = asyncio.create_task(reader.readline())
                if pending:
                    done, _ = await asyncio.wait((incoming, pending), return_when=asyncio.FIRST_COMPLETED)
                    if pending in done:
                        print(json.dumps(pending.result(), ensure_ascii=False), file=sys.__stdout__, flush=True)
                        pending = None
                line = await incoming
                if not line:
                    os._exit(0)
                if line == b'stop\n':
                    if pending:
                        # Hermes interrupts this exact running generation, or drops
                        # the queued submission if the gateway has not claimed it.
                        await client.rpc('prompt.cancel', session_id=sid, admission_id=admission)
                        pending.cancel()
                        with suppress(asyncio.CancelledError):
                            await pending
                        pending = None
                    print('stopped', file=sys.__stdout__, flush=True)
                else:
                    sid, admission = await submit(client, json.loads(line))
                    pending = asyncio.create_task(reply(client, sid, admission))
