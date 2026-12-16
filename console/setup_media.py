"""Package the project-owned setup answer file and guest helper."""
import io
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import pycdlib

from control_config import ROOT, STATE


UNATTEND = 'urn:schemas-microsoft-com:unattend'
WCM = 'http://schemas.microsoft.com/WMIConfig/2002/State'
ET.register_namespace('', UNATTEND)
ET.register_namespace('wcm', WCM)


def validate_username(username):
    # Local Windows account names are limited to 20 UTF-16 code units.
    if (not isinstance(username, str) or not username or not username.isprintable()
            or username != username.strip() or username.endswith('.')
            or len(username.encode('utf-16-le')) > 40
            or any(c in r'"/\[]:|<>+=;,?*%@' for c in username)
            or username.casefold() in {'none', 'administrator', 'guest', 'defaultaccount',
                                       'defaultuser0', 'wdagutilityaccount', 'users', 'administrators'}):
        raise ValueError('Windows のローカルユーザー名は予約名や使用できない記号を避け、1〜20文字で指定してください')
    return username


def account_answer_file(path, username):
    root = ET.parse(path).getroot()
    ns = {'': UNATTEND}
    shell = root.find("./settings[@pass='oobeSystem']/component[@name='Microsoft-Windows-Shell-Setup']", ns)
    # Keep the existing first-logon helper and let Windows handle the remaining setup pages.
    oobe = ET.SubElement(shell, 'OOBE')
    # A VM with an isolated virtual NIC still gets the network setup page.
    ET.SubElement(oobe, 'HideWirelessSetupInOOBE').text = 'true'
    ET.SubElement(oobe, 'HideOnlineAccountScreens').text = 'true'
    accounts = ET.SubElement(ET.SubElement(shell, 'UserAccounts'), 'LocalAccounts')
    account = ET.SubElement(accounts, 'LocalAccount', {f'{{{WCM}}}action': 'add'})
    ET.SubElement(account, 'Group').text = 'Administrators'
    ET.SubElement(account, 'Name').text = validate_username(username)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def build_setup_iso(state, username=None):
    directory = state / 'setup'
    directory.mkdir(mode=0o700, exist_ok=True)
    target = directory / 'console-tools.iso'
    iso = pycdlib.PyCdlib()
    iso.new(interchange_level=3, joliet=3, vol_ident='CONSOLE_TOOLS')
    try:
        for name in ('Autounattend.xml', 'bridge.ps1', 'install.cmd', 'stop-old.ps1'):
            iso_name = name.upper().replace('-', '_') + ';1'
            source = ROOT / 'guest' / name
            if name == 'Autounattend.xml' and username is not None:
                data = account_answer_file(source, username)
                iso.add_fp(io.BytesIO(data), len(data), iso_path='/' + iso_name, joliet_path='/' + name)
            else:
                iso.add_file(str(source), iso_path='/' + iso_name, joliet_path='/' + name)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as out:
            temp = Path(out.name)
            try:
                iso.write_fp(out)
                out.flush()
                os.replace(temp, target)
            finally:
                temp.unlink(missing_ok=True)
    finally:
        iso.close()
    return target


if __name__ == '__main__':
    build_setup_iso(STATE)
