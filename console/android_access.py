"""Private client for the Android EmulatorController API."""
import asyncio
from contextlib import asynccontextmanager

import grpc
from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.empty_pb2 import Empty

from endpoint_access import service_socket

# Wire subset of the EmulatorController schema shipped in the Android Emulator.
# Upstream: platform/external/qemu/android/android-grpc/services/emulator-controller/proto.
def schema():
    file = descriptor_pb2.FileDescriptorProto(name='android_console.proto', package='android.console',
                                             syntax='proto3')
    fields = descriptor_pb2.FieldDescriptorProto
    uint, sint, blob, string, message = (fields.TYPE_UINT32, fields.TYPE_INT32, fields.TYPE_BYTES,
                                        fields.TYPE_STRING, fields.TYPE_MESSAGE)

    def add(name, *definitions):
        target = file.message_type.add(name=name)
        for number, key, kind, *nested in definitions:
            field = target.field.add(number=number, name=key, type=kind)
            if nested:
                field.type_name = '.android.console.' + nested[0]
                if len(nested) > 1:
                    field.label = fields.LABEL_REPEATED

    add('Rotation', (1, 'rotation', sint))
    add('ImageFormat', (2, 'rotation', message, 'Rotation'), (3, 'width', uint), (4, 'height', uint))
    add('Image', (1, 'format', message, 'ImageFormat'), (4, 'image', blob))
    add('Keyboard', (2, 'event_type', sint), (4, 'key', string), (5, 'text', string))
    add('ClipData', (1, 'text', string))
    add('Touch', (1, 'x', sint), (2, 'y', sint), (3, 'identifier', sint), (4, 'pressure', sint))
    add('TouchEvent', (1, 'touches', message, 'Touch', True))
    add('MicrophoneState', (1, 'enabled', fields.TYPE_BOOL))
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClassesForFiles([file.name], pool)


WIRE = {key.rsplit('.', 1)[-1]: value for key, value in schema().items()}
SERVICE = '/android.emulation.control.EmulatorController/'


class Android:
    def __init__(self, channel, token, paste):
        self.channel = channel
        self.metadata = (('authorization', 'Bearer ' + token),)
        self.paste = paste

    def call(self, method, mode, target, request, timeout=None):
        rpc = getattr(self.channel, mode)(SERVICE + method, request_serializer=lambda msg: msg.SerializeToString(),
                                         response_deserializer=target.FromString)
        return rpc(request, timeout=timeout, metadata=self.metadata)

    async def screenshot(self):
        return await self.call('getScreenshot', 'unary_unary', WIRE['Image'], WIRE['ImageFormat'](), 10)

    def frames(self):
        return self.call('streamScreenshot', 'unary_stream', WIRE['Image'],
                         WIRE['ImageFormat'](width=960, height=960))

    async def event(self, event, touch_id=0):
        if not isinstance(event, dict):
            raise ValueError('Androidの操作を指定してください')
        if set(event) == {'text'}:
            await self.insert_text(event['text'])
            return
        if set(event) == {'key'} and isinstance(event['key'], str) and 0 < len(event['key']) <= 32:
            request = WIRE['Keyboard'](event_type=2, key=event['key'])
            await self.call('sendKey', 'unary_unary', Empty, request, 5)
            return
        if (set(event) != {'x', 'y', 'pressed'} or type(event['pressed']) is not bool
                or any(type(event[axis]) is not int or not 0 <= event[axis] <= 4096 for axis in ('x', 'y'))):
            raise ValueError('タッチ座標とpressedを指定してください')
        request = WIRE['TouchEvent']()
        request.touches.add(x=event['x'], y=event['y'], identifier=touch_id, pressure=1024 if event['pressed'] else 0)
        await self.call('sendTouch', 'unary_unary', Empty, request, 5)

    async def insert_text(self, text):
        if not isinstance(text, str) or not 1 <= len(text.encode('utf-8')) <= 12000:
            raise ValueError('入力するテキストは1〜12000バイトで指定してください')
        if text.isascii() and all(ch.isprintable() or ch in '\n\t' for ch in text):
            await self.call('sendKey', 'unary_unary', Empty, WIRE['Keyboard'](text=text), 5)
        else:
            await self.call('setClipboard', 'unary_unary', Empty, WIRE['ClipData'](text=text), 5)
            await self.paste()

    async def enable_microphone(self, enabled):
        await self.call('setMicrophoneState', 'unary_unary', Empty, WIRE['MicrophoneState'](enabled=enabled), 5)


@asynccontextmanager
async def connect(manager, endpoint_id):
    path = service_socket(manager, endpoint_id, 'android')
    token = (path.parent / 'android.token').read_text().strip()
    async def paste():
        # Android KEYCODE_PASTE. Inject at the Android input layer to reach the focused editor.
        try:
            await asyncio.to_thread(manager.docker, 'exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
                                    manager.endpoint_name(endpoint_id), 'adb', 'shell', 'input', 'keyevent', '279', timeout=5)
        except RuntimeError as exc:
            raise ValueError('Androidの入力欄へテキストを送信できません') from exc

    async with grpc.aio.insecure_channel(f'unix:{path}', options=[('grpc.max_receive_message_length', 8 * 1024**2)]) as channel:
        yield Android(channel, token, paste)
