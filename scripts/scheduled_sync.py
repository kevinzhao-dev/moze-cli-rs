#!/usr/bin/env python3
"""Run the validated importer with bounded retries and private, redacted status."""
import argparse
import datetime as dt
import errno
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('moze_sync', ROOT/'converter/sync.py')
importer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(importer)
sync = importer.sync


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def failure(error, phase):
    # Never persist exception messages, command arguments, paths, or source data.
    known = {
        'Newest iCloud backup is not downloaded': ('source_not_downloaded', True),
        'No downloaded MOZE 4 backups found': ('no_downloaded_backups', True),
        'Source changed during read; retry later': ('source_changed', True),
        'Unsupported MOZE Realm schema version': ('unsupported_schema', False),
        'Refusing source rollback': ('source_rollback', False),
        'Same timestamp has different backup contents': ('source_timestamp_conflict', False),
    }
    result = {'phase': phase, 'reason': 'validation_failed', 'retryable': False}
    if isinstance(error, OSError):
        result.update(reason='io_error', errno=error.errno,
                      retryable=error.errno in {errno.EAGAIN, errno.EBUSY, errno.EIO,
                                               errno.ETIMEDOUT, errno.ENOENT, errno.ESTALE})
    elif isinstance(error, subprocess.TimeoutExpired):
        result.update(reason='export_timeout', retryable=True)
    elif isinstance(error, subprocess.CalledProcessError):
        result.update(reason='export_failed', exit_code=error.returncode)
    elif isinstance(error, ValueError):
        reason, retryable = known.get(str(error), ('validation_failed', False))
        result.update(reason=reason, retryable=retryable)
    else:
        result['reason'] = 'unexpected_failure'
    return result


def save_status(path, value):
    fd, temporary = tempfile.mkstemp(prefix='.sync-status-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w') as out:
            json.dump(value, out)
            out.write('\n')
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def last_success(path):
    try:
        value = json.loads(path.read_text())['last_success']
        for field in ('at', 'backup_time'):
            dt.datetime.fromisoformat(value[field])
        if re.fullmatch(r'[0-9a-f]{64}', value['sha256']):
            return {key: value[key] for key in ('at', 'backup_time', 'sha256')}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def run_scheduled(source, data, node, mirror=None, *, attempts=3, retry_delay=60):
    source, data = source.resolve(), data.resolve()
    mirror = mirror.resolve() if mirror else None
    importer.validate_paths(source, data, mirror)
    importer.private_dir(data)
    path = data/'sync-status.json'
    if path.is_symlink():
        raise ValueError('Invalid status path')
    saved = {'version': 1, 'started_at': now(), 'last_success': last_success(path)}
    recovered_from = None
    for attempt in range(1, attempts + 1):
        phase = 'starting'
        def progress(value):
            nonlocal phase
            phase = value
        saved.update(status='running', attempt=attempt)
        saved.pop('finished_at', None)
        save_status(path, saved)
        try:
            result = sync(source, data, node, mirror, progress=progress)
        except Exception as error:
            detail = failure(error, phase)
            retry = detail['retryable'] and attempt < attempts
            saved.update(ok=False, status='retrying' if retry else 'failed',
                         finished_at=now(), error=detail)
            save_status(path, saved)
            if not retry:
                return saved
            recovered_from = detail
            time.sleep(retry_delay)
        else:
            saved.pop('error', None)
            saved.update(ok=True, status=result['status'], finished_at=now(),
                         backup_time=result['backup_time'], sha256=result['sha256'])
            saved['last_success'] = {'at': saved['finished_at'],
                                    'backup_time': result['backup_time'], 'sha256': result['sha256']}
            if recovered_from:
                saved['recovered_from'] = recovered_from
            save_status(path, saved)
            return saved


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path.home()/'Library/Mobile Documents/iCloud~amoos~Tally4/Documents')
    parser.add_argument('--data-dir', type=Path, default=Path.home()/'Library/Application Support/moze-rs')
    parser.add_argument('--mirror', type=Path)
    args = parser.parse_args()
    try:
        result = run_scheduled(args.source, args.data_dir, os.environ.get('MOZE_NODE', 'node'), args.mirror)
    except Exception as error:
        result = {'ok': False, 'status': 'failed', 'error': failure(error, 'status_setup')}
    print(json.dumps(result))
    raise SystemExit(0 if result['ok'] else 1)


if __name__ == '__main__':
    main()
