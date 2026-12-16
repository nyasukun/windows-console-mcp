"""Exercise the public Hermes coaching workflow without invoking any real devices."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from mcp.shared.memory import create_connected_server_and_client_session

CONSOLE = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(CONSOLE), str(CONSOLE / 'mcp')]
import hermes_bridge
import service
from hermes import training


class HermesTraining(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(hermes_bridge, 'STATE', self.root))
        self.catalog = service.create_mcp()[0]

    async def request(self, name, args):
        async with create_connected_server_and_client_session(self.catalog) as session:
            return await session.call_tool(name, args)

    async def call(self, name, **args):
        reply = await self.request(name, args)
        self.assertFalse(reply.isError, reply.content)
        return reply.structuredContent or json.loads(reply.content[0].text)

    async def test_inspect_preview_apply_compare_and_rollback(self):
        first = await self.call('hermes_inspect')
        self.assertIn('windows-console', first['skill'])
        lesson = 'When diagnosing an Android device, check container_logs before restarting it.'
        with patch('hermes.evaluation.evaluate', return_value={'passed': True}) as simulate:
            check = await self.call('hermes_evaluate', prompt='Check Android', guidance=lesson,
                                    expected_tool='container_logs')
            self.assertTrue(check['passed'])
            tools, _, skill, _ = simulate.call_args.args
            self.assertIn('console_stream_open', {t.name for t in tools})
            self.assertIn(lesson, skill)
        self.assertNotIn(lesson, training.active_skill(self.root))
        updated = await self.call('hermes_train', guidance=lesson, expected_revision=first['revision'])
        self.assertIn(lesson, training.active_skill(self.root))
        self.assertNotEqual(updated['revision'], first['revision'])
        stale = await self.request('hermes_train', {'guidance': 'overwrite',
                                             'expected_revision': first['revision']})
        self.assertTrue(stale.isError)
        self.assertEqual((await self.call('hermes_inspect'))['revision'], updated['revision'])
        restored = await self.call('hermes_rollback', expected_revision=updated['revision'])
        self.assertEqual(restored['revision'], first['revision'])
        self.assertEqual(training.active_skill(self.root), first['skill'])

    async def test_configuration_stays_private_and_only_bounded_markdown_is_stored(self):
        for file, data in (('provider.json', dict(name='openai', key='fixture-secret', model='demo')),
                           ('gpt-live.json', dict(key='fixture-live-secret', model='gpt-live-1'))):
            path = self.root / file
            path.write_text(json.dumps(data))
            path.chmod(0o600)
        status = await self.call('hermes_inspect')
        self.assertNotIn('fixture-secret', json.dumps(status))
        self.assertNotIn('fixture-live-secret', json.dumps(status))
        self.assertEqual(status['inference_model'], 'demo')
        self.assertEqual(status['live_model'], 'gpt-live-1')
        for value in (' ', 'x' * 20000, 'bad\x00input'):
            result = await self.request('hermes_train', {'guidance': value,
                                                  'expected_revision': status['revision']})
            self.assertTrue(result.isError)
        self.assertEqual(training.active_skill(self.root), status['skill'])

    async def test_shared_skill_tracks_only_committed_revisions_and_never_exposes_history(self):
        before = await self.call('hermes_inspect')
        directory = training.webapp_skill(self.root)
        skill = directory / 'SKILL.md'
        self.assertEqual(skill.read_text(), before['skill'])
        lesson = 'Check the selected Android device logs.'
        training.preview(self.root, lesson)
        self.assertEqual(skill.read_text(), before['skill'])
        added = await self.call('hermes_train', guidance=lesson, expected_revision=before['revision'])
        self.assertIn(lesson, skill.read_text())
        await self.call('hermes_rollback', expected_revision=added['revision'])
        self.assertEqual(skill.read_text(), before['skill'])
        self.assertEqual(list(directory.iterdir()), [skill])
        self.assertEqual(skill.stat().st_mode & 0o077, 0)

    async def test_one_exiting_webapp_does_not_block_other_profiles_or_lose_a_saved_revision(self):
        (self.root / 'webapp').mkdir()
        directory = training.webapp_skill(self.root)
        before = await self.call('hermes_inspect')
        refreshed = []

        async def docker(command, action, *args):
            if action == 'ps':
                self.assertIn('label=' + training.webapp_label(self.root), args)
                return 'aaaaaaaaaaaa\nbbbbbbbbbbbb'
            if args[0] == 'aaaaaaaaaaaa':
                raise RuntimeError('container exited')
            refreshed.append(args[0])
            return ''

        with patch.object(service, 'host', docker):
            added = await self.call('hermes_train', guidance='New step.', expected_revision=before['revision'])
        self.assertTrue(added['refresh_pending'])
        self.assertEqual(refreshed, ['bbbbbbbbbbbb'])
        after = await self.call('hermes_inspect')
        self.assertEqual(after['revision'], added['revision'])
        self.assertEqual(after['guidance'], 'New step.')
        self.assertEqual((directory / 'SKILL.md').read_text(), after['skill'])
