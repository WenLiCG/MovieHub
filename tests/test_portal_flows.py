"""Portal boundaries with isolated upstream responses and the actual HTTP dispatcher."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

from portal.server import App, CinemaServer, Handler
from portal.metadata import Titles
from configure import UPLOADER_CONNECTIONS


class PortalFlowTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app = App(Path(temp.name))
        self.addCleanup(self.app.title_pool.shutdown)
        self.upstream = Mock()
        self.app.client = lambda _: self.upstream
        self.session = {'csrf': 'fixture', 'username': 'fixture', 'results': {}}
        self.app.authenticate = lambda sid: self.session

    def start(self):
        server = CinemaServer(('127.0.0.1', 0), Handler)
        server.app = self.app
        self.server = server
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .02}, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)

    def request(self, route, data=None):
        conn = HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request('GET' if data is None else 'POST', '/discover/api/' + route,
                         None if data is None else json.dumps(data),
                         {'Origin': 'http://127.0.0.1:' + str(self.server.server_port),
                          'Content-Type': 'application/json', 'X-CSRF-Token': self.session['csrf']})
            response = conn.getresponse()
            return response.status, json.load(response)
        finally:
            conn.close()

    def test_preview_does_not_block_pause_or_accept_a_late_result(self):
        self.start()
        blocked, release, entered = threading.Event(), threading.Event(), threading.Event()
        self.session['results']['r'] = (time.time()+120, {'title': 'Show.S01E01.1080p.WEB-DL-ABC',
                                                         '_query': 'Show', '_kind': 'tv'})

        def lookup(method, path):
            if 'lookup?' not in path:
                return {}
            blocked.set()
            release.wait(4)
            return [{'tvdbId': 42, 'title': 'Show'}]

        self.upstream.json.side_effect = lookup
        self.app.task_action = lambda *_: entered.set() or {}
        with ThreadPoolExecutor(max_workers=2) as pool:
            preview = pool.submit(self.request, 'preview-version', {'release_id': 'r'})
            try:
                self.assertTrue(blocked.wait(2))
                pause = pool.submit(self.request, 'task-action', {'id':'torrent:x', 'action':'pause'})
                self.assertTrue(entered.wait(2))
                self.assertEqual(pause.result()[0], 200)
                self.assertFalse(preview.done())
                self.session['results'].clear()
            finally:
                release.set()
            self.assertEqual(preview.result()[0], 400)
            self.assertFalse(self.session.get('version_previews'))

    def test_status_uses_one_snapshot_and_keeps_health_separate(self):
        self.start()
        checks = {k: {'complete': k != 'uploader'} for k in ('cloud','downloader','indexers','television','uploader')}
        self.app.status = Mock(return_value={'checks': checks})
        self.app.config = Mock(return_value={k: 'fixture' for k in UPLOADER_CONNECTIONS})
        self.session['native_sessions'] = {'qb': (1,'private-ticket'), 'sonarr': (2,'')}
        code, result = self.request('status')
        self.assertEqual(code, 200)
        self.app.status.assert_called_once()
        self.assertTrue(all(result['onboarding'].values()))
        self.assertFalse(result['checks']['uploader']['complete'])
        self.assertEqual(result['native_unavailable'], ['sonarr'])
        self.assertNotIn('private-ticket', json.dumps(result))

    def test_setup_reports_known_errors_and_hides_upstream_details(self):
        self.start()
        with patch('portal.onboarding.claim_pending', return_value=True):
            for msg in ('当前影院实例与设置链接不匹配。', '请选择有效的影片资料地区。', '同名账号已存在。', 'private-token'):
                with self.subTest(msg=msg), patch('portal.onboarding.claim_owner', side_effect=ValueError(msg)):
                    status, result = self.request('first-run', {'token':'fixture'})
                    self.assertEqual(status,400)
                    if msg == 'private-token':
                        self.assertNotIn(msg, str(result))
                    else:
                        self.assertEqual(result['error'], msg)

    def test_sonarr_requires_matching_connection_and_both_capabilities(self):
        def fields(**kwargs):
            return [{'name':k,'value':v} for k,v in kwargs.items()]
        native = {'name':'Cinema qB','enable':True,'implementation':'QBittorrent',
                  'fields': fields(host='qbittorrent', port=8080, tvCategory='sonarr-tv')}
        sync = {'name':'Cinema Sonarr','syncLevel':'fullSync','implementation':'Sonarr',
                'fields':fields(baseUrl='http://sonarr:8989/sonarr',prowlarrUrl='http://prowlarr:9696/search')}
        site = {'enableInteractiveSearch':True}
        routes = {'/api/v3/rootfolder':[{'path':'/media/library/tv'}], '/api/v3/downloadclient':[native],
                  '/api/v1/applications':[sync], '/api/v3/indexer':[site]}
        self.upstream.json.side_effect = lambda method,path: routes.get(path, [])
        self.app.qb = Mock(side_effect=OSError())
        check = lambda: self.app.status()['checks']['television']
        self.assertFalse(check()['complete'])
        site.update(enableRss=True,enableAutomaticSearch=True)
        self.assertTrue(check()['complete'])
        native['fields'][-1]['value']='wrong'
        self.assertFalse(check()['complete'])
        native['fields'][-1]['value']='sonarr-tv'
        sync['fields'][0]['value']='http://other'
        self.assertFalse(check()['complete'])

    def test_list_titles_are_nonblocking_deduplicated_and_discard_outdated_work(self):
        blocked, release = threading.Event(), threading.Event()
        def fetch(*args):
            blocked.set()
            release.wait(3)
            return [{'Name':'中文名', 'ProviderIds':{'Tvdb':'42'}}]
        self.upstream.json.side_effect = fetch
        session = {'token':'fixture'}
        rows = [{'tvdbId':42,'title':'Original','alternateTitles':[{'title':'旧名'}]}]
        with ThreadPoolExecutor() as pool:
            try:
                result = pool.submit(self.app.list_titles, session, rows)
                self.assertTrue(blocked.wait(1))
                self.assertEqual(result.result(timeout=1)[42]['title'],'旧名')
                self.app.list_titles(session, rows)
                with self.app.lock:
                    self.app.title_generation += 1
            finally:
                release.set()
        self.app.title_pool.shutdown()
        self.upstream.json.assert_called_once()
        self.assertNotIn(42,self.app.localized)

    def test_episode_list_beyond_cache_is_read_only_and_rejects_removed_series(self):
        rows = [{'id':i, 'tvdbId':i, 'tags':[]} for i in range(1,502)]
        routes = {'/api/v3/series':rows, '/api/v3/series/1':rows[0], '/api/v3/episode?seriesId=1':[],
                  '/api/v3/tag':[{'label':'cinema-unfollowed','id':7}]}
        def call(method, path):
            self.assertEqual(method,'GET')
            return {'records':[], 'totalRecords':0} if 'queue?' in path else routes[path]
        self.upstream.json.side_effect=call
        self.app.require_version = Mock()
        self.session['series'] = {str(i): rows[i-1] for i in range(2,502)}
        self.assertEqual(self.app.episodes(self.session, {'id':'1'})['series_id'],1)
        rows[0]['tags']=[7]
        with self.assertRaisesRegex(ValueError,'已从追剧列表移除'):
            self.app.episodes(self.session, {'id':'1'})
        with self.assertRaisesRegex(ValueError,'已从追剧列表移除'):
            self.app.download_episodes({'series_id':1,'episode_ids':[3]})

    def test_episode_timeout_returns_exact_retry_boundary(self):
        ids=list(range(1,206))
        sent=[]
        def call(method,path,body=None):
            if method=='POST':
                sent.append(body['episodeIds'])
                if len(sent)==2:
                    raise TimeoutError()
                return {}
            if path.endswith('/series/9'):
                return {'tvdbId':42}
            if '/queue?' in path:
                return {'records':[], 'totalRecords':0}
            return [{'id':n,'seasonNumber':1,'episodeNumber':n} for n in ids]
        self.upstream.json.side_effect=call
        self.app.require_version=Mock()
        result=self.app.download_episodes({'series_id':9,'episode_ids':ids})
        self.assertEqual(result['confirmed'],ids[:100])
        self.assertEqual(result['unknown'],ids[100:200])
        self.assertEqual(result['unsent'],ids[200:])
        self.app.download_episodes({'series_id':9,'episode_ids':result['unsent']})
        self.assertEqual(sent,[ids[:100],ids[100:200],ids[200:]])

    def test_bare_site_attributes(self):
        parser=Titles()
        parser.feed('<div class><table class="torrentname"><a href onmouseover></a>'
                    '<a href="details.php?id=8"></a><span class="torrent-smalldescr">简介</span></table></div>')
        self.assertEqual(parser.items['8']['subtitle'],'简介')
