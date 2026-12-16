"""Contract for unattended single-host installation and recovery."""
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

from scripts import quick_install as quick, build_all_in_one as bundle


class QuickInstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.domain = 'cinema.example.org'
        self.password = 'Test only $\u4e2d\\！" '

    def test_interactive_reads_exactly_three_fields_preserving_password(self):
        with patch.object(sys.stdin, 'isatty', return_value=True), \
                patch('builtins.input', side_effect=['Cinema.Example.org', 'Admin']) as prompt, \
                patch.object(quick.getpass, 'getpass', return_value=self.password) as hidden:
            self.assertEqual(quick.read_input(), (self.domain, 'Admin', self.password))
        self.assertEqual(prompt.call_count, 2)
        hidden.assert_called_once()

    def test_stdin_and_owner_subprocess_do_not_expose_password(self):
        data = {'domain':self.domain, 'username':'QA', 'password':self.password}
        with patch.object(sys, 'stdin', Mock(buffer=BytesIO(json.dumps(data).encode()), isatty=lambda:False)), \
                patch.object(quick.subprocess, 'run') as runner, redirect_stdout(StringIO()) as out:
            _, name, password = quick.read_input()
            quick.bind_owner(name, password)
        self.assertNotIn(self.password, out.getvalue())
        args, kwargs = runner.call_args
        self.assertNotIn(self.password, str(args))
        self.assertNotIn('env', kwargs)
        self.assertEqual(json.loads(kwargs['input']), {'username':'QA','password':self.password})
        self.assertTrue(kwargs['check'])

    def test_bad_input_never_starts_services(self):
        for d in ('https://bad.test', '127.0.0.1', 'bad', 'x.test/other'):
            data = json.dumps({'domain':d,'username':'QA','password':self.password}).encode()
            with patch.object(sys,'stdin', Mock(buffer=BytesIO(data), isatty=lambda:False)), \
                    patch.object(quick, 'install') as run, self.assertRaises(SystemExit):
                quick.main()
            run.assert_not_called()

    def test_original_directories_untouched(self):
        media = self.root/'media'
        media.mkdir()
        (media/'keep').write_bytes(b'original')
        with self.assertRaises(ValueError):
            quick.initialize(self.root, self.domain)
        self.assertEqual((media/'keep').read_bytes(), b'original')
        self.assertFalse((self.root/'.cinema-quick-install').exists())
        (self.root/'.env').write_text('CINEMA_ROLE=all\nMOVIE_DOMAIN=other.example.org\n')
        with self.assertRaises(ValueError):
            quick.initialize(self.root, self.domain)
        self.assertIn('other.example.org', (self.root/'.env').read_text())

    def test_existing_shared_host_and_other_site(self):
        sites = self.root/'sites'
        sites.mkdir()
        self.assertIsNone(quick.host_proxy(self.domain, sites))
        path = sites/(self.domain+'.caddy')
        path.write_text(self.domain+' {\n reverse_proxy 127.0.0.1:18081\n}\n')
        self.assertEqual(quick.host_proxy(self.domain, sites), 18081)
        path.write_text(self.domain+' {\n reverse_proxy 10.1.1.1:8899\n}')
        with self.assertRaises(ValueError):
            quick.host_proxy(self.domain, sites)
        quick.gateway_override(self.root,self.domain,18081)
        self.assertIn('127.0.0.1:18081:80', (self.root/'compose.override.yaml').read_text())
        (self.root/'gateway').mkdir()
        (self.root/'gateway/Caddyfile').write_text((quick.ROOT/'gateway/Caddyfile').read_text(encoding='utf-8'))
        quick.gateway_config(self.root, '172.25.0.1')
        local = self.root/'gateway/Caddyfile.local'
        self.assertIn('trusted_proxies static 172.25.0.1/32',local.read_text())
        self.assertEqual(local.read_text().count('header_up X-Forwarded-For {client_ip}'),3)
        with self.assertRaises(ValueError):
            quick.gateway_config(self.root,'172.26.0.1')
        self.assertIn('172.25.0.1/32',local.read_text())

    def test_already_installed_never_rebuilds_or_starts_services(self):
        (self.root / 'state').mkdir()
        (self.root / 'state/base-services-started').write_text('original')
        with patch.object(quick,'initialize'), patch.object(quick,'host_proxy',return_value=18081), \
                patch.object(quick,'run'), patch.object(quick,'compose',return_value=' '.join(quick.SERVICES)) as compose, \
                patch.object(quick,'bind_owner',side_effect=ValueError) as owner, self.assertRaises(ValueError):
            quick.install(self.root,self.domain,'admin',self.password)
        owner.assert_called_once_with('admin', self.password, verify_only=True)
        compose.assert_called_once_with('ps', '--status', 'running', '--services', capture=True)
        self.assertFalse((self.root / 'compose.override.yaml').exists())
        self.assertEqual((self.root / 'state/base-services-started').read_text(), 'original')

    def test_failed_claim_prevents_opening_gateway(self):
        with patch.object(quick,'initialize'), patch.object(quick,'host_proxy',return_value=None), \
                patch.object(quick,'run'), patch.object(quick,'compose') as compose, \
                patch.object(quick,'bind_owner',side_effect=ValueError), self.assertRaises(ValueError):
            quick.install(self.root,self.domain,'admin',self.password)
        self.assertTrue(any(c.args[0]=='up' for c in compose.call_args_list))
        self.assertFalse(any(c.args[0]=='up' and 'gateway' in c.args for c in compose.call_args_list))

    def test_package_shell_and_default_install_mode(self):
        for mode in [True,False]:
            file=bundle.build(quick.ROOT,self.root/'setup.sh',quick=mode)
            self.assertEqual(file.with_suffix('.sh.sha256').read_text().split()[0],
                             hashlib.sha256(file.read_bytes()).hexdigest())
            text=file.read_text(encoding='utf-8')
            self.assertIn('exec bash "$DEST/install.sh" '+('quick\n' if mode else 'install "${ROLE[@]}"\n'),text)
            if os.name=='posix':
                res=subprocess.run(['bash',str(file),'--help'],check=True,capture_output=True,text=True)
                self.assertEqual('cinema-quick-install.sh' in res.stdout,mode)
                if mode:
                    r=subprocess.run(['bash',str(file),'--role','worker'],capture_output=True)
                    self.assertNotEqual(r.returncode,0)


if __name__=='__main__':
    unittest.main()
