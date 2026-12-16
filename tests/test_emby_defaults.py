"""Run: python -m unittest discover -s tests -p test_emby_defaults.py"""
import copy
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from integration import activate_cloud_library, emby_defaults
from portal.server import App


class Emby:
    def __init__(self):
        self.calls = []
        self.libraries = []
        self.config = {'MetadataCountryCode': 'US', 'EnableRemoteAccess': False, 'SortRemoveWords': ['the']}
        self.options = dict(PreferredMetadataLanguage='en', MetadataCountryCode='US',
                            EnableRealtimeMonitor=False, SaveLocalMetadata=True, MetadataSavers=['Nfo'],
                            SaveLocalThumbnailSets=True, DownloadImagesInAdvance=False,
                            EnableChapterImageExtraction=True, ExtractChapterImagesDuringLibraryScan=True,
                            EnableMarkerDetection=True, EnableMarkerDetectionDuringLibraryScan=True,
                            SubtitleDownloadLanguages=[], SubtitleDownloadMaxAgeDays=180,
                            RequirePerfectSubtitleMatch=True, SaveSubtitlesWithMedia=True,
                            SkipSubtitlesIfEmbeddedSubtitlesPresent=False, SkipSubtitlesIfAudioTrackMatches=False,
                            SubtitleFetcherOrder=[], DisabledSubtitleFetchers=[],
                            TypeOptions=[], CustomOption='keep')
        self.types = [{'Type': 'Movie', 'MetadataFetchers': [{'Name': 'TheTVDB', 'DefaultEnabled': True},
                      {'Name': 'TheMovieDb', 'DefaultEnabled': False}],
                      'ImageFetchers': [{'Name': 'Image Capture', 'DefaultEnabled': True},
                      {'Name': 'TheMovieDb', 'DefaultEnabled': True}],
                      'DefaultImageOptions': [{'Type': 'Primary', 'Limit': 1, 'MinWidth': 0}]}]

    def json(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path == '/Library/VirtualFolders/Query':
            return {'Items': copy.deepcopy(self.libraries)}
        if path == '/System/Configuration':
            return copy.deepcopy(self.config)
        return {'DefaultLibraryOptions': copy.deepcopy(self.options), 'TypeOptions': copy.deepcopy(self.types),
                'SubtitleFetchers': [{'Name': 'Open Subtitles', 'DefaultEnabled': True}]}

    def request(self, method, path, body=None):
        self.calls.append((method, path, copy.deepcopy(body)))
        if path == '/System/Configuration':
            self.config = copy.deepcopy(body)
        elif path == '/Library/VirtualFolders':
            self.libraries.append({'Name': body['Name'], 'CollectionType': body['CollectionType'],
                                   'Locations': body['Paths'], 'LibraryOptions': copy.deepcopy(body['LibraryOptions']),
                                   'ItemId': str(len(self.libraries)+1)})
        elif path == '/Library/VirtualFolders/LibraryOptions':
            next(lib for lib in self.libraries if lib['ItemId'] == body['Id'])['LibraryOptions'] = copy.deepcopy(body['LibraryOptions'])
        elif path == '/Library/VirtualFolders/Paths':
            next(lib for lib in self.libraries if lib['ItemId'] == body['Id'])['Locations'].append(body['Path'])


class Emby4102(Emby):
    def __init__(self):
        super().__init__()
        self.schemas = {
            kind: json.loads((Path(__file__).parent / 'fixtures' /
                              f'emby-4.10.2-default-options-{kind}.json').read_text())['response']
            for kind in ('movies', 'tvshows')
        }

    def json(self, method, path, body=None):
        if urlsplit(path).path == '/Libraries/AvailableOptions':
            self.calls.append((method, path, body))
            kind = parse_qs(urlsplit(path).query)['LibraryContentType'][0]
            return copy.deepcopy(self.schemas[kind])
        return super().json(method, path, body)


class DefaultsTests(unittest.TestCase):
    def test_activate_cloud_keeps_ids_and_resumes_partial_addition(self):
        api = Emby4102()
        emby_defaults(api)
        before = copy.deepcopy(api.libraries)
        api.libraries[0]['Locations'].append('/library/新盘/Movies')
        with tempfile.TemporaryDirectory() as temp:
            for _ in range(2):
                activate_cloud_library(api, '/新盘', Path(temp))
            self.assertTrue((Path(temp) / '新盘/TV').is_dir())
        self.assertEqual(sum(p == '/Library/VirtualFolders/Paths' for _, p, _ in api.calls), 1)
        emby_defaults(api, ['/aliyun', '/新盘'])
        for old, current, folder in zip(before, api.libraries, ['Movies', 'TV']):
            self.assertEqual(old['ItemId'], current['ItemId'])
            self.assertEqual(old['LibraryOptions'], current['LibraryOptions'])
            self.assertEqual(current['Locations'], old['Locations'] + ['/library/新盘/' + folder])

    def test_activate_conflicting_second_library_makes_no_change(self):
        api = Emby()
        emby_defaults(api)
        api.libraries.append(dict(CollectionType='tvshows', Locations=['/library/other/TV'], ItemId='3'))
        with tempfile.TemporaryDirectory() as temp, self.assertRaisesRegex(ValueError, '其他 Emby'):
            activate_cloud_library(api, '/other', Path(temp))
        self.assertFalse(any(p == '/Library/VirtualFolders/Paths' for _, p, _ in api.calls))

    def test_4102_creates_libraries_without_optional_metadata_fields(self):
        api = Emby4102()
        expected_config = {**api.config, 'PreferredMetadataLanguage': 'zh-CN', 'MetadataCountryCode': 'CN'}
        emby_defaults(api)
        self.assertEqual(api.config, expected_config)
        self.assertEqual([path for method, path, _ in api.calls if method == 'POST'][:3],
                         ['/System/Configuration', '/Library/VirtualFolders', '/Library/VirtualFolders'])
        self.assertEqual([lib['Name'] for lib in api.libraries], ['电影', '电视剧'])
        self.assertEqual([lib['CollectionType'] for lib in api.libraries], ['movies', 'tvshows'])
        submissions = [body['LibraryOptions'] for method, path, body in api.calls
                       if method == 'POST' and path == '/Library/VirtualFolders']
        self.assertEqual(len(submissions), 2)
        recommended = {
            'EnableRealtimeMonitor': True,
            'SaveLocalMetadata': False,
            'MetadataSavers': [],
            'SaveLocalThumbnailSets': False,
            'DownloadImagesInAdvance': True,
            'EnableChapterImageExtraction': False,
            'ExtractChapterImagesDuringLibraryScan': False,
            'EnableMarkerDetection': False,
            'EnableMarkerDetectionDuringLibraryScan': False,
        }
        for kind, options in zip(('movies', 'tvshows'), submissions):
            with self.subTest(kind=kind):
                self.assertNotIn('PreferredMetadataLanguage', options)
                self.assertNotIn('MetadataCountryCode', options)
                self.assertEqual({key: options[key] for key in recommended}, recommended)
                self.assertEqual(options.keys(), api.schemas[kind]['DefaultLibraryOptions'].keys())
                for item in options['TypeOptions']:
                    self.assertEqual(item['MetadataFetchers'][0], 'TheMovieDb')
                    self.assertEqual(item['ImageFetchers'][0], 'TheMovieDb')
        self.assertEqual(sum(path.startswith('/Items/') for _, path, _ in api.calls), 2)

    def test_empty_server_keeps_explicit_locale_preferences(self):
        for language, country, expected in (
            ('ja', 'US', ('ja', 'US')), ('ja', '', ('ja', 'CN')), ('', 'FR', ('zh-CN', 'FR')),
        ):
            with self.subTest(language=language, country=country):
                api = Emby4102()
                api.config.update(PreferredMetadataLanguage=language, MetadataCountryCode=country)
                emby_defaults(api)
                self.assertEqual((api.config['PreferredMetadataLanguage'], api.config['MetadataCountryCode']), expected)
                writes = [p for m, p, _ in api.calls if m == 'POST' and p == '/System/Configuration']
                self.assertEqual(len(writes), int((language, country) != expected))

    def test_existing_library_keeps_explicit_locale_and_other_libraries_inherit(self):
        for explicit in ({'PreferredMetadataLanguage': 'en'}, {'MetadataCountryCode': 'US'},
                         {'PreferredMetadataLanguage': 'ja', 'MetadataCountryCode': 'JP'}):
            with self.subTest(explicit=explicit):
                api = Emby()
                api.libraries = [{'Name': '电影', 'CollectionType': 'movies', 'ItemId': '1',
                                  'Locations': ['/library/aliyun/Movies'], 'LibraryOptions': explicit}]
                emby_defaults(api)
                self.assertFalse(any(path == '/System/Configuration' for _, path, _ in api.calls))
                for key in ('PreferredMetadataLanguage', 'MetadataCountryCode'):
                    self.assertEqual(api.libraries[0]['LibraryOptions'].get(key), explicit.get(key))
                    self.assertNotIn(key, api.libraries[1]['LibraryOptions'])

    def test_unsaved_server_locale_stops_before_creating_libraries_and_can_retry(self):
        api = Emby4102()
        with patch.object(api, 'request') as ignore_writes:
            with self.assertRaisesRegex(ValueError, '尚未确认影片资料语言和地区'):
                emby_defaults(api)
            self.assertEqual([c.args[1] for c in ignore_writes.call_args_list], ['/System/Configuration'])
        emby_defaults(api)
        emby_defaults(api)
        self.assertEqual(len(api.libraries), 2)
        self.assertEqual(sum(m == 'POST' and p == '/System/Configuration' for m, p, _ in api.calls), 1)

    def test_4102_missing_required_fields_fail_before_any_post(self):
        for kind in ('movies', 'tvshows'):
            for key in (
                'EnableRealtimeMonitor', 'SaveLocalMetadata', 'MetadataSavers',
                'SaveLocalThumbnailSets', 'DownloadImagesInAdvance',
                'EnableChapterImageExtraction', 'ExtractChapterImagesDuringLibraryScan',
                'EnableMarkerDetection', 'EnableMarkerDetectionDuringLibraryScan',
            ):
                with self.subTest(kind=kind, key=key):
                    api = Emby4102()
                    del api.schemas[kind]['DefaultLibraryOptions'][key]
                    with self.assertRaisesRegex(ValueError, 'Emby 媒体库字段与核查版本不符，停止应用推荐设置。'):
                        emby_defaults(api)
                    self.assertFalse(any(method == 'POST' for method, _, _ in api.calls))

    def test_4102_server_must_confirm_required_preferences(self):
        api = Emby4102()
        original = api.json

        def altered_readback(method, path, body=None):
            result = original(method, path, body)
            if path == '/Library/VirtualFolders/Query':
                for library in result['Items']:
                    library['LibraryOptions']['DownloadImagesInAdvance'] = False
            return result

        api.json = altered_readback
        with self.assertRaisesRegex(ValueError, 'Emby 尚未确认推荐设置，请重新应用。'):
            emby_defaults(api)
        self.assertEqual(sum(path == '/Library/VirtualFolders' for _, path, _ in api.calls), 2)
        self.assertFalse(any(path.startswith('/Items/') for _, path, _ in api.calls))

    def test_first_login_initializes_once_across_restart_and_manual_restore_still_works(self):
        with tempfile.TemporaryDirectory() as temp, patch('portal.server.emby_defaults') as apply:
            native = Mock()
            native.json.return_value = {'AccessToken': 'private-token', 'User': {'Id': '1', 'Policy': {'IsAdministrator': True}}}
            app = App(Path(temp)); app.client = lambda _: native
            app.login({'username': 'admin', 'password': 'private-password'})
            app.login({'username': 'admin', 'password': 'private-password'})
            restarted = App(Path(temp)); restarted.client = lambda _: native
            restarted.login({'username': 'admin', 'password': 'private-password'})
            apply.assert_called_once_with(native)
            self.assertEqual((Path(temp) / 'emby-defaults.applied').read_text(), '1\n')
            restarted.metadata_defaults({'token': 'private-token'})
            self.assertEqual(apply.call_count, 2)

    def test_initialization_failure_keeps_login_available_and_retries(self):
        with tempfile.TemporaryDirectory() as temp, patch('portal.server.emby_defaults', side_effect=[ValueError('unavailable'), None]) as apply:
            app = App(Path(temp)); native = Mock(); app.client = lambda _: native
            native.json.return_value = {'AccessToken': 'token', 'User': {'Id': '1', 'Policy': {'IsAdministrator': True}}}
            sid, _ = app.login({'username': 'admin', 'password': 'password'})
            self.assertIn(sid, app.sessions)
            self.assertFalse((Path(temp) / 'emby-defaults.applied').exists())
            app.login({'username': 'admin', 'password': 'password'})
            self.assertTrue((Path(temp) / 'emby-defaults.applied').is_file())
            self.assertEqual(apply.call_count, 2)

    def test_pending_library_readback_keeps_first_login_available(self):
        api = Emby4102()
        api.config.update(PreferredMetadataLanguage='zh-CN', MetadataCountryCode='CN')
        auth = Mock()
        auth.json.return_value = {'AccessToken': 'token', 'User': {'Id': '1', 'Policy': {'IsAdministrator': True}}}
        with tempfile.TemporaryDirectory() as temp:
            app = App(Path(temp))
            app.client = Mock(side_effect=[auth, api, api])
            api.opener = Mock()
            # Emby has accepted both creates but has not listed the folders yet.
            with patch.object(api, 'request'):
                sid, session = app.login({'username': 'admin', 'password': 'password'})
            self.assertIn(sid, app.sessions)
            self.assertFalse((app.state / 'emby-defaults.applied').exists())
            app.metadata_defaults(session)
            self.assertTrue((app.state / 'emby-defaults.applied').is_file())

    def test_non_administrator_cannot_initialize_defaults(self):
        with tempfile.TemporaryDirectory() as temp, patch('portal.server.emby_defaults') as apply:
            app = App(Path(temp)); native = Mock(); app.client = lambda _: native
            native.json.return_value = {'AccessToken': 'token', 'User': {'Id': '1', 'Policy': {'IsAdministrator': False}}}
            with self.assertRaises(ValueError): app.login({'username': 'viewer', 'password': 'password'})
            apply.assert_not_called()
            self.assertFalse((Path(temp) / 'emby-defaults.applied').exists())

    def test_creates_native_libraries_and_only_fills_missing_metadata(self):
        api = Emby()
        emby_defaults(api)
        self.assertEqual([lib['Name'] for lib in api.libraries], ['电影', '电视剧'])
        self.assertEqual([lib['Locations'] for lib in api.libraries], [['/library/aliyun/Movies'], ['/library/aliyun/TV']])
        for lib in api.libraries:
            options = lib['LibraryOptions']
            self.assertNotIn('PreferredMetadataLanguage', options)
            self.assertNotIn('MetadataCountryCode', options)
            self.assertEqual(options['TypeOptions'][0]['MetadataFetchers'], ['TheMovieDb', 'TheTVDB'])
            self.assertEqual(options['TypeOptions'][0]['ImageFetchers'], ['TheMovieDb'])
            self.assertFalse(options['SaveLocalMetadata'])
            self.assertFalse(options['EnableMarkerDetection'])
            self.assertFalse(options['EnableChapterImageExtraction'])
            self.assertEqual(options['SubtitleDownloadLanguages'], ['zh-CN', 'zh-TW'])
            self.assertEqual(options['SubtitleFetcherOrder'], ['Open Subtitles'])
            self.assertEqual(options['SubtitleDownloadMaxAgeDays'], 0)
            self.assertFalse(options['RequirePerfectSubtitleMatch'])
            self.assertFalse(options['SaveSubtitlesWithMedia'])
        refreshes = [path for method, path, body in api.calls if path.startswith('/Items/')]
        self.assertEqual(len(refreshes), 2)
        self.assertTrue(all('ReplaceAllMetadata=false&ReplaceAllImages=false' in path for path in refreshes))
        # Native item titles, provider IDs, watch history and posters are never written.
        self.assertTrue(all(path == '/System/Configuration' or path.startswith(('/Library/', '/Libraries/', '/Items/'))
                            for _, path, _ in api.calls))

    def test_reapplying_preserves_names_paths_and_unrelated_options(self):
        api = Emby()
        emby_defaults(api)
        api.libraries[0]['Name'] = '我的电影'
        api.libraries[0]['LibraryOptions']['CustomOption'] = 'manual'
        before = copy.deepcopy(api.libraries)
        emby_defaults(api)
        self.assertEqual(api.libraries, before)
        self.assertEqual(sum(path == '/Library/VirtualFolders' for _, path, _ in api.calls), 2)

    def test_existing_manual_subtitle_preferences_are_preserved(self):
        api = Emby()
        api.options.update(SubtitleDownloadLanguages=['zh'], RequirePerfectSubtitleMatch=True,
                           SubtitleDownloadMaxAgeDays=30, SaveSubtitlesWithMedia=True,
                           SubtitleFetcherOrder=['Manual'], DisabledSubtitleFetchers=['Open Subtitles'])
        emby_defaults(api)
        for library in api.libraries:
            for key, value in api.options.items():
                if 'Subtitle' in key:
                    self.assertEqual(library['LibraryOptions'][key], value)

    def test_server_must_confirm_subtitle_preferences(self):
        api = Emby()
        original = api.request
        def ignoring_language(method, path, body=None):
            original(method, path, body)
            for library in api.libraries:
                library['LibraryOptions']['SubtitleDownloadLanguages'] = []
        api.request = ignoring_language
        with self.assertRaises(ValueError): emby_defaults(api)

    def test_conflicts_and_missing_provider_fail_before_any_write(self):
        for mode in ('type', 'shared', 'duplicate', 'name', 'provider'):
            with self.subTest(mode=mode):
                api = Emby()
                if mode == 'provider':
                    api.types[0]['MetadataFetchers'] = []
                else:
                    lib = {'Name': '电视剧', 'CollectionType': 'tvshows', 'Locations': ['/library/aliyun/TV']}
                    if mode == 'type': lib['CollectionType'] = 'movies'
                    if mode == 'shared': lib['Locations'].append('/unrelated')
                    if mode == 'name': lib['Locations'] = ['/unrelated']
                    api.libraries = [lib, copy.deepcopy(lib)] if mode == 'duplicate' else [lib]
                with self.assertRaises(ValueError): emby_defaults(api)
                self.assertFalse(any(method == 'POST' for method, _, _ in api.calls))
