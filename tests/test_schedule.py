"""Scheduled sync must retain safe diagnostics and recover from transient failures."""
import errno
import importlib.util
import json
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('scheduled_sync', ROOT/'scripts/scheduled_sync.py')
scheduled = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scheduled)


class ScheduledSync(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='moze-schedule-test-')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root/'source'
        self.source.mkdir()
        self.data = self.root/'data'

    def run_sync(self):
        return scheduled.run_scheduled(self.source, self.data, 'node', retry_delay=0)

    def read_status(self):
        return json.loads((self.data/'sync-status.json').read_text())

    def test_transient_failure_retries_and_retains_safe_cause(self):
        def attempt(*args, progress, **kwargs):
            progress('source_read')
            if mock.call_count == 1:
                raise OSError(errno.ETIMEDOUT, 'PRIVATE SOURCE PATH AND NOTE')
            return {'status': 'updated', 'backup_time': '2026-01-02T12:00:00',
                    'sha256': 'a'*64, 'counts': {'PRIVATE COLLECTION': 99}}
        with patch.object(scheduled, 'sync', side_effect=attempt) as mock:
            result = self.run_sync()
        self.assertTrue(result['ok'])
        self.assertEqual(mock.call_count, 2)
        saved = self.read_status()
        self.assertEqual(saved['attempt'], 2)
        self.assertEqual(saved['backup_time'], '2026-01-02T12:00:00')
        self.assertEqual(saved['recovered_from']['phase'], 'source_read')
        self.assertEqual(saved['recovered_from']['errno'], errno.ETIMEDOUT)
        self.assertNotIn('PRIVATE', json.dumps(saved))
        self.assertEqual(stat.S_IMODE((self.data/'sync-status.json').stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.data.stat().st_mode), 0o700)

    def test_permanent_failure_is_not_retried_and_preserves_last_success(self):
        with patch.object(scheduled, 'sync', return_value={
                'status': 'unchanged', 'backup_time': '2026-01-01T12:00:00', 'sha256': '0'*64}):
            self.run_sync()
        successful = self.read_status()['last_success']
        def fail(*args, progress, **kwargs):
            progress('validation')
            raise ValueError('Unsupported MOZE Realm schema version')
        with patch.object(scheduled, 'sync', side_effect=fail) as mock:
            result = self.run_sync()
        self.assertFalse(result['ok'])
        self.assertEqual(mock.call_count, 1)
        saved = self.read_status()
        self.assertEqual(saved['last_success'], successful)
        self.assertEqual(saved['error']['reason'], 'unsupported_schema')
        self.assertEqual(saved['error']['phase'], 'validation')

    def test_retries_are_bounded_and_unknown_error_text_is_not_saved(self):
        with patch.object(scheduled, 'sync', side_effect=OSError(errno.EIO, 'PRIVATE DATA')) as mock:
            self.assertFalse(self.run_sync()['ok'])
        self.assertEqual(mock.call_count, 3)
        self.assertEqual(self.read_status()['status'], 'failed')
        with patch.object(scheduled, 'sync', side_effect=ValueError('PRIVATE DATA')) as mock:
            self.assertFalse(self.run_sync()['ok'])
        self.assertEqual(mock.call_count, 1)
        self.assertNotIn('PRIVATE', (self.data/'sync-status.json').read_text())

    def test_rejects_status_symlink_without_overwriting_target(self):
        self.data.mkdir()
        target = self.root/'untouched'
        target.write_text('keep')
        (self.data/'sync-status.json').symlink_to(target)
        with patch.object(scheduled, 'sync') as mock:
            with self.assertRaises(ValueError):
                self.run_sync()
        mock.assert_not_called()
        self.assertEqual(target.read_text(), 'keep')

    def test_real_import_recovers_from_mirror_io_error_without_reimport(self):
        subprocess.run(['node', str(ROOT/'tests/make-fixture.mjs'), str(self.root)],
                       check=True, capture_output=True, timeout=30)
        backup = self.source/'MOZE_4.0_2026-01-01_12:00:00.zip'
        with zipfile.ZipFile(backup, 'w') as archive:
            archive.write(self.root/'1.realm', 'moze.realm')
        original_hash = scheduled.importer.digest(backup)
        mirror = self.root/'mirror'
        original_copy = scheduled.importer.atomic_copy
        failures = 0
        def copy(source, target):
            nonlocal failures
            if target.parent == mirror.resolve() and failures == 0:
                failures += 1
                raise OSError(errno.ETIMEDOUT, 'synthetic mirror timeout')
            return original_copy(source, target)
        with patch.object(scheduled.importer, 'atomic_copy', side_effect=copy), \
                patch.object(scheduled.importer, 'build', wraps=scheduled.importer.build) as build:
            result = scheduled.run_scheduled(self.source, self.data, 'node', mirror, retry_delay=0)
        self.assertTrue(result['ok'])
        self.assertEqual(result['attempt'], 2)
        self.assertEqual(result['recovered_from']['phase'], 'mirror')
        self.assertEqual(build.call_count, 1)
        self.assertEqual(scheduled.importer.digest(backup), original_hash)
        self.assertEqual(scheduled.importer.digest(mirror/(result['sha256']+'.sqlite3')),
                         scheduled.importer.digest(self.data/'finance.sqlite3'))
        self.assertEqual(self.read_status()['sha256'], original_hash)


if __name__ == '__main__':
    unittest.main()
