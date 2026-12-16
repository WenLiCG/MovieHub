import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import update_files


class SplitUpdateTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'Linux Bash updater')
    def test_upgrade_invokes_only_services_available_on_each_host(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = Path(__file__).resolve().parents[1]
            source = base/'source'
            for item in update_files.source_files(root):
                path = source/item.relative_to(root)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(item, path)
            script = source/'scripts/update_portal.sh'
            script.write_text(script.read_text().replace('$EUID -eq 0', '1 -eq 1', 1))
            docker = base/'docker'
            docker.write_text("""#!/bin/sh
for arg; do
    case "$CINEMA_TEST_ROLE:$arg" in
        playback:portal|playback:uploader|*:relay|*:gateway|worker:emby) exit 7 ;;
    esac
done
echo "$*" >> "$TRACE"
case "$*" in
    *'config --format json') echo '{"name":"cinema","services":{}}' ;;
    *'ps --status running --services')
        if [ "$CINEMA_TEST_ROLE" = playback ]; then printf 'emby\\nopenlist\\n'; else printf 'portal\\nuploader\\n'; fi ;;
esac
""")
            docker.chmod(0o755)
            for role in ('playback', 'worker'):
                with self.subTest(role=role):
                    target = base/role
                    (target/'state/openlist-runtime').mkdir(parents=True)
                    (target/'state/openlist-runtime/instance-id').write_text('running')
                    if role == 'worker':
                        (target/'media').mkdir()
                    (target/'.env').write_text(f'CINEMA_ROLE={role}\nCOMPOSE_FILE=compose.{role}.yaml\n')
                    for name in ('compose.yaml', f'compose.{role}.yaml'):
                        shutil.copyfile(source/name, target/name)
                    trace = base/(role+'.log')
                    result = subprocess.run(['bash', script, target], capture_output=True, text=True, timeout=30,
                                            env={**os.environ, 'PATH':str(base)+os.pathsep+os.environ['PATH'],
                                                 'TRACE':str(trace), 'CINEMA_TEST_ROLE':role})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    calls = trace.read_text()
                    resumed = []
                    for call in calls.splitlines():
                        if ' up ' not in call:
                            continue
                        args = call.split(' up ', 1)[1].split()
                        services = [arg for arg in args if not arg.startswith('-')]
                        self.assertTrue(services, call)
                        self.assertIn('--no-deps', args)
                        self.assertIn('--no-build', args)
                        self.assertIn('--wait' if role == 'playback' else '--force-recreate', args)
                        resumed.extend(services)
                    expected = ['emby', 'openlist'] if role == 'playback' else ['portal', 'uploader']
                    self.assertCountEqual(resumed, expected)
                    if role == 'worker':
                        self.assertIn('exec -T portal', calls)

    def test_split_backup_upgrade_and_rollback_preserve_role_and_runtime(self):
        for role in ('playback', 'worker'):
            with self.subTest(role=role), tempfile.TemporaryDirectory() as temp:
                source, target = Path(temp)/'source', Path(temp)/'deployed'
                source.mkdir()
                (target/'state/openlist').mkdir(parents=True)
                if role == 'worker':
                    (target/'media').mkdir()
                compose = f'compose.{role}.yaml'
                settings = f'CINEMA_ROLE={role}\nCOMPOSE_FILE={compose}\n'
                (target/'.env').write_text(settings)
                for name in ('compose.yaml', compose):
                    (source/name).write_text('new source')
                    (target/name).write_text('previous source')
                runtime_data = target/'state/openlist/config.json'
                runtime_data.write_text('existing settings')
                update_files.roots(source, target)
                with patch.object(update_files, 'source_files', return_value=list(source.iterdir())):
                    backup = update_files.snapshot(source, target)
                    update_files.apply(source, target, backup)
                with tarfile.open(backup) as archive:
                    self.assertEqual(archive.extractfile(compose).read(), b'previous source')
                    self.assertEqual(archive.extractfile('state/openlist/config.json').read(), b'existing settings')
                self.assertEqual((target/compose).read_text(), 'new source')
                self.assertFalse((target/'state/relay-token').exists())
                self.assertFalse((target/'state/relay').exists())
                self.assertEqual((target/'state/uploader/data').is_dir(), role == 'worker')
                self.assertEqual((target/'media').is_dir(), role == 'worker')
                update_files.restore(target, backup)
                self.assertEqual((target/compose).read_text(), 'previous source')
                self.assertEqual((target/'.env').read_text(), settings)
                self.assertEqual(runtime_data.read_text(), 'existing settings')
