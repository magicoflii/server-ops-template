"""所有写入都在隔离样例中。只用 Docker CLI 的 config 子命令，不调用引擎。"""

import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import model, runtime, secret_files


ROOT = Path(__file__).resolve().parents[1]
SERVICE = '''
[services.web]
runtime = "compose"
[services.web.endpoint]
protocol = "http"
scope = "lan"
port = 8080
[services.web.dependencies.api]
server = "node02"
service = "api"
auth = "none"
'''
COMPOSE = '''name: server-ops
services:
  web:
    image: example.invalid/web:1
    pull_policy: never
    ports: ["${HOST_IP:?Missing}:8080:80"]
    environment:
      API: "http://${IP_NODE02:?Missing}:8000"
    labels:
      ops.config-hash: "${CONFIG_HASH_WEB:?Missing}"
    volumes:
      - type: bind
        source: ./generated/web/site.json
        target: /site.json
        read_only: true
        bind: {create_host_path: false}
'''
INIT = ['init', '--id', 'node01', '--interface', 'eth0', '--ip', '192.0.2.1']
HAS_COMPOSE = shutil.which('docker') and not subprocess.run(
    ['docker', 'compose', 'version'], capture_output=True).returncode


class OpsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        for name in ('ops', '.gitignore'):
            shutil.copy(ROOT / name, name)
        # 即使在已配置的实例中运行，也绝不复制或应用其实际服务声明。
        Path('services.toml').write_text('[server]\nid = ""\ninterface = ""\n[services]\n')
        Path('network.toml').touch()
        Path('secrets.example.toml').touch()
        Path('compose.yaml').write_text('name: server-ops\nservices: {}\n')
        shutil.copytree(ROOT / 'scripts', 'scripts')
        subprocess.run(['git', 'init', '-q', '-b', 'main'], check=True)
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def ops(self, *args, fail=False):
        result = subprocess.run(['./ops', *args], text=True, capture_output=True)
        self.assertEqual(result.returncode, int(fail), result)
        self.assertNotIn('Traceback', result.stderr)
        return result.stdout + result.stderr

    def setup_repo(self):
        self.ops(*INIT)
        with open('services.toml', 'a') as f:
            f.write(SERVICE)
        with open('network.toml', 'a') as f:
            f.write('node02 = "192.0.2.2"\n')
        Path('compose.yaml').write_text(COMPOSE)
        Path('configs/web').mkdir(parents=True)
        Path('configs/web/site.json.tmpl').write_text('{"ip":"{{ IP_NODE02 }}","original":"$host"}')
        return model.catalog()

    def test_empty_and_init_preserves_existing(self):
        self.assertIn('尚未实例化', self.ops('apply', fail=True))
        self.ops(*INIT)
        self.assertIn('空母版', self.ops('apply', '--dry-run', fail=True))
        path = Path('secrets.toml')
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_text('# preserve\n')
        self.ops(*INIT)
        self.assertEqual(path.read_text(), '# preserve\n')
        self.assertEqual(model.load('network.toml'), {'node01': '192.0.2.1'})
        self.ops('init', '--id', 'node03', fail=True)
        self.ops('init', '--ip', '192.0.2.9', fail=True)
        self.assertEqual(model.load('services.toml')['server']['id'], 'node01')
        self.assertFalse(Path('import').exists())

    def test_init_does_not_follow_link_or_copy_populated_template(self):
        Path('secrets.toml').symlink_to('real')
        self.ops(*INIT, fail=True)
        self.assertFalse(Path('real').exists())
        Path('secrets.toml').unlink()
        Path('secrets.example.toml').write_text('[local.app.default]\nkey="not-an-example"')
        self.assertNotIn('not-an-example', self.ops(*INIT, fail=True))
        self.assertFalse(Path('secrets.toml').exists())

    def test_git_rules_and_delivery(self):
        self.setup_repo()
        Path('import').mkdir()
        Path('import/age.key').touch()
        ignored = ['secrets.toml', '.env.ops-tmp', 'age.key', 'import/age.key', 'generated/compose.env']
        result = subprocess.run(['git', 'check-ignore', *ignored, 'secrets.toml.age', 'age.pub', 'secrets.example.toml'],
                                text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.splitlines(), ignored)
        runtime.delivery()
        with self.assertRaisesRegex(ValueError, '不可移交'):
            runtime.delivery(True)
        shutil.rmtree('import')
        runtime.delivery(True)
        subprocess.run(['git', 'add', '-f', 'secrets.toml'], check=True)
        with self.assertRaisesRegex(ValueError, '已跟踪'):
            runtime.delivery()

    def test_ip_change_extra_host_and_bad_address(self):
        cfg = self.setup_repo()
        env, files = model.resolve(cfg)
        self.assertEqual(json.loads(files[Path('generated/web/site.json')]), {'ip': '192.0.2.2', 'original': '$host'})
        self.assertIn('http://192.0.2.1:8080', self.ops('endpoints'))
        net = Path('network.toml')
        net.write_text(net.read_text() + 'node03="192.0.2.3"\n')
        self.assertEqual((env, files), model.resolve(cfg))
        net.write_text(net.read_text().replace('192.0.2.2', '192.0.2.12'))
        self.assertNotEqual(env['CONFIG_HASH_WEB'], model.resolve(cfg)[0]['CONFIG_HASH_WEB'])
        for ip in ('0.0.0.0', '127.0.0.1', '192.0.2.1', 'bad', ''):
            net.write_text(f'node01="192.0.2.1"\nnode02="{ip}"')
            with self.assertRaises(ValueError):
                model.resolve(cfg)
        self.assertFalse(list(Path('generated').iterdir()))

    def test_mount_and_interface_guards(self):
        cfg = self.setup_repo()
        env, _ = model.resolve(cfg)
        dep = {'server': 'node02', 'protocol': 'smb', 'share': 'docs', 'mount': str(Path.cwd())}
        with patch.object(runtime, 'output', return_value='[]'), self.assertRaisesRegex(ValueError, '网卡'):
            runtime.interface(env['HOST_IP'], 'eth0')
        with patch.object(runtime, 'run', return_value=(1, '', b'')), self.assertRaisesRegex(ValueError, '禁止回退'):
            runtime.mount_guard(dep, env, 'node01')
        row = {'target': dep['mount'], 'source': '//192.0.2.2/docs', 'fstype': 'cifs', 'options': 'rw'}
        for override in ({}, {'options': 'ro'}, {'source': '//192.0.2.3/docs'}, {'fstype': 'ext4'}):
            raw = json.dumps({'filesystems': [row | override]})
            with patch.object(runtime, 'output', return_value=raw):
                with self.assertRaises(ValueError) if override else contextlib.nullcontext():
                    runtime.mount_guard(dep, env, 'node01')

    @unittest.skipUnless(HAS_COMPOSE, '需要本机 Compose 插件')
    def test_real_compose_parser_and_bad_publication(self):
        self.setup_repo()
        with patch.dict(os.environ, {'HOST_IP': '0.0.0.0', 'COMPOSE_PROFILES': '*', 'COMPOSE_FILE': 'bad.yml'}):
            self.ops('check', '--config-only')
        self.assertFalse(list(Path('generated').iterdir()))
        for change in (COMPOSE.replace('${HOST_IP:?Missing}:', ''), COMPOSE.replace('8080', '8081'),
                       COMPOSE.replace('never', 'always'), COMPOSE.replace('read_only: true', 'read_only: false'),
                       COMPOSE.replace('IP_NODE02', 'NOT_IN_ENV')):
            Path('compose.yaml').write_text(change)
            self.ops('check', '--config-only', fail=True)

    def test_service_secrets_are_not_rendered_in_env(self):
        cfg = self.setup_repo()
        folder = Path.cwd() / 'private'
        self.enterContext(patch.object(secret_files, 'directory', return_value=folder))
        env, files = model.resolve(cfg)
        Path('secrets.example.toml').write_text('[local.web.default]\nkey=""')
        Path('secrets.toml').write_text('[local.web.default]\nkey="canary"')
        cfg['services']['web']['secret_files'] = {'key': 'local.web.default.key'}
        secret_files.prepare(cfg, env)
        self.assertEqual(env['SECRET_VERSION_WEB'], 'pending')
        self.assertNotIn('canary', str((env, files)))
        self.assertFalse(folder.exists())
        secret_files.prepare(cfg, env, publish=['web'])
        version = env['SECRET_VERSION_WEB']
        self.assertNotEqual(version, 'pending')
        self.assertEqual((folder / 'key').read_text(), 'canary')
        self.assertEqual((folder / 'key').stat().st_mode & 0o777, 0o600)
        secret_files.prepare(cfg, env, publish=['web'])
        self.assertEqual(env['SECRET_VERSION_WEB'], version)
        Path('secrets.toml').write_text('[local.web.default]\nkey="rotated"')
        secret_files.prepare(cfg, env, publish=['web'])
        self.assertNotEqual(env['SECRET_VERSION_WEB'], version)
        cfg['services']['web']['secret_files'] = {'key': 'local.db.admin.key'}
        with self.assertRaisesRegex(ValueError, '未声明'):
            secret_files.prepare(cfg, env)

    def test_native_only_instance_needs_no_docker_or_gpu(self):
        self.ops(*INIT)
        with open('services.toml', 'a') as f:
            f.write('\n[services.storage]\nruntime="systemd"\nunit="smbd.service"\n')
        self.ops('init')
        with patch.object(runtime, 'compose', side_effect=AssertionError), patch.object(runtime, 'interface'), \
                patch.object(runtime, 'run', return_value=(0, '', b'')):
            runtime.execute(SimpleNamespace(command='status', profile=[]), model.catalog())
        self.assertIn('systemd 单元已运行', self.log.getvalue())

    def test_conflicting_port_and_missing_image_stop_plan(self):
        port = {'host_ip': '192.0.2.1', 'protocol': 'tcp', 'published': '8080'}
        spec = {'image': 'example.invalid/app:1', 'ports': [port]}
        with patch.object(runtime.socket, 'socket', side_effect=OSError), self.assertRaisesRegex(ValueError, '端口占用'):
            runtime.free_ports('web', spec, None, set())
        with patch.object(runtime, 'live', return_value={}), patch.object(runtime, 'compose', return_value='web hash'), \
                patch.object(runtime, 'run', return_value=(1, '', b'')), self.assertRaisesRegex(ValueError, '缺少本机镜像'):
            runtime.plan({'web': spec}, {}, [], set())

    @unittest.skipUnless(HAS_COMPOSE, '需要本机 Compose 插件')
    def test_dry_run_apply_repeat_and_failure(self):
        cfg = self.setup_repo()
        args = SimpleNamespace(command='apply', profile=[], dry_run=True)
        self.enterContext(patch.object(runtime, 'interface'))
        self.enterContext(patch.object(runtime, 'free_ports'))
        running = {}
        self.enterContext(patch.object(runtime, 'live', return_value=running))
        origin = runtime.run
        starts = []

        def tools(argv, **opts):
            if argv[0] == 'git' or 'config' in argv:
                return origin(argv, **opts)
            if 'inspect' in argv:
                return 0, 'image-id', b''
            self.assertIn('up', argv)
            self.assertIn('--no-build', argv)
            self.assertEqual(argv[argv.index('--pull') + 1], 'never')
            starts.append(argv)
            hashed = runtime.compose(['config', '--hash', '*'], opts['env'], []).split()[1]
            running['web'] = {'Config': {'Labels': {'com.docker.compose.config-hash': hashed}},
                              'NetworkSettings': {'Ports': {'80/tcp': [{'HostIp': '192.0.2.1', 'HostPort': '8080'}]}},
                              'State': {'Status': 'running', 'Running': True}, 'Image': 'image-id'}
            return 0, '', b''

        self.enterContext(patch.object(runtime, 'run', side_effect=tools))
        runtime.execute(args, cfg)
        self.assertFalse(starts or list(Path('generated').iterdir()))
        args.dry_run = False
        runtime.execute(args, cfg)
        dest = Path('generated/web/site.json')
        before = dest.stat().st_ino
        runtime.execute(args, cfg)
        self.assertEqual(len(starts), 1)
        self.assertEqual(dest.stat().st_ino, before)
        Path('configs/web/site.json.tmpl').write_text('{"bad":')
        with self.assertRaisesRegex(ValueError, '格式错误'):
            runtime.execute(args, cfg)
        self.assertEqual(dest.stat().st_ino, before)
        self.assertEqual(len(starts), 1)
