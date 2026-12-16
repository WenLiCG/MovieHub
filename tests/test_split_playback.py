import json
import unittest
from unittest.mock import Mock

from scripts.playback_setup import INDEX, configure_index, scan


class PlaybackIndexTests(unittest.TestCase):
    def test_only_finished_folders_are_indexed_and_conflicting_settings_survive_retries(self):
        stores = []
        checked = []

        def request(method, path, body=None):
            if path == "/api/fs/get":
                checked.append(body["path"])
                data = {"is_dir": True}
            elif path.startswith("/api/admin/storage/list"):
                data = {"total": len(stores), "content": stores[:]}
            elif path == "/api/fs/list":
                data = {"total": 1, "content": [{"name": "films"}]}
            elif path == "/api/admin/storage/create":
                stores.append(body)
                data = {"id": 1}
            else:
                self.fail(path)
            return {"code": 200, "data": data}

        ol = Mock()
        ol.json.side_effect = request
        configure_index(ol, "/films", create=True)
        configure_index(ol, "/films", create=True)
        self.assertEqual(len(stores), 1)
        index = stores[0]
        self.assertEqual(index["mount_path"], INDEX)
        options = json.loads(index["addition"])
        self.assertEqual(set(checked), {"/films/Movies", "/films/TV"})
        self.assertEqual(options["paths"], "/films/Movies\n/films/TV")
        self.assertEqual(options["SaveLocalMode"], "update")
        self.assertTrue(options["withSign"])
        self.assertNotIn("strm", options["downloadFileTypes"])
        with self.assertRaises(ValueError):
            configure_index(ol, "/another", create=True)
        self.assertEqual(len(stores), 1)
        self.assertEqual(index["addition"], json.dumps(options))

    def test_timer_skips_a_running_scan_and_refreshes_only_the_playback_index(self):
        ol = Mock()
        for done, calls in ((False, 1), (True, 2)):
            with self.subTest(done=done):
                ol.reset_mock()
                ol.json.return_value = {"code": 200, "data": {"is_done": done}}
                scan(ol)
                self.assertEqual(ol.json.call_count, calls)
                if done:
                    ol.json.assert_called_with("POST", "/api/admin/scan/start", {"path": INDEX, "limit": 2})
        ol.json.return_value = {"code": 200, "data": {}}
        with self.assertRaises(ValueError):
            scan(ol)
