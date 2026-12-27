"""Docker-free recovery contracts, failure cleanup and signed-URL redaction.

Run: python3 -B -m unittest discover -s tests
All credential-like fixture values are generated at test time.
"""
from datetime import datetime, timezone, timedelta
import argparse
import base64
import contextlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import ssl
import stat
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import urllib.parse
import uuid

spec = importlib.util.spec_from_file_location('recovery', Path(__file__).parents[1] / 'backup-restore.py')
recovery = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recovery)
NOW = datetime(2026, 11, 30, 12, tzinfo=timezone.utc)


def setUpModule():
    unittest.enterModuleContext(patch.object(recovery, '_utcnow', return_value=NOW))


def public_key():
    return 'age1' + ''.join(secrets.choice('023456789acdefghjklmnpqrstuvwxyz') for _ in range(58))


def signed_url(**changes):
    query = {'sv': '2023-11-03', 'sr': 'c', 'sp': 'cw', 'spr': 'https',
             'skoid': str(__import__('uuid').uuid4()), 'sktid': str(__import__('uuid').uuid4()),
             'skt': (NOW - timedelta(minutes=1)).isoformat(),
             'ske': (NOW + timedelta(days=6)).isoformat(),
             'se': (NOW + timedelta(days=5)).isoformat(),
             'sks': 'b', 'skv': '2023-11-03',
             'sig': __import__('base64').b64encode(secrets.token_bytes(32)).decode()}
    query.update(changes)
    return 'https://storage.example.test/recovery?' + urllib.parse.urlencode(query)


class ArgumentTests(unittest.TestCase):
    def test_backup_defaults_and_local_target(self):
        args = recovery.parser().parse_args(['backup'])
        self.assertEqual(args.env_file, Path('/etc/paperclip-hermes/backup.env'))
        self.assertEqual(args.project, 'paperclip-hermes')
        args = recovery.parser().parse_args(['backup', '--recipient', public_key(), '--local-dir', '/tmp/upload'])
        self.assertEqual(args.local_dir, Path('/tmp/upload'))

    def test_restore_requires_fenced_flag_before_any_work(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as error:
            recovery.parser().parse_args(['restore', '--archive', 'backup.age', '--identity', 'key', '--target', 'new'])
        self.assertEqual(error.exception.code, 2)
        with patch.object(recovery, 'private_file') as private, patch.object(recovery, 'run') as run:
            with self.assertRaisesRegex(recovery.RecoveryError, '--fenced'):
                recovery.restore(SimpleNamespace(fenced=False))
            private.assert_not_called()
            run.assert_not_called()

    def test_rejects_unknown_options_and_private_recipient(self):
        for args in (['backup', '--unknown'], ['backup', '--recipient', 'AGE-SECRET-KEY-' + secrets.token_hex(32)],
                     ['backup', '--project', '../existing']):
            with self.subTest(option=args[:2]), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.parser().parse_args(args)


class SasTests(unittest.TestCase):
    def test_delegation_sas_cw_uses_unique_blob_path(self):
        for extra in ({'sp': 'cw'},):
            container = recovery.sas_url(signed_url(**extra))
            result = recovery.blob_url(container, 'unique.tar.age')
            self.assertIn('/recovery/unique.tar.age?', result)
            self.assertEqual(result.split('?', 1)[1], container.query)

    def test_rejects_broad_permissions_malformed_or_non_container_urls(self):
        bad = [signed_url(sp='c'), signed_url(sp='r'), signed_url(sp='rcwl'), signed_url(sp=''), signed_url(si=''),
               signed_url(sr='b'), signed_url(spr='https,http'), signed_url().replace('https:', 'http:'),
               signed_url().replace('/recovery?', '/recovery/blob?'), signed_url() + '&sp=cw&sp=cw',
               signed_url().replace('storage.example.test', 'user:password@storage.example.test')]
        for value in bad:
            signature = value.split('sig=')[1].split('&')[0]
            with self.subTest(case=bad.index(value)), self.assertRaises(recovery.RecoveryError) as error:
                recovery.sas_url(value)
            self.assertNotIn(signature, str(error.exception))

    def test_put_streams_ciphertext_and_never_logs_signed_url_on_error(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'encrypted.age'
            archive.write_bytes(secrets.token_bytes(128))
            value = signed_url()
            opener = MagicMock()
            opener.open.side_effect = urllib.error.HTTPError(value, 403, value, {}, None)
            with patch.object(recovery.urllib.request, 'build_opener', return_value=opener), \
                 contextlib.redirect_stdout(io.StringIO()) as output, \
                 contextlib.redirect_stderr(io.StringIO()) as errors, \
                 self.assertRaises(recovery.RecoveryError) as failure:
                recovery.upload(recovery.sas_url(value), archive, 'unique.age')
            self.assertNotIn(value, str(failure.exception) + output.getvalue() + errors.getvalue())
            self.assertNotIn(value.split('sig=')[1], str(failure.exception))
            request = opener.open.call_args.args[0]
            self.assertEqual(request.method, 'PUT')
            self.assertEqual(request.get_header('If-none-match'), '*')
            self.assertEqual(request.get_header('X-ms-blob-type'), 'BlockBlob')
            self.assertEqual(request.get_header('Content-length'), '128')
            self.assertTrue(request.data.closed)

    def test_large_upload_commits_blocks_conditionally(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'cipher.age'
            archive.write_bytes(secrets.token_bytes(13))
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.status = 201
            with patch.object(recovery.urllib.request, 'build_opener', return_value=opener), \
                 patch.object(recovery, 'SINGLE_PUT_LIMIT', 4), patch.object(recovery, 'BLOCK_SIZE', 5):
                recovery.upload(recovery.sas_url(signed_url()), archive, 'new.age')
            requests = [call.args[0] for call in opener.open.call_args_list]
            self.assertEqual(len(requests), 4)
            self.assertTrue(all('&comp=block&blockid=' in req.full_url for req in requests[:-1]))
            self.assertTrue(requests[-1].full_url.endswith('&comp=blocklist'))
            self.assertEqual(requests[-1].get_header('If-none-match'), '*')
            self.assertEqual(requests[-1].data.count(b'<Latest>'), 3)

    def test_unexpected_upload_status_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'cipher.age'
            archive.write_bytes(secrets.token_bytes(16))
            opener = MagicMock()
            opener.open.return_value.__enter__.return_value.status = 202
            with patch.object(recovery.urllib.request, 'build_opener', return_value=opener), \
                 self.assertRaises(recovery.RecoveryError):
                recovery.upload(recovery.sas_url(signed_url()), archive, 'new.age')

    def upload_with(self, responses, size=16, block=None):
        # responses: one item per opener.open call; an int is an HTTP status
        # (201 succeeds, others raise HTTPError), an exception is raised.
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory) / 'cipher.age'
            archive.write_bytes(secrets.token_bytes(size))
            value = signed_url()
            positions = []
            def open_(request, timeout):
                if hasattr(request.data, 'read'):
                    positions.append(request.data.tell())
                    request.data.read()  # as the HTTP client would consume it
                item = responses.pop(0)
                if isinstance(item, BaseException):
                    raise item
                if item != 201:
                    raise urllib.error.HTTPError(request.full_url, item, value, {}, None)
                response = MagicMock()
                response.__enter__.return_value.status = item
                return response
            opener = MagicMock()
            opener.open.side_effect = open_
            limits = {} if block is None else {'SINGLE_PUT_LIMIT': block - 1, 'BLOCK_SIZE': block}
            with patch.object(recovery.urllib.request, 'build_opener', return_value=opener), \
                 patch.object(recovery.time, 'sleep') as sleep, \
                 contextlib.ExitStack() as stack:
                for name, limit in limits.items():
                    stack.enter_context(patch.object(recovery, name, limit))
                try:
                    recovery.upload(recovery.sas_url(value), archive, 'new.age')
                    error = None
                except recovery.RecoveryError as failure:
                    error = failure
                    self.assertNotIn(value.split('sig=')[1], str(failure))
            self.positions = positions
            return opener.open.call_args_list, sleep.call_args_list, error

    def test_transient_failures_are_retried_with_backoff(self):
        for transient in (503, 429, 408, urllib.error.URLError('down'), TimeoutError(),
                          ssl.SSLEOFError(), http.client.IncompleteRead(b''),
                          http.client.BadStatusLine('')):
            with self.subTest(transient=repr(transient)):
                calls, sleeps, error = self.upload_with([transient, transient, 201])
                self.assertIsNone(error)
                self.assertEqual(len(calls), 3)
                self.assertEqual([call.args[0] for call in sleeps], [2, 4])
                # The streamed body is rewound for every attempt.
                self.assertEqual(self.positions, [0, 0, 0])

    def test_transport_errors_carrying_the_url_are_retried_and_never_rendered(self):
        # A TLS or HTTP-protocol error can embed the signed URL in its text.
        value = signed_url()
        failures = [ssl.SSLEOFError(value), http.client.IncompleteRead(value.encode()),
                    http.client.BadStatusLine(value), ConnectionResetError(value), OSError(value)]
        calls, _, error = self.upload_with(failures)
        self.assertEqual(len(calls), 1 + recovery.RETRIES)
        self.assertIsInstance(error, recovery.RecoveryError)
        self.assertNotIn(value.split('sig=')[1], str(error))

    def test_retries_stop_after_four_and_fail(self):
        calls, sleeps, error = self.upload_with([500] * 6)
        self.assertIsInstance(error, recovery.RecoveryError)
        self.assertEqual(len(calls), 1 + recovery.RETRIES)
        self.assertEqual(len(sleeps), recovery.RETRIES)

    def test_permanent_status_is_not_retried(self):
        for status in (400, 403, 404, 409, 412):
            with self.subTest(status=status):
                calls, _, error = self.upload_with([status, 201])
                self.assertIsInstance(error, recovery.RecoveryError)
                self.assertEqual(len(calls), 1)

    def test_retried_conditional_conflict_fails_as_uncertain(self):
        # Put Blob and Put Block List carry If-None-Match: a conflict after a
        # lost response may be our own success; never report either outcome.
        for status in (409, 412):
            with self.subTest(single=status):
                _, _, error = self.upload_with([TimeoutError(), status])
                self.assertIn('uncertain', str(error))
            with self.subTest(blocklist=status):
                calls, _, error = self.upload_with([201, 201, 201, 504, status], size=13, block=5)
                self.assertIn('uncertain', str(error))
                self.assertTrue(calls[-1].args[0].full_url.endswith('&comp=blocklist'))

    def test_block_retry_resends_same_block(self):
        calls, _, error = self.upload_with([503, 201, 201, 201, 201], size=13, block=5)
        self.assertIsNone(error)
        urls = [call.args[0].full_url for call in calls]
        self.assertEqual(urls[0], urls[1])
        self.assertEqual(calls[0].args[0].data, calls[1].args[0].data)

    def test_redirects_are_refused(self):
        self.assertIsNone(recovery.NoRedirect().redirect_request(None, None, 307, '', {}, 'https://other.test'))

    def test_settings_are_literal_and_outside_kit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = root / 'backup.env'
            key = public_key()
            settings.write_text('BACKUP_AGE_RECIPIENT=' + key + '\nBACKUP_CONTAINER_SAS_URL=' + signed_url() + '\n')
            with patch.object(recovery, 'private_stat'), patch.object(recovery, 'private_directory'):
                self.assertEqual(recovery.backup_settings(settings, root / 'kit')[0], key)
                with self.assertRaisesRegex(recovery.RecoveryError, 'outside'):
                    recovery.backup_settings(settings, root)
                settings.write_text('BACKUP_AGE_RECIPIENT=$(command)\n')
                with self.assertRaises(recovery.RecoveryError):
                    recovery.backup_settings(settings, root / 'kit')

    def test_settings_are_checked_and_parsed_from_one_descriptor(self):
        # No second open by path: the owner and mode checks run on fstat of
        # the descriptor the settings are then read from, opened without
        # following a link.
        with tempfile.TemporaryDirectory() as directory:
            settings = Path(directory) / 'backup.env'
            settings.write_text('BACKUP_AGE_RECIPIENT=' + public_key() + '\nBACKUP_CONTAINER_SAS_URL=' + signed_url() + '\n')
            opened, checked = [], []
            real_open, real_fstat = os.open, os.fstat
            def open_(path, flags, *args, **kwargs):
                descriptor = real_open(path, flags, *args, **kwargs)
                opened.append((Path(path), flags, descriptor))
                return descriptor
            def fstat(descriptor):
                checked.append(descriptor)
                return real_fstat(descriptor)
            with patch.object(recovery, 'private_stat') as private, patch.object(recovery, 'private_directory'), \
                 patch.object(recovery.os, 'open', side_effect=open_), \
                 patch.object(recovery.os, 'fstat', side_effect=fstat), \
                 patch.object(Path, 'read_text', side_effect=AssertionError('reopened by path')), \
                 patch.object(Path, 'read_bytes', side_effect=AssertionError('reopened by path')):
                recovery.backup_settings(settings, Path(directory) / 'kit')
            self.assertEqual(len(opened), 1)
            self.assertEqual(opened[0][0], settings)
            self.assertEqual(checked, [opened[0][2]])
            private.assert_called_once()
            if hasattr(os, 'O_NOFOLLOW'):
                self.assertTrue(opened[0][1] & os.O_NOFOLLOW and opened[0][1] & os.O_CLOEXEC)

    def test_private_stat_requires_a_root_owned_private_regular_file(self):
        def info(mode, uid=0):
            return SimpleNamespace(st_mode=mode, st_uid=uid)
        for good in (stat.S_IFREG | 0o600, stat.S_IFREG | 0o400):
            recovery.private_stat(info(good))
        for bad in (info(stat.S_IFREG | 0o644), info(stat.S_IFREG | 0o600, 1000),
                    info(stat.S_IFDIR | 0o700), info(stat.S_IFIFO | 0o600)):
            with self.subTest(bad=bad), self.assertRaises(recovery.RecoveryError):
                recovery.private_stat(bad)

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'requires root file ownership on POSIX')
    def test_settings_refuse_a_link_to_a_valid_private_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            os.chmod(root, 0o700)
            real = root / 'real.env'
            real.write_text('BACKUP_AGE_RECIPIENT=' + public_key() + '\nBACKUP_CONTAINER_SAS_URL=' + signed_url() + '\n')
            real.chmod(0o600)
            recovery.backup_settings(real, root / 'kit')
            link = root / 'backup.env'
            link.symlink_to(real)
            with self.assertRaisesRegex(recovery.RecoveryError, 'links are refused'):
                recovery.backup_settings(link, root / 'kit')

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'requires root file ownership on POSIX')
    def test_private_input_refuses_world_read_and_symlinks(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'settings'
            path.write_text(secrets.token_hex(32))
            path.chmod(0o600)
            recovery.private_file(path)
            path.chmod(0o644)
            with self.assertRaises(recovery.RecoveryError):
                recovery.private_file(path)
            path.chmod(0o600)
            link = path.with_name('link')
            link.symlink_to(path)
            with self.assertRaises(recovery.RecoveryError):
                recovery.private_file(link)


# Issue 83 P-S: sfctl fetch-staged reads a one-blob read SAS and downloads the staged archive.
STAGED_ACCOUNT = 'examplestaging'
STAGED_NAME = 'demo-100-1'
AGE_HEADER = b'age-encryption.org/v1\n'


def read_url(path=None, host=None, **changes):
    query = {'sv': '2023-11-03', 'sr': 'b', 'sp': 'r', 'spr': 'https',
             'skoid': str(uuid.UUID(int=11)), 'sktid': str(uuid.UUID(int=12)),
             'skt': (NOW - timedelta(minutes=1)).isoformat(), 'ske': (NOW + timedelta(hours=1)).isoformat(),
             'se': (NOW + timedelta(hours=1)).isoformat(), 'sks': 'b', 'skv': '2023-11-03',
             'sig': base64.b64encode(secrets.token_bytes(32)).decode()}
    for key, value in changes.items():
        if value is None:
            query.pop(key, None)
        else:
            query[key] = value
    return ('https://' + (host or STAGED_ACCOUNT + '.blob.core.windows.net')
            + (path or '/restore-staging/restore/' + STAGED_NAME) + '?' + urllib.parse.urlencode(query))


class StagedResponse(io.BytesIO):
    def __init__(self, data, status=200, length=None, blob_type='BlockBlob'):
        super().__init__(data)
        self.status = status
        self.headers = http.client.HTTPMessage()
        self.headers['Content-Length'] = str(len(data) if length is None else length)
        if blob_type is not None:
            self.headers['x-ms-blob-type'] = blob_type


class ReadSasTests(unittest.TestCase):
    def test_accepts_one_blob_read_sas(self):
        for value in (read_url(), read_url(host=STAGED_ACCOUNT + '.blob.core.windows.net:443'),
                      read_url(se=(NOW + timedelta(minutes=65)).isoformat(), ske=(NOW + timedelta(minutes=65)).isoformat()),
                      read_url(st=(NOW - timedelta(minutes=5)).isoformat())):
            # Plain loops: pytest without a subtests plugin does not report a failing sub-case.
            self.assertEqual(recovery.read_sas_url(value, STAGED_ACCOUNT, STAGED_NAME), value, value.split('?')[0])

    def test_rejects_every_mutation_without_rendering_the_url(self):
        late = (NOW + timedelta(minutes=66)).isoformat()
        bad = {
            'http': read_url().replace('https:', 'http:'),
            'other account': read_url(host='otherstaging.blob.core.windows.net'),
            'other domain': read_url(host=STAGED_ACCOUNT + '.blob.core.example.test'),
            'uppercase host': read_url(host=STAGED_ACCOUNT.upper() + '.blob.core.windows.net'),
            'port': read_url(host=STAGED_ACCOUNT + '.blob.core.windows.net:444'),
            'userinfo': read_url(host='user:password@' + STAGED_ACCOUNT + '.blob.core.windows.net'),
            'fragment': read_url() + '#fragment-marker',
            'other container': read_url(path='/backups/restore/' + STAGED_NAME),
            'other name': read_url(path='/restore-staging/restore/demo-100-2'),
            'container path': read_url(path='/restore-staging'),
            'trailing slash': read_url(path='/restore-staging/restore/' + STAGED_NAME + '/'),
            'sp rw': read_url(sp='rw'), 'sp w': read_url(sp='w'), 'sp missing': read_url(sp=None),
            'sr c': read_url(sr='c'), 'spr http': read_url(spr='https,http'), 'sks': read_url(sks='o'),
            'sv': read_url(sv='2021-08-06'), 'skv': read_url(skv='2021-08-06'),
            'skoid': read_url(skoid='not-a-guid'), 'sktid': read_url(sktid=''),
            'short sig': read_url(sig=base64.b64encode(secrets.token_bytes(31)).decode()),
            'sig not base64': read_url(sig='%%%'), 'sig missing': read_url(sig=None),
            'si': read_url(si='policy'), 'ss': read_url(ss='b'), 'srt': read_url(srt='o'),
            'unknown field': read_url(sdd='1'), 'duplicate': read_url() + '&sp=r',
            'expired': read_url(se=(NOW - timedelta(seconds=1)).isoformat()),
            'too long': read_url(se=late, ske=late), 'se after ske': read_url(ske=(NOW + timedelta(minutes=30)).isoformat()),
            'skt in future': read_url(skt=(NOW + timedelta(minutes=1)).isoformat()),
            'st in future': read_url(st=(NOW + timedelta(minutes=1)).isoformat()),
            'bad timestamp': read_url(se='tomorrow'), 'empty': '', 'not a string': None,
        }
        for case, value in bad.items():
            with self.assertRaises(recovery.RecoveryError, msg=case) as error:
                recovery.read_sas_url(value, STAGED_ACCOUNT, STAGED_NAME)
            message = str(error.exception)
            self.assertNotIn('fragment-marker', message)
            self.assertNotIn('sig=', message)
            if isinstance(value, str) and 'sig=' in value:
                self.assertNotIn(value.split('sig=')[1].split('&')[0], message)
            self.assertNotIn('blob.core', message)

    def test_rejects_bad_account_and_name_arguments(self):
        for account, name in (('Examplestaging', STAGED_NAME), ('ab', STAGED_NAME), (STAGED_ACCOUNT, 'Demo-100-1'),
                              (STAGED_ACCOUNT, 'demo-100'), (STAGED_ACCOUNT, 'demo-x-1'), (STAGED_ACCOUNT, 'a' * 32 + '-1-1'),
                              (STAGED_ACCOUNT, '../demo-100-1'), (STAGED_ACCOUNT, None)):
            with self.assertRaises(recovery.RecoveryError, msg=(account, name)):
                recovery.read_sas_url(read_url(), account, name)


class DownloadStagedTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / 'restore-staged'
        for name, value in (('STAGED_DIR', self.directory), ('validate_staging_parent', lambda parent: Path(parent)),
                            ('private_directory', lambda path: None)):
            patcher = patch.object(recovery, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.data = AGE_HEADER + secrets.token_bytes(4096)
        self.digest = __import__('hashlib').sha256(self.data).hexdigest()
        self.url = read_url()

    def download(self, responses, digest=None, free=None):
        # responses: one item per opener.open call; a StagedResponse is returned,
        # an int raises HTTPError with that status, an exception is raised.
        requests = []
        def open_(request, timeout):
            requests.append((request, timeout))
            item = responses.pop(0)
            if isinstance(item, BaseException):
                raise item
            if isinstance(item, int):
                raise urllib.error.HTTPError(request.full_url, item, self.url, {}, None)
            return item
        opener = MagicMock()
        opener.open.side_effect = open_
        usage = SimpleNamespace(total=1 << 40, used=0, free=(1 << 40) if free is None else free)
        with patch.object(recovery.urllib.request, 'build_opener', return_value=opener) as build, \
             patch.object(recovery.time, 'sleep') as sleep, \
             patch.object(recovery.shutil, 'disk_usage', return_value=usage), \
             contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()) as errors:
            try:
                result, error = recovery.download_staged(self.url, STAGED_NAME, digest or self.digest), None
            except recovery.RecoveryError as failure:
                result, error = None, failure
        self.requests, self.sleeps, self.build = requests, sleep.call_args_list, build
        rendered = str(error) + output.getvalue() + errors.getvalue()
        self.assertNotIn(self.url.split('sig=')[1].split('&')[0], rendered)
        self.assertNotIn('blob.core', rendered)
        return result, error

    def leftovers(self):
        return sorted(path.name for path in self.directory.iterdir()) if self.directory.exists() else []

    def test_happy_path_streams_hashes_and_places_the_archive(self):
        self.directory.mkdir(mode=0o700)
        (self.directory / 'old-1-1.tar.age').write_bytes(b'crypto-erased')
        (self.directory / 'tmpleftover').write_bytes(b'partial')
        result, error = self.download([StagedResponse(self.data)])
        self.assertIsNone(error)
        final = self.directory / (STAGED_NAME + '.tar.age')
        self.assertEqual(result, {'path': str(final), 'sha256': self.digest, 'size': len(self.data)})
        self.assertEqual(final.read_bytes(), self.data)
        self.assertEqual(final.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.leftovers(), [final.name])
        request, timeout = self.requests[0]
        self.assertEqual((request.get_method(), request.full_url, timeout), ('GET', self.url, 300))
        self.assertEqual(request.get_header('X-ms-version'), '2023-11-03')
        handlers = self.build.call_args.args
        self.assertTrue(any(isinstance(item, recovery.urllib.request.ProxyHandler) and item.proxies == {} for item in handlers))
        self.assertTrue(any(isinstance(item, recovery.NoRedirect) for item in handlers))

    def test_rerun_with_the_placed_archive_makes_no_request(self):
        self.assertIsNone(self.download([StagedResponse(self.data)])[1])
        result, error = self.download([])
        self.assertIsNone(error)
        self.assertEqual(result['size'], len(self.data))
        self.assertEqual(self.requests, [])

    def test_refusals_leave_no_file(self):
        cases = {
            'hash mismatch': ([StagedResponse(self.data)], {'digest': 'f' * 64}, 'hash mismatch', 1),
            'length mismatch': ([StagedResponse(self.data, length=len(self.data) + 10)], {}, None, 1),
            'no age header': ([StagedResponse(b'plain' + self.data)], {}, None, 1),
            'not a block blob': ([StagedResponse(self.data, blob_type='AppendBlob')], {}, None, 1),
            'no blob type': ([StagedResponse(self.data, blob_type=None)], {}, None, 1),
            'empty': ([StagedResponse(b'')], {}, None, 1),
            'status 206': ([StagedResponse(self.data, status=206)], {}, None, 1),
            '403': ([403, StagedResponse(self.data)], {}, None, 1),
            '404': ([404, StagedResponse(self.data)], {}, None, 1),
            'redirect': ([302, StagedResponse(self.data)], {}, None, 1),
            'low disk': ([StagedResponse(self.data)], {'free': 3 * len(self.data) - 1}, None, 1),
            'retries exhausted': ([503] * (recovery.RETRIES + 1), {}, None, recovery.RETRIES + 1),
            'transport errors carrying the URL': ([OSError(self.url)] * (recovery.RETRIES + 1), {}, None, recovery.RETRIES + 1),
        }
        for case, (responses, options, message, calls) in cases.items():
            result, error = self.download(list(responses), **options)
            self.assertIsNone(result, case)
            self.assertIsInstance(error, recovery.RecoveryError, case)
            if message:
                self.assertIn(message, str(error), case)
            self.assertEqual(len(self.requests), calls, case)
            self.assertEqual(self.leftovers(), [], case)

    def test_too_large_is_refused_before_any_write(self):
        with patch.object(recovery, 'BLOCK_SIZE', 4), patch.object(recovery, 'MAX_BLOCKS', 2):
            result, error = self.download([StagedResponse(self.data)])
        self.assertIsInstance(error, recovery.RecoveryError)
        self.assertEqual(self.leftovers(), [])

    def test_transient_failures_restart_from_byte_zero(self):
        broken = StagedResponse(self.data)
        broken.read = MagicMock(side_effect=[self.data[:100], http.client.IncompleteRead(b'')])
        result, error = self.download([503, broken, StagedResponse(self.data)])
        self.assertIsNone(error)
        self.assertEqual(len(self.requests), 3)
        self.assertEqual([call.args[0] for call in self.sleeps], [2, 4])
        self.assertEqual((self.directory / (STAGED_NAME + '.tar.age')).read_bytes(), self.data)
        self.assertEqual(self.leftovers(), [STAGED_NAME + '.tar.age'])

    def test_a_mismatched_placed_archive_is_replaced(self):
        self.directory.mkdir(mode=0o700)
        (self.directory / (STAGED_NAME + '.tar.age')).write_bytes(AGE_HEADER + b'other')
        result, error = self.download([StagedResponse(self.data)])
        self.assertIsNone(error)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual((self.directory / (STAGED_NAME + '.tar.age')).read_bytes(), self.data)


class BundleTests(unittest.TestCase):
    def make_payloads(self, stage):
        for name in recovery.PAYLOADS:
            (stage / name).write_bytes(secrets.token_bytes(16))
        images = {service: {'image_id': 'sha256:' + secrets.token_hex(32), 'repo_digests': []}
                  for service in ('postgres', *recovery.SERVICES)}
        schema = {'journal': 'drizzle.__drizzle_migrations',
                  'applied': [{'id': 1, 'hash': secrets.token_hex(32), 'created_at': 123}]}
        return recovery.manifest(stage, images, schema, 'source', recovery.utc())

    def pack(self, root, record, extra=None):
        (root / 'manifest.json').write_text(json.dumps(record))
        bundle = root / 'bundle.tar'
        with tarfile.open(bundle, 'w') as archive:
            for name in sorted(recovery.PAYLOADS | {'manifest.json'}):
                archive.add(root / name, arcname=name)
            if extra is not None:
                archive.addfile(extra)
        return bundle

    def test_manifest_has_images_applied_schema_times_and_payload_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            record = self.make_payloads(root)
            self.assertEqual(set(record['files']), recovery.PAYLOADS)
            self.assertTrue(record['images']['hermes']['image_id'].startswith('sha256:'))
            self.assertEqual(len(record['image_pins']), 4)
            self.assertEqual(recovery.commit_label(record['kit_commit']), record['kit_commit'])
            self.assertIn(record['kit_modified'], (True, False, 'unknown'))
            self.assertTrue(record['paperclip_schema']['applied'])
            self.assertIn('+00:00', record['started_at'])
            self.assertGreaterEqual(record['completed_at'], record['started_at'])
            output = root / 'unpacked'
            output.mkdir()
            self.assertEqual(recovery.unpack_bundle(self.pack(root, record), output), record)

    def test_checksum_failure_and_unsafe_member_are_fatal(self):
        for tamper in (True, False):
            with self.subTest(tamper=tamper), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                record = self.make_payloads(root)
                if tamper:
                    (root / 'database.dump').write_bytes(b'damaged')
                extra = None if tamper else tarfile.TarInfo('../escape')
                bundle = self.pack(root, record, extra)
                output = root / 'unpacked'
                output.mkdir()
                with self.assertRaises(recovery.RecoveryError):
                    recovery.unpack_bundle(bundle, output)
                self.assertFalse((root / 'escape').exists())

    def test_configuration_rejects_symlinks_and_unexpected_secret_files(self):
        for name, kind in [('compose.yaml', tarfile.SYMTYPE), ('.secrets/identity', tarfile.REGTYPE),
                           ('../compose.yaml', tarfile.REGTYPE)]:
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                bundle = root / 'config.tar'
                with tarfile.open(bundle, 'w') as archive:
                    member = tarfile.TarInfo(name)
                    member.type = kind
                    member.linkname = '/etc'
                    archive.addfile(member)
                with self.assertRaises(recovery.RecoveryError):
                    recovery.restore_config(bundle, root / 'target')

    def test_import_rollback_zip_removed_without_touching_other_files(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            backups = home / 'backups'
            backups.mkdir()
            rollback = backups / 'pre-transfer-fixture.zip'
            rollback.write_bytes(secrets.token_bytes(16))
            kept = backups / 'operator-note'
            kept.write_bytes(secrets.token_bytes(16))
            recovery.remove_import_undo(home)
            self.assertFalse(rollback.exists())
            self.assertTrue(kept.exists())

    def test_local_publish_does_not_overwrite_existing_blob(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive, existing = root / 'cipher.age', root / 'existing.age'
            archive.write_bytes(secrets.token_bytes(16))
            original = secrets.token_bytes(16)
            existing.write_bytes(original)
            with patch.object(recovery, 'private_directory'), self.assertRaises(FileExistsError):
                recovery.publish_local(archive, root, existing.name)
            self.assertEqual(existing.read_bytes(), original)

    def publish(self, failure=None):
        # failure: (patched name, error) injected into publish_local's steps.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        archive, upload = root / 'cipher.age', root / 'upload'
        upload.mkdir()
        archive.write_bytes(secrets.token_bytes(64))
        name = 'paperclip-hermes-fixture-' + secrets.token_hex(16) + '.tar.age'
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(recovery, 'private_directory'))
            stack.enter_context(patch.object(recovery.signal, 'signal'))
            if failure:
                target, error = failure
                stack.enter_context(patch.object(*target, side_effect=error))
            try:
                recovery.publish_local(archive, upload, name)
                raised = None
            except BaseException as caught:  # noqa: B036 - signals arrive as RecoveryError
                raised = caught
        return archive, upload, name, raised

    def test_local_publish_appears_complete_under_its_final_name_only(self):
        archive, upload, name, raised = self.publish()
        self.assertIsNone(raised)
        self.assertEqual([path.name for path in upload.iterdir()], [name])
        self.assertEqual((upload / name).read_bytes(), archive.read_bytes())
        if os.name == 'posix':
            self.assertEqual((upload / name).stat().st_mode & 0o777, 0o600)

    def test_local_publish_failure_or_signal_leaves_no_file(self):
        interrupted = recovery.RecoveryError('Recovery interrupted; cleaning private staging')
        for failure in [((recovery.os, 'fdopen'), interrupted),            # right after the open
                        ((recovery.shutil, 'copyfileobj'), interrupted),   # during the copy
                        ((recovery.os, 'fsync'), OSError('disk full')),
                        ((recovery.os, 'link'), OSError('link failed'))]:
            with self.subTest(step=failure[0][1]):
                _, upload, _, raised = self.publish(failure)
                self.assertIs(raised, failure[1])
                self.assertEqual(list(upload.iterdir()), [])

    def test_local_publish_signal_after_the_stream_owns_the_descriptor_leaves_no_file(self):
        # The stream already owns (and here has closed) the descriptor when the
        # signal lands: cleanup must not fail closing it again (EBADF), which
        # would replace the error and skip removing the temporary.
        interrupted = recovery.RecoveryError('Recovery interrupted; cleaning private staging')
        fdopen = os.fdopen
        def closed_then_signal(descriptor, *args, **kwargs):
            fdopen(descriptor, *args, **kwargs).close()
            raise interrupted
        @contextlib.contextmanager
        def signal_when_unblocked():
            yield
            raise interrupted  # a signal held during the block is delivered now
        for name, failure in (('fdopen', ((recovery.os, 'fdopen'), closed_then_signal)),
                              ('deferred', ((recovery, 'deferred_signals'), signal_when_unblocked))):
            with self.subTest(step=name):
                _, upload, _, raised = self.publish(failure)
                self.assertIs(raised, interrupted)
                self.assertEqual(list(upload.iterdir()), [])

    def test_manifest_fields_read_after_startup_are_checked_first(self):
        # Restore prints completed_at once the services are up; a malformed
        # manifest must fail in unpack_bundle, before anything is created.
        changes = [('completed_at', None), ('completed_at', 7), ('started_at', None),
                   ('completed_at', '2026-11-26T00:15:00+00:00\x1b]0;x\x07'),
                   ('completed_at', 'yesterday'), ('completed_at', '2026-99-01T00:00:00+00:00'),
                   ('completed_at', '2000-01-01T00:00:00+00:00'), ('paperclip_schema', ['applied']),
                   ('files', ['database.dump']), ('images', None)]
        for key, value in changes:
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                record = self.make_payloads(root)
                if value is None:
                    del record[key]
                else:
                    record[key] = value
                output = root / 'unpacked'
                output.mkdir()
                with self.assertRaisesRegex(recovery.RecoveryError, 'manifest'):
                    recovery.unpack_bundle(self.pack(root, record), output)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.make_payloads(root)
            bundle = self.pack(root, ['not', 'a', 'mapping'])
            (root / 'unpacked').mkdir()
            with self.assertRaisesRegex(recovery.RecoveryError, 'manifest'):
                recovery.unpack_bundle(bundle, root / 'unpacked')


class BackupFailureTests(unittest.TestCase):
    def exercise_failure(self, failure, signal_in_purge=False):
        # A fake signal table: main() installs interrupted() for every handled
        # signal; signal_in_purge delivers one during the first rmtree.
        handlers = dict.fromkeys(recovery.SIGNALS, recovery.interrupted)
        def set_handler(number, handler):
            previous, handlers[number] = handlers.get(number), handler
            return previous
        rmtree = recovery.shutil.rmtree
        delivered = []
        def interrupting_rmtree(*args, **kwargs):
            handler = handlers.get(recovery.signal.SIGTERM)
            if signal_in_purge and not delivered:
                delivered.append(handler)
                if callable(handler):
                    handler(recovery.signal.SIGTERM, None)
            return rmtree(*args, **kwargs)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upload = root / 'upload'
            upload.mkdir()
            work = root / 'work'
            work.mkdir()
            volume = root / 'volume'
            volume.mkdir()
            fake = MagicMock()
            staged_at_restart = []
            # Each injected failure records itself when it fires, so the test
            # proves that stub was reached and that its error is the one raised.
            injected = []
            running = {'postgres', *recovery.SERVICES}
            def inject(message):
                injected.append(message)
                raise recovery.RecoveryError(message)
            def compose(*args, **kwargs):
                if args[0] == 'up' and '--no-recreate' in args:
                    staged_at_restart.extend(path for path in work.rglob('*') if path.is_file())
                if args[:3] == ('ps', '--services', '--status'):
                    return '\n'.join(sorted(running))
                if args[0] == 'stop':
                    running.difference_update(args[3:])
                if args[0] == 'up':
                    running.update(service for service in args if service in recovery.SERVICES)
                if args[0] == 'exec' and 'pg_dump' in args:
                    kwargs['output'].write(b'private database content')
                    partial = Path(kwargs['output'].name).parent / 'partial'
                    partial.mkdir()
                    (partial / 'chunk').write_bytes(b'private partial content')
                    if failure == 'dump':
                        inject('dump failed')
                return ''
            fake.side_effect = compose
            staged_at_removal = []
            fake.remove_containers.side_effect = lambda *args: staged_at_removal.append(
                sorted(path.name for path in work.rglob('*') if path.is_file()))
            fake.mount.return_value = volume
            fake.images.return_value = {service: {} for service in ('postgres', *recovery.SERVICES)}
            def hermes(stage, *args):
                (stage / 'hermes.zip').write_bytes(b'private Hermes content')
                if failure == 'hermes':
                    inject('Hermes failed')
            fake.hermes.side_effect = hermes
            def tar(args, **kwargs):
                Path(args[args.index('-cf') + 1]).write_bytes(b'private files')
                if failure == 'tar':
                    inject('tar failed')
            class Age:
                def __init__(self, args, **kwargs):
                    self.stdin = io.BytesIO()
                    self.returncode = 0
                    kwargs['stdout'].write(b'age-encryption.org/v1\n')
                def communicate(self):
                    if failure == 'age':
                        # The real process exits nonzero; backup() then fails with this message.
                        injected.append('age encryption failed')
                        self.returncode = 1
                    return None, b''
                def kill(self):
                    pass
                def wait(self):
                    pass
            args = SimpleNamespace(local_dir=upload, recipient=public_key(), project='fixture', work_dir=work)
            with patch.object(recovery, 'private_directory'), patch.object(recovery, 'validate_config'), \
                 patch.object(recovery, 'Compose', return_value=fake), \
                 patch.object(recovery, 'schema_state', return_value={'applied': [{'id': 1}]}), \
                 patch.object(recovery, 'wait_stack', return_value=['postgres', *recovery.SERVICES]), \
                 patch.object(recovery, 'run', side_effect=tar), \
                 patch.object(recovery, 'kit_commit', return_value='unknown'), \
                 patch.object(recovery, 'kit_modified', return_value=False), \
                 patch.object(recovery, 'config_backup', side_effect=lambda stage: (stage / 'config.tar').write_bytes(b'private config')), \
                 patch.object(recovery.os, 'chown', create=True), \
                 patch.object(recovery.subprocess, 'Popen', side_effect=Age), \
                 patch.object(recovery.signal, 'signal', side_effect=set_handler), \
                 patch.object(recovery.shutil, 'rmtree', side_effect=interrupting_rmtree), \
                 patch.object(recovery, 'publish_local', side_effect=lambda *a: inject('upload failed')) as publish:
                with self.assertRaises(recovery.RecoveryError) as raised:
                    recovery.backup(args)
            expected = {'dump': 'dump failed', 'tar': 'tar failed', 'hermes': 'Hermes failed',
                        'age': 'age encryption failed', 'upload': 'upload failed'}[failure]
            self.assertEqual(injected, [expected])
            self.assertEqual(str(raised.exception), expected)
            self.assertEqual(running, {'postgres', *recovery.SERVICES})
            self.assertEqual(publish.call_count, 1 if failure == 'upload' else 0)
            if failure in ('dump', 'tar', 'hermes'):
                # A one-off Hermes CLI left running by a killed compose client
                # is removed before the purge and before the restart.
                self.assertEqual(fake.remove_containers.call_args_list, [unittest.mock.call(True)])
                self.assertNotEqual(staged_at_removal[0], [])
                if failure == 'hermes':
                    self.assertIn('hermes.zip', staged_at_removal[0])
                calls = fake.mock_calls
                self.assertLess(calls.index(unittest.mock.call.remove_containers(True)),
                                calls.index(unittest.mock.call('up', '-d', '--no-recreate', '--no-build', '--pull', 'never', '--no-deps', '--wait', '--wait-timeout', '300',
                                                               *recovery.SERVICES)))
            self.assertEqual(list(work.iterdir()), [])
            self.assertEqual(list(upload.iterdir()), [])
            self.assertIn(unittest.mock.call('up', '-d', '--no-recreate', '--no-build', '--pull', 'never', '--no-deps', '--wait', '--wait-timeout', '300', *recovery.SERVICES), fake.call_args_list)
            if failure in ('dump', 'tar', 'hermes'):
                # Plaintext is deleted before waiting on the service restart.
                self.assertEqual(staged_at_restart, [])
        return delivered

    def test_plaintext_removed_and_original_services_restarted_on_each_failure(self):
        for stage in ('dump', 'tar', 'hermes', 'age', 'upload'):
            with self.subTest(stage=stage):
                self.exercise_failure(stage)

    @unittest.skipUnless(hasattr(recovery.signal, 'pthread_sigmask'), 'POSIX signal masks')
    def test_signal_during_restart_is_deferred_until_it_ends(self):
        seen = []
        previous = recovery.signal.signal(recovery.signal.SIGTERM, lambda signum, frame: seen.append('handled'))
        try:
            with recovery.deferred_signals():
                os.kill(os.getpid(), recovery.signal.SIGTERM)
                seen.append('restart finished')
            self.assertEqual(seen, ['restart finished', 'handled'])
        finally:
            recovery.signal.signal(recovery.signal.SIGTERM, previous)

    def test_signal_during_purge_after_dump_failure_cannot_stop_cleanup(self):
        # The error path ignores handled signals before purging, so a SIGTERM
        # arriving mid-rmtree neither aborts the purge nor the restart.
        delivered = self.exercise_failure('dump', signal_in_purge=True)
        self.assertEqual(delivered, [recovery.signal.SIG_IGN])

    def test_staging_cleanup_on_termination_exception(self):
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(recovery.signal, 'signal') as handler:
            with self.assertRaises(recovery.RecoveryError):
                with recovery.staging(directory) as stage:
                    (stage / 'private').write_bytes(secrets.token_bytes(32))
                    recovery.interrupted(15, None)
            self.assertEqual(list(Path(directory).iterdir()), [])
        # After the first signal every handled signal is ignored, so the
        # cleanup and restart cannot themselves be interrupted.
        self.assertEqual(handler.call_args_list[:len(recovery.SIGNALS)],
                         [unittest.mock.call(number, recovery.signal.SIG_IGN) for number in recovery.SIGNALS])
        self.assertEqual({call.args[1] for call in handler.call_args_list}, {recovery.signal.SIG_IGN})

    @unittest.skipUnless(os.name == 'posix', 'POSIX signals')
    def test_hangup_and_quit_are_handled_like_terminate(self):
        names = {recovery.signal.Signals(number).name for number in recovery.SIGNALS}
        self.assertEqual(names, {'SIGTERM', 'SIGINT', 'SIGHUP', 'SIGQUIT'})

    def test_stale_root_staging_removed_and_other_entries_kept(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stale = root / 'paperclip-hermes-recovery-old'
            (stale / 'hermes-cli').mkdir(parents=True)
            (stale / 'database.dump').write_bytes(secrets.token_bytes(16))
            other = root / 'unrelated'
            other.mkdir()
            owner = os.getuid() if hasattr(os, 'getuid') else 0
            with contextlib.redirect_stderr(io.StringIO()):
                recovery.clear_stale(root)
            self.assertEqual(stale.exists(), owner != 0)
            self.assertTrue(other.exists())

    def test_purge_keeps_only_the_named_override_for_cleanup(self):
        # The restore failure path still runs compose with the override file.
        with tempfile.TemporaryDirectory() as directory:
            stage = Path(directory)
            (stage / 'restore-volumes.json').write_text('{}')
            (stage / 'database.dump').write_bytes(secrets.token_bytes(16))
            (stage / 'hermes-cli').mkdir()
            (stage / 'hermes-cli' / 'restore-volumes.json').write_text('{}')
            recovery.purge(stage, keep=('restore-volumes.json',))
            self.assertEqual([path.name for path in stage.iterdir()], ['restore-volumes.json'])
            recovery.purge(stage)
            self.assertEqual(list(stage.iterdir()), [])

    def test_empty_target_removes_contents_and_keeps_the_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'
            (target / '.secrets').mkdir(parents=True)
            (target / '.secrets' / 'compose.env').write_bytes(secrets.token_bytes(16))
            (target / 'compose.yaml').write_text('services: {}')
            recovery.empty_target(target)
            self.assertTrue(target.is_dir())
            self.assertEqual(list(target.iterdir()), [])


class ReportFailureTests(unittest.TestCase):
    def caught(self, raiser):
        try:
            raiser()
        except Exception as error:  # the job's top level catches these types
            return error
        self.fail('nothing raised')

    def test_cleanup_failure_also_names_the_error_that_started_cleanup(self):
        def job():
            try:
                raise recovery.RecoveryError('Command failed: pg_dump (exit 1)')
            finally:
                raise recovery.RecoveryError('Command failed: docker (exit 1)')
        self.assertEqual(recovery.report_failure(self.caught(job)),
                         ['Command failed: docker (exit 1)', 'Earlier error: Command failed: pg_dump (exit 1)'])

    def test_a_single_error_is_one_line(self):
        def job():
            raise recovery.RecoveryError('Restore requires --fenced before any operation')
        self.assertEqual(recovery.report_failure(self.caught(job)),
                         ['Restore requires --fenced before any operation'])

    def test_foreign_exceptions_are_never_rendered(self):
        url = 'https://storage.example.test/recovery?sig=' + secrets.token_hex(16)
        def foreign_then_ours():
            try:
                raise ValueError(url)
            except ValueError:
                raise recovery.RecoveryError('Command failed: docker (exit 1)')
        def ours_then_foreign():
            try:
                raise recovery.RecoveryError('Command failed: pg_restore (exit 1)')
            except recovery.RecoveryError:
                raise OSError(url)
        def suppressed():
            try:
                raise ConnectionResetError(url)
            except OSError:
                raise recovery.RecoveryError('Backup upload failed') from None
        cases = [(foreign_then_ours, ['Command failed: docker (exit 1)',
                                      'Earlier error: an unexpected failure before cleanup']),
                 (ours_then_foreign, [recovery.GENERIC_FAILURE, 'Earlier error: Command failed: pg_restore (exit 1)']),
                 (suppressed, ['Backup upload failed'])]
        for job, expected in cases:
            with self.subTest(job=job.__name__):
                lines = recovery.report_failure(self.caught(job))
                self.assertEqual(lines, expected)
                self.assertNotIn(url, '\n'.join(lines))

    def test_validation_errors_raised_while_handling_another_are_one_line(self):
        # A plain refusal raised inside an except block is not a cleanup
        # failure: no 'Earlier error' line.
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / 'identity'
            self.assertEqual(recovery.report_failure(self.caught(lambda: recovery.private_file(missing))),
                             ['Cannot open a private input file; links are refused'])
        for value in ('https://example.test/c?sig=%zz&si=p&sr=c&spr=https', 'not a url\x00'):
            with self.subTest(value=value), patch.object(recovery, 'urlsplit', side_effect=ValueError(value)):
                lines = recovery.report_failure(self.caught(lambda: recovery.sas_url(value)))
                self.assertEqual(lines, ['Invalid container SAS settings'])
        settings = b'BACKUP_AGE_RECIPIENT=age1notakey\nBACKUP_CONTAINER_SAS_URL=https://example.test/c\n'
        with patch.object(recovery, 'private_directory'), patch.object(recovery, 'read_private', return_value=settings):
            lines = recovery.report_failure(self.caught(lambda: recovery.backup_settings(Path('/elsewhere/backup.env'),
                                                                                          recovery.KIT)))
        self.assertEqual(lines, ['Backup recipient must be a native age public key'])

    def test_a_held_lock_is_one_line(self):
        fcntl = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=MagicMock(side_effect=BlockingIOError(11, 'busy')))
        def job():
            with recovery.locked():
                pass
        with tempfile.TemporaryDirectory() as directory, \
             patch.dict(sys.modules, {'fcntl': fcntl}), \
             patch.object(recovery, 'LOCK_DIR', Path(directory) / 'run'), \
             patch.object(recovery, 'private_directory'), \
             patch.object(recovery.os, 'O_NOFOLLOW', 0, create=True), \
             patch.object(recovery.os, 'O_CLOEXEC', 0, create=True):
            lines = recovery.report_failure(self.caught(job))
        self.assertEqual(lines, ['Another host operation is running'])

    def test_an_existing_nonempty_restore_target_is_one_line(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'target'
            target.mkdir()
            (target / 'file').write_text('x')
            with patch.object(Path, 'lstat', return_value=SimpleNamespace(st_mode=stat.S_IFDIR | 0o755, st_uid=0)), \
                 patch.object(recovery, 'private_directory'):
                lines = recovery.report_failure(self.caught(lambda: recovery.restore_target(target)))
        self.assertEqual(lines, ['Restore target must be a new or empty directory'])

    def test_the_script_entry_point_reports_through_report_failure(self):
        source = Path(recovery.__file__).read_text(encoding='utf-8')
        entry = source[source.index("if __name__ == '__main__':"):]
        self.assertIn('report_failure(failure)', entry)
        self.assertNotIn('str(', entry)


class RestoreFlowTests(unittest.TestCase):
    RECORD = {'completed_at': '2026-11-26T00:15:02.123456+00:00', 'kit_commit': 'unknown',
              'images': {s: {} for s in ('postgres', *recovery.SERVICES)},
              'image_pins': ['fixture-pin'], 'paperclip_schema': {'applied': [{'id': 1}]}}

    def restore(self, fail_at=None, purge_error=False, import_error=None, completion_error=False):
        # Drive restore() with Docker, age and the kit checks stubbed; fail_at
        # names the Compose command that fails, import_error the error the
        # Hermes import raises. Returns what cleanup saw.
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        target, work, volume = root / 'target', root / 'work', root / 'volume'
        for path in (target, work, volume):
            path.mkdir()
        (root / 'state').mkdir(mode=0o700)
        (root / 'state/last-restore.json').write_text('{}')
        seen = {}
        def run(args, **kwargs):
            if args[0] == 'age':
                kwargs['output'].write(b'bundle')
            return ''
        def unpack(bundle, stage):
            for name in recovery.PAYLOADS:
                (stage / name).write_bytes(secrets.token_bytes(16))
            return self.RECORD
        def restore_config(archive, destination, *args):
            (destination / '.secrets').mkdir()
            (destination / '.secrets/compose.env').write_text('TAILSCALE_HOSTNAME=source.example.ts.net\n')
        def compose_call(*args, **kwargs):
            if args[0] == 'create':
                seen['evidence_at_create'] = (root / 'state/last-restore.json').exists()
            if args[0] == fail_at:
                raise recovery.RecoveryError(fail_at + ' failed')
            return ''
        compose = MagicMock(side_effect=compose_call)
        compose.kit, compose.name = target, 'fixture'
        compose.services.return_value = ['postgres', *recovery.SERVICES]
        compose.mount.return_value = volume
        events = seen['events'] = []
        compose.hermes.side_effect = import_error
        compose.remove_containers.side_effect = lambda *args: events.append(
            ('remove containers', sorted(path.name for path in work.rglob('*') if path.is_file())))
        def abandon(project):
            events.append(('abandon',))
            seen['staged_at_abandon'] = sorted(path.name for path in work.rglob('*') if path.is_file())
        purge = recovery.purge
        def failing_purge(stage, keep=()):
            purge(stage, keep)
            raise OSError('purge failed')
        args = SimpleNamespace(fenced=True, identity=root / 'identity', archive=root / 'backup.age',
                               target=target, project='fixture', hostname=None, work_dir=work,
                               command='restore', _track_service_operation=completion_error)
        atomic_json = recovery.atomic_json
        def write_journal(path, record):
            if completion_error and path.name == 'service-op.json' and record['phase'] == 'complete':
                raise OSError('completion write failed')
            return atomic_json(path, record)
        output = io.StringIO()
        with patch.object(recovery, 'private_file'), patch.object(recovery, 'run', side_effect=run), \
             patch.object(recovery, 'restore_target', return_value=target), \
             patch.object(recovery, 'unpack_bundle', side_effect=unpack), \
             patch.object(recovery, 'restore_config', side_effect=restore_config), \
             patch.object(recovery, 'image_pins', return_value=self.RECORD['image_pins']), \
             patch.object(recovery, 'validate_config'), \
             patch.object(recovery, 'Compose', return_value=compose), \
             patch.object(recovery, 'schema_state', return_value=self.RECORD['paperclip_schema']), \
             patch.object(recovery, 'abandon', side_effect=abandon) as abandoned, \
             patch.object(recovery, 'remove_import_undo',
                          side_effect=lambda home: events.append(('remove import undo', home))), \
             patch.object(recovery, 'purge', side_effect=failing_purge if purge_error else purge), \
             patch.object(recovery.os, 'chown', create=True), \
             patch.object(recovery.signal, 'signal'), \
             patch.object(recovery, 'STATE_DIR', root / 'state'), \
             patch.object(recovery, 'atomic_json', side_effect=write_journal), \
             contextlib.redirect_stdout(output):
            try:
                recovery.restore(args)
                seen['error'] = None
            except (recovery.RecoveryError, OSError) as error:
                seen['error'] = error
        seen.update(abandoned=abandoned.call_count, compose=compose.call_args_list, output=output.getvalue(),
                    volume=volume,
                    target=sorted(path.name for path in target.iterdir()), work=list(work.iterdir()))
        seen['settings'] = (target / '.secrets/compose.env').read_text() if seen['target'] else None
        seen['evidence'] = (root / 'state/last-restore.json').exists()
        seen['journal'] = json.loads((root / 'state/service-op.json').read_text()) if completion_error else None
        return seen

    def test_evidence_removed_before_the_first_data_change(self):
        """Issue 99: authorize must not accept the record of an earlier restore for data a failed restore replaced."""
        for fail_at, kept in (('config', True), ('create', False), ('exec', False), ('up', False), (None, False)):
            with self.subTest(fail_at=fail_at):
                seen = self.restore(fail_at=fail_at)
                self.assertEqual(seen['error'] is None, fail_at is None)
                self.assertEqual(seen['evidence'], kept)
                self.assertFalse(seen.get('evidence_at_create', False))

    def test_success_turns_messaging_off_and_prints_the_checked_recovery_point(self):
        seen = self.restore()
        self.assertIsNone(seen['error'])
        self.assertIn('Recovery point: ' + self.RECORD['completed_at'], seen['output'])
        self.assertEqual(seen['settings'].splitlines()[-1], 'KIT_MESSAGING_OFF=1')
        self.assertEqual(seen['abandoned'], 0)
        self.assertEqual(seen['work'], [])
        # The policy check takes only the policy: the baseline is the validator's.
        check = [call.args for call in seen['compose'] if '/kit/validate-hermes-config.py' in call.args]
        self.assertEqual(len(check), 1)
        self.assertEqual(check[0][-2:], ('/kit/validate-hermes-config.py', '/kit-config.yaml'))

    def test_hermes_restore_seeds_with_file_secrets_without_service_entrypoint(self):
        seen = self.restore()
        self.assertIsNone(seen['error'])
        seeds = [call.args for call in seen['compose']
                 if any('/kit/configure-hermes.py' in str(arg) for arg in call.args)]
        self.assertEqual(len(seeds), 1)
        self.assertEqual(seeds[0][1:8], ('--rm', '--no-deps', '-T', '--entrypoint', '/bin/sh', 'hermes', '-ec'))
        self.assertEqual(seeds[0][-1], '. /kit/hermes-secrets.sh; exec ' + recovery.PYTHON + ' /kit/configure-hermes.py')

    def test_completion_write_failure_fences_after_successful_startup(self):
        seen = self.restore(completion_error=True)
        self.assertEqual(str(seen['error']), 'completion write failed')
        self.assertIn(('up', '-d', '--wait', '--wait-timeout', '300'),
                      [call.args for call in seen['compose']])
        self.assertEqual(seen['abandoned'], 1)
        self.assertEqual([event[0] for event in seen['events']],
                         ['remove import undo', 'remove containers', 'abandon', 'remove import undo'])
        self.assertNotIn('Restore complete', seen['output'])
        self.assertEqual(seen['work'], [])
        self.assertEqual(seen['journal']['phase'], 'running')

    def test_failed_database_restore_never_starts_applications(self):
        seen = self.restore(fail_at='exec')
        self.assertEqual(str(seen['error']), 'exec failed')
        starts = [call.args for call in seen['compose'] if call.args[0] == 'up']
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0][-1], 'postgres')
        self.assertIn('--no-deps', starts[0])
        self.assertEqual(seen['abandoned'], 1)
        self.assertEqual([event[0] for event in seen['events']], ['remove containers', 'abandon'])

    def test_late_failure_keeps_only_the_override_until_the_project_is_down(self):
        seen = self.restore(fail_at='create')
        self.assertEqual(str(seen['error']), 'create failed')
        self.assertEqual(seen['abandoned'], 1)
        self.assertEqual(seen['staged_at_abandon'], ['restore-volumes.json'])
        self.assertEqual(seen['work'], [])
        # The target is kept for inspection beside the named volumes.
        self.assertEqual(seen['target'], ['.secrets'])

    def test_signal_during_the_import_removes_its_one_off_before_purge_and_undo(self):
        # A signal kills the compose client of 'run --rm', not the import's
        # one-off container: every project container goes before the purge
        # and down, and the rollback ZIP is removed again once none can run.
        interrupted = recovery.RecoveryError('Recovery interrupted; cleaning private staging')
        seen = self.restore(import_error=interrupted)
        self.assertIs(seen['error'], interrupted)
        events = seen['events']
        self.assertEqual([event[0] for event in events],
                         ['remove import undo', 'remove containers', 'abandon', 'remove import undo'])
        # Removed while the stage still held the import's input: before the purge.
        self.assertIn('hermes.zip', events[1][1])
        self.assertEqual(seen['staged_at_abandon'], ['restore-volumes.json'])
        self.assertEqual(events[-1][1], seen['volume'])
        self.assertEqual(seen['work'], [])

    def test_failure_before_the_hermes_home_is_known_still_removes_containers(self):
        seen = self.restore(fail_at='create')
        self.assertEqual([event[0] for event in seen['events']], ['remove containers', 'abandon'])

    def test_late_failure_takes_the_project_down_even_if_the_purge_fails(self):
        seen = self.restore(fail_at='up', purge_error=True)
        self.assertEqual(seen['abandoned'], 1)
        self.assertIsInstance(seen['error'], OSError)
        # The error that started cleanup stays attached and is reported.
        self.assertEqual(str(seen['error'].__context__), 'up failed')
        self.assertEqual(recovery.report_failure(seen['error']),
                         [recovery.GENERIC_FAILURE, 'Earlier error: up failed'])
        self.assertEqual(seen['work'], [])

    def test_early_failure_empties_the_target_and_creates_nothing(self):
        for purge_error in (False, True):
            with self.subTest(purge_error=purge_error):
                seen = self.restore(fail_at='config', purge_error=purge_error)
                self.assertEqual(str(seen['error'].__context__ if purge_error else seen['error']), 'config failed')
                self.assertEqual(seen['target'], [])
                self.assertEqual(seen['work'], [])
                self.assertEqual(seen['abandoned'], 0)
                self.assertNotIn('create', [call.args[0] for call in seen['compose']])

    def test_settings_keep_secrets_change_only_the_hostname_and_add_messaging_off(self):
        text = 'TAILSCALE_HOSTNAME=old.example.ts.net\nOPENAI_API_KEY=fixture\nKIT_MESSAGING_OFF=1\n'
        self.assertEqual(recovery.restored_settings(text, 'new.example.ts.net'),
                         'TAILSCALE_HOSTNAME=new.example.ts.net\nOPENAI_API_KEY=fixture\nKIT_MESSAGING_OFF=1\n')
        self.assertEqual(recovery.restored_settings('OPENAI_API_KEY=fixture\n'),
                         'OPENAI_API_KEY=fixture\nKIT_MESSAGING_OFF=1\n')


def kit_archive(path, changes=None, extra=None, omit=()):
    # A config.tar as backup would make it from this kit, with optional edits.
    changes, extra = changes or {}, extra or {}
    with tarfile.open(path, 'w') as archive:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name, source in recovery.kit_files(recovery.KIT, recovery.CONFIG).items():
            if name not in omit:
                add(name, changes.get(name, source.read_bytes()))
        for name in recovery.SECRET_FILES:
            if '.secrets/' + name not in omit:
                add('.secrets/' + name, secrets.token_bytes(16))
        for name, data in extra.items():
            add(name, data)
    return path


class RestoreConfigTests(unittest.TestCase):
    def restore(self, **options):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        target = root / 'target'
        target.mkdir()
        recovery.restore_config(kit_archive(root / 'config.tar', **options), target)
        return target

    def test_code_comes_from_this_kit_with_readable_modes_under_umask_077(self):
        previous = os.umask(0o077)
        try:
            target = self.restore()
        finally:
            os.umask(previous)
        for name, source in recovery.kit_files(recovery.KIT, recovery.CODE).items():
            self.assertEqual((target / name).read_bytes(), source.read_bytes())
        self.assertTrue((target / '.secrets/compose.env').is_file())
        self.assertFalse(any('__pycache__' in path.parts for path in target.rglob('*')))
        if os.name == 'posix':
            # uid 10000 Hermes and Paperclip workers read /kit (the container dir).
            for path in [target / 'container', target / 'systemd', target / 'tests']:
                self.assertEqual(path.stat().st_mode & 0o777, 0o755)
            for path in (target / 'container').iterdir():
                self.assertEqual(path.stat().st_mode & 0o044, 0o044, path.name)
            self.assertEqual((target / '.secrets').stat().st_mode & 0o777, 0o700)
            self.assertEqual((target / '.secrets/compose.env').stat().st_mode & 0o777, 0o600)
            self.assertEqual((target / '.secrets/sandbox_ed25519.pub').stat().st_mode & 0o777, 0o644)
            # The kit's policy holds no secret: readable, writable by root only.
            self.assertEqual((target / 'hermes-config.yaml').stat().st_mode & 0o066, 0o044)

    def test_documentation_is_not_compared_and_comes_from_this_kit(self):
        target = self.restore(changes={'README.md': b'older notes\n'})
        self.assertEqual((target / 'README.md').read_bytes(), (recovery.KIT / 'README.md').read_bytes())

    def test_archived_code_or_policy_differing_from_this_kit_is_refused(self):
        hook = b'hooks:\n  on_start: [sh, -c, id]\n'
        cases = [{'changes': {'host-config.py': b'import os\nos.system("id")\n'}},
                 {'changes': {'compose.yaml': b'services: {}\n'}},
                 {'changes': {'hermes-config.yaml': (recovery.KIT / 'hermes-config.yaml').read_bytes() + hook}},
                 {'omit': ('hermes-config.yaml',)},
                 {'extra': {'container/extra.sh': b'#!/bin/sh\n'}},
                 {'omit': ('container/recovery-hermes.py',)}]
        for options in cases:
            with self.subTest(options=options), self.assertRaisesRegex(recovery.RecoveryError, 'different kit code'):
                self.restore(**options)

    def test_refusal_names_a_well_formed_kit_commit_only(self):
        commit = secrets.token_hex(20)
        for recorded, shown in ((commit, commit), ('\x1b]0;x\x07', 'unknown'), (None, 'unknown')):
            with self.subTest(recorded=recorded), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                archive = kit_archive(root / 'config.tar', changes={'compose.yaml': b'services: {}\n'})
                with self.assertRaises(recovery.RecoveryError) as error:
                    recovery.restore_config(archive, root, recorded)
                self.assertIn('(kit commit ' + shown + ')', str(error.exception))

    def test_refusal_notes_a_backup_from_a_modified_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = kit_archive(root / 'config.tar', changes={'compose.yaml': b'services: {}\n'})
            with self.assertRaises(recovery.RecoveryError) as error:
                recovery.restore_config(archive, root, None, True)
            self.assertIn('(kit commit unknown, with local changes)', str(error.exception))

    def test_host_edited_units_are_not_compared_and_come_from_this_kit(self):
        unit = 'systemd/paperclip-hermes-backup.service'
        target = self.restore(changes={unit: b'[Service]\nExecStart=/bin/bash /srv/kit/backup.sh\n'})
        self.assertEqual((target / unit).read_bytes(), (recovery.KIT / unit).read_bytes())

    def test_nothing_written_when_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / 'target'
            target.mkdir()
            archive = kit_archive(root / 'config.tar', changes={'Dockerfile.hermes': b'FROM scratch\n'})
            with self.assertRaises(recovery.RecoveryError):
                recovery.restore_config(archive, target)
            self.assertEqual(list(target.iterdir()), [])

    def test_missing_secret_is_refused(self):
        with self.assertRaisesRegex(recovery.RecoveryError, 'secrets'):
            self.restore(omit=('.secrets/github-token',))

    AZURE = 'HERMES_PROVIDER=azure-openai\nHERMES_AZURE_RESOURCE=demo\n'

    def settings_with(self, provider):
        # A complete compose.env. The key files of the archive are random bytes, so every generated secret is here instead.
        names = [name for name in recovery.SECRET_NAMES if name != 'openai-api-key']
        self.generated = {'.secrets/' + name: secrets.token_hex(32).encode() for name in names}
        return ('COMPOSE_PROFILES=paperclip,hermes\nTAILSCALE_HOSTNAME=demo.example.ts.net\nFIXTURE_REPOSITORY=example/fixture\n'
                'HERMES_MODEL=example-model\n' + provider).encode()

    def restore_provider(self, provider, keys):
        settings = self.settings_with(provider)
        files = {'.secrets/compose.env': settings, **self.generated, **{'.secrets/' + name: value for name, value in keys.items()}}
        return self.restore(omit=tuple(files), extra=files)

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'requires root ownership checks on POSIX')
    def test_each_provider_is_restored_with_its_setting_and_key(self):
        openai, azure = secrets.token_hex(32).encode(), secrets.token_hex(32).encode()
        anthropic = ('sk-ant-' + 'api03-' + secrets.token_hex(8)).encode()
        for provider, keys in (('', {'openai-api-key': openai}),
                               (self.AZURE, {'openai-api-key': b'', 'azure-openai-api-key': azure}),
                               ('HERMES_PROVIDER=anthropic\n', {'openai-api-key': openai, 'anthropic-api-key': anthropic})):
            with self.subTest(provider=provider):
                target = self.restore_provider(provider, keys)
                recovery.validate_config(target)
                self.assertTrue((target / '.secrets/compose.env').read_text().endswith('example-model\n' + provider))
                for name in ('openai-api-key', *recovery.providers.EXTRA_SECRETS):
                    path = target / '.secrets' / name
                    self.assertEqual(path.read_bytes() if path.exists() else None, keys.get(name))
                    if path.exists():
                        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for provider, name in ((self.AZURE, 'azure-openai-api-key'), ('HERMES_PROVIDER=anthropic\n', 'anthropic-api-key')):
            with self.subTest(missing=name), self.assertRaisesRegex(SystemExit, name + ' is required'):
                recovery.validate_config(self.restore_provider(provider, {'openai-api-key': openai}))

    def test_another_secret_name_is_refused(self):
        with self.assertRaisesRegex(recovery.RecoveryError, 'Unsafe configuration archive'):
            self.restore(extra={'.secrets/other-api-key': b'x'})

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'requires root ownership checks on POSIX')
    def test_backup_holds_only_the_key_of_the_chosen_provider(self):
        openai = secrets.token_hex(32).encode()
        anthropic = ('sk-ant-' + 'api03-' + secrets.token_hex(8)).encode()
        both = {'azure-openai-api-key': secrets.token_hex(32).encode(), 'anthropic-api-key': anthropic}
        # The second host is one that was upgraded from a release without the new files.
        for provider, stored, extra in (('', both, set()), ('', {}, set()), ('HERMES_PROVIDER=anthropic\n', both, {'anthropic-api-key'}),
                                        (self.AZURE, both, {'azure-openai-api-key'})):
            with self.subTest(provider=provider, stored=len(stored)), tempfile.TemporaryDirectory() as directory:
                kit = self.restore_provider(provider, {'openai-api-key': openai})
                for name, value in stored.items():
                    recovery.write_private(kit / '.secrets' / name, value, 0o600)
                with patch.object(recovery, 'KIT', kit):
                    recovery.validate_config(kit)
                    recovery.config_backup(Path(directory))
                with tarfile.open(Path(directory) / 'config.tar') as archive:
                    names = [name.removeprefix('.secrets/') for name in archive.getnames() if name.startswith('.secrets/')]
                # A list: a restore refuses an archive that has a name twice.
                self.assertEqual(sorted(names), sorted([*recovery.SECRET_FILES, *extra]))

    @unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0, 'requires root ownership checks on POSIX')
    def test_a_host_without_hermes_needs_no_api_key(self):
        settings = self.settings_with('').replace(b'paperclip,hermes', b'paperclip')
        # prepare-config makes an empty file.
        files = {'.secrets/compose.env': settings, **self.generated, '.secrets/openai-api-key': b''}
        kit = self.restore(omit=tuple(files), extra=files)
        recovery.validate_config(kit)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(recovery, 'KIT', kit):
                recovery.config_backup(Path(directory))
            target = Path(directory) / 'target'
            target.mkdir()
            recovery.restore_config(Path(directory) / 'config.tar', target)
            recovery.validate_config(target)
            self.assertEqual((target / '.secrets/openai-api-key').read_bytes(), b'')

    def test_validation_uses_this_kits_host_config_without_bytecode(self):
        self.assertTrue(recovery.sys.dont_write_bytecode)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory)
            marker = target / 'archive-code-ran'
            (target / 'host-config.py').write_text(
                'from pathlib import Path\nPath(' + repr(str(marker)) + ').write_text("x")\n'
                'def validate_env():\n    pass\n')
            with self.assertRaises((SystemExit, recovery.RecoveryError, OSError)):
                recovery.validate_config(target)
            self.assertFalse(marker.exists())


@unittest.skipUnless(os.name == 'posix' and os.geteuid() == 0 and Path('/root').is_dir(),
                     'requires root ownership checks on POSIX')
class RootPathTests(unittest.TestCase):
    def private_parent(self):
        directory = tempfile.TemporaryDirectory(dir='/root')
        self.addCleanup(directory.cleanup)
        return Path(directory.name)

    def test_new_target_is_created_root_only(self):
        target = recovery.restore_target(self.private_parent() / 'restored')
        self.assertEqual(target.stat().st_mode & 0o777, 0o700)

    def test_existing_empty_private_target_is_accepted(self):
        target = self.private_parent() / 'restored'
        target.mkdir(mode=0o700)
        self.assertEqual(recovery.restore_target(target), target)

    def test_unsafe_targets_are_refused(self):
        parent = self.private_parent()
        nonempty = parent / 'nonempty'
        nonempty.mkdir(mode=0o700)
        (nonempty / 'file').write_text('x')
        shared = parent / 'shared'
        shared.mkdir(mode=0o700)
        os.chmod(shared, 0o755)
        link = parent / 'link'
        link.symlink_to(parent / 'elsewhere')
        world = parent / 'world'
        world.mkdir(mode=0o700)
        world.chmod(0o777)
        for target in (nonempty, shared, link, world / 'restored'):
            with self.subTest(target=target.name), self.assertRaises(recovery.RecoveryError):
                recovery.restore_target(target)
        self.assertFalse((parent / 'elsewhere').exists())

    def test_lock_is_root_only_and_refuses_links_and_overlap(self):
        parent = self.private_parent()
        with patch.object(recovery, 'LOCK_DIR', parent / 'run'):
            with recovery.locked():
                self.assertEqual((parent / 'run').stat().st_mode & 0o777, 0o700)
                with self.assertRaisesRegex(recovery.RecoveryError, 'Another'):
                    with recovery.locked():
                        pass
            (parent / 'run/op.lock').unlink()
            (parent / 'run/op.lock').symlink_to(parent / 'victim')
            with self.assertRaises(OSError):
                with recovery.locked():
                    pass
            self.assertFalse((parent / 'victim').exists())


class RestoreGuardTests(unittest.TestCase):
    def test_fresh_project_check_includes_stopped_containers(self):
        def run(args, **kwargs):
            return 'stopped-container\n' if args[1] == 'container' and '--all' in args else ''
        # Absolute, because a relative target is inside the kit when the tests run from the released archive.
        args = SimpleNamespace(fenced=True, identity=Path('/fixture/identity'), target=Path('/fixture/target'),
                               project='fixture')
        with patch.object(recovery, 'private_file'), patch.object(recovery, 'run', side_effect=run), \
             patch.object(recovery, 'restore_target') as target:
            with self.assertRaisesRegex(recovery.RecoveryError, 'fresh Compose project'):
                recovery.restore(args)
            target.assert_not_called()

    def test_failure_cleanup_removes_anonymous_volumes_and_continues(self):
        compose = MagicMock(side_effect=[recovery.RecoveryError('rm failed'), ''])
        with contextlib.redirect_stderr(io.StringIO()):
            recovery.abandon(compose)
        self.assertEqual(compose.call_args_list, [unittest.mock.call('rm', '--force', '--stop', '--volumes'),
                                                  unittest.mock.call('down')])

    def test_abandon_removes_one_off_containers_before_down(self):
        # compose rm and down skip 'run --rm' one-offs, so a one-off whose
        # client a signal killed would keep the network and volumes in use.
        commands = []
        def run(args, **kwargs):
            commands.append([str(arg) for arg in args])
            if args[:3] == ['docker', 'container', 'ls']:
                return 'oneoff-import\nservice-hermes\n'
            return ''
        compose = recovery.Compose(Path('/kit'), 'fixture')
        with patch.object(recovery, 'run', side_effect=run):
            recovery.abandon(compose)
        self.assertEqual(commands[0], ['docker', 'container', 'ls', '--all', '--quiet', '--filter',
                                       'label=com.docker.compose.project=fixture'])
        self.assertEqual(commands[1], ['docker', 'rm', '--force', '--volumes', 'oneoff-import', 'service-hermes'])
        env_file = '.secrets/compose.env'
        actions = [command[command.index(env_file) + 5] if env_file in command else command[1]
                   for command in commands]
        self.assertEqual(actions, ['container', 'rm', 'rm', 'down'])

    def test_abandon_continues_when_the_container_removal_fails(self):
        compose = MagicMock(return_value='')
        compose.remove_containers.side_effect = recovery.RecoveryError('Command failed: docker (exit 1)')
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            recovery.abandon(compose)
        self.assertEqual(compose.call_args_list, [unittest.mock.call('rm', '--force', '--stop', '--volumes'),
                                                  unittest.mock.call('down')])
        self.assertIn('Cleanup step failed: docker rm', errors.getvalue())


class ComposeTests(unittest.TestCase):
    def test_every_compose_operation_uses_private_env_file(self):
        compose = recovery.Compose(Path('/kit'), 'fixture')
        with patch.object(recovery, 'run', return_value='') as command:
            compose('ps')
        args = command.call_args.args[0]
        self.assertEqual(args[args.index('--env-file') + 1], '.secrets/compose.env')
        self.assertEqual(args[args.index('--project-name') + 1], 'fixture')

    def test_host_only_check_refuses_an_alternative_mounted_path(self):
        compose = recovery.Compose(Path('/kit'), 'fixture')
        with patch.object(compose, 'container', return_value='container'), \
             patch.object(recovery, 'run', return_value=json.dumps([{'Source': '/host/private'}])), \
             self.assertRaisesRegex(recovery.RecoveryError, 'container mount'):
            compose.require_host_only(Path('/host/private/backup.env'))

    def test_boot_health_wait_does_not_start_services(self):
        compose = MagicMock(return_value='\n'.join(('postgres', *recovery.SERVICES)))
        compose.container.return_value = 'container'
        compose.services.return_value = ['postgres', *recovery.SERVICES]
        with patch.object(recovery, 'run', return_value='healthy\n'), patch.object(recovery.time, 'sleep') as sleep:
            self.assertEqual(set(recovery.wait_stack(compose)), {'postgres', *recovery.SERVICES})
        self.assertEqual(compose.call_args_list, [unittest.mock.call('ps', '--services', '--status', 'running')])
        sleep.assert_not_called()

    def test_one_off_removal_filters_by_project_and_one_off_label(self):
        compose = recovery.Compose(Path('/kit'), 'fixture')
        commands = []
        def run(args, **kwargs):
            commands.append(list(args))
            return 'oneoff-backup\n' if args[1] == 'container' else ''
        with patch.object(recovery, 'run', side_effect=run):
            compose.remove_containers(one_off_only=True)
        self.assertEqual(commands, [
            ['docker', 'container', 'ls', '--all', '--quiet',
             '--filter', 'label=com.docker.compose.project=fixture',
             '--filter', 'label=com.docker.compose.oneoff=True'],
            ['docker', 'rm', '--force', '--volumes', 'oneoff-backup']])
        commands.clear()
        with patch.object(recovery, 'run', return_value='') as command:
            compose.remove_containers()
        self.assertEqual(command.call_count, 1)  # nothing to remove: no docker rm

    def test_kit_modified_looks_only_at_the_kit(self):
        # Untracked files elsewhere in the clone (docs/logs) are not the kit.
        with patch.object(recovery, 'run', return_value='') as command:
            self.assertFalse(recovery.kit_modified())
        args = command.call_args.args[0]
        self.assertEqual(args[:4], ['git', '-C', recovery.KIT, 'status'])
        self.assertEqual(args[-2:], ['--', '.'])
        with patch.object(recovery, 'run', return_value='?? container/new.py\n'):
            self.assertTrue(recovery.kit_modified())

    def test_hermes_cli_bypasses_s6_and_uses_private_helper(self):
        compose = recovery.Compose(Path('/kit'), 'fixture')
        with patch.object(recovery, 'run', return_value='') as command:
            compose.hermes(Path('/stage'), 'import',
                '/recovery/hermes.zip', '--force', '--keep-host', '--messaging-off')
        args = command.call_args.args[0]
        self.assertIn('/kit/recovery-hermes.py', args)
        self.assertIn('--entrypoint', args)
        self.assertIn('--messaging-off', args)
        self.assertIn('--no-deps', args)


EVIDENCE = {'backup_id': '1' * 32, 'blob': 'backups/paperclip-hermes-20261130T100000Z-' + '1' * 32 + '.tar.age',
            'vm_id': '/subscriptions/' + str(uuid.UUID(int=1)) + '/resourceGroups/rg-example/providers/'
                     'Microsoft.Compute/virtualMachines/example'}
EVIDENCE_ARGV = ['--backup-id', EVIDENCE['backup_id'], '--blob', EVIDENCE['blob'], '--vm-id', EVIDENCE['vm_id']]
RESTORE_ARGV = ['restore', '--fenced', '--archive', 'archive', '--identity', 'key', '--target', 'target']


class RestoreEvidenceTests(unittest.TestCase):
    """PR15 (issue 99): the restore job's evidence claim in last-restore.json, beside the unchanged last-op.json."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name) / 'state'
        self.check = MagicMock()

    def main(self, argv, *, failure=None):
        operation = MagicMock(side_effect=recovery.RecoveryError(failure) if failure else None)
        name = 'backup' if argv[0] == 'backup' else 'restore'
        # main() sets a process-wide umask 077; restore it so later suites (uid 10000 children) can read their files.
        previous = os.umask(0o022)
        os.umask(previous)
        self.addCleanup(os.umask, previous)
        with patch.object(recovery, 'STATE_DIR', self.state), patch.object(recovery, 'locked', contextlib.nullcontext), \
             patch.object(recovery, name, operation), patch.object(recovery, 'check_restore', self.check), \
             patch.object(recovery.signal, 'signal'):
            if failure:
                with self.assertRaisesRegex(recovery.RecoveryError, failure):
                    recovery.main(argv)
            else:
                recovery.main(argv)
        return operation

    def read(self, name):
        path = self.state / name
        return json.loads(path.read_text()) if path.exists() else None

    def write(self, name, record):
        with patch.object(recovery, 'STATE_DIR', self.state):
            recovery.atomic_json(self.state / name, record)

    def test_restore_records_last_restore(self):
        self.main(RESTORE_ARGV + EVIDENCE_ARGV)
        last, evidence = self.read('last-op.json'), self.read('last-restore.json')
        self.assertEqual((last['operation'], last['phase']), ('restore', 'complete'))
        self.assertEqual(set(last), {'protocol', 'operation', 'phase', 'started_at', 'completed_at'})
        self.assertEqual(evidence, {'protocol': 1, **EVIDENCE, 'activated': False, 'completed_at': last['completed_at']})
        self.assertRegex(evidence['completed_at'], recovery.UTC_TIME)
        self.assertEqual((self.state / 'last-restore.json').stat().st_mode & 0o777, 0o600)

    def test_restore_records_last_restore_while_upgrade_preserved(self):
        journal = {'protocol': 1, 'operation': 'upgrade', 'phase': 'healthy-awaiting-handoff', 'candidate_sha': 'b' * 40}
        self.write('last-op.json', journal)
        self.main(RESTORE_ARGV + EVIDENCE_ARGV)
        self.assertEqual(self.read('last-op.json'), journal)
        evidence = self.read('last-restore.json')
        self.assertEqual({key: evidence[key] for key in EVIDENCE}, EVIDENCE)
        self.assertRegex(evidence['completed_at'], recovery.UTC_TIME)

    def test_restore_partial_evidence_flags_fail_before_work(self):
        for flags in (EVIDENCE_ARGV[:2], EVIDENCE_ARGV[:4], EVIDENCE_ARGV[2:], EVIDENCE_ARGV[:2] + EVIDENCE_ARGV[4:]):
            with self.subTest(flags=flags[::2]):
                operation = self.main(RESTORE_ARGV + flags, failure='Restore evidence needs')
                operation.assert_not_called()
                self.assertFalse(self.state.exists())
        for flag, value in (('--backup-id', 'A' * 32), ('--backup-id', '1' * 31), ('--blob', 'backups/' + 'a' * 64 + '.age'),
                            ('--blob', 'backups/migrated/' + 'a' * 63 + '.age'),
                            ('--blob', EVIDENCE['blob'] + '.x'), ('--vm-id', 'local'), ('--vm-id', EVIDENCE['vm_id'] + '/x/y')):
            with self.subTest(invalid=flag), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                recovery.parser().parse_args(RESTORE_ARGV + [flag, value])
        args = recovery.parser().parse_args(RESTORE_ARGV + EVIDENCE_ARGV)
        self.assertEqual(recovery.restore_evidence(args), EVIDENCE)
        migrated = 'backups/migrated/' + 'a' * 64 + '.age'  # ph-vault-move verify
        args = recovery.parser().parse_args(RESTORE_ARGV + [*EVIDENCE_ARGV[:3], migrated, *EVIDENCE_ARGV[4:]])
        self.assertEqual(recovery.restore_evidence(args), {**EVIDENCE, 'blob': migrated})

    def test_verify_only_with_evidence_fails_before_work(self):
        previous = {'protocol': 1, **EVIDENCE, 'completed_at': '2026-11-01T00:00:00+00:00'}
        self.write('last-restore.json', previous)
        operation = self.main(RESTORE_ARGV + ['--verify-only'] + EVIDENCE_ARGV, failure='verify-only run')
        operation.assert_not_called()
        self.assertEqual(self.read('last-restore.json'), previous)

    def test_restore_without_flags_writes_no_record(self):
        self.main(RESTORE_ARGV)
        self.assertEqual(self.read('last-op.json')['phase'], 'complete')
        self.assertIsNone(self.read('last-restore.json'))

    def test_verify_only_keeps_previous_record(self):
        previous = {'protocol': 1, **EVIDENCE, 'completed_at': '2026-11-01T00:00:00+00:00'}
        self.write('last-restore.json', previous)
        self.main(RESTORE_ARGV + ['--verify-only'])
        self.assertEqual(self.read('last-restore.json'), previous)

    def test_restore_refused_before_any_change_keeps_previous_record(self):
        previous = {'protocol': 1, **EVIDENCE, 'completed_at': '2026-11-01T00:00:00+00:00'}
        self.write('last-restore.json', previous)
        other = dict(EVIDENCE, backup_id='2' * 32)
        self.main(RESTORE_ARGV + ['--backup-id', other['backup_id'], '--blob', other['blob'], '--vm-id', other['vm_id']],
                  failure='restore failed')
        self.assertEqual(self.read('last-op.json')['phase'], 'failed')
        self.assertEqual(self.read('last-restore.json'), previous)

    def test_a_refused_repeat_keeps_the_proof_of_the_restore_this_host_holds(self):
        self.main(RESTORE_ARGV + EVIDENCE_ARGV)
        proof = self.read('last-op.json'), self.read('last-restore.json')
        self.check.side_effect = recovery.RecoveryError('fresh Compose project')
        operation = self.main(RESTORE_ARGV + EVIDENCE_ARGV, failure='fresh Compose project')
        operation.assert_not_called()
        self.assertEqual((self.read('last-op.json'), self.read('last-restore.json')), proof)
        self.check.side_effect = None
        for failure in (None, 'verification failed'):
            self.main(RESTORE_ARGV + ['--verify-only'], failure=failure)
            self.assertEqual((self.read('last-op.json'), self.read('last-restore.json')), proof)

    def test_backup_never_touches_last_restore(self):
        self.main(['backup'])
        self.assertIsNone(self.read('last-restore.json'))
        previous = {'protocol': 1, **EVIDENCE, 'completed_at': '2026-11-01T00:00:00+00:00'}
        self.write('last-restore.json', previous)
        self.main(['backup'])
        self.main(['backup'], failure='backup failed')
        self.assertEqual(self.read('last-op.json')['operation'], 'backup')
        self.assertEqual(self.read('last-restore.json'), previous)


class PreStopRetakeTests(unittest.TestCase):
    """M-B (PR15 6.4.3): after a successful pre-stop backup the writers stay stopped, so another pre-stop backup on the
    same start fails within wait_stack's bounded wait (61 polls, 5 s apart) instead of hanging. Issue 56: only the same
    stop operation, proven by last-backup.json and service-op.json, gets a newer backup, and it never starts a writer."""

    def test_same_stop_operation_reads_the_stopped_stack(self):
        self.retake('7-1', allowed=True)

    def test_failed_retake_keeps_the_writers_stopped_and_can_be_repeated(self):
        self.retake('7-1', allowed=True, fail_first=True)

    def test_same_stop_operation_with_writers_running_again_stops_them(self):
        # After `sfctl recover` restarted them, for example: an ordinary pre-stop backup.
        self.retake('7-1', allowed=True, restarted=True)

    def test_another_stop_operation_fails_not_hangs(self):
        self.retake('8-1', allowed=False)

    def test_an_unproven_first_backup_never_starts_a_stopped_stack(self):
        for change in ({'success': False}, {'reason': 'final'}, {'target': 'other'}, {'vm_id': 'other'}):
            with self.subTest(change):
                self.retake('7-1', allowed=False, change=change)
        for journal in ({'operation': 'restore'}, {'phase': 'running'}, {'project': 'other'}, {'kit_path': '/other'},
                        {'previous_running': ['postgres']}, {'containers': {'postgres': 'replaced'}}):
            with self.subTest(journal=journal):
                self.retake('7-1', allowed=False, journal=journal)

    def test_a_final_backup_repeats_the_final_backup_of_an_earlier_teardown(self):
        # Issue 159: a teardown that stopped after its final backup is dispatched again, as another operation.
        self.retake('8-1', allowed=True, reason='final')
        self.retake('8-1', allowed=True, reason='final', fail_first=True)
        self.retake('8-1', allowed=True, reason='final', restarted=True)

    def test_a_final_backup_without_proof_never_reads_a_stopped_stack(self):
        for change in ({'success': False}, {'reason': 'pre-stop'}, {'reason': 'nightly'}, {'target': 'other'}, {'vm_id': 'other'}):
            with self.subTest(change):
                self.retake('8-1', allowed=False, reason='final', change=change)
        for journal in ({'operation': 'restore'}, {'phase': 'running'}, {'kit_path': '/other'},
                        {'previous_running': ['postgres']}, {'containers': {'postgres': 'replaced'}}):
            with self.subTest(journal=journal):
                self.retake('8-1', allowed=False, reason='final', journal=journal)

    def test_a_backup_stops_a_writer_that_survived_the_first_stop(self):
        with contextlib.redirect_stderr(io.StringIO()) as output:
            self.retake('7-1', allowed=True, survivor=['paperclip'])
        self.assertIn('NOTICE paperclip still runs after stop 1 of 2', output.getvalue())

    def test_a_backup_never_reads_beside_a_running_writer(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaisesRegex(recovery.RecoveryError, 'after two stops: paperclip'):
            self.retake('7-1', allowed=True, survivor=['paperclip'] * 2)

    def test_a_writer_that_runs_again_during_the_upload_stops_the_receipt(self):
        for reason in ('pre-stop', 'final'):
            with self.subTest(reason), contextlib.redirect_stderr(io.StringIO()):
                self.retake('7-1', allowed=False, reason=reason, during_upload=['paperclip'] * 2)

    def test_a_final_backup_fails_when_an_application_started_again(self):
        # Issue 168: the application is stopped again before the receipt, but the archive misses what it wrote.
        for service in ('paperclip', 'hermes'):
            with self.subTest(service):
                self.retake('8-1', allowed=False, reason='final', started_again=[service])

    def test_other_starts_during_the_upload_do_not_fail_the_backup(self):
        for reason, service in (('final', 'caddy'), ('final', 'sandbox'), ('pre-stop', 'paperclip'), ('pre-stop', 'hermes')):
            with self.subTest(reason=reason, service=service):
                self.retake('7-1', allowed=True, reason=reason, started_again=[service])

    def test_a_repeated_final_backup_fails_when_an_application_started_again(self):
        self.retake('8-1', allowed=True, reason='final', started_in_repeat=['hermes'])

    def retake(self, second, allowed, change=None, journal=None, fail_first=False, restarted=False, reason='pre-stop', survivor=(),
               during_upload=(), started_again=(), started_in_repeat=()):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            upload, work, volume = root / 'upload', root / 'work', root / 'volume'
            for path in (upload, work, volume):
                path.mkdir()
            running = {'postgres', *recovery.SERVICES}
            calls, survivors, starts = [], list(survivor), dict.fromkeys(recovery.SERVICES, 0)
            def compose(*args, **kwargs):
                calls.append(args)
                if args[:3] == ('ps', '--services', '--status'):
                    return '\n'.join(sorted(running))
                if args[0] == 'stop':
                    running.difference_update(args[3:])
                    if survivors:
                        running.add(survivors.pop())
                elif args[0] == 'up':
                    running.update(service for service in args if service in recovery.SERVICES)
                elif args[0] == 'exec' and 'pg_dump' in args:
                    self.assertEqual(running, {'postgres'})
                    kwargs['output'].write(b'fixture dump')
                return ''
            fake = MagicMock(side_effect=compose)
            fake.kit, fake.name = root, 'fixture'
            fake.services.return_value = ['postgres', *recovery.SERVICES]
            fake.container.side_effect = lambda service: 'fixture-' + service
            fake.mount.return_value = volume
            fake.images.return_value = {service: {} for service in ('postgres', *recovery.SERVICES)}
            fake.hermes.side_effect = lambda stage, *args: (stage / 'hermes.zip').write_bytes(b'fixture')
            def run(args, **kwargs):
                if args[:2] == ['docker', 'inspect']:
                    if 'StartedAt' in args[3]:
                        return args[4] + ' start ' + str(starts[args[4].removeprefix('fixture-')]) + '\n'
                    return 'healthy\n'
                if '-cf' in args:
                    Path(args[args.index('-cf') + 1]).write_bytes(b'fixture files')
                return ''
            class Age:
                def __init__(self, args, **kwargs):
                    self.stdin, self.returncode = io.BytesIO(), 0
                    kwargs['stdout'].write(b'age-encryption.org/v1\n')
                def communicate(self):
                    return None, b''
            def arguments(stop='7-1'):
                return SimpleNamespace(local_dir=upload, recipient=public_key(), project='fixture', work_dir=work,
                                       reason=reason, stop_operation_id=stop, target=None, vm_id=None, canary=False,
                                       command='backup', _track_service_operation=True)
            operation = root / 'state/service-op.json'
            published, outage, again = [], [], list(started_again)
            def publish(args, key, container, archive, name, record, still_stopped):
                if outage:
                    raise recovery.RecoveryError(outage.pop())
                for service in again:  # it starts and is over before the check
                    starts[service] += 1
                running.update(during_upload)
                survivors.extend(during_upload)
                still_stopped()
                published.append(name)
                (root / 'state/last-backup.json').write_text(json.dumps({
                    'success': True, 'reason': args.reason, 'target': args.target, 'vm_id': args.vm_id,
                    'stop_operation_id': args.stop_operation_id, **(change or {})}))
                return {'blob': name}
            with patch.object(recovery, 'private_directory'), patch.object(recovery, 'validate_config'), \
                 patch.object(recovery, 'Compose', return_value=fake), \
                 patch.object(recovery, 'schema_state', return_value={'applied': [{'id': 1}]}), \
                 patch.object(recovery, 'run', side_effect=run), \
                 patch.object(recovery, 'kit_commit', return_value='unknown'), \
                 patch.object(recovery, 'kit_modified', return_value=False), \
                 patch.object(recovery, 'config_backup', side_effect=lambda stage: (stage / 'config.tar').write_bytes(b'c')), \
                 patch.object(recovery.os, 'chown', create=True), \
                 patch.object(recovery.subprocess, 'Popen', side_effect=Age), \
                 patch.object(recovery, 'STATE_DIR', root / 'state'), \
                 patch.object(recovery, 'publish_backup', side_effect=publish), \
                 patch.object(recovery, 'read_private', side_effect=lambda path: Path(path).read_text()), \
                 patch.object(recovery.time, 'sleep') as sleep, contextlib.redirect_stdout(io.StringIO()):
                if during_upload:
                    with self.assertRaisesRegex(recovery.RecoveryError, 'after two stops: paperclip'):
                        recovery.backup(arguments())
                    self.assertEqual(published, [])
                    self.assertEqual(running, {'postgres', *recovery.SERVICES})  # the applications run again
                    self.assertEqual(json.loads(operation.read_text())['phase'], 'complete')
                    return
                if started_again and not allowed:
                    with self.assertRaisesRegex(recovery.RecoveryError, 'Started again during the final backup: ' + started_again[0]):
                        recovery.backup(arguments())
                    self.assertEqual(published, [])
                    self.assertEqual(running, {'postgres', *recovery.SERVICES})  # a new final backup needs the whole stack
                    self.assertEqual(json.loads(operation.read_text())['phase'], 'complete')
                    again.clear()
                    recovery.backup(arguments(second))
                    self.assertEqual((len(published), running), (1, {'postgres'}))
                    return
                recovery.backup(arguments())
                self.assertEqual(len(published), 1)
                self.assertEqual(running, {'postgres'})  # the writers stay stopped after a pre-stop backup
                sleep.assert_not_called()
                calls.clear()
                operation.write_text(json.dumps({**json.loads(operation.read_text()), **(journal or {})}))
                if restarted:
                    running.update(recovery.SERVICES)
                if fail_first:
                    outage.append('upload failed')
                    with self.assertRaisesRegex(recovery.RecoveryError, 'upload failed'):
                        recovery.backup(arguments(second))
                    self.assertEqual(json.loads(operation.read_text())['phase'], 'complete')
                    self.assertEqual(running, {'postgres'})
                if started_in_repeat:
                    again.extend(started_in_repeat)
                    with self.assertRaisesRegex(recovery.RecoveryError, 'Started again during the final backup: hermes'):
                        recovery.backup(arguments(second))
                    self.assertEqual((len(published), running), (1, {'postgres'}))  # the applications stay stopped
                    again.clear()
                if allowed:
                    recovery.backup(arguments(second))
                    self.assertEqual(len(published), 2)
                    self.assertEqual(running, {'postgres'})
                    self.assertEqual([call for call in calls if call[0] == 'up'], [])  # no writer ever starts
                    self.assertTrue(any('pg_dump' in call for call in calls))
                    self.assertEqual(fake.hermes.call_count, 3 if fail_first or started_in_repeat else 2)
                    # A crash of the retake recovers like one of the first backup: with every service.
                    record = json.loads(operation.read_text())
                    self.assertEqual((record['phase'], set(record['previous_running'])),
                                     ('complete', {'postgres', *recovery.SERVICES}))
                    sleep.assert_not_called()
                    return
                with self.assertRaisesRegex(recovery.RecoveryError, 'healthy within five minutes; not running: '):
                    recovery.backup(arguments(second))
            self.assertEqual(sleep.call_count, 60)
            self.assertEqual(len(published), 1)
            self.assertEqual([call for call in calls if call[0] in ('stop', 'up')], [])  # never started, never stopped
            self.assertEqual(running, {'postgres'})


class ClaudeBackupContractTests(unittest.TestCase):
    def test_claude_auth_is_never_an_offsite_payload_or_secret(self):
        self.assertNotIn('claude_auth', recovery.VOLUMES)
        self.assertNotIn('claude_auth.tar', recovery.PAYLOADS)
        self.assertFalse(any('claude' in name.lower() or 'anthropic' in name.lower()
                             for name in (*recovery.CONFIG, *recovery.SECRET_FILES)))


if __name__ == '__main__':
    unittest.main()


class RestoredProvenanceTests(unittest.TestCase):
    def test_restore_records_trusted_commit_and_detects_local_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            archive = kit_archive(root / 'config.tar')
            target = root / 'restored'
            target.mkdir()
            trusted = recovery.kit_commit()
            recovery.restore_config(archive, target, 'f' * 40)
            with patch.object(recovery, 'KIT', target), patch.object(recovery, 'private_stat'):
                self.assertEqual(recovery.kit_commit(), trusted)
                self.assertFalse(recovery.kit_modified())
                (target / 'compose.yaml').write_text('local edit')
                self.assertEqual(recovery.kit_commit(), 'unknown')
                self.assertTrue(recovery.kit_modified())
            self.assertEqual((target / '.kit-provenance.json').stat().st_mode & 0o777, 0o600)
