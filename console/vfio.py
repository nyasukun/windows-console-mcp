"""Resolve only a host-configured, pre-bound GPU for a managed Windows VM."""
import os
from pathlib import Path
import re


PCI_ADDRESS = r'[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]'


def vm_gpu_args():
    address = os.environ.get('WINDOWS_VM_GPU_PCI', '').lower()
    if not re.fullmatch(PCI_ADDRESS, address):
        raise ValueError('ホストの WINDOWS_VM_GPU_PCI に専用GPUのPCIアドレスを設定してください')
    return vfio_args(address, Path('/sys/bus/pci/devices'), Path('/dev/vfio'))


def vfio_args(address, pci, vfio):
    gpu = pci / address
    if not address.endswith('.0') or not gpu.exists() or not (gpu / 'class').read_text().startswith('0x03'):
        raise ValueError(f'専用GPUのPCIアドレスを確認してください · {address}')
    try:
        group = (gpu / 'iommu_group').resolve(strict=True)
    except FileNotFoundError:
        raise ValueError(f'ホストのIOMMUと専用GPUの設定を確認してください · {address}') from None
    functions = sorted((group / 'devices').iterdir())
    if (address not in {device.name for device in functions} or
            any(device.name.rsplit('.', 1)[0] != address.rsplit('.', 1)[0] or
                (device / 'driver').resolve().name != 'vfio-pci' for device in functions)):
        raise ValueError(f'専用GPUのIOMMUグループ {group.name} の全機能を vfio-pci に割り当ててください')
    nodes = [vfio / 'vfio', vfio / group.name]
    if not all(node.is_char_device() for node in nodes):
        raise ValueError(f'専用GPUのVFIOデバイスを確認してください · {group.name}')
    args = ['--ulimit', 'memlock=-1:-1',
            '-e', 'WINDOWS_VFIO_PCI=' + ','.join(device.name for device in functions)]
    for node in nodes:
        args.extend(['--device', str(node), '--group-add', str(node.stat().st_gid)])
    return args
