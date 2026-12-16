"""Shared settings for the Hermes installer and host services."""
from dataclasses import dataclass, field
import json
import re
import stat

from control_config import SERVICE_STATE

IMAGE = ('nousresearch/hermes-agent:v1.0.3@'
         'sha256:a573bcc2879965f535d2f4be4dae7165df041f162872afde5ad5d87064682761')
PROVIDERS = {'openai': 'https://api.openai.com/v1', 'openrouter': 'https://openrouter.ai/api/v1'}
STATE = SERVICE_STATE / 'hermes'


def load_private_config(path):
    if path.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise ValueError('Hermes の設定ファイルは所有者だけが読めるようにしてください')
    return json.loads(path.read_text())


def valid_key(key):
    return isinstance(key, str) and bool(key) and key.isascii() and key.isprintable() and ' ' not in key


@dataclass(frozen=True)
class Provider:
    name: str
    key: str = field(repr=False)
    model: str

    def __post_init__(self):
        if (self.name not in PROVIDERS or not valid_key(self.key) or
                not re.fullmatch(r'[A-Za-z0-9_./:@-]{1,160}', self.model)):
            raise ValueError('OpenAI または OpenRouter のモデルIDとAPIキーを確認してください')
        if self.model.rsplit('/', 1)[-1].lower().startswith('gpt-live-'):
            raise ValueError('GPT Live のモデルは通話用の設定で指定してください')

    @property
    def origin(self):
        return PROVIDERS[self.name]

    @classmethod
    def load(cls, path):
        return cls(**load_private_config(path))


GPT_LIVE_MODELS = ('gpt-live-1.1', 'gpt-live-1')
LIVE_URL = PROVIDERS['openai'] + '/live/sessions'


@dataclass(frozen=True)
class GPTLive:
    key: str = field(repr=False)
    model: str = GPT_LIVE_MODELS[0]

    def __post_init__(self):
        if not valid_key(self.key) or self.model not in GPT_LIVE_MODELS:
            raise ValueError('GPT Live 用のモデルIDと OpenAI API キーを確認してください')

    @classmethod
    def load(cls, path):
        return cls(**load_private_config(path))
