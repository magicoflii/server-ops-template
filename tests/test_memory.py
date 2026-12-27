"""隔离空实例测试。任务、授权、目标均为虚构标记，不发起业务或设备操作。"""

from contextlib import chdir
import fcntl
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from scripts import journal as j, memory, model, runtime


ROOT = Path(__file__).resolve().parents[1]


class MemoryTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(tempfile.TemporaryDirectory())))
        for name in ('ops', '.gitignore'):
            shutil.copy(ROOT / name, name)
        shutil.copytree(ROOT / 'scripts', 'scripts')
        Path('services.toml').write_text('[server]\nid = ""\ninterface = ""\n[services]\n')
        Path('network.toml').touch()
        Path('secrets.example.toml').touch()
        subprocess.run(['git', 'init', '-q', '-b', 'main'], check=True)

    def ops(self, *args, fail=False):
        p = subprocess.run(['./ops', *args], text=True, capture_output=True, timeout=12)
        self.assertEqual(p.returncode, int(fail), p)
        self.assertNotIn('Traceback', p.stderr)
        return p.stdout + p.stderr

    def new(self, *args):
        self.ops('init', '--id', 'node02', *args)

    def add(self, key='01', *options):
        self.ops('task', 'add', key, '核实样例', '--accept', '样例数量一致', *options)

    def running(self):
        self.new()
        self.add()
        self.ops('task', 'ready', '01')
        self.ops('task', 'start', '01')

    def test_template_empty_and_coordinator(self):
        self.ops('resume', fail=True)
        self.assertFalse(j.LIVE.parent.exists())
        self.new('--role', 'coordinator', '--project-id', 'demo')
        self.assertIn('coordinator', self.ops('resume'))
        self.assertFalse(Path('import').exists())
        self.assertEqual(j.LIVE.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(j.LIVE.stat().st_mode & 0o777, 0o600)

    def test_member_reinit_preserves_all_state(self):
        self.ops('init', '--id', 'node02', '--role', 'member', '--project-id', 'demo', fail=True)
        self.ops('init', '--id', 'node02', '--role', 'member', '--project-id', 'demo', '--coordinator', 'node02', fail=True)
        self.new('--role', 'member', '--project-id', 'demo', '--coordinator', 'node01')
        self.add()
        before = j.LIVE.read_bytes()
        self.new()
        self.assertIn('node01', self.ops('resume'))
        self.ops('init', '--role', 'standalone', fail=True)
        self.assertEqual(j.LIVE.read_bytes(), before)

    def test_transitions_and_evidence(self):
        self.new()
        self.add()
        self.add('02', '--depends', '01')
        self.ops('task', 'ready', '02', fail=True)
        self.ops('task', 'start', '01', fail=True)
        self.ops('task', 'wait', '01', '--reason', '待确认')
        self.ops('task', 'start', '01', fail=True)
        self.ops('task', 'ready', '01')
        self.ops('task', 'start', '01')
        self.ops('task', 'complete', '01', '--evidence', '越级', fail=True)
        self.ops('task', 'verify', '01')
        self.ops('task', 'complete', '01', '--evidence', '  ', fail=True)
        self.ops('task', 'complete', '01', '--evidence', '隔离校验通过')
        self.ops('task', 'ready', '01', fail=True)
        self.assertIn('候选待核（不代表授权）: 02', self.ops('resume'))
        self.ops('task', 'ready', '02')
        self.assertIn('1/2', self.ops('progress'))
        self.assertIn('前置: 01', self.ops('task', 'show', '02'))

    def high(self, *options):
        self.new()
        self.add('H', '--risk', 'high', '--authorization', 'TEST-01')
        self.ops('task', 'ready', 'H')
        self.ops('task', 'start', 'H', '--target', '虚拟对象', '--confirm', 'OTHER', fail=True)
        self.ops('task', 'start', 'H', '--target', '虚拟对象', '--confirm', 'TEST-01', *options)

    def test_no_replay_after_interrupted_transaction(self):
        self.high()
        self.ops('transaction', 'resolve', 'H', '--outcome', 'applied', '--evidence', '测试', fail=True)
        begin = ('transaction', 'begin', 'H', '--confirm', 'TEST-01')
        self.ops(*begin)
        self.ops('checkpoint', 'save', 'H', '--note', '结果未知', '--next', '禁止重试，先查结果')
        before = j.LIVE.read_bytes()
        report = self.ops('resume')
        for detail in ['executing', 'TEST-01', '虚拟对象', '禁止重试', '停止变更']:
            self.assertIn(detail, report)
        self.ops('task', 'verify', 'H', fail=True)
        self.ops('memory', 'snapshot', '--reviewed', fail=True)
        self.ops(*begin, fail=True)
        with self.assertRaisesRegex(ValueError, '未决'):
            memory.guard(model.load('services.toml')['server'], SimpleNamespace(command='apply'))
        self.assertEqual(j.LIVE.read_bytes(), before)
        self.ops('transaction', 'resolve', 'H', '--outcome', 'applied', '--evidence', '虚拟对象已存在')
        self.ops('task', 'complete', 'H', '--evidence', '已验收')
        self.ops('task', 'start', 'H', '--confirm', 'TEST-01', '--target', '虚拟对象', fail=True)
        self.ops('task', 'add', 'H2', '重复', '--accept', '测试', '--risk', 'high', '--authorization', 'TEST-01', fail=True)

    def test_prepared_cancel_is_terminal(self):
        self.high()
        self.ops('transaction', 'resolve', 'H', '--outcome', 'unchanged', '--evidence', '复核无变化')
        self.ops('task', 'ready', 'H', fail=True)
        self.assertIn('unchanged', self.ops('transaction', 'list'))

    def test_bound_operation_failure_consumes_intent_once(self):
        self.high('--operation', 'apply')
        # 缺少业务地址，预检失败，绝不触达容器引擎。
        with Path('services.toml').open('a') as stream:
            stream.write('[services.demo]\nruntime="systemd"\nunit="example.service"\n')
        opts = ('--transaction', 'H', '--confirm', 'TEST-01')
        self.ops('apply', '--dry-run', *opts, fail=True)
        self.ops('secrets', 'backup', *opts, fail=True)
        self.ops('transaction', 'begin', 'H', '--confirm', 'TEST-01', fail=True)
        self.assertIn('prepared', self.ops('transaction', 'list'))
        self.assertIn('已登记 executing', self.ops('apply', *opts, fail=True))
        self.assertIn('不可重复', self.ops('apply', *opts, fail=True))
        self.assertIn('未决', self.ops('apply', fail=True))
        self.assertIn('executing apply', self.ops('resume'))

    def test_recover_without_chat_or_docker_leaves_files_unchanged(self):
        self.high()
        self.ops('transaction', 'begin', 'H', '--confirm', 'TEST-01')
        self.ops('checkpoint', 'save', 'H', '--note', '核查未完成', '--next', '先查对象状态')
        # 模拟仅保留 Python 的独立进程，业务凭据、Git CLI、Docker 和网络工具均不可用。
        Path('secrets.toml').unlink()
        Path('bin').mkdir()
        Path('bin/python3').symlink_to(sys.executable)

        def inventory():
            return {p: (p.stat().st_mtime_ns, p.stat().st_size) for p in Path('.').rglob('*')}

        before = inventory()
        p = subprocess.run(['./ops', 'resume'], env={'PATH': str(Path('bin').resolve())},
                           text=True, capture_output=True, check=True)
        self.assertEqual(inventory(), before)
        for detail in ('node02', 'H running high', 'executing', 'TEST-01', '先查对象状态', '不得重复执行'):
            self.assertIn(detail, p.stdout)

    def test_migration_and_missing_both_layers(self):
        Path('services.toml').write_text('[server] # v1\nid = "node02"\ninterface = "eth0"\n[services]\n')
        Path('secrets.toml').write_text('# example only\n')
        Path('secrets.toml').chmod(0o600)
        self.ops('init')
        self.assertIn('standalone', self.ops('resume'))
        self.assertEqual(Path('secrets.toml').read_text(), '# example only\n')
        j.LIVE.parent.rename('quarantined')
        j.SNAPSHOT.rename('historical.json')
        self.ops('init', fail=True)
        self.assertFalse(j.LIVE.parent.exists())

    def test_missing_and_corrupt_live_never_silently_reset(self):
        self.running()
        previous = j.PREVIOUS.read_bytes()
        j.LIVE.write_bytes(b'{')
        self.assertIn('previous.json 版本 2', self.ops('resume', fail=True))
        self.ops('init', fail=True)
        self.ops('memory', 'restore', '--reconciled', fail=True)
        self.assertEqual(j.PREVIOUS.read_bytes(), previous)
        j.LIVE.unlink()
        self.ops('init', fail=True)
        self.assertFalse(j.LIVE.exists())

    def test_durable_replace_failure_keeps_valid_live(self):
        self.running()
        before = j.LIVE.read_bytes()
        with patch('scripts.journal.os.replace', side_effect=OSError):
            with self.assertRaises(OSError):
                j.write(j.LIVE, j.empty(j.identity(model.load('services.toml')['server'])))
        self.assertEqual(j.LIVE.read_bytes(), before)
        self.ops('memory', 'check')

    def test_restore_snapshot_only_after_reconciliation(self):
        self.running()
        self.ops('checkpoint', 'save', '01', '--note', '已核对样例', '--next', '查数量')
        self.ops('memory', 'snapshot', '--reviewed')
        j.LIVE.parent.rename('quarantined')
        self.ops('init', fail=True)
        history = self.ops('resume', fail=True)
        self.assertIn('仅供历史核对', history)
        self.assertIn('已核对样例', history)
        self.ops('memory', 'restore', '--reconciled')
        self.assertIn('查数量', self.ops('checkpoint'))
        self.ops('task', 'verify', '01')
        self.assertIn('verifying', self.ops('resume'))

    def test_cross_instance_and_corrupt_state_rejected(self):
        self.new()
        j.write(j.LIVE, j.empty(j.identity({'id': 'node02', 'memory_id': 'a' * 32})))
        self.ops('memory', 'check', fail=True)
        j.write(j.LIVE, j.empty(j.identity({'id': 'node03', 'memory_id': 'a' * 32})))
        self.ops('resume', fail=True)
        j.LIVE.write_bytes(j.SNAPSHOT.read_bytes().replace(b'node02', b'node03'))
        self.assertIn('校验失败', self.ops('resume', fail=True))

    def test_locks_and_stale_revision(self):
        self.new()
        self.add()
        self.ops('task', 'ready', '01', '--expect', '0', fail=True)
        # 生产入口持有目录锁，不是文件锁。
        fd = os.open('.', os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.assertIn('已有其他', self.ops('task', 'ready', '01', fail=True))
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.ops('task', 'ready', '01', '--expect', '1')

    def test_live_and_missing_job_never_infer_success(self):
        self.running()
        with subprocess.Popen(['python3', '-B', '-c', 'input()'], stdin=subprocess.PIPE) as worker:
            self.ops('jobs', 'add', 'demo', '01', '--pid', str(worker.pid), '--probe', '核对数量')
            self.assertIn('仍在', self.ops('jobs'))
            self.ops('jobs', 'close', 'demo', '--outcome', 'done', '--evidence', '测试', fail=True)
            worker.communicate(b'go\n', timeout=5)
        self.assertIn('不代表成功', self.ops('resume'))
        self.ops('task', 'verify', '01', fail=True)
        self.ops('memory', 'snapshot', '--reviewed', fail=True)
        self.ops('jobs', 'close', 'demo', '--outcome', 'done', '--evidence', '核对通过')
        self.ops('task', 'verify', '01')

    def test_sensitive_input_and_staged_content(self):
        self.new()
        sample = 'password=' + 'not-a-real-value'
        self.assertNotIn(sample, self.ops('task', 'add', '01', sample, '--accept', '测试', fail=True))
        self.assertNotIn(sample, j.LIVE.read_text())
        subprocess.run(['git', 'add', str(j.SNAPSHOT), 'services.toml'], check=True)
        self.ops('memory', 'check', '--staged')
        Path('project').mkdir()
        Path('project/notes.md').write_text(sample)
        subprocess.run(['git', 'add', 'project'], check=True)
        Path('project/notes.md').write_text('已脱敏')
        self.assertNotIn(sample, self.ops('memory', 'check', '--staged', fail=True))
        subprocess.run(['git', 'check-ignore', '-q', str(j.LIVE)], check=True)
        subprocess.run(['git', 'add', '-f', str(j.LIVE)], check=True)
        with self.assertRaisesRegex(ValueError, '已跟踪'):
            runtime.delivery()

    def test_symlink_and_unsafe_modes(self):
        j.LIVE.parent.symlink_to('absent', target_is_directory=True)
        self.ops('init', '--id', 'node02', fail=True)
        self.assertFalse(Path('absent').exists())
        j.LIVE.parent.unlink()
        self.new()
        j.LIVE.chmod(0o644)
        self.ops('resume', fail=True)
        j.LIVE.chmod(0o600)
        j.PREVIOUS.symlink_to('absent')
        self.ops('task', 'add', '01', '样例', '--accept', '核对', fail=True)
        self.assertFalse((j.PREVIOUS.parent / 'absent').exists())
