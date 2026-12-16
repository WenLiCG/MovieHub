"""An upload discovered after a remove request must respect its original scope."""
from pathlib import Path
import unittest
from unittest.mock import Mock

import test_tasks
from archive import task_actions
from uploader import Uploader, candidate


class LateDiscoveryTests(unittest.TestCase):
    setUp = test_tasks.TaskTests.setUp
    tearDown = test_tasks.TaskTests.tearDown
    run_action = test_tasks.TaskTests.run_action

    def movie(self):
        video = self.media/'downloads/movies/3.mkv'
        return candidate('movie:'+'3'*40+':0', video, '/aliyun/Movies/M/3.mkv', 10, added_on=3)

    def test_remove_before_discovery_survives_restart_and_allows_readdition(self):
        movie = self.movie()
        self.run_action('delete', key='torrent:'+'3'*40)
        self.uploader.upload = Mock()
        self.uploader.run([movie], self.sources)
        self.uploader.upload.assert_not_called()
        self.assertTrue(Path(movie['source']).exists())
        self.assertEqual(task_actions(self.uploader.state/'uploads.sqlite3')[0]['state'], 'done')
        self.uploader.db.close()
        self.uploader = Uploader(self.remote, self.state/'data', self.media)
        self.uploader.upload = Mock()
        self.uploader.run([movie], self.sources)
        self.uploader.upload.assert_not_called()
        self.uploader.run([{**movie, 'added_on':333}], self.sources)
        self.uploader.upload.assert_called_once()

    def test_unapproved_late_job_blocks_file_delete(self):
        movie = self.movie()
        self.run_action('delete', True, key='torrent:'+'3'*40)
        self.uploader.upload = Mock()
        self.uploader.run([movie], self.sources)
        self.uploader.upload.assert_not_called()
        self.assertTrue(Path(movie['source']).exists())
        action = task_actions(self.uploader.state/'uploads.sqlite3')[0]
        self.assertEqual((action['state'], action['error']), ('blocked','task_changed'))

    def test_first_discovery_after_qb_remove_does_not_create_an_upload(self):
        self.run_action('delete', key='torrent:'+'3'*40)
        self.uploader.process_actions(self.sources)
        self.uploader.upload = Mock()
        self.uploader.run([self.movie()], self.sources)
        self.uploader.upload.assert_not_called()

    def test_late_sonarr_hardlink_does_not_resume_management_of_removed_file(self):
        with self.uploader.db:
            self.uploader.db.execute('DELETE FROM jobs WHERE id=?', (self.jobs[1]['id'],))
        self.run_action('delete', key='torrent:'+'2'*40)
        self.uploader.process_actions(self.sources)
        late = {**self.jobs[1], 'added_on':0, 'torrent_hash':None, 'download_source':self.jobs[1]['source']}
        sidecar = candidate('tv-sub:2:sub', Path(late['source']).with_suffix('.srt'),
                            '/aliyun/TV/Show/2.srt', 3, parent_id=late['id'], tvdb_id=42)
        Path(sidecar['source']).write_bytes(b'sub')
        self.uploader.upload = Mock()
        self.uploader.run([sidecar, late], self.sources)
        self.uploader.upload.assert_not_called()
        other = candidate('tv:99', self.media/'library/tv/Show/different.mkv',
                          '/aliyun/TV/Show/different.mkv', 10, tvdb_id=42)
        Path(other['source']).write_bytes(b'frame-data')
        self.uploader.run([other], self.sources)
        self.uploader.upload.assert_called_once()
