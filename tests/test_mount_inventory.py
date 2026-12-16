"""The form's initial /aliyun value is not a verified historical mount."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import configure
from portal.server import App
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'uploader'))
from uploader import configured_mounts


class MountInventoryTests(unittest.TestCase):
    def test_first_custom_mount_excludes_unrelated_local_storage(self):
        for initial, history in [
            ({}, []),
            ({'openlist_token': 'test', 'qb_url': 'test'}, []),
            ({'openlist_url': 'test', 'openlist_token': 'test'}, ['/aliyun']),
            ({'cloud_mount': '/old', 'cloud_mounts': ['/first']}, ['/first', '/old']),
        ]:
            with self.subTest(initial=initial), tempfile.TemporaryDirectory() as base:
                state = Path(base)
                (state/'config.json').write_text(json.dumps(initial))
                app = App(state)
                ol = Mock()
                with patch.object(app, 'openlist', return_value=(ol, 'test')), \
                        patch.object(app, 'prepare_cloud_mount') as verify, \
                        patch('portal.server.activate_cloud_library'):
                    app.cloud_mount({'token': 'test'}, {'mount_path': '/aliyun-drive'})
                    verify.assert_called_once_with(ol, '/aliyun-drive', '')
                    app.cloud_mount({'token': 'test'}, {'mount_path': '/next'})
                expected = history + ['/aliyun-drive', '/next']
                self.assertEqual(app.config()['cloud_mounts'], expected)
                self.assertEqual(configured_mounts(app.config()), ('/next', expected))
                self.assertEqual(json.loads((state/'relay-token/cinema-mounts.json').read_text())['mounts'], expected)

    def test_legacy_uploader_without_inventory_keeps_its_default(self):
        self.assertEqual(configured_mounts({'cloud_mount': '/archive'}), ('/archive', ['/aliyun','/archive']))

    def test_new_all_in_one_defers_indexing_until_setup_across_entry_points(self):
        for entry in ('web', 'cli'):
            with self.subTest(entry=entry), tempfile.TemporaryDirectory() as base:
                root = Path(base)
                (root/'relay').mkdir()
                (root/'relay/config.example.yml').write_text('  token: "__OPENLIST_TOKEN__"\n')
                with patch('os.chown', create=True):
                    configure.prepare(root, 'cinema.example.com')
                inventory = root/'state/relay-token/cinema-mounts.json'
                self.assertEqual(json.loads(inventory.read_text()), {'mounts': []})
                if entry == 'web':
                    app = App(root/'state/uploader')
                    (app.state/'relay-token').mkdir()
                    inventory = app.state/'relay-token/cinema-mounts.json'
                    inventory.write_text('{"mounts":[]}')
                    with patch.object(app, 'openlist', return_value=(Mock(), 'test')), \
                            patch.object(app, 'prepare_cloud_mount'), patch('portal.server.read_api_key', return_value='test'), \
                            patch('portal.server.connect_services'):
                        app.configure({'username': 'test'}, {'qb_password': 'test'})
                else:
                    with patch('builtins.print'), patch('builtins.input', return_value='admin'), \
                            patch('configure.getpass.getpass', side_effect=['test', 'test']), \
                            patch('integration.read_api_key', return_value='test'), patch('integration.connect_services'):
                        configure.connect(root)
                self.assertEqual(json.loads(inventory.read_text()), {'mounts': ['/aliyun']})
