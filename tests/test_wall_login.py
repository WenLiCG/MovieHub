import unittest
from unittest.mock import Mock

from integration import APIError
from portal.server import App


class WallLoginTests(unittest.TestCase):
    def test_only_embys_returned_identity_grants_portal_access(self):
        app = App()
        client = Mock()
        app.client = lambda name: client
        app.initialize_library = Mock()
        body = {"Username": "viewer", "Pw": "example"}
        viewer = {"Name": "viewer", "Id": "1", "Policy": {"IsAdministrator": False}}
        admin = {"Name": "owner", "Id": "2", "Policy": {"IsAdministrator": True}}
        client.json.return_value = {"AccessToken": "owned-session", "User": admin}
        result, sid = app.web_login(body, {}, {"x-emby-device-id": ["browser"]}, "test", "")
        self.assertEqual(result, client.json.return_value)
        self.assertEqual(app.sessions[sid]["user"], "2")
        self.assertEqual(app.sessions[sid]["username"], "owner")
        client.json.assert_called_once_with("POST", "/Users/AuthenticateByName?X-Emby-Device-Id=browser", body)
        client.json.side_effect = APIError(401, "invalid credentials")
        with self.assertRaises(APIError):
            app.web_login(body, {}, {}, "test", sid)
        self.assertIn(sid, app.sessions)
        client.json.side_effect = None
        client.json.return_value = {"AccessToken": "viewer-session", "User": viewer}
        _, replacement = app.web_login(body, {}, {}, "test", sid)
        self.assertIsNone(replacement)
        self.assertNotIn(sid, app.sessions)
        app.initialize_library.assert_called_once()
