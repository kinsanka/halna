"""Phone worker regression checks. No gateway launch, network call or modem access."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import hermes_bootstrap  # Use the same installed dependencies as the phone worker.

sys.path.insert(0, str(Path(__file__).resolve().parent))
import a7670_hermes as phone
from hermes_state import SessionDB


class PhoneRuntimeTests(unittest.TestCase):
    def test_phone_worker_reopens_persisted_history_with_no_tools_and_no_gateway(self):
        from cli import HermesCLI
        from run_agent import AIAgent

        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            db = SessionDB(home / 'state.db')
            try:
                db.create_session('old-phone-session', source='cli')
                db.set_session_title('old-phone-session', 'test isolated friend')
                db.append_message('old-phone-session', 'user', 'fixture user turn')
                db.append_message('old-phone-session', 'assistant', 'fixture reply')
            finally:
                db.close()
            runtime = dict(provider='openai', api_mode='chat_completions',
                           api_key='test-only', base_url='http://127.0.0.1:9/v1')
            callbacks = []
            with patch.object(HermesCLI, '_init_agent', side_effect=AssertionError('phone must not use gateway CLI')), \
                    patch('hermes_cli.runtime_provider.resolve_runtime_provider', return_value=runtime):
                worker = phone.NativeEngine(home, home / 'workspace', 'a7670-friend-v1-test',
                                            'gpt-4o-mini', 'none', 'public fixture persona',
                                            callbacks.append, friend_mode=True, display_title='test isolated friend')
                try:
                    self.assertIsInstance(worker.agent, AIAgent)
                    self.assertEqual(worker.agent.session_id, 'old-phone-session')
                    self.assertEqual([m['content'] for m in worker.history], ['fixture user turn', 'fixture reply'])
                    self.assertEqual(worker.agent.tools, [])
                    self.assertFalse(worker.agent.valid_tool_names)
                    self.assertEqual(worker.agent.ephemeral_system_prompt, 'public fixture persona')
                    self.assertNotIn('Canonical Shared History', worker.agent._cached_system_prompt)
                finally:
                    worker.close()


if __name__ == '__main__':
    unittest.main()
