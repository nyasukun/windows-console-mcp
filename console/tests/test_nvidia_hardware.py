import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[2] / 'containers/android-nvidia/hardware.py'
spec = importlib.util.spec_from_file_location('nvidia_hardware', path)
hardware = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hardware)


class ChromeNvidiaDriver(unittest.TestCase):
    def test_fallback_is_used_when_default_nvml_cannot_read_the_device(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name in ('libnvidia-ml.so.1', 'libGLX_nvidia.so.0', 'libnvidia-eglcore.so.580.178.04'):
            (directory / name).touch()
        with patch.object(hardware, 'output', side_effect=[ValueError('Driver/library mismatch'), '00000000:65:00.0'
                          ]) as output:
            address, libraries = hardware.driver_configuration('0', directory)
        self.assertEqual(address, '00000000:65:00.0')
        self.assertEqual(output.call_args.kwargs['env']['LD_LIBRARY_PATH'], str(directory))
        self.assertEqual(libraries['libGLX_nvidia.so.0'], directory / 'libGLX_nvidia.so.0')
        self.assertEqual(libraries['nvidia_icd.json'], directory / 'nvidia_icd.json')

    def test_matching_default_driver_is_preferred_over_inactive_fallback_directory(self):
        with patch.object(hardware, 'output', return_value='00000000:65:00.0') as output:
            address, libraries = hardware.driver_configuration('0', Path('/absent'))
        output.assert_called_once()
        self.assertEqual(address, '00000000:65:00.0')
        self.assertIsNone(libraries)
