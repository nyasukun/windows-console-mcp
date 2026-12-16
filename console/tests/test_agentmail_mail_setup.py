"""Exercise AgentMail setup without contacting the service."""
import io
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hermes import setup


class AgentMailSetup(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(setup, 'STATE', self.state))
        self.enterContext(patch.dict(os.environ, AGENTMAIL_API_KEY='fixture-management-key'))
        self.address = self.enterContext(patch('builtins.input', return_value=' inbox@example.test '))
        self.secret = self.enterContext(patch.object(setup, 'getpass', return_value=' fixture-inbox-key '))
        self.configure = self.enterContext(patch('hermes.mailbox.configure'))
        self.sync = self.enterContext(patch('hermes.mailbox.sync_inboxes'))
        self.manage = self.enterContext(patch.object(setup.agentmail, 'manage'))
        self.stdout = self.enterContext(redirect_stdout(io.StringIO()))
        self.stderr = self.enterContext(redirect_stderr(io.StringIO()))

    def invoke(self, operation, *options):
        with patch.object(sys, 'argv', ['setup.py', '--agentmail', operation, *options]):
            try:
                setup.main()
            except SystemExit as exc:
                return exc.code
        return 0

    def test_mail_uses_separate_hidden_key_and_reports_success(self):
        self.assertEqual(self.invoke('mail'), 0, self.stderr.getvalue())
        self.configure.assert_awaited_once_with(self.state, 'inbox@example.test', 'fixture-inbox-key')
        self.sync.assert_not_called()
        self.manage.assert_not_called()
        self.assertIn('AgentMail', self.stdout.getvalue())
        self.assertNotIn('fixture-', self.stdout.getvalue() + self.stderr.getvalue())

    def test_mail_rejected_before_prompt_when_combined_with_other_setup(self):
        self.assertEqual(self.invoke('mail', '--update-image'), 2)
        self.address.assert_not_called()
        self.secret.assert_not_called()
        self.configure.assert_not_called()

    def test_mail_error_is_reported_without_success_or_keys(self):
        self.configure.side_effect = ValueError('受信箱を確認してください')
        self.assertEqual(self.invoke('mail'), 1)
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertIn('受信箱を確認してください', self.stderr.getvalue())
        self.assertNotIn('fixture-', self.stderr.getvalue())

    def test_sync_inboxes_uses_saved_key_and_prints_only_count(self):
        self.sync.return_value = ['first@example.test', 'second@example.test']
        self.assertEqual(self.invoke('sync-inboxes'), 0, self.stderr.getvalue())
        self.sync.assert_awaited_once_with(self.state)
        self.address.assert_not_called()
        self.secret.assert_not_called()
        self.configure.assert_not_called()
        self.manage.assert_not_called()
        self.assertEqual(self.stdout.getvalue(), 'AgentMail の受信箱 2 件を読み取り対象に設定しました。\n')
        self.assertEqual(self.stderr.getvalue(), '')

    def test_sync_inboxes_must_be_standalone(self):
        self.assertEqual(self.invoke('sync-inboxes', '--model', 'demo'), 2)
        self.assertIn('単独', self.stderr.getvalue())
        self.sync.assert_not_called()
        self.address.assert_not_called()
        self.secret.assert_not_called()

    def test_sync_inboxes_failure_reports_error_without_prompting(self):
        self.sync.side_effect = ValueError('メール設定を確認してください')
        self.assertEqual(self.invoke('sync-inboxes'), 1)
        self.assertEqual(self.stdout.getvalue(), '')
        self.assertEqual(self.stderr.getvalue(), 'メール設定を確認してください\n')
        self.address.assert_not_called()
        self.secret.assert_not_called()

    def test_organization_key_commands_do_not_prompt_for_mail(self):
        for operation in ('list', 'create'):
            with self.subTest(operation=operation):
                self.assertEqual(self.invoke(operation), 0)
                self.manage.assert_awaited_once_with(self.state, operation)
                self.manage.reset_mock()
        self.sync.assert_not_called()
        self.address.assert_not_called()
        self.secret.assert_not_called()
        self.configure.assert_not_called()
