"""Versioned, host-owned instructions for the bundled Windows Console skill."""
import hashlib
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from control_config import legacy_lock
from hermes.config import GPTLive, IMAGE, Provider, load_private_config

BUNDLED = Path(__file__).parent / 'skills/windows-console/SKILL.md'
FILENAME = 'voice-training.json'


def _history(state):
    try:
        return load_private_config(state / FILENAME)['versions']
    except FileNotFoundError:
        return ['']


def _render(guidance):
    skill = BUNDLED.read_text(encoding='utf-8')
    if guidance:
        skill += '\n## Operator guidance\n\n' + guidance + '\n'
    return skill


def _revision(skill):
    return hashlib.sha256(skill.encode()).hexdigest()


def active_skill(state):
    return _render(_history(state)[-1])


def _append(previous, guidance):
    if not isinstance(guidance, str) or not guidance.strip() or '\x00' in guidance:
        raise ValueError('追加する手順を指定してください')
    updated = (previous + '\n\n' + guidance.strip()).strip()
    if len(updated.encode()) > 8192:
        raise ValueError('追加手順の合計は UTF-8 で 8192 バイト以内にしてください')
    return updated


def preview(state, guidance=None):
    current = _history(state)[-1]
    return _render(current if guidance is None else _append(current, guidance))


def inspect_skill(state):
    versions = _history(state)
    skill = _render(versions[-1])
    result = {'skill': skill, 'guidance': versions[-1], 'revision': _revision(skill),
              'rollback_available': len(versions) > 1, 'image': IMAGE}
    for name, loader, filename in [('inference_model', Provider, 'provider.json'),
                                    ('live_model', GPTLive, 'gpt-live.json')]:
        try:
            result[name] = loader.load(state / filename).model
        except (OSError, TypeError, ValueError):
            result[name] = None
    return result


def update(state, expected_revision, guidance=None, *, rollback=False):
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with legacy_lock(state, filename='voice-training.lock'):
        versions = _history(state)
        if expected_revision != _revision(_render(versions[-1])):
            raise ValueError('スキルが更新されました。hermes_inspect で最新の内容を確認してください')
        if rollback:
            if len(versions) < 2:
                raise ValueError('復元できる版がありません')
            versions.pop()
        else:
            versions.append(_append(versions[-1], guidance))
        with NamedTemporaryFile('w', dir=state, encoding='utf-8', delete=False) as output:
            path = Path(output.name)
            try:
                json.dump({'versions': versions}, output, ensure_ascii=False)
                output.flush()
                os.fsync(output.fileno())
                os.replace(path, state / FILENAME)
            finally:
                path.unlink(missing_ok=True)
        return {'revision': _revision(_render(versions[-1])), 'rollback_available': len(versions) > 1}
