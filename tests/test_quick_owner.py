"""Exercise the local owner claim with the same persistent records as the web setup."""
from contextlib import redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from configure import UPLOADER_CONNECTIONS
from portal import onboarding
from scripts import bootstrap_owner as bootstrap, quick_owner
from test_onboarding import ClaimEmby


class QuickOwnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / 'state/uploader'
        self.state.mkdir(parents=True)
        self.record = self.state / 'onboarding-account.json'
        self.marker = self.root / '.cinema-quick-install'
        self.marker.write_text('cinema.example.org\n')
        self.marker.chmod(0o600)
        self.env = self.root / '.env'
        self.env.write_text('CINEMA_ROLE=all\nMOVIE_DOMAIN=cinema.example.org\n')
        (self.root / '.cinema-web-setup').touch(mode=0o600)
        self.emby = ClaimEmby()
        self.credentials = {'username': 'personal', 'password': '包含 空格 $!\\%"'}
        self.enterContext(patch.object(bootstrap, 'ROOT', self.root))
        if os.name != 'posix' or os.geteuid() != 0:
            self.enterContext(patch.object(bootstrap, 'local_marker',
                                          lambda path: path.is_file() and not path.is_symlink()))
        self.enterContext(patch.object(bootstrap, 'initialize_services', self.initialize))
        self.wait = self.enterContext(patch.object(bootstrap, 'wait_ready'))
        self.enterContext(patch.object(onboarding, 'emby_admin', self.emby.login))

    def initialize(self, root, app, owner, native, *, hide):
        self.assertTrue(hide)
        self.assertNotEqual(owner, native)
        self.assertNotIn(self.credentials['password'], (*owner, *native))
        self.emby.name, self.emby.password = owner
        self.initial = owner
        return 'owner'

    def invoke(self, data=None, *args):
        body = json.dumps(self.credentials if data is None else data, ensure_ascii=False)
        output = StringIO()
        with (patch.object(sys, 'argv', ['quick_owner', *args]),
              patch.object(sys, 'stdin', StringIO(body + '\n')), redirect_stdout(output)):
            quick_owner.main()
        self.assertNotIn(self.credentials['password'], output.getvalue())
        self.assertNotIn('#setup=', output.getvalue())

    def test_first_claim_then_replay_only_authenticates(self):
        self.invoke()
        self.assertEqual((self.emby.name, self.emby.password), tuple(self.credentials.values()))
        self.assertEqual(json.loads(self.record.read_text()), {'user_id': 'owner'})
        self.assertEqual((self.state / 'emby-defaults.applied').read_text(), '1\n')
        self.assertFalse((self.root / '.cinema-web-setup').exists())
        self.invoke()
        self.invoke(None, '--verify')
        self.wait.assert_called_once()
        with self.assertRaises(SystemExit):
            self.invoke({**self.credentials, 'password': 'changed'})
        self.assertEqual(self.emby.writes, 2)
        self.assertEqual(self.emby.password, self.credentials['password'])

    def test_resumes_interrupted_claim_only_with_original_credentials(self):
        self.emby.fail_password = True
        with self.assertRaises(OSError):
            quick_owner.ensure_owner(**self.credentials)
        row = json.loads(self.record.read_text())
        self.assertEqual(row['phase'], 'binding')
        self.assertNotIn(self.credentials['password'], row.values())
        with self.assertRaisesRegex(ValueError, '首次提交'):
            quick_owner.ensure_owner('different', 'different')
        self.emby.fail_password = False
        self.invoke()
        self.assertEqual(json.loads(self.record.read_text()), {'user_id': 'owner'})
        self.assertEqual(self.emby.writes, 3)

    def test_verification_never_claims_pending_owner_or_accepts_another_id(self):
        bootstrap.main()
        ready = self.record.read_bytes()
        with self.assertRaises(SystemExit):
            self.invoke(None, '--verify')
        self.assertEqual(self.record.read_bytes(), ready)
        self.assertEqual(self.emby.writes, 0)
        self.invoke()
        self.record.write_text('{"user_id":"other"}')
        with self.assertRaises(SystemExit):
            self.invoke(None, '--verify')
        self.assertEqual(json.loads(self.record.read_text()), {'user_id': 'other'})

    def test_rejects_previous_wizard_other_domain_and_role_without_writes(self):
        bootstrap.main()
        ready = self.record.read_bytes()
        self.marker.unlink()
        with self.assertRaises(SystemExit):
            self.invoke()
        self.marker.write_text('other.example.org\n')
        self.marker.chmod(0o600)
        with self.assertRaises(SystemExit):
            self.invoke()
        self.marker.write_text('cinema.example.org\n')
        for role in ('playback', 'worker'):
            self.env.write_text(f'CINEMA_ROLE={role}\nMOVIE_DOMAIN=cinema.example.org\n')
            with self.assertRaises(SystemExit):
                self.invoke()
        self.assertEqual(self.record.read_bytes(), ready)
        self.assertEqual(self.emby.writes, 0)

    def test_rejects_existing_connections_and_user_supplied_token(self):
        (self.state / 'config.json').write_text(json.dumps(dict.fromkeys(UPLOADER_CONNECTIONS, 'configured')))
        with self.assertRaises(SystemExit):
            self.invoke()
        self.assertFalse(self.record.exists())
        (self.state / 'config.json').unlink()
        for data in ({**self.credentials, 'token': 'old'}, {'username': 'admin', 'password': ' '}, []):
            with self.assertRaises(SystemExit):
                self.invoke(data)
        self.assertFalse(self.record.exists())
        self.assertEqual(self.emby.writes, 0)

    def test_failure_hides_upstream_errors_and_preserves_native_retry(self):
        secret = 'upstream-sensitive-error'
        with patch.object(bootstrap, 'initialize_services', side_effect=OSError(secret)):
            with self.assertRaises(SystemExit) as failure:
                self.invoke()
        self.assertNotIn(secret, str(failure.exception))
        incomplete = json.loads(self.record.read_text())
        self.assertEqual(incomplete['phase'], 'initializing')
        self.invoke()
        self.assertEqual(self.initial, (incomplete['username'], incomplete['password']))


if __name__ == '__main__':
    unittest.main()
