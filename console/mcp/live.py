"""Session-local screen and input streams with latest-frame backpressure."""
import asyncio
import hashlib
import io
import json
import uuid
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import aiohttp
from anyio import BrokenResourceError, CancelScope, ClosedResourceError
from mcp import types
from mcp.server.fastmcp import Image
from mcp.server.stdio import stdio_server
from PIL import Image as PillowImage
from pydantic import AnyUrl, Field
from typing_extensions import TypedDict

from demo_frame import demo_jpeg
from live_screen import frames, jpeg


MAX_STREAMS = 4
STREAM_IDLE_SECONDS = 300


@dataclass(frozen=True)
class StreamTarget:
    path: str = ''
    state: Path | None = None
    vm_id: str | None = None
    endpoint_id: str | None = None
    tab_id: str | None = None

    @property
    def key(self):
        return self.vm_id, self.endpoint_id, self.tab_id


class Move(TypedDict):
    op: Literal['move']
    x: int
    y: int


class Key(TypedDict):
    op: Literal['key']
    key: str
    down: bool


class Button(TypedDict):
    op: Literal['button']
    button: Literal['left','middle','right','side','extra']
    down: bool


class Wheel(TypedDict):
    op: Literal['wheel']
    direction: Literal['up','down']


Events = Annotated[list[Move | Key | Button | Wheel], Field(min_length=1, max_length=256)]


class FrameView:
    def __init__(self, uri):
        self.uri = uri
        self.sequence = 0
        self.frame = None
        self.size = self.native = None
        self.timestamp_ms = 0
        self.subscriber = None
        self.notified = False

    async def notify(self):
        if self.subscriber and not self.notified:
            self.notified = True
            await self.subscriber.send_resource_updated(AnyUrl(self.uri))


View = Literal['bare', 'demo']


def decode_frame(data):
    with PillowImage.open(io.BytesIO(data), formats=['PNG', 'JPEG']) as frame:
        return frame.convert('RGB')


class LiveStream:
    def __init__(self, connect, target, views, fps, width):
        self.id = uuid.uuid4().hex
        uri = f'windows-console://live/{self.id}/frame'
        names = ('bare', 'demo') if views == 'both' else (views,)
        self.views = {name: FrameView(uri if name == 'bare' else uri + '/demo') for name in names}
        self.primary = names[0]
        self.connect = connect
        self.target = target
        self.options = views, fps, width
        self.path = target.path
        self.endpoint = target.endpoint_id is not None
        self.state = target.state
        self.changed = asyncio.Condition()
        self.repaint = asyncio.Event()
        self.canvas = self.step = None
        self.deadline = 0
        self.demo_ready = asyncio.Event()
        self.started_at = self.last_used = asyncio.get_running_loop().time()
        self.input_lock = asyncio.Lock()
        self.input_seq = 0
        self.last_ack = self.last_request = None
        self.openers = 0
        self.closed = False
        self.problem = None
        self.client = self.ws = None
        self.task = asyncio.create_task(self.run_capture(fps, width))

    def touch(self):
        self.last_used = asyncio.get_running_loop().time()

    async def expire_when_idle(self):
        loop = asyncio.get_running_loop()
        while (remaining := self.last_used + STREAM_IDLE_SECONDS - loop.time()) > 0:
            await asyncio.sleep(remaining)
        self.closed = True
        raise TimeoutError('Stream idle timeout. Reopen with console_stream_open')

    @property
    def ready(self):
        return all(v.sequence for v in self.views.values())

    def describe(self):
        _, fps, width = self.options
        return dict(self.metadata(), vm_id=self.target.vm_id, endpoint_id=self.target.endpoint_id,
                    tab_id=self.target.tab_id, max_fps=fps, max_width=width,
                    status='ready' if self.ready else 'starting',
                    next_input_sequence=None if self.endpoint else self.input_seq + 1,
                    views={name: self.metadata(name) for name in self.views})

    def get_view(self, name=None):
        try:
            return self.views[name or self.primary]
        except KeyError:
            raise ValueError(f'View {name!r} was not enabled by console_stream_open') from None

    def metadata(self, name=None):
        view = self.get_view(name)
        return dict(stream_id=self.id, view=name or self.primary, frame_sequence=view.sequence,
                    timestamp_ms=view.timestamp_ms, native_size=view.native,
                    image_size=view.size, frame_uri=view.uri)

    async def publish(self, view, encoded, native):
        frame, size = encoded
        if view.frame == frame and view.native == native:
            return
        async with self.changed:
            view.frame, view.size, view.native = frame, size, native
            view.sequence += 1
            view.timestamp_ms = round((asyncio.get_running_loop().time() - self.started_at) * 1000)
            self.changed.notify_all()
        await view.notify()

    async def endpoint_frames(self, fps):
        pending = None
        changed = asyncio.Event()
        async with self.connect() as client:
            async with client.ws_connect('http://localhost' + self.path + '/frames', max_msg_size=8 * 1024**2) as reader:
                async def receive():
                    nonlocal pending
                    try:
                        async for message in reader:
                            if message.type == aiohttp.WSMsgType.BINARY:
                                pending = message.data
                                changed.set()
                    finally:
                        changed.set()

                task = asyncio.create_task(receive())
                loop = asyncio.get_running_loop()
                try:
                    while True:
                        await changed.wait()
                        changed.clear()
                        if pending is None:
                            await task
                            return
                        frame, pending = pending, None
                        began = loop.time()
                        yield await asyncio.to_thread(decode_frame, frame)
                        if task.done() and pending is None:
                            await task
                            return
                        await asyncio.sleep(max(0, 1 / fps - (loop.time() - began)))
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    async def capture(self, fps, width):
        if self.endpoint:
            updates = self.endpoint_frames(fps)
        else:
            updates = frames(fps, self.state) if self.state is not None else frames(fps)
        async with aclosing(updates):
            async for canvas in updates:
                if 'demo' in self.views:
                    # RFB updates its image in place after this iteration returns.
                    self.canvas = canvas if self.endpoint else canvas.copy()
                    self.repaint.set()
                if 'bare' in self.views:
                    await self.publish(self.views['bare'], await asyncio.to_thread(jpeg, canvas, width), canvas.size)
        raise RuntimeError('Display stream disconnected')

    async def watch_demo(self):
        async with self.connect() as client:
            async with client.get('http://localhost' + self.path + '/walkthrough',
                                  timeout=aiohttp.ClientTimeout(sock_connect=5, sock_read=25)) as response:
                response.raise_for_status()
                buffer = bytearray()
                async for chunk in response.content.iter_any():
                    buffer.extend(chunk)
                    while (end := buffer.find(b'\n\n')) >= 0:
                        message = bytes(buffer[:end])
                        del buffer[:end + 2]
                        if message.startswith(b'event: step\ndata: '):
                            self.step = json.loads(message.split(b'\n', 1)[1][6:])
                            remaining = self.step['remaining_ms'] / 1000 if self.step else 0
                            self.deadline = asyncio.get_running_loop().time() + remaining
                            self.demo_ready.set()
                            self.repaint.set()
                        elif message.startswith(b'event: pointer\ndata: ') and self.step:
                            self.step = dict(self.step, pointer=json.loads(message.split(b'\n', 1)[1][6:]))
                            self.repaint.set()
        raise RuntimeError('Walkthrough feed disconnected')

    async def render_demo(self, fps, width):
        await self.demo_ready.wait()
        loop = asyncio.get_running_loop()
        while True:
            await self.repaint.wait()
            self.repaint.clear()
            canvas = self.canvas
            if canvas is None:
                continue
            began = loop.time()
            remaining = self.deadline - began
            encoded = await asyncio.to_thread(demo_jpeg, canvas, width, self.step, remaining)
            await self.publish(self.views['demo'], encoded, canvas.size)
            if self.step and self.step['text'] and remaining > 0:
                # Render the countdown even when the guest framebuffer is idle.
                self.repaint.set()
            await asyncio.sleep(max(0, 1/fps - (loop.time() - began)))

    async def run_capture(self, fps, width):
        try:
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(self.expire_when_idle())
                tasks.create_task(self.capture(fps, width))
                if 'demo' in self.views:
                    tasks.create_task(self.watch_demo())
                    tasks.create_task(self.render_demo(fps, width))
        except ExceptionGroup as group:
            exc = group.exceptions[0]
            self.problem = str(exc) or 'Display stream disconnected'
        finally:
            self.closed = True
            async with self.changed:
                self.changed.notify_all()
            try:
                if self.ws is not None and not self.ws.closed:
                    await self.ws.close()
            finally:
                if self.client is not None:
                    await self.client.close()
            if self.problem:
                for view in self.views.values():
                    view.notified = False
                    try:
                        # A disconnected subscriber must not hold up session teardown.
                        async with asyncio.timeout(.5):
                            await view.notify()
                    except (OSError, RuntimeError, BrokenResourceError, ClosedResourceError):
                        pass

    async def open(self):
        self.openers += 1
        try:
            for view in self.views.values():
                await self.wait(view, 0, 10)
                if not view.frame:
                    raise TimeoutError('No initial display frame received')
            self.touch()
            return self.describe()
        except BaseException:
            # Another request may still be waiting for this same capture.
            if self.openers == 1 and not self.ready:
                with CancelScope(shield=True):
                    await self.close()
            raise
        finally:
            self.openers -= 1

    async def wait(self, view, after, timeout):
        async with self.changed:
            try:
                async with asyncio.timeout(timeout):
                    await self.changed.wait_for(lambda: view.sequence > after or self.problem or self.closed)
            except TimeoutError:
                pass
            if self.problem or self.closed:
                raise RuntimeError(self.problem or 'Stream closed')

    async def input(self, seq, events):
        if self.endpoint:
            raise ValueError('Use android_input, android_swipe or browser_input for this stream')
        if not self.ready:
            raise RuntimeError('Stream is still starting. Wait for console_stream_open before sending input')
        async with self.input_lock:
            if self.closed or self.problem:
                raise RuntimeError(self.problem or 'Stream closed')
            signature = hashlib.sha256(json.dumps(events, sort_keys=True).encode()).digest()
            if seq == self.input_seq and signature == self.last_request:
                return self.last_ack
            if seq != self.input_seq + 1:
                raise ValueError(f'Expected input sequence {self.input_seq+1}')
            failure = 'Input connection failed, no input sent. Reopen with console_stream_open'
            try:
                if self.client is None:
                    self.client = self.connect()
                if self.ws is None:
                    self.ws = await self.client.ws_connect('http://localhost' + self.path + '/stream-input', heartbeat=15)
                if self.ws.closed or self.closed:
                    await self.ws.close()
                    raise RuntimeError('Input stream disconnected')
                failure = 'Input acknowledgement lost. Reopen and inspect the screen before retrying'
                await self.ws.send_json({'events':events})
                ack = await self.ws.receive_json(timeout=20)
            except asyncio.CancelledError:
                self.problem = failure
                raise
            except Exception as exc:
                self.problem = failure
                raise RuntimeError(failure) from exc
            self.input_seq, self.last_request = seq, signature
            self.last_ack = dict(ack, input_sequence=seq, frame_sequence=self.get_view().sequence)
            return self.last_ack

    async def close(self):
        if not self.closed:
            self.closed = True
            self.task.cancel()
            async with self.changed:
                self.changed.notify_all()
        await asyncio.gather(self.task, return_exceptions=True)


def install(mcp, connection, target=None):
    active: dict[str, LiveStream] = {}

    def stream(ident):
        item = active.get(ident)
        if item is None or item.closed:
            raise ValueError('Unknown stream. Use console_stream_list on this MCP session to find the '
                             'stream_id (not endpoint_id or tab_id), or reopen with console_stream_open')
        return item

    def register(item):
        active[item.id] = item
        item.task.add_done_callback(lambda _: active.pop(item.id, None))

    @mcp.tool()
    async def console_stream_list() -> dict:
        """Recover stream IDs, targets, views and next input sequences in this MCP session.
        Listing does not refresh the idle timeout. Wait for status ready before using a new stream.
        """
        return dict(streams=[item.describe() for item in active.values() if not item.closed],
                    max_streams=MAX_STREAMS, idle_timeout_seconds=STREAM_IDLE_SECONDS)

    @mcp.tool()
    async def console_stream_open(max_fps: Annotated[int, Field(ge=1,le=30)]=12,
                                  max_width: Annotated[int, Field(ge=160,le=4096)]=1280,
                                  views: Literal['bare', 'demo', 'both']='bare', vm_id: str | None = None,
                                  endpoint_id: str | None = None, tab_id: str | None = None) -> dict:
        """Start incremental JPEG capture: bare, demo with annotations, or both.
        Each enabled view has its own frame_uri and frame_sequence in the views map.
        Subscribe to its URI or pass view to console_stream_next. For Android and Chrome,
        pass endpoint_id (and tab_id for Chrome) and use the device's own input tools.
        Different targets can run in parallel. Repeating identical settings reuses the stream.
        Use console_stream_list to recover lost IDs. Unused streams expire after five minutes.
        """
        if target is None and (endpoint_id is not None or tab_id is not None):
            raise ValueError('This server does not provide endpoint displays')
        selected = target(vm_id, endpoint_id, tab_id) if target else StreamTarget(vm_id=vm_id)
        # Reserve synchronously before the first await. Other targets can start and
        # close independently while the caller is waiting for its initial frame.
        item = next((s for s in active.values() if s.target.key == selected.key and not s.closed), None)
        if item is not None:
            if item.options != (views, max_fps, max_width):
                raise ValueError(f'This target has different settings on stream_id={item.id}. '
                                 'Use console_stream_list to inspect it or console_stream_close with '
                                 'that stream_id before changing settings')
        else:
            if sum(not s.closed for s in active.values()) >= MAX_STREAMS:
                raise ValueError(f'Limit of {MAX_STREAMS} streams in this MCP session. '
                                 'Use console_stream_list and console_stream_close to free a slot')
            item = LiveStream(connection, selected, views, max_fps, max_width)
            register(item)
        return await item.open()

    @mcp.tool()
    async def console_stream_next(stream_id: str, after: Annotated[int, Field(ge=0)]=0,
                                  timeout_ms: Annotated[int, Field(ge=0,le=30000)]=5000,
                                  view: View | None = None) -> types.CallToolResult:
        """Wait for a newer frame. Returns JPEG and metadata, or metadata only on timeout."""
        item = stream(stream_id)
        selected = item.get_view(view)
        item.touch()
        await item.wait(selected, after, timeout_ms / 1000)
        changed = selected.sequence > after
        content = [types.TextContent(type='text', text=json.dumps(dict(item.metadata(view), changed=changed)))]
        if changed:
            content.append(Image(data=selected.frame, format='jpeg').to_image_content())
        return types.CallToolResult(content=content)

    @mcp.tool()
    async def console_stream_input(stream_id: str, sequence: Annotated[int, Field(ge=1)], events: Events) -> dict:
        """Send an ordered input batch over the persistent console link. Coordinates 0..32767.
        Keys/buttons may span batches. Release within 20 seconds of inactivity. ACK reports applied count;
        inspect error on partial failure. After ACK advance sequence, including on a rejected batch.
        """
        item = stream(stream_id)
        item.touch()
        try:
            return await item.input(sequence, events)
        finally:
            if item.problem:
                with CancelScope(shield=True):
                    await item.close()

    @mcp.tool()
    async def console_stream_close(stream_id: str) -> dict:
        """Stop capture, release the input link and drop the cached frame."""
        with CancelScope(shield=True):
            await stream(stream_id).close()
        return {'closed':True}

    @mcp.tool()
    async def console_stream_close_all() -> dict:
        """Stop all captures and release all input links in this MCP session only."""
        items = list(active.values())
        with CancelScope(shield=True):
            await asyncio.gather(*(item.close() for item in items))
        return dict(closed=len(items), stream_ids=[item.id for item in items])

    def read_frame(stream_id, view):
        item = stream(stream_id)
        if item.problem:
            raise RuntimeError(item.problem)
        selected = item.get_view(view)
        if not selected.frame:
            raise RuntimeError('Stream is still starting. Wait for console_stream_open')
        item.touch()
        selected.notified = False
        return selected.frame

    @mcp.resource('windows-console://live/{stream_id}/frame', mime_type='image/jpeg')
    def latest_frame(stream_id: str) -> bytes:
        return read_frame(stream_id, 'bare')

    @mcp.resource('windows-console://live/{stream_id}/frame/demo', mime_type='image/jpeg')
    def latest_demo_frame(stream_id: str) -> bytes:
        return read_frame(stream_id, 'demo')

    low = mcp._mcp_server

    def lookup(uri):
        for item in active.values():
            if item.closed:
                continue
            for view in item.views.values():
                if str(uri) == view.uri:
                    item.touch()
                    return view
        raise ValueError('Unknown live frame resource')

    @low.subscribe_resource()
    async def subscribe(uri):
        item = lookup(uri)
        item.subscriber = low.request_context.session
        item.notified = False

    @low.unsubscribe_resource()
    async def unsubscribe(uri):
        item = lookup(uri)
        item.subscriber = None
        item.notified = False

    async def run(reader=None, writer=None):
        if reader is None:
            async with stdio_server() as streams:
                return await run(*streams)
        options = low.create_initialization_options()
        options.capabilities.resources.subscribe = True
        try:
            await low.run(reader, writer, options)
        finally:
            await console_stream_close_all()

    return run
