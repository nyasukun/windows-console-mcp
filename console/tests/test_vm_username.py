"""Check Windows setup media in a temporary inventory, without starting a VM."""
import io
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import pycdlib

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
from setup_media import build_setup_iso
from vm_manager import Conflict, VMManager, template_fingerprint


def answer_file(path):
    iso = pycdlib.PyCdlib()
    iso.open(str(path))
    try:
        data = io.BytesIO()
        iso.get_file_from_iso_fp(data, joliet_path='/Autounattend.xml')
        return data.getvalue()
    finally:
        iso.close()


class WindowsSetupUser(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / 'Windows.iso').touch()
        self.manager = VMManager(state=self.root / 'state', media=self.root)
        self.template = self.manager.save_template('Windows', 'Windows.iso', 2, 4096, 64)['id']

    def test_initial_account_reaches_only_the_selected_vm_setup_media(self):
        vm = self.manager.create_vm('Workstation', self.template, username='LUNA')
        saved = self.manager.vm(vm['id'])
        self.assertEqual(saved['username'], 'LUNA')
        self.assertNotIn('password', saved)
        # Stop at the next step after ISO creation, before Docker or KVM.
        with (patch.object(self.manager, 'statuses', return_value={}),
              patch.object(self.manager, 'docker', side_effect=AssertionError('unexpected Docker call')),
              patch('vm_manager.install_relay', side_effect=InterruptedError),
              self.assertRaises(InterruptedError)):
            self.manager.start_vm(vm['id'])
        media = self.manager.vm_dir(vm['id']) / 'setup' / 'console-tools.iso'
        xml = ET.fromstring(answer_file(media))
        ns = {'': 'urn:schemas-microsoft-com:unattend'}
        shell = xml.find("./settings[@pass='oobeSystem']/component[@name='Microsoft-Windows-Shell-Setup']", ns)
        account, = shell.findall('UserAccounts/LocalAccounts/LocalAccount', ns)
        self.assertEqual(account.get('{http://schemas.microsoft.com/WMIConfig/2002/State}action'), 'add')
        self.assertEqual(account.findtext('Name', namespaces=ns), 'LUNA')
        self.assertEqual(account.findtext('Group', namespaces=ns), 'Administrators')
        self.assertIsNone(shell.find('.//Password', ns))
        self.assertIsNone(shell.find('AutoLogon', ns))
        self.assertEqual(shell.findtext('OOBE/HideOnlineAccountScreens', namespaces=ns), 'true')
        self.assertEqual(shell.findtext('OOBE/HideWirelessSetupInOOBE', namespaces=ns), 'true')
        self.assertIn('install.cmd', shell.findtext('.//CommandLine', namespaces=ns))

        other = self.manager.create_vm('Default', self.template)
        self.assertNotIn('username', other)
        original = (CONSOLE / 'guest/Autounattend.xml').read_bytes()
        self.assertEqual(answer_file(build_setup_iso(self.root)), original)

    def test_unicode_account_is_encoded_as_xml_text(self):
        path = build_setup_iso(self.root, username='月 & 星')
        self.assertEqual(ET.fromstring(answer_file(path)).findtext('.//{*}Name'), '月 & 星')

    def test_installer_can_discover_answer_file_without_selecting_a_disk(self):
        ns = {'': 'urn:schemas-microsoft-com:unattend'}
        for username in (None, 'Luna'):
            xml = ET.fromstring(answer_file(build_setup_iso(self.root, username=username)))
            setup = xml.find("./settings[@pass='windowsPE']/component[@name='Microsoft-Windows-Setup']", ns)
            self.assertIsNotNone(setup)
            self.assertEqual(setup.findtext('EnableFirewall', namespaces=ns), 'true')
            self.assertIsNone(setup.find('DiskConfiguration', ns))
            self.assertIsNone(setup.find('ImageInstall', ns))

    def test_invalid_names_do_not_create_inventory_records(self):
        for username in ('', '   ', '...', 'a' * 21, 'guest', 'Administrator', 'NONE',
                         'a/b', 'domain\\account', 'a@b', 'x<y', 'end.', 'bad\x00', 123):
            with self.subTest(username=username), self.assertRaises(ValueError):
                self.manager.create_vm('Test', self.template, username=username)
        self.assertEqual(self.manager.read()['vms'], {})

    def test_changed_template_requires_fresh_confirmation(self):
        original = self.manager.read()['templates'][self.template]
        revision = template_fingerprint(original)
        changed = self.manager.save_template('Windows', 'Windows.iso', 4, 8192, 64, self.template)
        with self.assertRaises(Conflict):
            self.manager.create_vm('Test', self.template, username='LUNA', template_revision=revision)
        self.assertEqual(self.manager.read()['vms'], {})
        vm = self.manager.create_vm('Test', self.template, username='LUNA',
                                    template_revision=template_fingerprint(changed))
        self.assertEqual(vm['vcpus'], 4)
        self.assertNotIn('template_revision', vm)
