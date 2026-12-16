import contextlib
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch

from configure import UPLOADER_CONNECTIONS
from portal import onboarding
from scripts import bootstrap_owner


class ClaimEmby:
    def __init__(self):
        self.name, self.password = 'setup-private', 'private-password'
        self.other_admin = False
        self.fail_password = False
        self.writes = 0
        self.config = {'MetadataCountryCode': 'CN', 'PreferredMetadataLanguage': 'zh-CN', 'EnableRemoteAccess': False}
        self.country_writes = []

    @contextlib.contextmanager
    def login(self, app, name, password):
        if (name, password) != (self.name, self.password):
            raise onboarding.APIError(401, 'not authorized')
        yield self, {'Id': 'owner', 'Name': self.name}

    def json(self, method, path, body=None):
        if method == 'GET':
            if path == '/Localization/Countries':
                return [{'TwoLetterISORegionName': code} for code in ('CN', 'JP', 'US', '029')]
            if path == '/System/Configuration':
                return self.config.copy()
            me = {'Id': 'owner', 'Name': self.name, 'Policy': {'IsAdministrator': True}}
            return ([me, {'Id':'someone','Name':'viewer','Policy':{'IsAdministrator':self.other_admin}}]
                    if path == '/Users' else me)
        self.writes += 1
        if path == '/Users/owner':
            self.name = body['Name']
        elif path == '/Users/owner/Password':
            if self.fail_password:
                raise OSError('connection interrupted')
            self.password = body['NewPw']
        else:
            raise AssertionError('unexpected user mutation')

    def request(self, method, path, body):
        if (method, path) != ('POST', '/System/Configuration'):
            raise AssertionError('unexpected system mutation')
        self.country_writes.append(body)
        self.config = body.copy()


class OnboardingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = MagicMock()
        self.app.state = Path(temp.name)
        self.app.lock = threading.Lock()
        self.app.worker = False
        self.app.sessions = {'a': {'user': 'owner'}, 'b': {'user': 'guest'}}
        self.app.config.return_value = {}
        self.app.status.return_value = {'checks': {k: {'complete': True} for k in
            ['cloud', 'downloader', 'indexers', 'television']}}

    def fresh_claim(self):
        emby = ClaimEmby()
        token = 'a' * 43
        onboarding.private_write(self.app.state/'onboarding-account.json', json.dumps({
            'version':1, 'phase':'ready', 'username':emby.name, 'password':emby.password,
            'user_id':'owner', 'token':token}))
        return emby, {'token':token, 'username':'personal', 'password':'my-private-pass'}

    def test_new_claim_accepts_one_owner_across_concurrent_requests(self):
        emby, payload = self.fresh_claim()
        self.assertTrue(onboarding.claim_pending(self.app))
        def submit():
            try:
                onboarding.claim_owner(self.app,payload)
            except PermissionError:
                return False
            return True
        with patch.object(onboarding,'emby_admin',emby.login), ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted([f.result() for f in [pool.submit(submit),pool.submit(submit)]]),[False,True])
        self.assertEqual(emby.writes,2)
        self.assertFalse(onboarding.claim_pending(self.app))
        self.assertEqual(onboarding.owner_record(self.app),{'user_id':'owner'})
        self.assertEqual((emby.name,emby.password),('personal','my-private-pass'))

    def test_incomplete_claim_binds_retry_to_exact_name_and_password(self):
        emby, payload = self.fresh_claim()
        with patch.object(onboarding,'emby_admin',emby.login):
            emby.fail_password=True
            with self.assertRaises(OSError):
                onboarding.claim_owner(self.app,payload)
            self.assertEqual(emby.name,'personal')
            self.assertNotIn(payload['password'],(self.app.state/'onboarding-account.json').read_text())
            with self.assertRaisesRegex(ValueError,'首次提交'):
                onboarding.claim_owner(self.app,{**payload,'username':'other'})
            emby.fail_password=False
            onboarding.claim_owner(self.app,payload)
        self.assertEqual(onboarding.owner_record(self.app),{'user_id':'owner'})

    def test_country_write_must_be_confirmed_and_bound_retry_preserves_other_settings(self):
        emby, payload = self.fresh_claim()
        expected = {**emby.config, 'MetadataCountryCode': 'JP'}
        with patch.object(onboarding, 'emby_admin', emby.login):
            with patch.object(emby, 'request') as failed:
                with self.assertRaisesRegex(ValueError, '尚未确认'):
                    onboarding.claim_owner(self.app, {**payload, 'metadata_country': 'JP'})
                failed.assert_called_once_with('POST', '/System/Configuration', expected)
            self.assertTrue(onboarding.claim_pending(self.app))
            self.assertEqual(onboarding.owner_record(self.app)['metadata_country'], 'JP')
            with self.assertRaisesRegex(ValueError, '首次提交'):
                onboarding.claim_owner(self.app, {**payload, 'metadata_country': 'US'})
            onboarding.claim_owner(self.app, payload)
        self.assertEqual(emby.country_writes, [expected])
        self.assertEqual(emby.config, expected)
        self.assertFalse(onboarding.claim_pending(self.app))

    def test_legacy_binding_can_resume_with_default_country(self):
        emby, payload = self.fresh_claim()
        emby.config['MetadataCountryCode'] = 'US'
        with patch.object(onboarding, 'emby_admin', emby.login):
            emby.fail_password = True
            with self.assertRaises(OSError):
                onboarding.claim_owner(self.app, payload)
            record = onboarding.owner_record(self.app)
            del record['metadata_country']  # Records written before the country selector.
            onboarding.private_write(self.app.state/'onboarding-account.json', json.dumps(record))
            emby.fail_password = False
            onboarding.claim_owner(self.app, payload)
        self.assertEqual(emby.config['MetadataCountryCode'], 'CN')
        self.assertFalse(onboarding.claim_pending(self.app))

    def test_numeric_region_keeps_its_leading_zero(self):
        emby, payload = self.fresh_claim()
        with patch.object(onboarding, 'emby_admin', emby.login):
            onboarding.claim_owner(self.app, {**payload, 'metadata_country': '029'})
        self.assertEqual(emby.config['MetadataCountryCode'], '029')

    def test_invalid_and_unsupported_countries_leave_owner_and_config_untouched(self):
        emby, payload = self.fresh_claim()
        with patch.object(onboarding, 'emby_admin', emby.login):
            for country in ('ZZ', 'FR', ['JP'], None):
                with self.subTest(country=country), self.assertRaisesRegex(ValueError, '国家或地区'):
                    onboarding.claim_owner(self.app, {**payload, 'metadata_country': country})
        self.assertEqual((emby.writes, emby.country_writes), (0, []))
        self.assertEqual(onboarding.owner_record(self.app)['phase'], 'ready')

    def test_no_claim_for_legacy_completed_or_already_owned_site(self):
        emby, payload = self.fresh_claim()
        with patch.object(onboarding,'emby_admin',emby.login):
            with self.assertRaises(PermissionError):
                onboarding.claim_owner(self.app,{**payload,'token':'b'*43})
            with self.assertRaises(ValueError):
                onboarding.claim_owner(self.app,{**payload,'password':'    '})
            emby.other_admin=True
            with self.assertRaisesRegex(ValueError,'其他管理员'):
                onboarding.claim_owner(self.app,payload)
            self.app.config.return_value = dict.fromkeys(UPLOADER_CONNECTIONS,'already-configured')
            self.assertFalse(onboarding.claim_pending(self.app))
            with self.assertRaises(PermissionError):
                onboarding.claim_owner(self.app,payload)
            self.app.config.return_value={}
            onboarding.mark_account(self.app,'owner')
            with self.assertRaises(PermissionError):
                onboarding.claim_owner(self.app,payload)
        self.assertEqual(emby.writes,0)
        self.assertEqual(emby.country_writes, [])

    def test_completed_legacy_install_needs_no_writes_or_extra_first_step(self):
        self.app.config.return_value = dict.fromkeys(UPLOADER_CONNECTIONS, 'configured')
        self.assertEqual(onboarding.state(self.app), {'account': True, 'cloud': True, 'indexer': True})
        self.assertEqual(list(self.app.state.iterdir()), [])
        self.app.config.return_value = {'qb_username': 'owner'}
        self.assertFalse(onboarding.state(self.app)['account'])

    def test_legacy_interrupted_bootstrap_uses_saved_credentials_without_issuing_a_link(self):
        marker = self.app.state / '.cinema-owner-pending'
        marker.write_text(json.dumps(['existing-owner','existing-password']))
        with patch.object(bootstrap_owner,'local_marker',return_value=True), \
                patch.object(bootstrap_owner,'initialize_services',return_value='original-id') as initialize, \
                patch.object(bootstrap_owner,'check_public') as preflight:
            bootstrap_owner.resume_legacy(self.app.state,self.app)
            credentials = ('existing-owner','existing-password')
            initialize.assert_called_once_with(self.app.state,self.app,credentials,credentials)
            self.assertEqual(onboarding.owner_record(self.app),{'user_id':'original-id'})
            self.assertFalse(onboarding.claim_pending(self.app))
            # An interruption after native initialization but before the gateway started must only recheck.
            bootstrap_owner.resume_legacy(self.app.state,self.app)
            self.assertEqual(initialize.call_count,1)
            preflight.assert_called_once_with(self.app.state,*credentials)

    def test_cloud_retries_a_created_mount_and_never_submits_the_rotating_token_twice(self):
        self.app.openlist.return_value = (MagicMock(), 'private')
        self.app.mount_inventory.return_value = {'/aliyun': {'path': '/aliyun', 'eligible': True}}
        session = {'username': 'owner'}
        with self.assertRaisesRegex(ValueError, '账号'):
            onboarding.cloud(self.app, session, {'refresh_token': 'new-grant'})
        onboarding.mark_account(self.app, 'owner')
        self.assertTrue(onboarding.cloud(self.app, session, {'refresh_token': 'new-grant'})['complete'])
        self.assertEqual(self.app.cloud_mount.call_args.args[1]['refresh_token'], '')
        self.app.configure.assert_called_once_with(session, {'expected_mount': '/aliyun'})

    def test_existing_viewer_name_collision_is_checked_before_any_native_change(self):
        client = MagicMock()
        client.json.return_value = [{'Id': 'owner', 'Name': 'old'}, {'Id': 'guest', 'Name': 'Viewer'}]
        @contextlib.contextmanager
        def proof(*_):
            yield client, {'Id': 'owner'}
        with patch.object(onboarding, 'emby_admin', proof), patch.object(onboarding, 'save_connections') as save:
            with self.assertRaisesRegex(ValueError, '同名'):
                onboarding.account(self.app, {'username': 'old', 'user': 'owner'},
                                   {'username': 'viewer', 'password': 'new-pass', 'current_password': 'old-pass'})
            save.assert_not_called()
        self.assertEqual(list(self.app.state.iterdir()), [])

    def test_failed_new_mount_can_be_repaired_without_overwriting_someone_elses_token(self):
        onboarding.mark_account(self.app, 'owner')
        ol = MagicMock()
        self.app.openlist.return_value = (ol, 'service')
        self.app.mount_inventory.return_value = {}
        self.app.cloud_mount.side_effect = ValueError('authorization failed')
        with self.assertRaises(ValueError):
            onboarding.cloud(self.app, {}, {'refresh_token':'bad-grant'})
        attempted = self.app.state/'onboarding-cloud-attempt.json'
        self.assertNotIn('bad-grant', attempted.read_text())
        self.app.mount_inventory.return_value = {'/aliyun': {'path':'/aliyun','eligible':True}}
        failed = {'id':3,'driver':'AliyundriveOpen','mount_path':'/aliyun','status':'failed','disabled':False}
        self.app.mount_pages.return_value = [failed]
        with self.subTest(unchanged=False):
            self.app.ol.return_value = {**failed,'addition':json.dumps({'refresh_token':'manually-changed'})}
            with self.assertRaises(ValueError):
                onboarding.cloud(self.app, {}, {'refresh_token':'corrected-grant'})
            self.assertFalse(any(c.args[1] == 'POST' for c in self.app.ol.call_args_list))
        with self.subTest(unchanged=True):
            self.app.ol.return_value = {**failed,'addition':json.dumps({'refresh_token':'bad-grant','root_folder_id':'root'})}
            self.app.cloud_mount.side_effect = None
            onboarding.cloud(self.app, {}, {'refresh_token':'corrected-grant'})
            update = self.app.ol.call_args.args
            self.assertEqual(update[1:3], ('POST','/api/admin/storage/update'))
            self.assertEqual(json.loads(update[3]['addition']), {'refresh_token':'corrected-grant','root_folder_id':'root'})
            self.assertFalse(attempted.exists())

    def test_owner_rotation_updates_only_current_emby_id_and_revokes_only_its_sessions(self):
        client = MagicMock()
        client.json.side_effect = lambda method, path, *args: ([{'Id': 'guest', 'Name': 'viewer'}]
                                  if path == '/Users' else {'Id': 'owner', 'Name': 'old'})
        @contextlib.contextmanager
        def proof(*_):
            yield client, {'Id': 'owner'}
        with patch.object(onboarding, 'emby_admin', proof), patch.object(onboarding, 'save_connections') as save:
            r = onboarding.account(self.app, {'username': 'old', 'user': 'owner'},
                                   {'username': 'new', 'password': 'new-pass', 'current_password': 'old-pass'})
        self.assertTrue(r['reauthenticate'])
        save.assert_called_once_with(self.app, 'old', 'old-pass')
        self.assertEqual(set(self.app.sessions), {'b'})
        self.assertEqual([(c.args[0], c.args[1]) for c in client.json.call_args_list if c.args[0]=='POST'],
                         [('POST','/Users/owner'),('POST','/Users/owner/Password')])
        self.assertTrue((self.app.state/'onboarding-account.json').exists())

    def test_failed_native_proof_does_not_persist_any_credentials_or_mutate_emby(self):
        client = MagicMock()
        @contextlib.contextmanager
        def proof(*_):
            yield client, {'Id': 'owner'}
        self.app.openlist.side_effect = ValueError('OpenList login refused')
        with patch.object(onboarding, 'emby_admin', proof), patch.object(onboarding, 'check_qb'):
            with self.assertRaisesRegex(ValueError,'OpenList'):
                onboarding.account(self.app, {'username':'owner','user':'owner'}, {'username':'owner','password':'new-pass','current_password':'old-pass'})
        self.assertEqual(list(self.app.state.iterdir()), [])
        client.json.assert_not_called()

    def test_indexer_does_not_enqueue_sync_for_an_empty_install(self):
        self.app.status.return_value['checks']['indexers']={'complete':False, 'message':'尚未添加站点'}
        self.assertFalse(onboarding.indexers(self.app)['complete'])
        self.app.client.assert_not_called()

