import http.client
from http.server import ThreadingHTTPServer
import threading
import unittest
from unittest.mock import Mock, patch

from portal.native_auth import NativeHandler


class NativeAuthTests(unittest.TestCase):
    def test_private_gateway_checks_session_for_every_service_and_never_returns_keys_to_ui(self):
        service_names = ('prowlarr', 'sonarr', 'qb', 'openlist')
        sessions = {'signed-in': {}}
        def authenticate(cookie):
            if cookie not in sessions:
                raise PermissionError
            return sessions[cookie]

        server = ThreadingHTTPServer(('127.0.0.1', 0), NativeHandler)
        server.app = Mock()
        server.app.authenticate.side_effect = authenticate
        server.app.origins = {'prowlarr': 'http://prowlarr:9696/search'}
        server.app.client.return_value.key = 'native-api-key'
        server.exchange_locks = {k: threading.Lock() for k in service_names}
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        def get(path, *, cookie='signed-in', extra=None):
            conn = http.client.HTTPConnection(*server.server_address)
            conn.request('GET', path, headers={'Host':'movie.test', 'Cookie':'cinema='+cookie, **(extra or {})})
            with conn.getresponse() as res:
                result = res.status, res.getheader('X-Cinema-Native'), res.read()
            conn.close()
            return result

        with patch('portal.native_auth.socket.gethostbyname_ex', return_value=('gateway', [], ['127.0.0.1'])), \
             patch('portal.native_auth.exchange', return_value='legitimate-ticket') as exchange, \
             patch('portal.native_auth.Client') as client:
            for name in service_names:
                path = '/authorize/' + name
                self.assertEqual(get(path, cookie=''), (302, None, b''))
                self.assertEqual(get(path), (204, 'legitimate-ticket', b''))
                self.assertEqual(get(path), (204, 'legitimate-ticket', b''))
                self.assertEqual(get(path, extra={'Origin':'https://elsewhere.test','X-Forwarded-Method':'POST'}), (403, None, b''))
            self.assertEqual(exchange.call_count, 4)
            client.return_value.json.return_value = {'apiKey':'native-api-key','urlBase':'/search','version':'test'}
            status, ticket, body = get('/initialize/prowlarr')
            self.assertEqual((status, ticket), (200, None))
            self.assertNotIn(b'native-api-key', body)
            self.assertIn(b'/search', body)
            sessions['signed-in']['native_sessions'].clear()
            exchange.side_effect = ValueError('private-upstream-detail')
            status, _, html = get('/authorize/sonarr', extra={'Accept':'text/html'})
            self.assertEqual(status, 503)
            self.assertIn(b'/discover/#settings', html)
            self.assertNotIn(b'private-upstream-detail', html)
            self.assertEqual(get('/initialize/sonarr', extra={'Accept':'text/html'}),
                             (503, None, b'{"error":"service_unavailable"}'))
            self.assertEqual(exchange.call_count, 5)
            sessions.clear()
            for name in service_names:
                self.assertEqual(get('/authorize/'+name), (302, None, b''))
        with patch('portal.native_auth.socket.gethostbyname_ex', return_value=('gateway', [], ['127.0.0.2'])):
            self.assertEqual(get('/authorize/qb'), (403, None, b''))
