import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vfio import vfio_args


class Passthrough(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.pci = self.root / 'pci'
        self.group = self.root / 'groups' / '17'
        self.vfio = self.root / 'dev'
        for directory in (self.pci, self.group / 'devices', self.vfio):
            directory.mkdir(parents=True)
        self.gpu = self.function('0000:65:00.0', '0x030000', 'vfio-pci')
        self.audio = self.function('0000:65:00.1', '0x040300', 'vfio-pci')
        for node in ('vfio', '17'):
            (self.vfio / node).touch()

    def function(self, address, device_class, driver):
        path = self.pci / address
        path.mkdir()
        (path / 'class').write_text(device_class)
        (path / 'driver').symlink_to(self.root / driver)
        (path / 'iommu_group').symlink_to(self.group)
        (self.group / 'devices' / address).symlink_to(path)
        return path

    def test_only_dedicated_vfio_nodes_and_exact_pci_functions_are_forwarded(self):
        with patch.object(Path, 'is_char_device', return_value=True):
            args = vfio_args(self.gpu.name, self.pci, self.vfio)
        pairs = list(zip(args[::2], args[1::2]))
        self.assertIn(('-e', 'WINDOWS_VFIO_PCI=0000:65:00.0,0000:65:00.1'), pairs)
        self.assertEqual([value for flag, value in pairs if flag == '--device'],
                         [str(self.vfio / 'vfio'), str(self.vfio / '17')])

    def test_live_host_gpu_and_unrelated_group_members_are_rejected(self):
        (self.audio / 'driver').unlink()
        (self.audio / 'driver').symlink_to(self.root / 'snd_hda_intel')
        with self.assertRaisesRegex(ValueError, 'vfio-pci'):
            vfio_args(self.gpu.name, self.pci, self.vfio)
        (self.audio / 'driver').unlink()
        (self.audio / 'driver').symlink_to(self.root / 'vfio-pci')
        self.function('0000:65:01.0', '0x020000', 'vfio-pci')
        with self.assertRaisesRegex(ValueError, 'IOMMU'):
            vfio_args(self.gpu.name, self.pci, self.vfio)
