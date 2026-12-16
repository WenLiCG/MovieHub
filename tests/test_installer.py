import hashlib
import base64
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from scripts import update_files

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('bundle', ROOT / 'scripts/build_all_in_one.py')
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


def archive(name='install.sh', kind=tarfile.REGTYPE):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w:gz') as tar:
        entries = {path: tarfile.REGTYPE for path in ('install.sh', 'compose.yaml', 'configure.py', 'integration.py', 'relay/custom-js/search.js')}
        entries[name] = kind
        for path, entry_type in entries.items():
            entry = tarfile.TarInfo(path)
            entry.type = entry_type
            entry.linkname = '/tmp/escaped'
            data = b'#!/bin/bash\nexit 0\n'
            entry.size = len(data) if entry_type == tarfile.REGTYPE else 0
            tar.addfile(entry, io.BytesIO(data))
    return stream.getvalue()


class InstallerTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'posix', 'Linux Bash installer')
    def test_split_install_setup_and_verify_follow_saved_role(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            (base / 'docker').write_text('#!/bin/sh\necho "docker $*" >> "$TRACE"\n')
            (base / 'python3').write_text("""#!/bin/sh
case "$*" in
  *compose_preflight.py*|*--connect|*playback_setup.py*) echo "$*" >> "$TRACE" ;;
  *) exec "$TEST_PYTHON" "$@" ;;
esac
""")
            for name in ('docker', 'python3'):
                (base / name).chmod(0o755)
            for role, services in [('playback', 'openlist emby'),
                                   ('worker', 'openlist prowlarr sonarr qbittorrent portal uploader')]:
                with self.subTest(role=role):
                    dest = base / role
                    dest.mkdir()
                    # Exercise the actual installer and configuration, without host provisioning.
                    script = dest / 'install.sh'
                    script.write_text((ROOT/'install.sh').read_text().replace('\ncheck_host\n', '\n'))
                    config = (ROOT/'configure.py').read_text()
                    (dest/'configure.py').write_text(config.replace('os.geteuid() != 1000', 'False'))
                    (dest/'scripts').mkdir()
                    (dest/'scripts/playback-timer.sh').write_text('echo "timer:$1" >> "$TRACE"\n')
                    trace = dest / 'events'
                    env = {**os.environ, 'PATH': str(base) + os.pathsep + os.environ['PATH'],
                           'TRACE': str(trace), 'TEST_PYTHON': sys.executable}

                    def run(*args, success=True):
                        result = subprocess.run(['bash', script, *args], env=env, input='https://a.example.org\n',
                                                text=True, capture_output=True, timeout=10)
                        self.assertEqual(result.returncode == 0, success, (args, result.stderr))

                    run('install', role)
                    self.assertIn('COMPOSE_FILE=compose.' + role + '.yaml', (dest/'.env').read_text())
                    run('setup')
                    if role == 'playback':
                        (dest/'state/openlist-runtime/scan-token').touch()
                    run('stop')
                    run('install')
                    run('verify')
                    run('public', success=False)
                    run('install', 'all', success=False)
                    events = trace.read_text().splitlines()
                    starts = [s for s in events if s.startswith('docker compose up')]
                    up = 'docker compose up -d --build '
                    self.assertEqual(starts, [up + services] + ([up + 'uploader'] if role == 'worker' else []) + [up + services])
                    timers = [s for s in events if s.startswith('timer:')]
                    if role == 'playback':
                        self.assertEqual(timers, ['timer:enable', 'timer:disable', 'timer:enable', 'timer:verify'])
                        self.assertIn('scripts/playback_setup.py', events)
                        self.assertIn('scripts/playback_setup.py --verify', events)
                    else:
                        self.assertFalse(timers)
                        self.assertIn('configure.py --role worker --connect', events)
                        self.assertIn('docker compose exec -T portal python -m portal.verify_setup', events)

    @unittest.skipUnless(os.name == 'nt', 'Windows SSH launcher')
    def test_windows_tunnel_prompts_and_rejects_command_or_option_injection(self):
        launcher = (ROOT / 'Open.cmd').read_text(encoding='utf-8')
        self.assertIn('set /p "CINEMA_SSH_TARGET=', launcher)
        self.assertIn('set "CINEMA_SSH_TARGET="', launcher)
        validation = next(line for line in launcher.splitlines() if line.startswith('powershell -NoProfile -Command '))
        code = validation.split('-Command "', 1)[1][:-1]
        for target, status in [('root@203.0.113.10', 0), ('admin@vps.example.com', 0),
                               ('', 1), ('-oProxyCommand=calc', 1), ('root@host" & calc', 1), ('root@host;calc', 1)]:
            result = subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', code],
                                    env={**os.environ, 'CINEMA_SSH_TARGET': target}, capture_output=True)
            self.assertEqual(result.returncode, status, target)

    def test_portal_update_backs_up_and_preserves_state_and_media(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source, target = base / 'source', base / 'existing'
            source.mkdir(); target.mkdir()
            for name in bundle.FILES:
                (source / name).write_text('new source', encoding='utf-8')
            for name in bundle.DIRECTORIES:
                (source / name).mkdir()
            (target / '.env').write_text('private-settings')
            (target / 'compose.yaml').write_text('old source')
            (target / 'compose.override.yaml').write_text('machine-specific-network-settings')
            (target / 'state/relay').mkdir(parents=True)
            (target / 'state/relay/config.yml').write_text('private-relay')
            (target / 'state/uploader').mkdir()
            (target / 'state/uploader/openlist-token').write_text('legacy-token')
            database = target / 'state/uploader/state.sqlite3'
            with closing(sqlite3.connect(database)) as db:
                db.execute('CREATE TABLE uploads(id INTEGER PRIMARY KEY)')
                db.execute('INSERT INTO uploads VALUES (42)')
                db.commit()
            database.chmod(0o640)
            if os.name == 'posix' and os.geteuid() == 0:
                os.chown(database, 1000, 1000)
            if os.name == 'posix':
                (database.parent / 'alias.sqlite3').hardlink_to(database)
            (target / 'media').mkdir()
            (target / 'media/video.mkv').write_bytes(b'keep-video')
            (target / 'gateway').mkdir(exist_ok=True)
            (target / 'gateway/Caddyfile.local').write_text('local-proxy')
            (target / '.cinema-quick-install').write_text('cinema.example.org')
            for name in ('removed.js', 'local.js'):
                (target/'relay').mkdir(exist_ok=True)
                (target/'relay'/name).write_text(name)
            (source/'relay/added.js').write_text('new')
            (source/'relay/added.js').chmod(0o600)
            (source/'relay/custom-js').mkdir()
            (source/'relay/custom-js/search.js').write_text('new')
            (source/'scripts/openlist-start.sh').write_text('#!/bin/sh\nexit 0\n', encoding='utf-8', newline='\n')
            (target/'relay').chmod(0o700)
            (target/'relay/custom-js').mkdir(mode=0o700)
            (target/'scripts').mkdir(mode=0o700)
            old_note = target / 'docs/archive/previous.md'
            old_note.parent.mkdir(parents=True)
            old_note.write_text('previous-release')
            old_manifest = json.dumps(['compose.yaml', 'relay/removed.js', 'docs/archive/previous.md'])
            (target/update_files.MANIFEST).write_text(old_manifest)
            with patch('os.chown', create=True):
                backup = update_files.snapshot(source, target)
                update_files.apply(source, target, backup)
            self.assertEqual((target / '.env').read_text(), 'private-settings')
            self.assertEqual((target / 'state/relay/config.yml').read_text(), 'private-relay')
            self.assertEqual((target / 'media/video.mkv').read_bytes(), b'keep-video')
            self.assertEqual((target / 'compose.yaml').read_text(), 'new source')
            self.assertEqual((target / 'compose.override.yaml').read_text(), 'machine-specific-network-settings')
            self.assertEqual((target/'state/relay-token/openlist-token').read_text(), 'legacy-token')
            self.assertEqual((target/'relay/added.js').read_text(), 'new')
            if os.name == 'posix':
                self.assertEqual((target/'relay/added.js').stat().st_mode & 0o777, 0o644)
                self.assertEqual((target/'relay').stat().st_mode & 0o777, 0o755)
                self.assertEqual((target/'relay/custom-js').stat().st_mode & 0o777, 0o755)
                self.assertEqual((target/'scripts').stat().st_mode & 0o777, 0o755)
            self.assertFalse((target/'relay/removed.js').exists())
            self.assertFalse(old_note.exists())
            backups = list((target / 'backups').glob('*.tar.gz'))
            self.assertEqual(len(backups), 1)
            with tarfile.open(backups[0]) as tar:
                self.assertEqual(tar.extractfile('compose.yaml').read(), b'old source')
                self.assertEqual(tar.extractfile('docs/archive/previous.md').read(), b'previous-release')
                self.assertEqual(tar.extractfile('.env').read(), b'private-settings')
                self.assertEqual(tar.extractfile('compose.override.yaml').read(), b'machine-specific-network-settings')
                self.assertEqual(tar.extractfile('gateway/Caddyfile.local').read(), b'local-proxy')
                self.assertEqual(tar.extractfile('.cinema-quick-install').read(), b'cinema.example.org')
                self.assertFalse(any(n.startswith('media/') for n in tar.getnames()))
                member = tar.getmember(database.relative_to(target).as_posix())
                if os.name == 'posix':
                    self.assertEqual((member.mode, member.uid, member.gid),
                                     (0o640, database.stat().st_uid, database.stat().st_gid))
                    self.assertTrue(tar.getmember('state/uploader/alias.sqlite3').isfile())
                    self.assertTrue(member.isfile())
                restored_db = base / 'restored.sqlite3'
                restored_db.write_bytes(tar.extractfile(member).read())
                with closing(sqlite3.connect(restored_db)) as db:
                    self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                    self.assertEqual(db.execute('SELECT id FROM uploads').fetchall(), [(42,)])
            update_files.restore(target, backup)
            self.assertEqual(old_note.read_text(), 'previous-release')
            self.assertFalse((target/'relay/added.js').exists())
            self.assertEqual((target/'relay/removed.js').read_text(), 'removed.js')
            self.assertEqual((target/'relay/local.js').read_text(), 'local.js')
            self.assertEqual((target/'compose.yaml').read_text(), 'old source')
            self.assertEqual((target/update_files.MANIFEST).read_text(), old_manifest)

    def test_snapshot_checks_filesystem_budgets_before_writing(self):
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp)
            (target/'compose.yaml').touch()
            (target/'.env').touch()
            (target/'state/relay').mkdir(parents=True)
            (target/'state/relay/config.yml').touch()
            (target/'state/emby/cache').mkdir(parents=True)
            (target/'state/emby/cache/preview').write_bytes(b'keep until verified regenerable')
            dbfile = target/'state/archive.db'
            with closing(sqlite3.connect(dbfile)) as db, db:
                db.execute('CREATE TABLE jobs(id TEXT, state TEXT)')
                db.execute("INSERT INTO jobs VALUES('1','published')")
            with patch('scripts.update_files.shutil.disk_usage', return_value=SimpleNamespace(free=1)), \
                    patch('scripts.update_files.tarfile.open') as opened:
                with self.assertRaisesRegex(ValueError, '备份.*不足'):
                    update_files.snapshot(ROOT, target)
                opened.assert_not_called()
                self.assertEqual(list((target/'backups').iterdir()), [])
            with patch('sys.stderr', new_callable=io.StringIO) as output:
                backup = update_files.snapshot(ROOT, target)
            self.assertIn('state/emby/cache', output.getvalue())
            with tarfile.open(backup) as tar:
                self.assertIn('state/emby/cache/preview', tar.getnames())
                self.assertIn(update_files.ROLLBACK, tar.getnames())
                restored = target/'restored.db'
                restored.write_bytes(tar.extractfile('state/archive.db').read())
            with closing(sqlite3.connect(restored)) as db:
                self.assertEqual(db.execute('PRAGMA integrity_check').fetchone(), ('ok',))
                self.assertEqual(db.execute('SELECT * FROM jobs').fetchall(), [('1','published')])

    def test_space_on_same_disk_is_combined_but_separate_sizes_are_checked(self):
        mib = 1024**2
        backup, scratch = Path('/backup'), Path('/scratch')
        for separate, available, failure in [(False, 160, '备份'), (True, 10, '临时'), (True, 160, '')]:
            with self.subTest(separate=separate, available=available), \
                    patch.object(Path, 'stat', autospec=True, side_effect=lambda p: SimpleNamespace(
                        st_dev=int(separate and p == scratch))), \
                    patch('scripts.update_files.shutil.disk_usage', side_effect=lambda p: SimpleNamespace(
                        free=(available if p == scratch else 160)*mib)):
                budgets = [(backup, 100*mib, '备份'), (scratch, 100*mib, '临时')]
                if failure:
                    with self.assertRaisesRegex(ValueError, failure):
                        update_files.check_space(budgets)
                else:
                    update_files.check_space(budgets)

    def test_release_payload_contains_required_emby_fixtures(self):
        data = bundle.make_payload(ROOT)
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            names = set(tar.getnames())
            self.assertTrue(bundle.FIXTURES <= names)
            self.assertNotIn('docs/DEPLOYMENT.md', names)
            self.assertNotIn('HANDOFF.md', names)
            self.assertEqual({p for p in names if p.startswith('docs/')},
                             {'docs/' + name for name in bundle.PUBLIC_DOCS})

    def test_local_documents_never_enter_installer(self):
        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp)
            for name in bundle.FILES:
                (source / name).write_text('source')
            for name in bundle.DIRECTORIES:
                (source / name).mkdir()
            for name in ['docs/archive/case/report.md', 'docs/private.txt', 'docs/notes.md',
                         'docs/DEPLOYMENT.md', 'HANDOFF.md']:
                path = source / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text('private-note')
            (source / 'docs/SETUP.md').write_text('guide')
            with tarfile.open(fileobj=io.BytesIO(bundle.make_payload(source)), mode='r:gz') as tar:
                self.assertEqual(set(tar.getnames()), {*bundle.FILES, 'docs/SETUP.md'})

    @unittest.skipUnless(os.name == 'posix', 'Linux Bash updater')
    def test_running_gateway_upgrade_retries_reload_and_restores_old_release(self):
        payload = bundle.make_payload(ROOT)
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = bundle.extract_payload(payload, base/'source', hashlib.sha256(payload).hexdigest())
            script = source/'scripts/update_portal.sh'
            # Run the actual upgrade flow as an ordinary CI user, against private temporary files.
            script.write_text(script.read_text().replace('$EUID -eq 0', '1 -eq 1', 1))
            (source/'compose.yaml').write_text('services: {gateway: {image: "caddy:new"}}\n')
            docker = base/'docker'
            docker.write_text("""#!/bin/sh
set -eu
case "$*" in
  *'config --format json') echo '{"name":"cinema","services":{}}' ;;
  *'ps --status running --services') [ -z "${TRACE:-}" ] || { echo portal; echo gateway; } ;;
  *'exec -T portal python '*)
    if grep -q 'caddy:new' compose.yaml; then image=new; else image=old; fi
    [ -z "${TRACE:-}" ] || echo "probe-$image" >> "$TRACE"
    [ "${FAIL_NEW:-no}" != both ] && { [ "$image" = old ] || [ "${FAIL_NEW:-no}" != portal ]; } ;;
  *'caddy validate '*) grep -q 'caddy:new' compose.yaml; echo validate-new >> "$TRACE" ;;
  *' up '*' gateway')
    if grep -q 'caddy:new' compose.yaml; then image=new; else image=old; fi
    echo "$image" > "$TRACE.live"
    echo "up-$image" >> "$TRACE" ;;
  *'caddy reload '*)
    image=$(cat "$TRACE.live")
    echo "reload-$image" >> "$TRACE"
    if [ ! -e "$TRACE.ready-$image" ]; then touch "$TRACE.ready-$image"; exit 1; fi
    [ "$image" = old ] || [ "$FAIL_NEW" != yes ] ;;
  'ps -aq '*|*'ps -aq '*|*'config --quiet'|*'stop '*|*' build portal uploader relay'|*' up -d --no-build --no-deps --force-recreate portal') ;;
  *) echo "Unexpected Docker invocation: $*" >&2; exit 1 ;;
esac
""")
            docker.chmod(0o755)
            (base/'sleep').write_text('#!/bin/sh\nexit 0\n')
            (base/'sleep').chmod(0o755)
            for failure in ('no', 'yes', 'portal', 'both'):
                with self.subTest(failure=failure):
                    target = base/('target-'+failure)
                    for folder in ('media','state/relay','state/openlist-runtime'):
                        (target/folder).mkdir(parents=True)
                    (target/'.env').touch()
                    (target/'state/relay/config.yml').touch()
                    (target/'state/openlist-runtime/instance-id').write_text('test')
                    (target/'compose.yaml').write_text('services: {gateway: {image: "caddy:old"}}\n')
                    trace = target/'events'
                    Path(str(trace)+'.live').write_text('old\n')
                    result = subprocess.run(['bash', script, target], capture_output=True, text=True, timeout=30,
                                            env={**os.environ,'PATH':str(base)+os.pathsep+os.environ['PATH'],
                                                 'TRACE':str(trace),'FAIL_NEW':failure})
                    self.assertEqual(result.returncode == 0, failure == 'no', result.stderr)
                    events = trace.read_text().splitlines()
                    if failure in ('portal', 'both'):
                        self.assertNotIn('up-new', events)
                        self.assertIn('probe-new', events)
                    else:
                        self.assertEqual(events[:5], ['probe-new','validate-new','up-new','reload-new','reload-new'])
                    if failure != 'no':
                        self.assertEqual(events[events.index('up-old'):][:4], ['up-old','reload-old','reload-old','probe-old'])
                        self.assertEqual('部分恢复失败' in result.stderr, failure == 'both')
                        self.assertIn('caddy:old', (target/'compose.yaml').read_text())
                    else:
                        self.assertEqual(len(events), 5)
                        self.assertIn('caddy:new', (target/'compose.yaml').read_text())
            # Upgrading before cloud setup (no config.json and no openlist instance-id) must not crash.
            unconfigured = base / 'target-unconfigured'
            for folder in ('media', 'state/relay', 'state/openlist-runtime'):
                (unconfigured / folder).mkdir(parents=True)
            (unconfigured / '.env').touch()
            (unconfigured / 'state/relay/config.yml').touch()
            (unconfigured / 'compose.yaml').write_text('services: {gateway: {image: "caddy:old"}}\n')
            res = subprocess.run(['bash', script, unconfigured], capture_output=True, text=True, timeout=30,
                                 env={**os.environ, 'PATH': str(base) + os.pathsep + os.environ['PATH']})
            self.assertEqual(res.returncode, 0, res.stderr)
            # A second upgrade must exit before snapshotting or changing any service.
            snapshots = set((unconfigured/'backups').iterdir())
            locked = subprocess.run(['flock', str(unconfigured), 'bash', script, unconfigured],
                                    capture_output=True, text=True, timeout=30,
                                    env={**os.environ, 'PATH': str(base) + os.pathsep + os.environ['PATH']})
            self.assertNotEqual(locked.returncode, 0)
            self.assertIn('部署操作', locked.stderr)
            self.assertEqual(set((unconfigured/'backups').iterdir()), snapshots)

    @unittest.skipUnless(os.name == 'posix', 'Linux Bash updater')
    def test_updater_only_restarts_running_services_across_roles_and_rollback(self):
        payload = bundle.make_payload(ROOT)
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            source = bundle.extract_payload(payload, base/'source', hashlib.sha256(payload).hexdigest())
            script = source/'scripts/update_portal.sh'
            script.write_text(script.read_text().replace('$EUID -eq 0', '1 -eq 1', 1))
            docker = base/'docker'
            docker.write_text("""#!/bin/bash
set -eu
echo "$*" >> "$TRACE"
case "$*" in
  *'config --format json') echo '{"name":"cinema","services":{}}' ;;
  *'ps --status running --services') for item in $ACTIVE; do echo "$item"; done ;;
  'ps -aq '*) ;;
  *'ps -aq '*) echo "${!#}" ;;
  'inspect --format '*) echo "old-${!#}" ;;
  *' build '*) [ "$FAIL" = no ] ;;
  *'config --quiet'|*' stop '*|*' up '*|*' exec -T portal python '*|'tag '*) ;;
  *) echo "Unexpected Docker invocation: $*" >&2; exit 1 ;;
esac
""")
            docker.chmod(0o755)
            for role, active, failure in [
                ('all', 'portal uploader relay openlist', False), ('all', 'portal relay', False),
                ('all', 'relay', True), ('all', '', False), ('worker', 'openlist portal', False),
                ('worker', 'openlist portal', True), ('worker', '', False),
                ('playback', 'openlist emby', False), ('playback', 'emby', False), ('playback', '', False),
            ]:
                with self.subTest(role=role, active=active, failure=failure), tempfile.TemporaryDirectory(dir=base) as target_dir:
                    target = Path(target_dir)
                    (target/'.env').write_text('CINEMA_ROLE=' + role + '\n')
                    (target/'compose.yaml').write_text('original')
                    (target/'state').mkdir()
                    if role != 'playback':
                        (target/'media').mkdir()
                    if role == 'all':
                        (target/'state/relay').mkdir()
                    (target/update_files.role_config(role)).touch()
                    trace = target/'events'
                    result = subprocess.run(['bash', script, target], capture_output=True, text=True, timeout=40,
                                            env={**os.environ, 'PATH':str(base)+os.pathsep+os.environ['PATH'],
                                                 'ACTIVE':active, 'TRACE':str(trace), 'FAIL':'yes' if failure else 'no'})
                    self.assertEqual(result.returncode == 0, not failure, result.stderr)
                    lines = trace.read_text().splitlines()
                    startups = [line for line in lines if ' up ' in line]
                    resumed = set()
                    for line in startups:
                        services = [word for word in line.split(' up ')[1].split() if not word.startswith('-')]
                        self.assertTrue(services, line)
                        self.assertIn('--no-deps', line)
                        resumed.update(services)
                    self.assertEqual(resumed, set(active.split()))
                    self.assertEqual(any('exec -T portal python' in line for line in lines), 'portal' in active)
                    builds = [line.split(' build ')[1] for line in lines if ' build ' in line]
                    self.assertEqual(builds, {'all':['portal uploader relay'], 'worker':['portal uploader'], 'playback':[]}[role])
                    if failure:
                        self.assertEqual((target/'compose.yaml').read_text(), 'original')
                        self.assertTrue(any(line.startswith('tag cinema-update-backup:portal-') and line.endswith(' old-portal')
                                            for line in lines))

    def test_safe_unpack_and_resume_preserve_configuration(self):
        data = archive()
        digest = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory() as temp:
            target = Path(temp) / 'cinema'
            previous_umask = os.umask(0o077)
            try:
                bundle.extract_payload(data, target, digest)
            finally:
                os.umask(previous_umask)
            if os.name == 'posix':
                self.assertEqual((target / 'relay/custom-js').stat().st_mode & 0o777, 0o755)
                self.assertEqual((target / 'relay').stat().st_mode & 0o777, 0o755)
                self.assertEqual((target / 'relay/custom-js/search.js').stat().st_mode & 0o777, 0o644)
            (target / '.env').write_text('PRIVATE=preserved')
            bundle.extract_payload(data, target, digest)
            self.assertEqual((target / '.env').read_text(), 'PRIVATE=preserved')
            with self.assertRaises(ValueError):
                bundle.extract_payload(data, Path(temp) / 'corrupt', '0' * 64)
            self.assertFalse((Path(temp) / 'corrupt').exists())
            if os.name == 'posix':
                (target / 'install.sh').unlink()
                (target / 'install.sh').symlink_to(target / 'configure.py')
                with self.assertRaisesRegex(ValueError, '符号链接'):
                    bundle.extract_payload(data, target, digest)

    def test_unsafe_archive_and_existing_directory_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            for name, kind in [('../escape', tarfile.REGTYPE), ('/escape', tarfile.REGTYPE), ('link', tarfile.SYMTYPE)]:
                data = archive(name, kind)
                with self.assertRaises(ValueError):
                    bundle.extract_payload(data, Path(temp) / 'cinema', hashlib.sha256(data).hexdigest())
                self.assertFalse((Path(temp) / 'cinema').exists())
            target = Path(temp) / 'existing'
            target.mkdir()
            (target / 'keep.txt').write_text('keep')
            data = archive()
            with self.assertRaises(ValueError):
                bundle.extract_payload(data, target, hashlib.sha256(data).hexdigest())
            self.assertEqual((target / 'keep.txt').read_text(), 'keep')

    def test_package_allowlist_excludes_secrets(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in bundle.FILES:
                (root / name).write_text('package source\n', encoding='utf-8', newline='\n')
            for name in bundle.DIRECTORIES:
                (root / name).mkdir()
            (root / '.env').write_text('SECRET')
            (root / 'uploader/.env').write_text('SECRET')
            (root / 'uploader/private.key').write_text('SECRET')
            (root / 'uploader/main.py').write_text('print(1)')
            (root / 'scripts/build_all_in_one.py').write_text('print(1)')
            (root / 'scripts/update_portal.sh').write_text('#!/bin/bash\nexit 0\n', newline='\n')
            (root / 'portal/index.html').write_text('<html lang="zh-CN"></html>')
            (root / 'tests/test_installer.py').write_text('print(1)')
            (root / 'tests/search-entry.test.cjs').write_text('console.log(1)')
            (root / 'gateway/Caddyfile').write_text('example.com { respond "ok" }')
            (root / 'tests/.env').write_text('SECRET')
            data = bundle.make_payload(root)
            with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
                names = tar.getnames()
            self.assertIn('uploader/main.py', names)
            self.assertIn('scripts/build_all_in_one.py', names)
            self.assertIn('scripts/update_portal.sh', names)
            self.assertIn('portal/index.html', names)
            self.assertIn('.dockerignore', names)
            self.assertIn('tests/test_installer.py', names)
            self.assertIn('tests/search-entry.test.cjs', names)
            self.assertIn('gateway/Caddyfile', names)
            self.assertFalse(any('.env' in name or 'private.key' in name for name in names))
            result = bundle.build(root, root / 'dist/cinema-all-in-one.sh')
            contents = result.read_bytes()
            self.assertNotIn(b'\r', contents)
            embedded = base64.b64decode(contents.split(b'\n__CINEMA_PAYLOAD__\n', 1)[1])
            self.assertEqual(embedded, data)
            self.assertTrue(result.with_suffix('.sh.sha256').read_text().startswith(hashlib.sha256(contents).hexdigest()))
            python_source = contents.decode('utf-8').split("<<'PY_EXTRACT'\n", 1)[1].split('\nPY_EXTRACT', 1)[0]
            compile(python_source, 'embedded-extractor', 'exec')

    def test_port_conflicts_and_other_project_are_rejected(self):
        code = (ROOT / 'scripts/compose_preflight.py').read_text(encoding='utf-8')
        config = {'name': 'cinema', 'services': {'emby': {'ports': [{'published': '8096', 'host_ip': '127.0.0.1'}]}}}
        def outputs(args, **kwargs):
            if 'config' in args:
                return json.dumps(config)
            if 'inspect' in args:
                return json.dumps([{'Config': {'Labels': {'com.docker.compose.project.working_dir': '/another-install'}}}])
            return ''
        with patch('sys.argv', ['-', 'emby']), patch('subprocess.check_output', side_effect=outputs):
            with patch('socket.socket') as sock:
                sock.return_value.__enter__.return_value.bind.side_effect = OSError('occupied')
                with self.assertRaisesRegex(SystemExit, '端口预检'):
                    exec(compile(code, 'port-preflight', 'exec'), {})
        def other_project(args, **kwargs):
            if args[1:3] == ('ps', '-aq'):
                return 'other'
            return outputs(args, **kwargs)
        with patch('sys.argv', ['-']), patch('subprocess.check_output', side_effect=other_project):
            with self.assertRaisesRegex(SystemExit, '另一部署目录'):
                exec(compile(code, 'project-preflight', 'exec'), {})


if __name__ == '__main__':
    unittest.main()
