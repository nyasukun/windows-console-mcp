"""Set up the Hermes provider and a separate copy of the tracked project files."""
import argparse
import asyncio
from dataclasses import asdict
from getpass import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

CONSOLE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CONSOLE))
from hermes.config import GPT_LIVE_MODELS, IMAGE, PROVIDERS, STATE, GPTLive, Provider
from hermes import agentmail


def write_config(name, config):
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile('w', dir=STATE, delete=False) as file:
        path = Path(file.name)
        try:
            json.dump(asdict(config), file)
            file.close()
            os.replace(path, STATE / name)
        finally:
            path.unlink(missing_ok=True)


def update_image():
    subprocess.run(['docker', 'pull', IMAGE], check=True)


def setup(provider_name, model):
    provider = Provider(provider_name, getpass('APIキー（入力は表示しません）: ').strip(), model)
    update_image()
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
    write_config('provider.json', provider)
    print(f'Hermes: {provider.name} / {provider.model}')
    print(f'作業ツリー: {workspace}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--provider', choices=PROVIDERS)
    parser.add_argument('--model')
    parser.add_argument('--gpt-live', action='store_true', help='GPT Live の通話設定を更新します')
    parser.add_argument('--live-model', choices=GPT_LIVE_MODELS)
    parser.add_argument('--update-image', action='store_true', help='設定を保持して Hermes イメージを更新します')
    parser.add_argument('--agentmail', choices=('list', 'create'), help='組織の API キー一覧の取得、または一覧取得後に Hermes 用キーを発行します')
    args = parser.parse_args()
    if args.agentmail:
        if args.provider or args.model or args.gpt_live or args.live_model or args.update_image:
            parser.error('--agentmail は単独で指定してください')
        try:
            asyncio.run(agentmail.manage(STATE, args.agentmail))
        except (ValueError, RuntimeError, OSError) as exc:
            parser.exit(1, f'{exc}\n')
        return
    if args.update_image:
        if args.provider or args.model or args.gpt_live or args.live_model:
            parser.error('--update-image は単独で指定してください')
        update_image()
        return
    if args.gpt_live:
        if args.provider or args.model:
            parser.error('推論用の設定と GPT Live 用の設定は別々に実行してください')
        live = GPTLive(getpass('GPT Live 用 OpenAI API キー（入力は表示しません）: ').strip(),
                       args.live_model or GPT_LIVE_MODELS[0])
        write_config('gpt-live.json', live)
        print(f'GPT Live: {live.model}')
        return
    if args.live_model:
        parser.error('--live-model には --gpt-live を指定してください')
    name = args.provider or input('推論プロバイダー [openai/openrouter]: ').strip()
    if name not in PROVIDERS:
        parser.error('プロバイダーは openai または openrouter を選んでください')
    model = args.model or input('モデルID: ').strip()
    setup(name, model)


if __name__ == '__main__':
    main()
