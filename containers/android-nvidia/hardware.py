"""Report the host NVIDIA devices and driver mounts for managed Android and Chrome."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

LIBRARY_DIR = '/opt/android-nvidia'
DRIVER_LIBRARIES = ('libcuda.so', 'libnvidia-', 'libGLX_nvidia.so', 'libEGL_nvidia.so',
                    'libGLESv1_CM_nvidia.so', 'libGLESv2_nvidia.so')
NVIDIA_XORG_MODULES = Path('/usr/lib/x86_64-linux-gnu/nvidia/xorg')


def output(*command, env=None):
    result = subprocess.run(command, capture_output=True, text=True, env=env)
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or f'終了コード {result.returncode}'
        raise ValueError(f'{command[0]}: {message}')
    return result.stdout.strip()


def driver_configuration(index, fallback=None):
    probe = ('nvidia-smi', '-i', index, '--query-gpu=pci.bus_id', '--format=csv,noheader')
    try:
        return output(*probe), None
    except ValueError:
        if fallback is None:
            raise
    fallback = fallback.resolve(strict=True)
    if not (fallback / 'libnvidia-ml.so.1').is_file():
        raise ValueError(f'NVIDIA driver file is missing: {fallback / "libnvidia-ml.so.1"}')
    address = output(*probe, env=dict(os.environ, LD_LIBRARY_PATH=str(fallback)))
    libraries = {item.name: item.resolve(strict=True) for item in fallback.iterdir()
                 if item.name.startswith(DRIVER_LIBRARIES) and item.is_file()}
    libraries['nvidia_icd.json'] = fallback / 'nvidia_icd.json'
    libraries['nvidia_egl.json'] = fallback / 'nvidia_egl.json'
    return address, libraries


def system_driver_libraries(chrome):
    libraries = {}
    for row in output('ldconfig', '-p').splitlines():
        match = re.match(r'\s+(\S+) \([^)]*x86-64[^)]*\) => (\S+)$', row)
        if match:
            name, path = match.groups()
            if name.startswith(DRIVER_LIBRARIES):
                libraries.setdefault(name, Path(path).resolve(strict=True))
    libraries['nvidia_icd.json'] = Path('/usr/share/vulkan/icd.d/nvidia_icd.json')
    if chrome:
        libraries['nvidia_egl.json'] = Path('/usr/share/glvnd/egl_vendor.d/10_nvidia.json')
    return libraries


def configuration(index, chrome=False, fallback=None):
    address, libraries = driver_configuration(index, fallback if chrome else None)
    # nvidia-smi reports an eight-digit PCI domain, while sysfs uses four.
    bus_id = address[-12:].lower()
    info = Path(f'/proc/driver/nvidia/gpus/{bus_id}/information').read_text()
    minor = re.search(r'^Device Minor:\s*(\d+)', info, re.MULTILINE)
    if not minor:
        raise ValueError('NVIDIA device minor number is unavailable')
    drm = [str(Path('/dev/dri') / node.name) for node in Path('/sys/class/drm').iterdir()
           if re.fullmatch(r'(card|renderD)\d+', node.name) and (node / 'device').resolve().name == bus_id]
    if len(drm) != 2:
        raise ValueError(f'Expected NVIDIA card and render nodes for {bus_id}')
    devices = [f'/dev/nvidia{minor[1]}', '/dev/nvidiactl', '/dev/nvidia-uvm',
               '/dev/nvidia-modeset', *drm]
    paths = devices if chrome else ['/dev/kvm', *devices]
    groups = sorted({str(gid) for path in paths if (gid := Path(path).stat().st_gid)})
    if libraries is None:
        libraries = system_driver_libraries(chrome)
    if 'libGLX_nvidia.so.0' not in libraries:
        raise ValueError('The 64-bit NVIDIA driver libraries were not found')
    for path in libraries.values():
        if not path.is_file():
            raise ValueError(f'NVIDIA driver file is missing: {path}')

    _, bus, slot, function = re.split(r'[:.]', bus_id)
    library_dir = '/opt/windows-nvidia' if chrome else LIBRARY_DIR
    volumes = [{'type': 'bind', 'source': str(path), 'target': f'{library_dir}/{name}', 'read_only': True}
               for name, path in sorted(libraries.items())]
    environment = {'LD_LIBRARY_PATH': library_dir, 'VK_DRIVER_FILES': f'{library_dir}/nvidia_icd.json'}
    report = {'devices': [f'{path}:{path}' for path in devices], 'group_add': groups,
              'environment': environment, 'volumes': volumes}
    if chrome:
        environment.update(EGL_PLATFORM='surfaceless',
                           __EGL_VENDOR_LIBRARY_FILENAMES=f'{library_dir}/nvidia_egl.json')
        return report
    for module in ('nvidia_drv.so', 'libglxserver_nvidia.so'):
        if not (NVIDIA_XORG_MODULES / module).is_file():
            raise ValueError(f'NVIDIA Xorg module is missing: {module}')
    volumes.append({'type': 'bind', 'source': str(NVIDIA_XORG_MODULES), 'target': f'{LIBRARY_DIR}/xorg',
                    'read_only': True})
    environment.update(ANDROID_NVIDIA_BUS_ID='PCI:' + ':'.join(str(int(part, 16)) for part in (bus, slot, function)),
                       ANDROID_NVIDIA_GROUPS=','.join(groups))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--gpu', default='0', help='NVIDIA device index or UUID (default: 0)')
    parser.add_argument('--chrome', action='store_true', help='Discover devices and libraries for Chrome')
    parser.add_argument('--fallback', type=Path, help='Trusted directory containing matching NVIDIA graphics libraries')
    args = parser.parse_args()
    try:
        print(json.dumps(configuration(args.gpu, args.chrome, args.fallback)))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        parser.exit(1, f'Unable to configure the NVIDIA GPU: {exc}\n')


if __name__ == '__main__':
    raise SystemExit(main())
