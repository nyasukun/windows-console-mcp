"""Start and attach the Chrome, Android, and SSH containers."""
import ipaddress
import json
import os
import re
import shlex
import socket
import stat
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile

ANDROID_CAMERA_FACES = ('back', 'front')
CHROME_GPU_LABEL = 'windows-console.browser-gpu'
CHROME_GPU_READY = 'browser-gpu.ready'

def service_ready(path, kind, gpu_enabled=False):
    if kind == 'browser' and gpu_enabled and not (path.parent / CHROME_GPU_READY).is_file():
        return False
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(1)
            client.connect(str(path))
            if kind == 'android':
                return (path.parent / 'android.token').is_file()
            if kind == 'browser':
                client.sendall(b'GET /json/version HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n')
                return b'200 OK' in client.recv(128)
            return client.recv(128).startswith(b'SSH-')
    except OSError:
        return False


def prepare_ssh(directory):
    directory.mkdir(mode=0o700, exist_ok=True)
    for key in ('server', 'client'):
        path = directory / key
        if not path.exists():
            subprocess.run(['ssh-keygen', '-q', '-t', 'ed25519', '-N', '', '-f', str(path)], check=True)
    (directory / 'sshd_config').write_text(
        'ListenAddress 127.0.0.1\nHostKey /endpoint/ssh/server\n'
        'AuthorizedKeysFile /endpoint/ssh/client.pub\nStrictModes no\n'
        'PermitRootLogin prohibit-password\nPasswordAuthentication no\n'
        'KbdInteractiveAuthentication no\nUsePAM yes\nDisableForwarding yes\n'
        'X11Forwarding no\nPrintMotd no\nPermitUserEnvironment no\n'
    )


def default_image(kind):
    image = 'windows-android-nvidia:local' if kind == 'android' else f'windows-console-{kind}:local'
    return os.environ.get(f'WINDOWS_{kind.upper()}_IMAGE', image)


def android_volumes(manager, endpoint_id):
    return {key: manager.endpoint_name(endpoint_id) + '-' + key
            for key in ('android-data', 'android-profile')}


def remove_android_volumes(manager, endpoint_id):
    volumes = set(manager.docker('volume', 'ls', '--format', '{{.Name}}').splitlines())
    for volume in android_volumes(manager, endpoint_id).values():
        if volume in volumes:
            manager.docker('volume', 'rm', volume)


def nvidia_hardware(kind):
    hardware = Path(__file__).resolve().parents[1] / 'containers/android-nvidia/hardware.py'
    arguments = ['--gpu', os.environ.get(f'WINDOWS_{kind.upper()}_GPU', '0')]
    if kind == 'browser':
        arguments.append('--chrome')
        if fallback := os.environ.get('WINDOWS_BROWSER_NVIDIA_FALLBACK_DIR'):
            arguments += ['--fallback', fallback]
    result = subprocess.run([sys.executable, str(hardware), *arguments],
                            capture_output=True, text=True, timeout=15)
    if result.returncode:
        raise RuntimeError(result.stderr.strip())
    return json.loads(result.stdout)


def browser_gpu_key():
    selector = os.environ.get('WINDOWS_BROWSER_GPU', '0')
    version = Path('/sys/module/nvidia/version')
    key = selector + '@' + (version.read_text().strip() if version.is_file() else '')
    fallback = os.environ.get('WINDOWS_BROWSER_NVIDIA_FALLBACK_DIR', '')
    return key + '@' + fallback if fallback else key


def image_needs_upgrade(manager, item, name):
    if item.get('customized'):
        return False
    features = {
        'browser': [('chrome-extensions', '1'), ('media', '3')],
        'android': [('android-dns', '2')],
    }
    for feature, version in features.get(item['kind'], ()):
        label = '{{index .Config.Labels "windows-console.' + feature + '"}}'
        if manager.docker('container', 'inspect', '--format', label, name) != version:
            try:
                if manager.docker('image', 'inspect', '--format', label, default_image(item['kind'])) == version:
                    return True
            except RuntimeError:
                return False
    return False


def camera_devices(manager, endpoint_id, kind):
    config = manager.state / 'camera-devices.json'
    if not config.exists():
        return {}
    devices = json.loads(config.read_text())
    if not isinstance(devices, dict):
        raise ValueError('camera-devices.jsonに端末IDと仮想カメラを指定してください')
    assigned = []
    for entry in devices.values():
        if isinstance(entry, str):
            assigned.append(entry)
        elif isinstance(entry, dict) and entry and set(entry) <= set(ANDROID_CAMERA_FACES):
            assigned.extend(entry.values())
        else:
            raise ValueError('Androidの仮想カメラにはfront、backを指定してください')
    if (any(not isinstance(path, str) or not re.fullmatch(r'/dev/video\d+', path) for path in assigned)
            or len(set(assigned)) != len(assigned)):
        raise ValueError('端末とカメラごとに異なるV4L2 loopbackデバイスを指定してください')
    entry = devices.get(endpoint_id)
    if entry is None:
        return {}
    if kind == 'android':
        entry = {'front': entry} if isinstance(entry, str) else entry
        ordered = {key: entry[key] for key in ANDROID_CAMERA_FACES if key in entry}
    else:
        if not isinstance(entry, str):
            raise ValueError('ChromeにはV4L2 loopbackデバイスを1つ指定してください')
        ordered = {'camera': entry}
    available = {}
    for key, device in ordered.items():
        try:
            mode = Path(device).stat().st_mode
        except FileNotFoundError:
            continue
        if (not (Path('/sys/devices/virtual/video4linux') / Path(device).name).is_dir()
                or not stat.S_ISCHR(mode)):
            raise ValueError('V4L2 loopbackデバイスを指定してください')
        available[key] = device
    return available


def android_dns(item):
    return [str(ipaddress.IPv4Network(item['segment'])[1])] if item['topology_id'] else []


def needs_update(manager, item, spec, current):
    if image_needs_upgrade(manager, item, spec['container_name']):
        return True
    config, host = current['Config'], current['HostConfig']
    if item['kind'] == 'browser':
        labels = config.get('Labels') or {}
        if labels.get(CHROME_GPU_LABEL, '') != spec['labels'].get(CHROME_GPU_LABEL, ''):
            return True
    elif ((host.get('Dns') or []) != spec.get('dns', [])
          or any(m['Destination'] == '/etc/resolv.conf' for m in current['Mounts'])):
        return True

    # DRM numbers can move between GPUs after a reboot. Compare actual mappings
    # to the selected PCI device even if every old path still exists.
    devices = {d['PathOnHost'] + ':' + d['PathInContainer'] for d in host.get('Devices') or []}
    if devices != set(spec.get('devices', [])):
        return True
    if set(host.get('GroupAdd') or []) != set(spec.get('group_add', [])):
        return True
    env = dict(entry.split('=', 1) for entry in config.get('Env') or [] if '=' in entry)
    for key in ('ANDROID_NVIDIA_BUS_ID', 'ENDPOINT_CAMERA_LENSES'):
        if env.get(key) != spec['environment'].get(key):
            return True

    # Host driver upgrades also change the versioned library bind sources.
    prefix = ('/opt/android-nvidia/', '/opt/windows-nvidia/')
    mounted = {(m['Source'], m['Destination']) for m in current['Mounts'] if m['Destination'].startswith(prefix)}
    desired = {(m['source'], m['target']) for m in spec['volumes'] if m['target'].startswith(prefix)}
    return mounted != desired


def container_spec(manager, item, directory):
    uid, gid = os.getuid(), os.getgid()
    kind = item['kind']
    spec = {
        'image': default_image(kind), 'container_name': manager.endpoint_name(item['id']),
        'labels': dict([manager.label.split('=', 1)]), 'network_mode': 'none', 'init': True,
        'security_opt': ['no-new-privileges'], 'pids_limit': 512,
        'environment': {'ENDPOINT_UID': str(uid), 'ENDPOINT_GID': str(gid)},
        'volumes': [],
    }

    def mount(source, target, readonly=False):
        spec['volumes'].append({'type': 'bind', 'source': str(directory / source),
                                'target': target, 'read_only': readonly})

    mount('socket', '/endpoint/socket')
    if kind != 'android':
        mount('resolv.conf', '/etc/resolv.conf', True)
    if kind == 'browser':
        spec.update(user=f'{uid}:{gid}', cap_drop=['ALL'], mem_limit='2g')
        spec['environment']['PULSE_SERVER'] = 'unix:/endpoint/socket/pulse.sock'
        mount('home', '/endpoint/home')
        if item.get('gpu_enabled'):
            hardware = nvidia_hardware('browser')
            spec['devices'] = hardware['devices']
            spec['group_add'] = hardware['group_add']
            spec['volumes'] += hardware['volumes']
            spec['environment'].update(hardware['environment'], ENDPOINT_CHROME_GPU='1')
            spec['labels'][CHROME_GPU_LABEL] = browser_gpu_key()
    elif kind == 'android':
        if dns := android_dns(item):
            spec['dns'] = dns
        hardware = nvidia_hardware('android')
        spec['environment'].update(hardware['environment'])
        spec['environment'].update(ANDROID_MANAGED='1', EMULATOR_DEVICE='Samsung Galaxy S10',
                                   EMULATOR_GPU='host', USER_BEHAVIOR_ANALYTICS='false', WEB_VNC='false',
                                   PULSE_SERVER='unix:/tmp/console-pulse/pulse.sock', PULSE_SOURCE='console_mic',
                                   EMULATOR_ADDITIONAL_ARGS='-no-snapshot -audio pa -grpc 8554 -grpc-use-token')
        spec['volumes'] += hardware['volumes']
        for source, target in [('android-data', 'emulator'), ('android-profile', '.android')]:
            spec['volumes'].append({'type': 'volume', 'source': source, 'target': '/home/androidusr/' + target})
        spec.update(devices=['/dev/kvm:/dev/kvm', *hardware['devices']], group_add=hardware['group_add'],
                    tmpfs=['/tmp:mode=1777,exec'], shm_size='512m', stop_grace_period='30s')
    else:
        spec['cap_drop'] = ['NET_RAW']
        mount('home', '/root')
        for name in ('server', 'client.pub', 'sshd_config'):
            mount('ssh/' + name, '/endpoint/ssh/' + name, True)
    if kind in ('browser', 'android') and (cameras := camera_devices(manager, item['id'], kind)):
        groups = {int(group) for group in spec.get('group_add', ())}
        for index, path in enumerate(cameras.values()):
            spec.setdefault('devices', []).append(f'{path}:/dev/video{index}')
            groups.add(Path(path).stat().st_gid)
        spec['group_add'] = [str(group) for group in sorted(groups)]
        spec['environment']['ENDPOINT_VIRTUAL_CAMERA'] = '1'
        if kind == 'android':
            spec['environment']['ANDROID_NVIDIA_GROUPS'] = ','.join(spec['group_add'])
            spec['environment']['ENDPOINT_CAMERA_LENSES'] = ','.join(cameras)
            if len(cameras) == 2:
                # Emulator 37.3 registers one camera in webcam mode. Its environment
                # camera also accepts a live V4L2 device and can run alongside it.
                mount('camera-environment.ini', '/home/androidusr/emulator/environment.ini', True)
                camera_args = ' -camera-back webcam0 -camera-front environment'
            else:
                camera_args = f' -camera-{next(iter(cameras))} webcam0'
            spec['environment']['EMULATOR_ADDITIONAL_ARGS'] += camera_args
    return spec


def reuse_custom_settings(spec, current):
    # A hardware refresh must not build or apply an unfinished Compose edit.
    config, host = current['Config'], current['HostConfig']
    spec.update(image=current['Image'], pull_policy='never', command=config.get('Cmd'))
    if host.get('NanoCpus'):
        spec['cpus'] = host['NanoCpus'] / 1_000_000_000
    if host.get('Memory'):
        spec['mem_limit'] = host['Memory']
    managed = {'ENDPOINT_VIRTUAL_CAMERA', 'ENDPOINT_CAMERA_LENSES'}
    if (config.get('Labels') or {}).get(CHROME_GPU_LABEL):
        managed.update(('ENDPOINT_CHROME_GPU', 'LD_LIBRARY_PATH', 'EGL_PLATFORM',
                        'VK_DRIVER_FILES', '__EGL_VENDOR_LIBRARY_FILENAMES'))
    for entry in config.get('Env') or []:
        key, _, value = entry.partition('=')
        if key not in managed:
            spec['environment'].setdefault(key, value)


def create_container(manager, item, directory, spec, project_id, current=None):
    from vm_manager import bind_mount

    if item['kind'] == 'linux':
        prepare_ssh(directory / 'ssh')
    if spec['environment'].get('ENDPOINT_CAMERA_LENSES') == 'back,front':
        (directory / 'camera-environment.ini').write_text('version = 1\nscene.mode = webcam:/dev/video1\n')
    if item.get('customized'):
        if current is None:
            compose_container(manager, item, directory, spec, project_id)
            return
        reuse_custom_settings(spec, current)
    if item['kind'] == 'android' or item.get('customized'):
        render_container(manager, item, directory, ['compose', '-p', project_id], spec)
        return
    args = ['container', 'create', '--name', spec['container_name'],
            '--network', spec['network_mode'], '--init', '--security-opt', spec['security_opt'][0],
            '--pids-limit', str(spec['pids_limit'])]
    for name, value in spec['labels'].items():
        args += ['--label', f'{name}={value}']
    for name, value in spec['environment'].items():
        args += ['-e', f'{name}={value}']
    for cap in spec['cap_drop']:
        args += ['--cap-drop', cap]
    for key, flag in [('devices', '--device'), ('group_add', '--group-add')]:
        for value in spec.get(key, ()):
            args += [flag, value]
    for config_key, flag in [('user', '--user'), ('mem_limit', '--memory')]:
        if config_key in spec:
            args += [flag, spec[config_key]]
    for volume in spec['volumes']:
        args += ['--mount', bind_mount(volume['source'], volume['target'], volume['read_only'])]
    manager.docker(*args, spec['image'])


def prepare_project(item, directory):
    project = directory / 'project'
    project.mkdir(mode=0o700, parents=True, exist_ok=True)
    files = {
        'compose.yaml': 'services:\n  endpoint:\n    build:\n      context: .\n      dockerfile: Dockerfile\n',
        'Dockerfile': f"FROM {default_image(item['kind'])}\n",
    }
    for name, content in files.items():
        with suppress(FileExistsError), (project / name).open('x') as target:
            target.write(content)
    return {'compose': str(project / 'compose.yaml'), 'dockerfile': str(project / 'Dockerfile')}


def compose_container(manager, item, directory, spec, project_id):
    project = directory / 'project'
    arguments = ['compose', '--project-directory', str(project), '-p', project_id]
    raw = manager.docker(*arguments, '-f', str(project / 'compose.yaml'), 'config', '--format', 'json')
    config = json.loads(raw)
    services = config['services']
    if set(services) != {'endpoint'} or set(config) - {'name', 'services', 'networks'}:
        raise ValueError('Composeには endpoint サービスだけを定義してください')
    authored = services['endpoint']
    # Compose v5 emits this null default even when absent from the source.
    if authored.get('entrypoint') is None:
        authored.pop('entrypoint', None)
    supported = {'build', 'image', 'environment', 'command', 'cpus', 'mem_limit', 'networks'}
    if set(authored) - supported or set(authored.get('networks', {})) - {'default'}:
        raise ValueError('Composeで編集できる項目はbuild、image、environment、command、cpus、mem_limitです')
    if not (authored.get('build') or authored.get('image')):
        raise ValueError('Composeにbuildまたはimageを指定してください')
    if build := authored.get('build'):
        if set(build) - {'context', 'dockerfile', 'args', 'target'}:
            raise ValueError('buildではcontext、dockerfile、args、targetを指定できます')
        context = project.resolve()
        if (Path(build['context']).resolve() != context
                or not (context / build.get('dockerfile', 'Dockerfile')).resolve().is_relative_to(context)):
            raise ValueError('ビルド元とDockerfileは編集用ディレクトリ内に置いてください')
        spec['build'] = build
    spec['image'] = authored.get('image') or manager.endpoint_name(item['id']) + ':custom'
    environment = authored.get('environment', {})
    if set(environment) & (set(spec['environment']) | {'HOME'}):
        raise ValueError('コンソール接続用の環境変数は管理側で設定します')
    spec['environment'].update(environment)
    spec.update({key: authored[key] for key in ('cpus', 'mem_limit', 'command') if authored.get(key) is not None})
    render_container(manager, item, directory, arguments, spec)


def render_container(manager, item, directory, arguments, spec):
    model = {'services': {'endpoint': spec}}
    if item['kind'] == 'android':
        model['volumes'] = {key: {'name': name} for key, name in android_volumes(manager, item['id']).items()}
    with NamedTemporaryFile('w', dir=directory, suffix='.json') as file:
        # Values are already resolved by Compose config. Keep literal dollar signs on the second pass.
        rendered = json.dumps(model).replace('$', '$$')
        file.write(rendered)
        file.flush()
        manager.docker(*arguments, '-f', file.name, 'create', '--build', 'endpoint', timeout=600)


def nat_name(manager):
    return manager.name('egress', 'standalone')


def configure_network(manager, item):
    name = manager.endpoint_name(item['id'])
    desired = nat_name(manager) if item.get('internet_enabled') and not item['topology_id'] else 'none'
    networks = json.loads(manager.docker('container', 'inspect', '--format',
                                        '{{json .NetworkSettings.Networks}}', name)) or {}
    if set(networks) == {desired}:
        return
    if set(networks) - {'none', nat_name(manager)}:
        raise RuntimeError('コンテナに管理外のDockerネットワークが接続されています')
    if desired != 'none':
        existing = manager.docker('network', 'ls', '--filter', 'label=' + manager.label,
                                  '--format', '{{.Name}}').splitlines()
        if desired not in existing:
            manager.docker('network', 'create', '--driver', 'bridge', '--label', manager.label,
                           '--opt', 'com.docker.network.bridge.enable_icc=false', desired)
    detached = []
    try:
        for network in networks:
            manager.docker('network', 'disconnect', network, name)
            detached.append(network)
        manager.docker('network', 'connect', desired, name)
    except BaseException:
        for network in detached:
            with suppress(RuntimeError, OSError, subprocess.TimeoutExpired):
                manager.docker('network', 'connect', network, name)
        raise


def remove_unused_nat(manager, endpoints):
    if endpoints:
        return
    networks = manager.docker('network', 'ls', '--filter', 'label=' + manager.label,
                             '--format', '{{.Name}}').splitlines()
    if nat_name(manager) in networks:
        manager.docker('network', 'rm', nat_name(manager))


def attach(manager, item, topology, router):
    guest = manager.endpoint_name(item['id'])
    pid = int(manager.docker('container', 'inspect', '--format', '{{.State.Pid}}', guest))
    if pid <= 0:
        raise RuntimeError('コンテナのネットワークを開けません')
    port = 'ep' + item['id']
    peer = 'eg' + item['id']
    segment = ipaddress.IPv4Network(item['segment'])
    bridge = 'lan' + str(topology['segments'].index(item['segment']))
    # These short-lived helpers hold NET_ADMIN only in the selected router/guest namespace.
    # The endpoint process itself receives neither a Docker socket nor network administration.
    helper = ['run', '--rm', '--cap-drop', 'ALL', '--cap-add', 'NET_ADMIN',
              '--security-opt', 'no-new-privileges']
    try:
        manager.docker(*helper, '--network', 'container:' + router, '--mount',
                       f'type=bind,source=/proc/{pid}/ns/net,target=/run/netns/endpoint,readonly',
                       manager.image, 'sh', '-ec',
                       'ip link add "$1" type veth peer name "$2"; '
                       'ip link set "$1" master "$3"; ip link set "$1" up; '
                       'ip link set "$2" netns endpoint', 'sh', port, peer, bridge)
        manager.docker(*helper, '--network', 'container:' + guest, manager.image, 'sh', '-ec',
                       'ip link set "$1" name eth0; ip addr add "$2" dev eth0; '
                       'ip link set eth0 up; ip route replace default via "$3"',
                       'sh', peer, f"{item['address']}/{segment.prefixlen}", str(segment[1]))
    except BaseException:
        with suppress(RuntimeError, OSError, subprocess.TimeoutExpired):
            manager.docker('exec', router, 'ip', 'link', 'delete', port)
        raise
