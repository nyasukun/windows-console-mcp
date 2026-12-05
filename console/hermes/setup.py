"""Set up the Hermes provider and a separate copy of the tracked project files."""
import argparse
from dataclasses import asdict
from getpass import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
from hermes_bridge import IMAGE, PROVIDERS, STATE, Provider


def setup(provider_name, model):
    provider = Provider(provider_name, getpass('APIキー（入力は表示しません）: ').strip(), model)
    subprocess.run(['docker', 'pull', IMAGE], check=True)
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    project = CONSOLE.parent
    workspace = STATE / 'workspace'
    if not workspace.exists():
        revision = subprocess.check_output(['git', '-C', str(project), 'rev-parse', 'HEAD'], text=True).strip()
        with tempfile.TemporaryDirectory(prefix='.workspace-', dir=STATE) as scratch:
            scratch = Path(scratch)
            source = scratch / 'source'
            source.mkdir(mode=0o700)
            archive = scratch / 'source.tar'
            subprocess.run(['git', '-C', str(project), 'archive', '-o', str(archive), revision], check=True)
            subprocess.run(['tar', '-xf', str(archive), '-C', str(source)], check=True)
            source.rename(workspace)
        (STATE / 'workspace-revision').write_text(revision + '\n')
    with tempfile.NamedTemporaryFile('w', dir=STATE, delete=False) as file:
        json.dump(asdict(provider), file)
        credentials = Path(file.name)
    try:
        os.replace(credentials, STATE / 'provider.json')
    finally:
        credentials.unlink(missing_ok=True)
    print(f'Hermes: {provider.name} / {provider.model}')
    print(f'作業ツリー: {workspace}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=PROVIDERS)
    parser.add_argument('--model')
    args = parser.parse_args()
    name = args.provider or input('推論プロバイダー [openai/openrouter]: ').strip()
    if name not in PROVIDERS:
        parser.error('プロバイダーは openai または openrouter を選んでください')
    model = args.model or input('モデルID: ').strip()
    setup(name, model)


if __name__ == '__main__':
    main()
