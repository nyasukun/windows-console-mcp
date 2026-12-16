"""Private client for the Android EmulatorController API."""
import asyncio
from contextlib import asynccontextmanager
from subprocess import TimeoutExpired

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
    def __init__(self, channel, token, adb_shell):
        self.channel = channel
        self.metadata = (('authorization', 'Bearer ' + token),)
        self.adb_shell = adb_shell

    def call(self, method, mode, target, request, timeout=None):
        rpc = getattr(self.channel, mode)(SERVICE + method, request_serializer=lambda msg: msg.SerializeToString(),
                                         response_deserializer=target.FromString)
        return rpc(request, timeout=timeout, metadata=self.metadata)

    async def screenshot(self):
        return await self.call('getScreenshot', 'unary_unary', WIRE['Image'], WIRE['ImageFormat'](), 10)

    def frames(self):
        return self.call('streamScreenshot', 'unary_stream', WIRE['Image'],
                         WIRE['ImageFormat'](width=960, height=960))

    async def display_awake(self):
        # The emulator can keep streaming the last lock screen while Android sleeps.
        try:
            state = await self.adb_shell('dumpsys', 'power')
        except (OSError, RuntimeError, TimeoutExpired):
            return None  # ADB or the Android power service may still be starting.
        for line in state.splitlines():
            key, _, value = line.strip().partition('=')
            if key == 'mWakefulness':
                return {'Awake': True, 'Dreaming': True, 'Asleep': False, 'Dozing': False}.get(value)
        return None

    async def android_key(self, key, error):
        try:
            await self.adb_shell('input', 'keyevent', key)
        except (OSError, RuntimeError, TimeoutExpired) as exc:
            raise ValueError(error) from exc

    async def event(self, event, touch_id=0):
        if not isinstance(event, dict):
            raise ValueError('Androidの操作を指定してください')
        if set(event) == {'text'}:
            await self.insert_text(event['text'])
            return
        if event == {'key': 'WakeUp'}:
            # The emulator accepts but ignores the web WakeUp key. Android's
            # own wake-only key never toggles an already lit screen off.
            await self.android_key('KEYCODE_WAKEUP', 'Androidの画面を起こせません。起動後に再試行してください。')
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
            await self.android_key('279', 'Androidの入力欄へテキストを送信できません')

    async def enable_microphone(self, enabled):
        await self.call('setMicrophoneState', 'unary_unary', Empty, WIRE['MicrophoneState'](enabled=enabled), 5)


@asynccontextmanager
async def connect(manager, endpoint_id):
    path = service_socket(manager, endpoint_id, 'android')
    token = (path.parent / 'android.token').read_text().strip()

    async def adb_shell(*args):
        # Only fixed commands from this module go to the guest shell.
        return await asyncio.to_thread(manager.docker, 'exec', '--user', '1300:1301', '--env', 'HOME=/home/androidusr',
                                       manager.endpoint_name(endpoint_id), 'adb', 'shell', *args, timeout=5)

    async with grpc.aio.insecure_channel(f'unix:{path}', options=[('grpc.max_receive_message_length', 8 * 1024**2)]) as channel:
        yield Android(channel, token, adb_shell)
