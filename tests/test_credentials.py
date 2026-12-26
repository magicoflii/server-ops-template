"""凭据导入/恢复隔离测试。未安装 age 时只模拟子进程边界，不在产品中降级。"""

import contextlib
import io
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from scripts import credentials as creds


PROVIDER = '''[server]
id = "spark01"
[services.inference.auth]
type = "bearer"
fields = ["token"]
[services.inference.auth.credentials]
default = "通用"
knowledge = "知识库"
'''
CLIENT = '''[server]
id = "cpu01"
[services.app.dependencies.llm]
server = "spark01"
service = "inference"
credential = "knowledge"
[services.batch.dependencies.llm]
server = "spark01"
service = "inference"
'''
SCHEMA = '''# 保留原注释
[remote.spark01.inference.default]
token = ""  # 单行注释
[remote.spark01.inference.knowledge]
token = '' # 保留
'''
KEY = 'age1' + 'a' * 58
EXAMPLE = Path('secrets.example.toml')
PLAIN = Path('secrets.toml')
SNAPSHOT = Path('import/spark01')
IDENTITY = Path('import/age.key')


def private(path, data):
    path.write_text(data, encoding='utf-8')
    path.chmod(0o600)


class CredentialsTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(contextlib.chdir(self.enterContext(tempfile.TemporaryDirectory())))
        self.log = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.catalog = tomllib.loads(CLIENT)
        SNAPSHOT.mkdir(parents=True)
        private(IDENTITY, 'test identity')
        Path('age.pub').write_text(KEY)
        EXAMPLE.write_text(SCHEMA)
        private(PLAIN, SCHEMA)

    def snapshot(self):
        shutil.copy('age.pub', SNAPSHOT)
        with contextlib.chdir(SNAPSHOT):
            Path('services.toml').write_text(PROVIDER)
            EXAMPLE.write_text('[local.inference.default]\ntoken=""\n[local.inference.knowledge]\ntoken=""\n')
            private(PLAIN, '[local.inference.default]\ntoken="fake-default"\n'
                    '[local.inference.knowledge]\ntoken="fake-文\\n\\\"\\\\#"\n'
                    '[local.inference.admin]\ntoken="never-export"\n'
                    '[remote.other.service.default]\ntoken="never-export"\n')
            creds.run('backup', tomllib.loads(PROVIDER))
            PLAIN.unlink()

    def fake_age(self):
        blobs = {}

        def emulate(cmd, *, input, capture_output):
            self.assertTrue(capture_output)
            if cmd[1] == '-r':
                ciphertext = b'age-encryption.org/v1\n' + str(len(blobs)).encode()
                blobs[ciphertext] = input
                result = ciphertext
            else:
                self.assertEqual(cmd, ['age', '-d', '-i', 'import/age.key'])
                result = blobs[input]
            return subprocess.CompletedProcess(cmd, 0, result, b'')

        mock = self.enterContext(patch('subprocess.run', side_effect=emulate))
        self.snapshot()
        mock.reset_mock()
        return mock

    def test_offline_no_credentials_and_local_dependency(self):
        catalog = tomllib.loads('[server]\nid="cpu01"\n[services.db]\nruntime="systemd"\n'
                               '[services.web]\nruntime="compose"\n[services.web.dependencies.db]\n'
                               'server="cpu01"\nservice="db"\nauth="none"\n')
        EXAMPLE.write_text('# 尚无凭据')
        private(PLAIN, '')
        creds.check(catalog)
        with self.assertRaises(ValueError):
            creds.check(self.catalog)
        auth = catalog['services']['db']['auth'] = tomllib.loads(PROVIDER)['services']['inference']['auth']
        auth['credentials'] = {'default': '通用'}
        dep = catalog['services']['web']['dependencies']['db']
        del dep['auth']
        EXAMPLE.write_text('[local.db.default]\ntoken=""')
        with self.assertRaisesRegex(ValueError, 'local.db.default'):
            creds.check(catalog)
        private(PLAIN, '[local.db.default]\ntoken="fake-local"')
        creds.check(catalog)
        PLAIN.chmod(0o644)
        with self.assertRaisesRegex(ValueError, '权限'):
            creds.check(catalog)

    def test_import_preserves_comments_reuses_source_and_checks_offline(self):
        age = self.fake_age()
        private(PLAIN, SCHEMA + '[local.web.admin]\nuser = "unrelated"\n')
        with patch('builtins.input', return_value='yes'):
            creds.run('import', self.catalog)
        self.assertEqual(age.call_count, 1)
        text = PLAIN.read_text()
        self.assertIn('token = "fake-default"  # 单行注释', text)
        self.assertIn('# 保留原注释', text)
        self.assertIn('# 保留', text)
        self.assertIn('unrelated', text)
        self.assertNotIn('never-export', text)
        self.assertNotIn('fake-', self.log.getvalue())
        self.assertEqual(tomllib.loads(text)['remote']['spark01']['inference']['knowledge']['token'], 'fake-文\n"\\#')
        self.assertEqual(PLAIN.stat().st_mode & 0o777, 0o600)
        with patch('os.replace', side_effect=AssertionError):
            creds.run('import', self.catalog, yes=True)
        Path('import').rename('not-in-use')
        Path('age.pub').unlink()
        creds.check(self.catalog)

    def test_missing_table_field_and_empty_file(self):
        self.fake_age()
        for initial in ('', '# 头部\n[remote.spark01.inference.default]\n'):
            private(PLAIN, initial)
            creds.run('import', self.catalog, yes=True)
            creds.check(self.catalog)

    def test_conflict_nonstandard_and_failed_write_are_atomic(self):
        self.fake_age()
        for initial in (SCHEMA.replace('""', '"fake-old"'), SCHEMA.replace('token = ""', '"token" = ""')):
            private(PLAIN, initial)
            with self.assertRaises(ValueError) as err:
                creds.run('import', self.catalog, yes=True)
            self.assertNotIn('fake-', str(err.exception))
            self.assertEqual(PLAIN.read_text(), initial)
        private(PLAIN, SCHEMA)
        with patch('os.replace', side_effect=OSError('fake-error')), self.assertRaises(ValueError) as err:
            creds.run('import', self.catalog, yes=True)
        self.assertNotIn('fake-', str(err.exception))
        self.assertEqual(PLAIN.read_text(), SCHEMA)
        self.assertFalse(list(Path('.').glob('.secrets.*')))

    def test_bad_toml_and_nonempty_template_do_not_leak(self):
        for raw in ('token="fake-invalid"\nx=not_toml', SCHEMA.replace('""', '"fake-key"')):
            EXAMPLE.write_text(raw)
            with self.assertRaises(ValueError) as err:
                creds.check(self.catalog)
            self.assertNotIn('fake-', str(err.exception) + self.log.getvalue())

    def test_broken_second_source_never_commits_first_source(self):
        self.fake_age()
        shutil.copytree(SNAPSHOT, 'import/spark02')
        Path('import/spark02/services.toml').write_text(PROVIDER.replace('spark01', 'spark02'))
        self.catalog['services']['batch']['dependencies']['llm']['server'] = 'spark02'
        EXAMPLE.write_text(SCHEMA.replace('spark01.inference.default', 'spark02.inference.default'))
        private(PLAIN, '')
        with self.assertRaisesRegex(ValueError, '来源设备'):
            creds.run('import', self.catalog, yes=True)
        self.assertEqual(PLAIN.read_bytes(), b'')

    def test_validate_scope_before_decryption_and_require_consent(self):
        age = self.fake_age()
        with patch('builtins.input', return_value='N'), self.assertRaisesRegex(ValueError, '取消'):
            creds.run('import', self.catalog)
        for broken in (PROVIDER.replace('spark01', 'spark02'), PROVIDER.replace('knowledge', 'other'),
                       PROVIDER.replace('"token"', '"token", "other"')):
            (SNAPSHOT / 'services.toml').write_text(broken)
            with self.assertRaises(ValueError):
                creds.run('import', self.catalog, yes=True)
        (SNAPSHOT / 'services.toml').write_text(PROVIDER)
        (SNAPSHOT / 'age.pub').write_text(KEY.replace('a' * 58, 'c' * 58))
        with self.assertRaisesRegex(ValueError, '公钥'):
            creds.run('import', self.catalog, yes=True)
        shutil.copy('age.pub', SNAPSHOT)
        IDENTITY.chmod(0o644)
        with self.assertRaisesRegex(ValueError, '权限'):
            creds.run('import', self.catalog, yes=True)
        IDENTITY.chmod(0o600)
        (SNAPSHOT / 'secrets.toml.age').unlink()
        (SNAPSHOT / 'secrets.toml.age').symlink_to(PLAIN.resolve())
        with self.assertRaisesRegex(ValueError, '链接'):
            creds.run('import', self.catalog, yes=True)
        age.assert_not_called()

    def test_restore_rejects_wrong_machine_and_age_failure(self):
        age = self.fake_age()
        shutil.copy(SNAPSHOT / 'secrets.toml.age', '.')
        with self.assertRaisesRegex(ValueError, '来源设备'):
            creds.run('restore', self.catalog, yes=True)
        self.assertEqual(PLAIN.read_text(), SCHEMA)
        age.side_effect = FileNotFoundError()
        with self.assertRaisesRegex(ValueError, '找不到 age'):
            creds.run('restore', self.catalog, yes=True)
        age.side_effect = None
        age.return_value = subprocess.CompletedProcess([], 1, b'fake-output', b'fake-error')
        with self.assertRaises(ValueError) as err:
            creds.run('restore', self.catalog, yes=True)
        self.assertNotIn('fake-', str(err.exception) + self.log.getvalue())
        self.assertEqual(PLAIN.read_text(), SCHEMA)

    def roundtrip(self):
        creds.run('import', self.catalog, yes=True)
        before = PLAIN.read_bytes()
        creds.run('backup', self.catalog, yes=True)
        self.assertNotIn(b'fake-default', Path('secrets.toml.age').read_bytes())
        PLAIN.unlink()
        creds.run('restore', self.catalog, yes=True)
        self.assertEqual(PLAIN.read_bytes(), before)
        creds.check(self.catalog)

    def test_backup_and_restore(self):
        self.fake_age()
        self.roundtrip()

    @unittest.skipUnless(shutil.which('age') and shutil.which('age-keygen'), '缺少 age 或 age-keygen')
    def test_native_age(self):
        IDENTITY.unlink()
        subprocess.run(['age-keygen', '-o', str(IDENTITY)], check=True, capture_output=True)
        public = subprocess.check_output(['age-keygen', '-y', str(IDENTITY)])
        Path('age.pub').write_bytes(public)
        self.snapshot()
        self.roundtrip()
