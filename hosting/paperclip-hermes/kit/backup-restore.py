#!/usr/bin/env python3
"""Host-only recovery for this kit; Python 3.12 standard library, age and Docker.

No SAS is passed to a child, inherited environment, log or exception message.
Application output is private staging data; failures print only the operation.
"""
import argparse
import base64
from contextlib import contextmanager, suppress
from datetime import datetime, timezone, timedelta
import errno
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import parse_qs, quote, urlsplit, urlunsplit
import http.client
import urllib.error
import urllib.request
import uuid

# Importing the kit's host-config.py as root must leave no root-owned __pycache__.
sys.dont_write_bytecode = True

KIT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('hermes_providers', KIT / 'container/hermes-providers.py')
providers = importlib.util.module_from_spec(spec)
spec.loader.exec_module(providers)
LOCK_DIR = Path('/run/paperclip-hermes')
UPDATE_UNIT = 'paperclip-hermes-update.service'
BACKUP_ENV_FILE = Path('/etc/paperclip-hermes/backup.env')
# The Compose project sfctl, the backups and upgrades manage.
PROJECT = 'paperclip-hermes'
SERVICES = ('paperclip', 'hermes', 'sandbox', 'caddy')
VOLUMES = {
    'paperclip': ('paperclip', '/paperclip'),
    'caddy_data': ('caddy', '/data'),
    'caddy_config': ('caddy', '/config'),
    'public_ca': ('caddy', '/public-ca'),
    'sandbox_hostkeys': ('sandbox', '/etc/ssh/hostkeys'),
}
CONFIG = (
    'compose.yaml', 'Dockerfile.hermes', 'hermes-config.yaml', 'Caddyfile',
    'bootstrap.sh', 'host-config.py', 'block-metadata.sh', 'backup.sh',
    'restore.sh', 'backup-restore.py', 'kit-control.py', 'upgrade.sh', 'health.sh',
    'sfctl', 'join-tailnet.sh', 'container', 'systemd', 'tests',
    '.env.example', '.dockerignore', '.gitignore', '.gitattributes', 'README.md',
    'tailscale-policy.hujson', 'backup.env.example', 'recovery-sources.md',
)
# Restore trusts only data and secrets from an archive. Code and configuration,
# the Hermes startup policy included, come from the kit running the restore;
# archived copies must match it exactly. Documentation is not compared.
DOCS = ('README.md', 'recovery-sources.md', 'tests')
# Host units are edited for the checkout path at install time and restore
# never installs them, so they are not compared either.
HOST_LOCAL = ('systemd',)
CODE = tuple(name for name in CONFIG if name not in DOCS + HOST_LOCAL)
MEMBER_LIMIT = 16 * 1024 * 1024
SECRET_NAMES = {
    'postgres-password': 'POSTGRES_PASSWORD', 'better-auth-secret': 'BETTER_AUTH_SECRET',
    'paperclip-agent-jwt-secret': 'PAPERCLIP_AGENT_JWT_SECRET',
    'paperclip-tool-action-signing-secret': 'PAPERCLIP_TOOL_ACTION_SIGNING_SECRET',
    'paperclip-secrets-master-key': 'PAPERCLIP_SECRETS_MASTER_KEY',
    'hermes-gateway-key': 'API_SERVER_KEY',
    'hermes-dashboard-basic-auth-password': 'HERMES_DASHBOARD_BASIC_AUTH_PASSWORD',
    'hermes-dashboard-basic-auth-secret': 'HERMES_DASHBOARD_BASIC_AUTH_SECRET',
    'openai-api-key': 'OPENAI_API_KEY',
}
# Every backup and every start require all of these. The key files of the other providers (providers.EXTRA_SECRETS) are
# not here: a host that was upgraded from an older release does not have them.
SECRET_FILES = ('compose.env', 'github-token', 'sandbox_ed25519', 'sandbox_ed25519.pub', *SECRET_NAMES)
PAYLOADS = {'config.tar', 'database.dump', 'hermes.zip',
            *(name + '.tar' for name in VOLUMES)}
PYTHON = '/opt/hermes/.venv/bin/python'
SINGLE_PUT_LIMIT = 64 * 1024 * 1024
BLOCK_SIZE = 16 * 1024 * 1024
MAX_BLOCKS = 50000
RETRIES = 4
RETRY_STATUS = {408, 429, 500, 502, 503, 504}
# What utc() writes: datetime.isoformat() of an aware UTC time.
UTC_TIME = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?\+00:00')
# Restore leaves Hermes messaging off until the operator removes this setting.
MESSAGING_OFF = 'KIT_MESSAGING_OFF=1'
SIGNALS = tuple(getattr(signal, name) for name in ('SIGTERM', 'SIGINT', 'SIGHUP', 'SIGQUIT')
                if hasattr(signal, name))


class RecoveryError(Exception):
    pass


class Interrupted(RecoveryError):
    """Raised by the signal handler: never handle it like a failed command."""


def fail(message):
    raise RecoveryError(message)


def private_stat(info):
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        fail('Require a nonempty regular root-owned file with mode 0600 or 0400')


def read_private(path):
    # One descriptor for the checks and the read, so the file cannot be swapped
    # between them; a link is refused (O_NOFOLLOW) and a FIFO cannot block the
    # open (O_NONBLOCK; it then fails the regular-file check).
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
             | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0))
    # A plain validation error raised while handling another exception is
    # raised 'from None' throughout: report_failure() names an attached
    # context as an earlier, unexpected failure.
    try:
        descriptor = os.open(path, flags)
    except OSError:
        raise RecoveryError('Cannot open a private input file; links are refused') from None
    with os.fdopen(descriptor, 'rb') as stream:
        private_stat(os.fstat(stream.fileno()))
        data = stream.read()
    if not data.strip():
        fail('Private input file is empty')
    return data


def private_file(path):
    read_private(path)


def private_directory(path):
    info = Path(path).lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077:
        fail('Require a root-owned directory with mode 0700')


def recipient(value):
    # Intentionally only native age recipients; no plugin identity on the host.
    if not re.fullmatch(r'age1[0-9a-z]{58}', value):
        raise argparse.ArgumentTypeError('Supply a native age public recipient')
    return value


def project(value):
    if not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', value):
        raise argparse.ArgumentTypeError('Invalid Compose project name')
    return value


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest='command', required=True)
    backup = commands.add_parser('backup', help='Encrypt and upload a consistent recovery set')
    backup.add_argument('--env-file', type=Path, default=BACKUP_ENV_FILE,
                        help='Host-only backup settings (never the Compose environment)')
    backup.add_argument('--local-dir', type=Path,
                        help='Existing private local destination for the offline drill')
    backup.add_argument('--recipient', type=recipient,
                        help='Public recipient; required with --local-dir')
    backup.add_argument('--project', type=project, default='paperclip-hermes')
    backup.add_argument('--work-dir', type=Path, default=Path('/var/tmp'),
                        help='Staging parent; use a host encrypted filesystem with sufficient space')
    backup.add_argument('--canary', action='store_true')
    backup.add_argument('--reason', choices=['nightly', 'pre-stop', 'pre-upgrade', 'canary', 'final'], default='nightly')
    backup.add_argument('--target')
    backup.add_argument('--vm-id')
    backup.add_argument('--stop-operation-id')
    point = commands.add_parser('rollback-point')
    point.add_argument('action', choices=['create', 'restore'])
    point.add_argument('--path', type=Path, required=True)
    point.add_argument('--project', type=project, default='paperclip-hermes')
    restore = commands.add_parser('restore', help='Restore into an empty kit directory and new volumes')
    restore.add_argument('--fenced', action='store_true', required=True,
                         help='Confirm the old host/scheduler cannot run, including after reboot')
    restore.add_argument('--archive', type=Path, required=True, help='Downloaded encrypted backup')
    restore.add_argument('--identity', type=Path, required=True,
                         help='Temporary root-only age identity supplied by the operator')
    restore.add_argument('--target', type=Path, required=True, help='New, empty kit directory')
    restore.add_argument('--project', type=project, default='paperclip-hermes')
    restore.add_argument('--hostname', help='Destination MagicDNS FQDN; other secret values are preserved')
    restore.add_argument('--work-dir', type=Path, default=Path('/var/tmp'))
    restore.add_argument('--verify-only', action='store_true',
                         help='Check the archive and whether this kit can restore it; change nothing')
    restore.add_argument('--activate', action='store_true',
                         help='Install the restored secrets into this kit, start the services from it and empty --target '
                              '(only for the managed project ' + PROJECT + ')')
    restore.add_argument('--staged', action='store_true', help='Require an ephemeral identity in /run; destroy it after a restore')
    # Restore evidence (ph-move): the restore job's claim of which backup this is, recorded in last-restore.json
    # after a successful restore. All three or none; the archive itself does not carry them.
    restore.add_argument('--backup-id', type=evidence_value(EVIDENCE_BACKUP_ID, 'backup ID'),
                         help='Backup ID the restore job names (32 lowercase hex)')
    restore.add_argument('--blob', type=evidence_value(EVIDENCE_BLOB, 'backup blob name'),
                         help='Backup blob name the restore job names')
    restore.add_argument('--vm-id', type=evidence_value(EVIDENCE_VM_ID, 'ARM VM ID'),
                         help='ARM ID of the VM this restore runs on')
    return result


# The restore evidence shapes: the backup ID and blob name publish_backup produces (sfwf restore.BLOB), the name
# ph-vault-move gives a migrated archive (sfwf vaultmove.MIGRATED) and an ARM VM ID.
EVIDENCE_BACKUP_ID = r'[0-9a-f]{32}'
EVIDENCE_BLOB = (r'backups/(?:paperclip-hermes-[0-9]{8}T[0-9]{6}Z-[0-9a-f]{32}\.tar\.age'
                 r'|migrated/[0-9a-f]{64}\.age)')
EVIDENCE_VM_ID = (r'(?i:/subscriptions/[0-9a-fA-F-]{36}/resourceGroups/[A-Za-z0-9_.-]+'
                  r'/providers/Microsoft\.Compute/virtualMachines/[A-Za-z0-9_.-]+)')
EVIDENCE_FLAGS = (('backup_id', '--backup-id'), ('blob', '--blob'), ('vm_id', '--vm-id'))


def evidence_value(pattern, name):
    def check(value):
        if not re.fullmatch(pattern, value):
            raise argparse.ArgumentTypeError('Invalid ' + name)
        return value
    return check


def restore_evidence(args):
    """The restore job's evidence claim (backup_id, blob, vm_id), or None; a partial set fails before any work."""
    values = {key: getattr(args, key, None) for key, _ in EVIDENCE_FLAGS}
    given = [key for key, value in values.items() if value is not None]
    if not given:
        return None
    if len(given) != len(values):
        fail('Restore evidence needs ' + ', '.join(flag for _, flag in EVIDENCE_FLAGS) + ' together')
    if getattr(args, 'verify_only', False):
        # A verify-only run imports nothing, so it must never record (or overwrite) restore evidence.
        fail('Restore evidence cannot be recorded by a verify-only run')
    return values


def _utcnow():
    return datetime.now(timezone.utc)


def sas_url(value):
    # User delegation only. Shared Key is never a fallback. Duplicate fields
    # are ambiguous and the key expiry bounds both the grant and the SAS.
    try:
        url = urlsplit(value)
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        now = _utcnow()
        def when(name):
            value = query[name][0]
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|\+00:00)', value):
                fail('Invalid container SAS timestamp')
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        if (url.scheme != 'https' or not url.hostname
                or not re.fullmatch(r'(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', url.hostname)
                or url.username or url.password
                or url.port not in (None, 443) or url.fragment
                or not re.fullmatch(r'/[a-z0-9][a-z0-9-]{1,61}[a-z0-9]', url.path)
                or '--' in url.path
                or any(len(values) != 1 for values in query.values())
                or query.get('sr') != ['c'] or query.get('sp') != ['cw']
                or any(name in query for name in ('si', 'ss', 'srt'))
                or any(not query.get(name, [''])[0] for name in
                       ('sig', 'sv', 'skoid', 'sktid', 'skt', 'ske', 'sks', 'skv', 'se'))
                or query.get('sks') != ['b'] or query.get('spr') != ['https']
                or not now < when('ske') <= now + timedelta(days=7)
                or not now < when('se') <= when('ske')
                or when('se') - (when('st') if 'st' in query else now) > timedelta(days=7)
                or ('st' in query and when('st') > now)
                or when('skt') > now or when('ske') - when('skt') > timedelta(days=7)):
            fail('Invalid container SAS settings; require a write-only user-delegation SAS, at most 7 days')
        for name in ('skoid', 'sktid'):
            if not re.fullmatch(r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}', query[name][0]):
                fail('Invalid container SAS identity')
        # Support the version used by the pinned uploader. Unknown service
        # versions need explicit qualification before replacing a working grant.
        if any(query[name][0] != '2023-11-03' for name in ('sv', 'skv')):
            fail('Unsupported container SAS version; require 2023-11-03')
        if set(query) - {'sv', 'sr', 'sp', 'spr', 'sig', 'skoid', 'sktid', 'skt', 'ske', 'sks', 'skv', 'se', 'st'}:
            fail('Unsupported container SAS fields')
        if len(base64.b64decode(query['sig'][0], validate=True)) != 32:
            fail('Invalid container SAS signature')
        return url
    except (ValueError, TypeError, KeyError, OverflowError):
        raise RecoveryError('Invalid container SAS settings') from None


def backup_settings(path, kit):
    private_directory(Path(path).parent)
    resolved = Path(path).resolve()
    if resolved == kit or kit in resolved.parents:
        fail('The backup settings file must be outside the entire kit directory')
    # Checked and parsed from one descriptor (read_private). Do not source
    # shell syntax, expand variables or export these settings.
    values = {}
    for line in read_private(path).decode().splitlines():
        if not line.strip() or line.lstrip().startswith('#'):
            continue
        name, sep, value = line.partition('=')
        if (not sep or name in values or name not in
                ('BACKUP_AGE_RECIPIENT', 'BACKUP_CONTAINER_SAS_URL')
                or not value or re.search(r'[\s\x00-\x1f\x7f]', value)):
            fail('Use two unique literal NAME=value assignments in the backup settings file')
        values[name] = value
    if set(values) != {'BACKUP_AGE_RECIPIENT', 'BACKUP_CONTAINER_SAS_URL'}:
        fail('Backup settings need BACKUP_AGE_RECIPIENT and BACKUP_CONTAINER_SAS_URL')
    try:
        public_key = recipient(values['BACKUP_AGE_RECIPIENT'])
    except argparse.ArgumentTypeError:
        raise RecoveryError('Backup recipient must be a native age public key') from None
    return public_key, sas_url(values['BACKUP_CONTAINER_SAS_URL'])


def blob_url(container, name):
    return urlunsplit(container._replace(path=container.path + '/' + quote(name, safe='')))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def upload(container, archive, name, metadata=None):
    # PUT only, no list/read/delete or redirects. Transient failures are retried
    # with backoff; a retried conditional request that finds the blob present
    # may mean the earlier attempt succeeded unseen, so it fails as uncertain.
    # Larger archives use staged blocks; the final conditional commit is the
    # only publication. An error can leave uncommitted ciphertext blocks only.
    try:
        size = archive.stat().st_size
        if size > BLOCK_SIZE * MAX_BLOCKS:
            fail('Encrypted backup exceeds the supported block count')
        url = blob_url(container, name)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())

        def put(destination, data, length, headers):
            conditional = 'If-None-Match' in headers
            for attempt in range(RETRIES + 1):
                if attempt:
                    time.sleep(2 ** attempt)
                    if hasattr(data, 'seek'):
                        data.seek(0)
                request = urllib.request.Request(destination, data=data, method='PUT',
                    headers={'x-ms-version': '2023-11-03', 'Content-Length': str(length), **headers})
                try:
                    with opener.open(request, timeout=300) as response:
                        status = response.status
                        result.update(version=response.headers.get('x-ms-version-id', ''),
                                      etag=response.headers.get('ETag', ''))
                except urllib.error.HTTPError as error:
                    status = error.code
                except (OSError, http.client.HTTPException):
                    # Transient transport failures: URLError, timeouts, resets,
                    # TLS errors (ssl.SSLEOFError), IncompleteRead, BadStatusLine.
                    # Never rendered: the exception may carry the signed URL.
                    status = None
                if status == 201:
                    return
                if conditional and attempt and status in (409, 412):
                    fail('Backup upload outcome uncertain: a retried conditional PUT found the blob '
                         'already present; check it with a separate read credential before relying on it')
                if status is not None and status not in RETRY_STATUS:
                    fail('Backup upload failed (expected HTTP 201)')
            fail('Backup upload failed after retries')

        meta = {'x-ms-meta-' + key: str(value) for key, value in (metadata or {}).items()}
        result = {}
        with archive.open('rb') as stream:
            if size <= SINGLE_PUT_LIMIT:
                put(url, stream, size, {'x-ms-blob-type': 'BlockBlob',
                    'Content-Type': 'application/octet-stream', 'If-None-Match': '*', **meta})
            else:
                blocks = []
                while data := stream.read(BLOCK_SIZE):
                    block_id = base64.b64encode(f'{len(blocks):08d}'.encode()).decode()
                    put(url + '&comp=block&blockid=' + quote(block_id, safe=''), data, len(data),
                        {'Content-Type': 'application/octet-stream'})
                    blocks.append(block_id)
                body = ('<?xml version="1.0" encoding="utf-8"?><BlockList>' +
                        ''.join('<Latest>' + block_id + '</Latest>' for block_id in blocks) +
                        '</BlockList>').encode()
                put(url + '&comp=blocklist', body, len(body),
                    {'Content-Type': 'application/xml', 'x-ms-blob-content-type': 'application/octet-stream',
                     'If-None-Match': '*', **meta})
        return result
    except RecoveryError:
        raise
    except Exception:
        # HTTPError/URLError can contain the signed URL. Never stringify them.
        raise RecoveryError('Backup upload failed; no backup was published successfully') from None


# Issue 83 P-S: sfctl fetch-staged. The approved restore workflow encrypts a
# 1 h read SAS for exactly one restore-staging blob to the delivery key; it
# arrives only on stdin. The staged blob is the backup re-encrypted to the
# ephemeral restore identity, so the read SAS reaches no plaintext.
STAGED_DIR = Path('/data/restore-staged')
STAGED_NAME = r'[a-z0-9][a-z0-9-]{0,30}-[0-9]{1,20}-[0-9]{1,6}'
STAGED_SAS_LIFETIME = timedelta(minutes=65)
AGE_HEADER = b'age-encryption.org/v1\n'


def read_sas_url(value, account, name):
    # Fixed messages only: the URL, its signature and any fragment stay out.
    if (not isinstance(account, str) or not re.fullmatch(r'[a-z0-9]{3,24}', account)
            or not isinstance(name, str) or not re.fullmatch(STAGED_NAME, name)):
        fail('Invalid staged archive account or name')
    try:
        if not isinstance(value, str):
            raise TypeError()
        url = urlsplit(value)
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        now = _utcnow()
        def when(field):
            text = query[field][0]
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,7})?(?:Z|\+00:00)', text):
                fail('Invalid staged read SAS timestamp')
            return datetime.fromisoformat(text.replace('Z', '+00:00'))
        host = account + '.blob.core.windows.net'
        if (url.scheme != 'https' or url.netloc not in (host, host + ':443') or url.fragment
                or url.path != '/restore-staging/restore/' + name
                or any(len(values) != 1 for values in query.values())
                or query.get('sp') != ['r'] or query.get('sr') != ['b'] or query.get('spr') != ['https']
                or query.get('sks') != ['b']
                or any(field in query for field in ('si', 'ss', 'srt'))
                or set(query) - {'sv', 'sr', 'sp', 'spr', 'sig', 'skoid', 'sktid', 'skt', 'ske', 'sks', 'skv', 'se', 'st'}
                or any(not query.get(field, [''])[0] for field in
                       ('sig', 'sv', 'skoid', 'sktid', 'skt', 'ske', 'sks', 'skv', 'se'))
                or any(query[field][0] != '2023-11-03' for field in ('sv', 'skv'))
                or not now < when('se') <= now + STAGED_SAS_LIFETIME
                or when('se') > when('ske')
                or when('skt') > now or when('ske') - when('skt') > timedelta(days=7)
                or ('st' in query and (when('st') > now or when('se') - when('st') > STAGED_SAS_LIFETIME))):
            fail('Invalid staged read SAS; require a read-only user-delegation SAS for the one staged blob, at most 1 h')
        for field in ('skoid', 'sktid'):
            if not re.fullmatch(r'[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}', query[field][0]):
                fail('Invalid staged read SAS identity')
        if len(base64.b64decode(query['sig'][0], validate=True)) != 32:
            fail('Invalid staged read SAS signature')
        return value
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
        raise RecoveryError('Invalid staged read SAS') from None


def _file_sha256(path):
    result = hashlib.sha256()
    with Path(path).open('rb') as stream:
        while chunk := stream.read(1024 * 1024):
            result.update(chunk)
    return result.hexdigest()


def download_staged(url, name, sha256):
    # GET only, no proxy or redirect. A transient failure restarts from byte 0;
    # only a complete, hash-verified archive appears under its final name.
    if not re.fullmatch(STAGED_NAME, name) or not re.fullmatch(r'[0-9a-f]{64}', sha256):
        fail('Invalid staged archive name or hash')
    validate_staging_parent(STAGED_DIR.parent)
    with suppress(FileExistsError):
        STAGED_DIR.mkdir(mode=0o700)
    private_directory(STAGED_DIR)
    final = STAGED_DIR / (name + '.tar.age')
    info = final.lstat() if os.path.lexists(final) else None
    if info is not None and stat.S_ISREG(info.st_mode) and info.st_size > 0 and _file_sha256(final) == sha256:
        return {'path': str(final), 'sha256': sha256, 'size': info.st_size}
    # Leftovers are archives for a crypto-erased identity or interrupted temporaries.
    for path in STAGED_DIR.iterdir():
        if path.is_symlink() or path.is_file():
            path.unlink()
    temporary = None
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        for attempt in range(RETRIES + 1):
            if attempt:
                time.sleep(2 ** attempt)
            if temporary is not None:
                Path(temporary).unlink(missing_ok=True)
                temporary = None
            request = urllib.request.Request(url, method='GET', headers={'x-ms-version': '2023-11-03'})
            try:
                with opener.open(request, timeout=300) as response:
                    length = response.headers.get('Content-Length', '')
                    if (response.status != 200 or response.headers.get('x-ms-blob-type') != 'BlockBlob'
                            or not re.fullmatch(r'[0-9]{1,20}', length)
                            or not 0 < int(length) <= BLOCK_SIZE * MAX_BLOCKS):
                        fail('Staged archive response is not one block blob of a supported size')
                    length = int(length)
                    if shutil.disk_usage(STAGED_DIR).free < 3 * length:
                        fail('Not enough free space for the staged archive and its restore')
                    descriptor, temporary = tempfile.mkstemp(dir=STAGED_DIR)
                    digest, size = hashlib.sha256(), 0
                    with os.fdopen(descriptor, 'wb') as stream:
                        os.fchmod(stream.fileno(), 0o600)
                        while chunk := response.read(1024 * 1024):
                            if size < len(AGE_HEADER) and not (bytes(chunk[:len(AGE_HEADER) - size])
                                                                == AGE_HEADER[size:size + len(chunk)]):
                                fail('Staged archive is not an age file')
                            size += len(chunk)
                            if size > length:
                                fail('Staged archive length does not match')
                            digest.update(chunk)
                            stream.write(chunk)
                        stream.flush()
                        os.fsync(stream.fileno())
                    status = 200
            except RecoveryError:
                raise
            except urllib.error.HTTPError as error:
                status = error.code
            except (OSError, http.client.HTTPException):
                # Never rendered: the exception may carry the signed URL.
                status = None
            if status == 200:
                break
            if status is not None and status not in RETRY_STATUS:
                fail('Staged archive download failed (expected HTTP 200)')
        else:
            fail('Staged archive download failed after retries')
        if size != length or size < len(AGE_HEADER):
            fail('Staged archive length does not match')
        if digest.hexdigest() != sha256:
            fail('Staged archive hash mismatch')
        os.replace(temporary, final)
        temporary = None
        sync_directory(STAGED_DIR)
        return {'path': str(final), 'sha256': sha256, 'size': size}
    except RecoveryError:
        raise
    except Exception:
        raise RecoveryError('Staged archive download failed') from None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


def restart_services(compose, services):
    # Compose 2.38 (the CI runner) has no `start --wait`. Use the loaded
    # project model and health wait without replacing containers or images.
    if not services:
        return
    try:
        compose('up', '-d', '--no-recreate', '--no-build', '--pull', 'never',
                '--no-deps', '--wait', '--wait-timeout', '300', *services)
    except BaseException:
        print('ops-alert: service restart failed', file=sys.stderr)
        raise


def sync_directory(path):
    # Make a new directory entry durable (POSIX; the host job runs on Linux).
    if not hasattr(os, 'O_DIRECTORY'):
        return
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def publish_local(archive, destination, name):
    # The final name appears only complete: copy to a temporary name in the
    # same directory, fsync, then link it (link never replaces an existing
    # name). The temporary is removed on any failure or signal, including one
    # right after it is created. Both names carry this job's UUID.
    private_directory(destination)
    output = destination / name
    temporary = destination / ('.' + name + '.partial')
    for path in (output, temporary):
        if os.path.lexists(path):
            raise FileExistsError(errno.EEXIST, 'Local backup name already exists', path.name)
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
             | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_BINARY', 0))
    descriptor = target = None
    try:
        # No handled signal between the open and the stream taking over the
        # descriptor, so exactly one of them owns it when cleanup runs.
        with deferred_signals():
            descriptor = os.open(temporary, flags, 0o600)
            target = os.fdopen(descriptor, 'wb')
            descriptor = None  # the stream owns and closes it now
        with target, archive.open('rb') as source:
            shutil.copyfileobj(source, target)
            target.flush()
            os.fsync(target.fileno())
        with deferred_signals():
            os.link(temporary, output)
            temporary.unlink()
        sync_directory(destination)
    except BaseException:
        hold_signals()
        try:
            # Idempotent: a close that fails (already closed, EBADF) must not
            # replace the error that started cleanup or skip the unlink.
            with suppress(OSError):
                if target is not None:
                    target.close()
                elif descriptor is not None:
                    os.close(descriptor)
        finally:
            temporary.unlink(missing_ok=True)
        raise


def run(args, *, cwd=KIT, output=None, input_file=None, pass_fds=(), env=None):
    # Capture output privately rather than leaking config, archive filenames or
    # application/provider diagnostics into journald. No secret in args either.
    kwargs = {'cwd': cwd, 'stdout': output if output is not None else subprocess.PIPE,
              'stderr': subprocess.PIPE, 'stdin': input_file or subprocess.DEVNULL, 'pass_fds': pass_fds}
    if env is not None:
        kwargs['env'] = env
    if str(args[0]) == 'git':
        # Host operations always name the intended checkout explicitly. Inherited
        # Git context must not redirect its repository, index or configuration.
        kwargs['env'] = {key: value for key, value in os.environ.items() if not key.startswith('GIT_')}
    try:
        result = subprocess.run([str(arg) for arg in args], check=False, **kwargs)
    except OSError:
        raise RecoveryError('Cannot execute ' + str(args[0])) from None
    if result.returncode:
        fail('Command failed: ' + str(args[0]) + ' (exit ' + str(result.returncode) + ')')
    return result.stdout.decode() if output is None else ''


class Compose:
    def __init__(self, kit, name):
        self.kit = kit
        self.name = name
        self.files = []
        self.image_tag = kit_image_tag(kit)
        env = kit / '.secrets/compose.env'
        profiles = 'paperclip,hermes'
        if env.exists():
            for line in env.read_text().splitlines():
                if line.startswith('COMPOSE_PROFILES='):
                    profiles = line.split('=', 1)[1]
        if not profiles or not set(profiles.split(',')) <= {'paperclip', 'hermes'}:
            fail('Select paperclip, hermes or both profiles')
        self.profiles = [item for profile in profiles.split(',') for item in ('--profile', profile)]

    def __call__(self, *args, **kwargs):
        return run(['docker', 'compose', '--project-name', self.name,
                    '--env-file', '.secrets/compose.env', *self.profiles, *self.files, *args], cwd=self.kit,
                   env={**os.environ, 'KIT_IMAGE_TAG': self.image_tag}, **kwargs)

    def services(self):
        return self('config', '--services').split()

    def preserve_build_images(self):
        # An older upgrader or manual Compose invocation may have used a
        # fallback tag. Preserve the actual installed build before a candidate
        # can retag anything, including when every service is stopped.
        for service in self.services():
            if service in ('hermes', 'sandbox'):
                image = run(['docker', 'inspect', '--format', '{{.Image}}', self.container(service)]).strip()
                run(['docker', 'image', 'tag', image, 'software-factory-' + service + ':' + self.image_tag])

    def container(self, service):
        # Compose ps can include a run container left by a killed client.
        # Identify the persistent service independently of those one-offs.
        ids = run(['docker', 'container', 'ls', '--all', '--quiet', '--filter',
                   'label=com.docker.compose.project=' + self.name, '--filter',
                   'label=com.docker.compose.service=' + service, '--filter',
                   'label=com.docker.compose.oneoff=False']).split()
        if len(ids) != 1:
            fail('Expected exactly one container for ' + service)
        return ids[0]

    def mount(self, service, destination):
        raw = run(['docker', 'inspect', '--format', '{{json .Mounts}}', self.container(service)])
        matches = [m for m in json.loads(raw) if m['Destination'] == destination and m['Type'] == 'volume']
        if len(matches) != 1:
            fail('Expected a named volume for ' + service)
        return Path(matches[0]['Source'])

    def require_host_only(self, path):
        path = path.resolve()
        for service in self.services():
            raw = run(['docker', 'inspect', '--format', '{{json .Mounts}}', self.container(service)])
            for mount in json.loads(raw):
                if mount.get('Source'):
                    source = Path(mount['Source']).resolve()
                    if source == path or source in path.parents:
                        fail('Backup settings are reachable through a container mount')

    def images(self):
        images = {}
        for service in self.services():
            image_id = run(['docker', 'inspect', '--format', '{{.Image}}', self.container(service)]).strip()
            raw = run(['docker', 'image', 'inspect', '--format', '{{json .RepoDigests}}', image_id])
            images[service] = {'image_id': image_id, 'repo_digests': json.loads(raw) or []}
        return images

    def remove_containers(self, one_off_only=False):
        # A signal kills the 'docker compose run --rm' CLI (subprocess.run
        # kills its child), not the one-off container it started: that keeps
        # running with its volumes mounted, and 'compose rm'/'down' skip
        # one-offs. Remove this project's containers by label (with
        # one_off_only, only the one-offs) and their anonymous volumes.
        filters = ['--filter', 'label=com.docker.compose.project=' + self.name]
        if one_off_only:
            filters += ['--filter', 'label=com.docker.compose.oneoff=True']
        ids = run(['docker', 'container', 'ls', '--all', '--quiet', *filters]).split()
        if ids:
            run(['docker', 'rm', '--force', '--volumes', *ids])

    def hermes(self, stage, *args):
        # Bypass s6/the gateway completely. Only a one-shot CLI owns the stopped
        # home; neither backup nor import can start the application entrypoint.
        labels = (['--label', 'org.software-factory.recovery-run=' + self.recovery_run]
                  if hasattr(self, 'recovery_run') else [])
        return self('run', '--rm', '--no-deps', '-T', *labels, '--user', '10000:10000',
                    '--volume', str(stage) + ':/recovery',
                    '--env', 'HERMES_HOME=/opt/data', '--env', 'HOME=/opt/data',
                    '--entrypoint', PYTHON, 'hermes', '/kit/recovery-hermes.py', *args)


def schema_state(compose):
    # The tagged implementation discovers this journal in either schema.
    schema = compose('exec', '-T', 'postgres', 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1',
        '-U', 'paperclip', '-d', 'paperclip', '-c',
        "SELECT table_schema FROM information_schema.tables WHERE table_name = '__drizzle_migrations' "
        "AND table_schema IN ('drizzle', 'public') ORDER BY table_schema").split()
    if len(schema) != 1:
        fail('Paperclip migration journal missing or ambiguous')
    rows = compose('exec', '-T', 'postgres', 'psql', '-XAt', '-v', 'ON_ERROR_STOP=1',
        '-U', 'paperclip', '-d', 'paperclip', '-c',
        'SELECT coalesce(json_agg(t ORDER BY t.id), \'[]\'::json) FROM ' + schema[0] + '.__drizzle_migrations t')
    applied = json.loads(rows)
    if not applied:
        fail('Paperclip migration journal is empty')
    return {'journal': schema[0] + '.__drizzle_migrations', 'applied': applied}


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def image_pins(kit):
    text = (kit / 'compose.yaml').read_text() + (kit / 'Dockerfile.hermes').read_text()
    return sorted(set(re.findall(r'[A-Za-z0-9][A-Za-z0-9._/:+-]*@sha256:[a-f0-9]{64}', text)))


def kit_image_tag(kit):
    # Independent of the project name, checkout location and copied secrets.
    # The commit also separates identical code rebuilt for distinct releases.
    # Candidate builds cannot retag the previous kit's local images.
    files = {name: digest(path) for name, path in kit_files(kit, CODE).items()}
    return hashlib.sha256(json.dumps({'commit': kit_commit(kit), 'files': files}, sort_keys=True).encode()).hexdigest()


def installed_provenance(kit=None):
    kit = kit or KIT
    path = kit / '.kit-provenance.json'
    if not path.exists():
        return None
    record = json.loads(read_private(path))
    files = {name: digest(path) for name, path in kit_files(kit, CODE).items()}
    return record, files != record['files']


def kit_commit(kit=None):
    # The commit restore must check out. Git refuses a checkout root does not
    # own (safe.directory) rather than run its hooks or config: then 'unknown',
    # and the operator's pilot log is the record.
    kit = kit or KIT
    provenance = installed_provenance(kit)
    if provenance is not None:
        record, modified = provenance
        return 'unknown' if modified else commit_label(record['kit_commit'])
    try:
        value = run(['git', '-C', kit, 'rev-parse', '--verify', 'HEAD']).strip()
    except RecoveryError:
        return 'unknown'
    return commit_label(value)


def kit_modified():
    provenance = installed_provenance()
    if provenance is not None:
        return provenance[1]
    # Local edits to compared files make a later restore from the recorded
    # commit refuse, so record them.
    try:
        # Untracked files count: restore compares every file under the code
        # entries, tracked or not (ignored ones, such as .secrets, do not).
        # Scoped to the kit ('--', '.'): untracked files elsewhere in the
        # clone (docs/logs, other kits) are not the kit's code.
        return bool(run(['git', '-C', KIT, 'status', '--porcelain', '--', '.']).strip())
    except RecoveryError:
        return 'unknown'


def commit_label(value):
    # Archive data is untrusted: print only a well-formed object name.
    return value if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', value) else 'unknown'


def manifest(stage, images, schema, name, started):
    return {'format': 1, 'started_at': started, 'completed_at': utc(),
            'compose_project': name, 'kit_commit': kit_commit(),
            'kit_modified': kit_modified(),
            'images': images, 'image_pins': image_pins(KIT),
            'paperclip_schema': schema,
            'hermes_import': ['--force', '--keep-host', '--messaging-off'],
            'files': {name: digest(stage / name) for name in sorted(PAYLOADS)}}


def utc():
    return _utcnow().isoformat()


def validate_staging_parent(parent):
    # A private child is insufficient if another uid can rename it through a
    # writable parent. Standard root-owned sticky /tmp and /var/tmp are safe.
    parent = Path(parent).resolve(strict=True)
    for directory in (parent, *parent.parents):
        info = directory.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or (info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX)):
            fail('Staging ancestors must be root-owned and protected against renames')
    return parent


@contextmanager
def staging(parent):
    # A root-only tree on host storage. Nothing below it is mounted into an
    # application; only the one-shot Hermes CLI sees its own uid-owned subdir.
    parent = validate_staging_parent(parent)
    with tempfile.TemporaryDirectory(prefix='paperclip-hermes-recovery-', dir=parent) as directory:
        os.chmod(directory, 0o700)
        try:
            yield Path(directory)
        finally:
            # The final removal of staged plaintext must not be interrupted.
            hold_signals()


def hold_signals():
    # From here on a handled signal cannot interrupt cleanup (rmtree, service
    # restart, abandon); the job still ends with the error already raised.
    for number in SIGNALS:
        signal.signal(number, signal.SIG_IGN)


@contextmanager
def deferred_signals():
    # Block (not ignore) handled signals: one that arrives meanwhile is
    # delivered when the block ends, and the job still stops through
    # interrupted(). systemd's KillMode=mixed signals only this process.
    mask = getattr(signal, 'pthread_sigmask', None)
    previous = mask(signal.SIG_BLOCK, SIGNALS) if mask else None
    try:
        yield
    finally:
        if mask:
            mask(signal.SIG_SETMASK, previous)


def purge(stage, keep=()):
    # Remove staged plaintext now, before any long wait (service restart).
    # keep names non-secret files cleanup still needs (the Compose override).
    for path in stage.iterdir():
        if path.name in keep and path.is_file() and not path.is_symlink():
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def clear_stale(parent):
    # Called under the lock: a root-owned staging tree is a remnant of a run
    # that could not clean up (SIGKILL, power loss). Other owners' are not ours.
    parent = validate_staging_parent(parent)
    for path in parent.glob('paperclip-hermes-recovery-*'):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and info.st_uid == 0:
            shutil.rmtree(path)
            print('Removed stale private staging ' + path.name, file=sys.stderr)


def update_phase():
    try:
        return (LOCK_DIR / 'update-phase').read_text()
    except OSError:
        return None


def update_runs():
    # The update of Docker and Tailscale often runs just after the start of the host, when a workflow sends its first
    # commands. They wait while it holds the lock, for at most 50 minutes. The file alone can be left from a run that was killed.
    if update_phase() != 'locked':
        return False
    try:
        return run(['systemctl', 'show', '--property=ActiveState', '--value', UPDATE_UNIT]).strip() == 'activating'
    except Interrupted:
        raise
    except RecoveryError:
        return False


def wait_for_update():
    """Wait until the update that the host missed while it was off can restart nothing any more.

    It can still wait for the network, or for the lock that this command would take, and restart Docker just after the start
    of the applications. This does not wait for the end of the unit: its health check needs the applications.
    """
    while True:
        ended = update_phase() == 'done'
        try:
            state = dict(line.split('=', 1) for line in run(['systemctl', 'show', '--property=ActiveState,Job', UPDATE_UNIT]).splitlines())
        except Interrupted:
            raise
        except (RecoveryError, ValueError):
            return
        # A unit that waits for another one is still 'inactive', but it has a job. Then 'done' is of an older run.
        if state.get('ActiveState') == 'activating' and ended or state.get('ActiveState') != 'activating' and state.get('Job', '0') in ('', '0'):
            return
        time.sleep(2)


@contextmanager
def locked():
    import fcntl

    # A root-only directory, not world-writable /run/lock; never follow a link.
    with suppress(FileExistsError):
        LOCK_DIR.mkdir(mode=0o700)
    private_directory(LOCK_DIR)
    descriptor = os.open(LOCK_DIR / 'op.lock',
                         os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        busy = False
        while True:
            # Asked before the next try: an update that has just ended is then no refusal.
            updating = busy and update_runs()
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if busy and not updating:
                    raise RecoveryError('Another host operation is running') from None
            if updating:
                time.sleep(2)
            busy = True
        yield descriptor
    finally:
        os.close(descriptor)


def provider_secret(kit):
    # The key file of the chosen provider of Hermes. validate_env() refuses an unknown provider.
    provider = 'openai'
    for line in (kit / '.secrets/compose.env').read_text().splitlines():
        if line.strip().startswith('HERMES_PROVIDER='):
            provider = line.strip().split('=', 1)[1]
    return providers.PROVIDERS[provider]['secret']


def validate_config(kit):
    # Always this kit's validator, never host code from a restored directory.
    spec = importlib.util.spec_from_file_location('host_config', KIT / 'host-config.py')
    host = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(host)
    previous = Path.cwd()
    try:
        os.chdir(kit)
        host.validate_env()
    finally:
        os.chdir(previous)
    private_directory(kit / '.secrets')
    profiles = Compose(kit, 'paperclip-hermes').profiles
    required = [name for name in SECRET_FILES if name != 'openai-api-key']
    for name in [*required, provider_secret(kit)] if 'hermes' in profiles else required:
        if name.endswith('.pub'):
            continue
        private_file(kit / '.secrets' / name)


def config_backup(stage):
    # Fixed source set, never .git, runtime state, the host SAS, or an age identity.
    names = [*CONFIG, *('.secrets/' + name for name in SECRET_FILES)]
    chosen = provider_secret(KIT)
    if chosen in providers.EXTRA_SECRETS and (KIT / '.secrets' / chosen).exists():
        names.append('.secrets/' + chosen)
    for name in names:
        source = KIT / name
        entries = [source, *source.rglob('*')] if source.is_dir() else [source]
        if any(entry.is_symlink() for entry in entries):
            fail('Configuration backup refuses symlinks')
    run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cf', stage / 'config.tar',
         '-C', KIT, *names])


def wait_stack(compose, expected=None):
    # Persistent timers can fire while the daemon is still restoring containers.
    # Wait for existing services; never start a deliberately stopped project.
    expected = set(compose.services() if expected is None else expected)
    for attempt in range(61):
        running = compose('ps', '--services', '--status', 'running').split()
        if set(running) == expected:
            healthy = [run(['docker', 'inspect', '--format', '{{.State.Health.Status}}',
                            compose.container(service)]).strip() == 'healthy'
                       for service in sorted(expected)]
            if all(healthy):
                return running
        if attempt < 60:
            time.sleep(5)
    missing = sorted(expected - set(running))
    fail('Backup requires every selected existing service healthy within five minutes'
         + ('; not running: ' + ', '.join(missing) if missing else '; some are not healthy'))


def pre_stop_services(compose, reason='pre-stop'):
    # (receipt, captured services) of the pre-stop (or final) backup that left this
    # stack's writers stopped, or None without proof. The proof is that receipt, its
    # completed journal and the journal's own containers.
    paths = [STATE_DIR / name for name in ('last-backup.json', 'service-op.json')]
    if not all(path.exists() for path in paths):
        return None
    last, operation = (json.loads(read_private(path)) for path in paths)
    services = compose.services()
    captured = operation.get('previous_running')
    if not (last.get('success') is True and last.get('reason') == reason
            and operation.get('operation') == 'backup' and operation.get('phase') == 'complete'
            and operation.get('kit_path') == str(compose.kit.resolve()) and operation.get('project') == compose.name
            and isinstance(captured, list) and sorted(captured) == sorted(services)
            and operation.get('containers') == {service: compose.container(service) for service in services}):
        return None
    return last, captured


def running_details(compose, service):
    try:
        state = json.loads(run(['docker', 'inspect', '--format', '{{json .State}}', compose.container(service)]))
        return ' '.join(key + '=' + str(state.get(key)) for key in ('Status', 'Restarting', 'StartedAt', 'FinishedAt'))
    except Interrupted:
        raise
    except Exception:
        return 'state unavailable'


def stop_services(compose, services):
    """Stop the services and prove it, so that no dump or archive is read beside a writer.

    Issue 168: once in CI, 'compose stop' returned success and the next 'compose ps' still listed one of the
    services as running. The cause is unknown, so the second stop also records what Docker says about it.
    """
    if not services:
        return  # without a name, 'compose stop' would stop the whole project
    left = services
    for attempt in (1, 2):
        compose('stop', '--timeout', '90', *left)
        listed = compose('ps', '--services', '--status', 'running').split()
        left = [service for service in services if service in listed]
        if not left:
            return
        for service in left:
            print('NOTICE ' + service + ' still runs after stop ' + str(attempt) + ' of 2: ' + running_details(compose, service),
                  file=sys.stderr)
    fail('Services still run after two stops: ' + ', '.join(left))


def application_starts(compose, running):
    """The container of each application and its last start time, to see a start that is over again.

    Only the applications whose data the backup holds: a restart of caddy or the sandbox loses nothing.
    """
    return {service: run(['docker', 'inspect', '--format', '{{.Id}} {{.State.StartedAt}}', compose.container(service)]).strip()
            for service in ('paperclip', 'hermes') if service in running}


def stopped_for_same_stop(args, compose):
    # Issue 56: a successful pre-stop backup leaves the writers stopped. When the
    # same stop operation asks again (its first backup is too old by now), return
    # the services that backup captured: the new one reads them stopped and never
    # starts a writer, so no write can follow the first receipt. None means no
    # proof or a running writer: the backup then needs the whole running stack.
    # Issue 159: a final backup repeats an earlier final backup of any operation. A
    # teardown that stopped after its backup is dispatched again as a new one, and
    # nothing starts what a final backup stopped (kit-control.py start_services).
    proof = pre_stop_services(compose, args.reason)
    if proof is None:
        return None
    last, captured = proof
    same = ('target', 'vm_id') if args.reason == 'final' else ('target', 'vm_id', 'stop_operation_id')
    if any(last.get(key) != getattr(args, key) for key in same):
        return None
    if set(compose('ps', '--services', '--status', 'running').split()) & set(SERVICES):
        return None
    wait_stack(compose, [service for service in captured if service not in SERVICES])
    return captured


def service_operation(args, compose, running=None, stage=None, **details):
    if not getattr(args, '_track_service_operation', False):
        return
    record = {'protocol': 1, 'operation': args.command, 'phase': 'running',
              'run_id': uuid.uuid4().hex, 'kit_commit': kit_commit(),
              'kit_path': str(compose.kit.resolve()), 'project': compose.name,
              'previous_running': running or [],
              'containers': {name: compose.container(name) for name in (running or [])},
              'stage': str(stage) if stage is not None else None, **details}
    atomic_json(STATE_DIR / 'service-op.json', record)
    args._service_operation = record
    compose.recovery_run = record['run_id']


def update_service_operation(args, **changes):
    record = getattr(args, '_service_operation', None)
    if record is not None:
        record = {**record, **changes}
        atomic_json(STATE_DIR / 'service-op.json', record)
        args._service_operation = record


def finish_service_operation(args):
    update_service_operation(args, phase='complete')


def interrupted_operation(path):
    # The unresolved backup/restore journal, checked to be this kit's; None when nothing is unresolved.
    if not path.exists():
        return None
    record = json.loads(read_private(path))
    if record.get('phase') == 'complete':
        return None
    if (record.get('protocol') != 1 or record.get('operation') not in ('backup', 'restore')
            or record.get('phase') != 'running'
            or not isinstance(record.get('run_id'), str) or not re.fullmatch(r'[a-f0-9]{32}', record['run_id'])
            or record.get('kit_commit') != kit_commit()
            or not isinstance(record.get('project'), str)
            or not re.fullmatch(r'[a-z0-9][a-z0-9_-]*', record['project'])):
        fail('Invalid interrupted service operation identity')
    stage = record.get('stage')
    if stage is not None and (not isinstance(stage, str) or not Path(stage).is_absolute()
                              or not Path(stage).name.startswith('paperclip-hermes-recovery-')):
        fail('Invalid interrupted staging identity')
    return record


def remove_interrupted_stage(record):
    if record.get('stage') is not None and Path(record['stage']).exists():
        private_directory(record['stage'])
        shutil.rmtree(record['stage'])


def fail_last_operation(operation):
    # The interrupted run left its own outcome open.
    path = STATE_DIR / 'last-op.json'
    last = json.loads(read_private(path)) if path.exists() else {}
    if last.get('operation') == operation and last.get('phase') != 'failed':
        atomic_json(path, {**last, 'phase': 'failed', 'completed_at': utc()})


def recover_restore(record):
    # An interrupted off-site restore is abandoned, never replayed. Every step can be repeated, and the journal is
    # complete only after the last one.
    activated, target = record.get('installed_kit') is not None, record.get('target')
    if activated and record['installed_kit'] != str(KIT.resolve()):
        fail('The interrupted restore belongs to another installed kit')
    if target is not None and (not isinstance(target, str) or not Path(target).is_absolute()):
        fail('Invalid interrupted restore target')
    # Only containers carrying this restore's generation label can be removed.
    ids = run(['docker', 'container', 'ls', '--all', '--quiet', '--filter',
               'label=com.docker.compose.project=' + record['project'], '--filter',
               'label=org.software-factory.recovery-run=' + record['run_id']]).split()
    if ids:
        run(['docker', 'container', 'stop', '--time', '90', *ids])
        run(['docker', 'container', 'rm', '--volumes', *ids])
    remove_interrupted_stage(record)
    if activated:
        reverse_secrets()
    # The target was empty when this restore took it. After an import without --activate it stays for inspection.
    unchanged = record.get('step') == 'prepare'
    if target is not None and (activated or unchanged) and Path(target).exists():
        private_directory(target)
        empty_target(Path(target))
    if activated:
        drop_cleanup_record()
    if not unchanged:
        drop_restore_evidence()
    fail_last_operation('restore')
    atomic_json(STATE_DIR / 'service-op.json', {**record, 'phase': 'complete'})
    print('Interrupted restore removed before its import; no application data was changed.' if unchanged else
          'Interrupted restore fenced; inspect retained volumes and use a fresh project to restore again.')


def require_no_service_operation():
    path = STATE_DIR / 'service-op.json'
    if path.exists() and json.loads(read_private(path)).get('phase') != 'complete':
        fail('Recover the interrupted backup/restore before another operation')


def require_resolved_upgrade():
    path = STATE_DIR / 'last-op.json'
    if path.exists():
        record = json.loads(read_private(path))
        if record.get('operation') == 'upgrade' and record.get('phase') not in ('complete', 'rolled-back', 'prepare-failed'):
            fail('Recover the unresolved upgrade before taking a backup')


def backup(args):
    require_resolved_upgrade()
    args._restart_services = None
    try:
        return data_backup(args)
    except BaseException:
        # Only a pre-stop backup that actually reached writer shutdown needs
        # this restart. Invalid credentials/arguments must not start a stack.
        if args._restart_services is not None:
            compose, writers = args._restart_services
            with deferred_signals():
                restart_services(compose, writers)
            finish_service_operation(args)
        raise


def data_backup(args):
    if args.local_dir:
        if not args.recipient:
            fail('--local-dir requires --recipient')
        public_key, container = args.recipient, None
        args.local_dir = args.local_dir.resolve()
        private_directory(args.local_dir)
        if KIT == args.local_dir or KIT in args.local_dir.parents:
            fail('Local upload destination must be outside the kit')
    else:
        if args.recipient:
            fail('--recipient is only for --local-dir; configure the host settings file')
        public_key, container = backup_settings(args.env_file, KIT)
    config = {}
    host_config = BACKUP_ENV_FILE.parent / 'config.json'
    if container and host_config.exists():
        config = json.loads(read_private(host_config))
    args.target = getattr(args, 'target', None) or config.get('target') or ('local' if not container else None)
    args.vm_id = getattr(args, 'vm_id', None) or config.get('vm_id') or ('local' if not container else None)
    if not args.target or not args.vm_id:
        fail('Off-site backup requires target and VM identity, from arguments or host config.json')
    for value in (args.target, args.vm_id):
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_./:-]{1,512}', value):
            fail('Invalid backup target or VM identity')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,255}', args.target):
        fail('Invalid backup target name')
    reason = 'canary' if getattr(args, 'canary', False) else getattr(args, 'reason', 'nightly')
    if reason in ('pre-stop', 'final') and not getattr(args, 'stop_operation_id', None):
        fail('Pre-stop/final backups require --stop-operation-id')
    stop_id = getattr(args, 'stop_operation_id', None)
    if stop_id is not None and not re.fullmatch(r'[A-Za-z0-9_-]{1,255}', stop_id):
        fail('Invalid stop operation identity')
    if reason == 'canary':
        return canary(args, public_key, container)
    validate_config(KIT)
    compose = Compose(KIT, args.project)
    if container:
        compose.require_host_only(args.env_file)
    stopped = stopped_for_same_stop(args, compose) if reason in ('pre-stop', 'final') else None
    # The services to capture; after stopped_for_same_stop only the database runs.
    running = wait_stack(compose) if stopped is None else stopped
    started = utc()
    work_dir = args.work_dir.resolve()
    if work_dir == KIT or KIT in work_dir.parents:
        fail('Staging must be outside the kit')
    compose.require_host_only(work_dir)
    clear_stale(work_dir)
    try_remove_activation_copies()  # no restore is unresolved here: a cut-off cleanup ends with the next backup
    with staging(work_dir) as stage:
        # Finally restarts the original services even on dump/encryption/upload
        # failure; a partial stop also takes this path. A restart error fails.
        # On an error or signal, staged plaintext is deleted before the restart.
        try:
            service_operation(args, compose, running, stage)
            if reason in ('pre-stop', 'final'):
                # A failed retake leaves the writers as it found them: stopped.
                args._restart_services = (compose, [s for s in SERVICES if s in running] if stopped is None else [])
            stop_services(compose, [s for s in SERVICES if s in running])
            starts = application_starts(compose, running) if reason == 'final' else {}
            schema = schema_state(compose) if 'postgres' in running else {}
            with open(stage / 'database.dump', 'wb') as stream:
                if 'postgres' in running:
                    compose('exec', '-T', 'postgres', 'pg_dump', '-U', 'paperclip', '-d', 'paperclip',
                            '--format=custom', '--no-owner', '--no-acl', output=stream)
            config_backup(stage)
            for name, (service, destination) in VOLUMES.items():
                if service not in running:
                    with tarfile.open(stage / (name + '.tar'), 'w'):
                        pass
                    continue
                run(['tar', '--numeric-owner', '--acls', '--xattrs', '-cf', stage / (name + '.tar'),
                     '-C', compose.mount(service, destination), '.'])
            hermes_stage = stage / 'hermes-cli'
            hermes_stage.mkdir(mode=0o700)
            os.chown(hermes_stage, 10000, 10000)
            if 'hermes' in running:
                compose.hermes(hermes_stage, 'backup', '--output', '/recovery/hermes.zip', '--keep', '0')
                shutil.move(hermes_stage / 'hermes.zip', stage / 'hermes.zip')
            else:
                (stage / 'hermes.zip').touch()
            record = manifest(stage, compose.images(), schema, args.project, started)
            (stage / 'manifest.json').write_text(json.dumps(record, indent=2) + '\n')
        except BaseException:
            hold_signals()
            try:
                # A signal during the one-shot Hermes CLI leaves its one-off
                # container writing the stage with the Hermes home mounted:
                # remove it before the purge and the restart.
                remove_containers(compose, one_off_only=True)
            finally:
                purge(stage)
            raise
        finally:
            # A stop signal during the restart waits until it ends, so the
            # services this job stopped always come back.
            if reason not in ('pre-stop', 'final'):
                with deferred_signals():
                    restart_services(compose, [service for service in SERVICES if service in running])
                    finish_service_operation(args)
        # No plaintext aggregate archive is written: stream tar directly to age.
        with open(stage / 'backup.age', 'xb') as encrypted:
            process = subprocess.Popen(['age', '--encrypt', '--recipient', public_key],
                                       stdin=subprocess.PIPE, stdout=encrypted, stderr=subprocess.PIPE)
            try:
                with tarfile.open(fileobj=process.stdin, mode='w|') as archive:
                    for name in sorted(PAYLOADS | {'manifest.json'}):
                        archive.add(stage / name, arcname=name, recursive=False)
                process.stdin.close()
                process.stdin = None
                process.communicate()
                if process.returncode:
                    fail('age encryption failed')
            except BaseException:
                process.kill()
                process.wait()
                raise
        name = 'paperclip-hermes-' + _utcnow().strftime('%Y%m%dT%H%M%SZ-') + uuid.uuid4().hex + '.tar.age'
        def still_stopped():
            if reason in ('pre-stop', 'final'):
                stop_services(compose, [s for s in SERVICES if s in running])
            if reason == 'final':
                # Issue 168: a destroy deletes the disk after this backup, so what an application wrote since would be lost.
                now = application_starts(compose, running)
                again = [service for service in starts if now[service] != starts[service]]
                if again:
                    fail('Started again during the final backup: ' + ', '.join(again) + '. Take a new final backup')
        receipt = publish_backup(args, public_key, container, stage / 'backup.age', name, record, still_stopped)
        still_stopped()
        finish_service_operation(args)
        print('Backup published: ' + receipt['blob'])


def durable_private_directory(path):
    missing = []
    for directory in (path, *path.parents):
        if directory.exists():
            break
        missing.append(directory)
    for directory in reversed(missing):
        directory.mkdir(mode=0o700)
        sync_directory(directory.parent)
    private_directory(path)
    # Also covers retry after a previous mkdir's parent fsync failed.
    for directory in (path, *path.parents):
        sync_directory(directory)


def atomic_json(path, record):
    durable_private_directory(path.parent)
    descriptor, name = tempfile.mkstemp(prefix='.status-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'w') as stream:
            json.dump(record, stream, separators=(',', ':'))
            stream.write('\n')
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        sync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


STATE_DIR = Path('/data/paperclip-hermes')


def publish_backup(args, public_key, container, archive, name, record=None, still_stopped=lambda: None):
    # Issue 168: still_stopped stops a writer that runs again, and fails when it cannot. It comes before the receipt,
    # because a stop counts as backed up as soon as its receipt exists. An archive without a receipt counts for nothing.
    reason = 'canary' if getattr(args, 'canary', False) else getattr(args, 'reason', 'nightly')
    schema = (record or {}).get('paperclip_schema', {})
    pins = image_pins(KIT)
    # Full inventories stay in the encrypted manifest. Metadata and the public
    # receipt contain bounded identifiers, comfortably below Azure's 8 KiB cap.
    compact_digest = lambda value: hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    # As the manifest in the archive says it. Text, like every blob metadata value.
    modified = kit_modified() if record is None else record.get('kit_modified', 'unknown')
    metadata = {
        'kit_commit': kit_commit(), 'kit_modified': str(modified).lower(), 'image_digests': compact_digest(pins),
        'image_count': len(pins), 'schema': compact_digest(schema),
        'schema_count': len(schema.get('applied', [])),
        'recipient_fp': hashlib.sha256(public_key.encode()).hexdigest(),
        'target': getattr(args, 'target', 'local'), 'vm_id': getattr(args, 'vm_id', 'local'),
        'backup_id': uuid.uuid4().hex, 'completed_at': utc(), 'reason': reason,
    }
    if reason in ('pre-stop', 'final'):
        metadata.update(pre_stop='true', stop_operation_id=args.stop_operation_id)
    receipt = {**metadata, 'blob': 'backups/' + name, 'sha256': digest(archive),
               'size': archive.stat().st_size, 'success': True, 'data_backup': reason != 'canary'}
    if container:
        receipt.update(upload(container, archive, receipt['blob'], metadata) or {})
        still_stopped()
        receipt['completed_at'] = utc()
        # The receipt is an independent unique object, accessible without the VM.
        with tempfile.TemporaryDirectory(dir=archive.parent) as directory:
            path = Path(directory) / 'receipt.json'
            path.write_text(json.dumps(receipt) + '\n')
            upload(container, path, 'receipts/' + quote(metadata['target'], safe='') + '/' + metadata['backup_id'] + '.json')
    else:
        still_stopped()
        publish_local(archive, args.local_dir, name)
    atomic_json(STATE_DIR / ('last-canary.json' if reason == 'canary' else 'last-backup.json'), receipt)
    return receipt


def canary(args, public_key, container):
    # Credential proof only: no application stop and no data-backup clock reset.
    if container is None:
        fail('Canary requires an off-site upload credential')
    args.canary = True
    with staging(args.work_dir) as stage:
        archive = stage / 'canary.age'
        with archive.open('wb') as encrypted:
            run(['age', '--encrypt', '--recipient', public_key], output=encrypted)
        receipt = publish_backup(args, public_key, container, archive, 'canary-' + uuid.uuid4().hex + '.age')
    print('Canary published: ' + receipt['blob'])
    return receipt


def unpack_bundle(bundle, stage):
    expected = PAYLOADS | {'manifest.json'}
    seen = set()
    # A sparse member can declare any size and would fill the disk with zeros; the kit never writes one.
    limit = Path(bundle).stat().st_size
    with tarfile.open(bundle, 'r:') as archive:
        for member in archive:
            if (member.name not in expected or member.name in seen or not member.isfile()
                    or member.issparse() or member.size > limit):
                fail('Invalid recovery bundle member')
            seen.add(member.name)
            with archive.extractfile(member) as source, (stage / member.name).open('xb') as target:
                shutil.copyfileobj(source, target)
    if seen != expected:
        fail('Incomplete recovery bundle')
    record = json.loads((stage / 'manifest.json').read_text())
    # Check every field restore reads before anything starts, so nothing after
    # the services are up can fail on the manifest. The recovery point is
    # printed, so it must be a well-formed UTC time, not arbitrary text.
    if (not isinstance(record, dict) or record.get('format') != 1
            or not isinstance(record.get('files'), dict) or set(record['files']) != PAYLOADS
            or not isinstance(record.get('images'), dict)
            or not set(record['images']) <= {'postgres', *SERVICES}
            or not record['images']
            or not isinstance(record.get('paperclip_schema'), dict)
            or ('postgres' in record['images'] and not record['paperclip_schema'].get('applied'))
            or not all(isinstance(record.get(key), str) and UTC_TIME.fullmatch(record[key])
                       for key in ('started_at', 'completed_at'))):
        fail('Unsupported or incomplete recovery manifest')
    try:
        started, completed = (datetime.fromisoformat(record[key]) for key in ('started_at', 'completed_at'))
        if completed < started:
            fail('Recovery manifest timestamps are reversed')
    except ValueError:
        raise RecoveryError('Invalid recovery manifest timestamp') from None
    if any(digest(stage / name) != record['files'][name] for name in PAYLOADS):
        fail('Recovery payload checksum mismatch')
    return record


def kit_files(root, names):
    # Regular files below the named kit entries, without Python bytecode caches.
    files = {}
    for name in names:
        path = root / name
        for entry in ([path, *sorted(path.rglob('*'))] if path.is_dir() else [path]):
            relative = entry.relative_to(root)
            if '__pycache__' not in relative.parts and entry.is_file():
                files[relative.as_posix()] = entry
    return files


def write_private(path, data, mode):
    # A new file only; never through an existing name or link.
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_NOFOLLOW', 0)
             | getattr(os, 'O_BINARY', 0))
    with os.fdopen(os.open(path, flags, mode), 'wb') as stream:
        stream.write(data)
        os.chmod(path, mode)
        stream.flush()
        os.fsync(stream.fileno())


def install_kit(destination):
    # Copy this trusted kit's code, configuration and documentation with
    # explicit modes: the job's umask 077 must not make /kit unreadable to the
    # unprivileged container users (uid 10000 Hermes, Paperclip workers).
    for name, source in kit_files(KIT, CONFIG).items():
        directory = destination
        for part in PurePosixPath(name).parent.parts:
            directory = directory / part
            if not directory.is_dir():
                directory.mkdir()
            os.chmod(directory, 0o755)
        shutil.copyfile(source, destination / name)
        os.chmod(destination / name, 0o755 if source.stat().st_mode & 0o111 else 0o644)


def restore_config(archive, destination, commit='unknown', modified=False):
    # Restore trusts only data and secrets from the archive: age gives
    # confidentiality, not authenticity, and the manifest is in the same
    # payload. Code and configuration, hermes-config.yaml included, come from
    # this kit (KIT); archived copies must match it byte for byte, or the
    # restore is refused, naming the kit commit the manifest recorded.
    contents = {}
    with tarfile.open(archive) as source:
        for member in source:
            member_path = PurePosixPath(member.name)
            parts = member_path.parts
            if (not parts or member_path.is_absolute() or '..' in parts
                    or not (member.isfile() or member.isdir())
                    or (parts[0] not in CONFIG and member.name not in
                        ('.secrets', *('.secrets/' + name for name in (*SECRET_FILES, *providers.EXTRA_SECRETS))))):
                fail('Unsafe configuration archive')
            if member.isfile():
                if member.name in contents or member.issparse() or member.size > MEMBER_LIMIT:
                    fail('Unsafe configuration archive')
                with source.extractfile(member) as stream:
                    contents[member.name] = stream.read()
    archived = {name: data for name, data in contents.items()
                if PurePosixPath(name).parts[0] in CODE and '__pycache__' not in PurePosixPath(name).parts}
    trusted = {name: path.read_bytes() for name, path in kit_files(KIT, CODE).items()}
    if archived != trusted:
        fail('The backup was made with different kit code (kit commit ' + commit_label(commit)
             + (', with local changes' if modified else '') + '); '
             'check out the kit commit that made the backup and run its restore.sh '
             '(restore takes only data and secrets from the archive)')
    secrets = {name: contents.get('.secrets/' + name) for name in SECRET_FILES}
    if any(value is None for value in secrets.values()):
        fail('Configuration archive lacks the kit secrets')
    # Only the archive of a host with another provider has one. validate_config() refuses a missing key of the chosen one.
    secrets.update({name: contents['.secrets/' + name] for name in providers.EXTRA_SECRETS if '.secrets/' + name in contents})
    install_kit(destination)
    # Provenance comes from the trusted restore code's checkout, never the
    # untrusted archive's claimed commit. Hashes detect later local code edits.
    write_private(destination / '.kit-provenance.json', json.dumps({
        'kit_commit': kit_commit(),
        'files': {name: digest(path) for name, path in kit_files(destination, CODE).items()},
    }).encode(), 0o600)
    (destination / '.secrets').mkdir(mode=0o700)
    os.chmod(destination / '.secrets', 0o700)
    for name, data in secrets.items():
        write_private(destination / '.secrets' / name, data, 0o644 if name.endswith('.pub') else 0o600)


def restore_target(path, create=True):
    # A new root-only directory, or an existing empty one, reached only through
    # root-owned parents that nobody else can write (no swap of the path).
    # create=False makes the same checks and leaves the disk as it is.
    target = Path(path).absolute()
    if not target.name:
        fail('Restore target must be a new directory')
    target = target.parent.resolve() / target.name
    for directory in (target.parent, *target.parent.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            fail('Every parent of the restore target must be root-owned and not group/other-writable')
    if create:
        try:
            target.mkdir(mode=0o700)
            return target
        except FileExistsError:
            pass
    elif not os.path.lexists(target):
        return target
    # Checked outside the handler, so a refusal carries no exception context.
    private_directory(target)
    if any(target.iterdir()):
        fail('Restore target must be a new or empty directory')
    return target


def restored_settings(text, hostname=None):
    # The hostname is the only Compose setting restore changes. It also adds
    # KIT_MESSAGING_OFF=1: configure-hermes.py then switches every messaging
    # platform off at each start, so a restored bot cannot answer beside the
    # source host. The operator removes the line to turn messaging back on.
    if hostname:
        text = re.sub(r'(?m)^TAILSCALE_HOSTNAME=.*$', 'TAILSCALE_HOSTNAME=' + hostname, text)
    lines = [line for line in text.splitlines() if not line.startswith('KIT_MESSAGING_OFF=')]
    return '\n'.join([*lines, MESSAGING_OFF]) + '\n'


def empty_target(target):
    # The target is this job's root-only directory (restore_target): remove
    # what restore wrote, keep the directory itself.
    for path in target.iterdir():
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()


def remove_containers(compose, one_off_only=False):
    # A cleanup step: report a failure and let the remaining steps run.
    try:
        compose.remove_containers(one_off_only)
    except RecoveryError:
        print('Cleanup step failed: docker rm (' + ('one-off ' if one_off_only else '')
              + 'project containers)', file=sys.stderr)


def secret_directories():
    # The installed secrets, and beside them the complete replacement and the previous set during a switch.
    return tuple(KIT / name for name in ('.secrets', '.secrets-restored', '.secrets-previous'))


def remove_tree(path):
    if path.exists():
        shutil.rmtree(path)


def activate_secrets(target, compose):
    """Install the restored .secrets into this kit; return its Compose project with the restore's files and labels.

    sfctl, backups and upgrades always act on the installed kit. Without this they would start the restored project
    with the secrets that were generated when this host was prepared, which the restored database refuses.

    The replacement is complete and durable before one rename puts it in place, so .secrets never mixes two sets. The
    previous set stays beside it until the restore is complete; reverse_secrets() undoes every state in between.
    """
    live, restored, previous = secret_directories()
    sources = {path.name: path for directory in (live, target / '.secrets') for path in directory.iterdir()}
    if any(not stat.S_ISREG(path.lstat().st_mode) for path in sources.values()):
        fail('Secrets hold an unexpected entry')
    restored.mkdir(mode=0o700)
    for name, source in sorted(sources.items()):
        write_private(restored / name, source.read_bytes(), stat.S_IMODE(source.lstat().st_mode))
    sync_directory(restored)
    sync_directory(KIT)
    os.rename(live, previous)
    os.rename(restored, live)
    sync_directory(KIT)
    validate_config(KIT)
    installed = Compose(KIT, compose.name)
    installed.files = compose.files
    return installed


def reverse_secrets():
    # Back to the set from before the switch. Only for an unresolved restore: once it is complete, a previous set that
    # is still there is a leftover.
    live, restored, previous = secret_directories()
    remove_tree(restored)
    if previous.exists():
        if live.exists():
            os.rename(live, restored)
        os.rename(previous, live)
        sync_directory(KIT)
        remove_tree(restored)


def drop_cleanup_record():
    path = STATE_DIR / 'restore-cleanup.json'
    if path.exists():
        path.unlink()
        sync_directory(STATE_DIR)


def remove_activation_copies():
    # Plaintext that a complete activated restore no longer needs. Never while a restore is unresolved.
    # restore-cleanup.json names what is left to delete: the next backup replaces the restore's journal, and it
    # clears stale staging only in its own work directory.
    kits, path = [KIT], STATE_DIR / 'restore-cleanup.json'
    record = json.loads(read_private(path)) if path.exists() else None
    if record is not None:
        if any(not isinstance(record.get(key), str) or not Path(record[key]).is_absolute()
               for key in ('installed_kit', 'target', 'stage')):
            fail('Invalid restore cleanup record')
        kits.append(Path(record['installed_kit']))
    for kit in kits:
        for name in ('.secrets-restored', '.secrets-previous'):
            remove_tree(kit / name)
    if record is not None:
        if Path(record['stage']).exists():
            private_directory(record['stage'])
            remove_tree(Path(record['stage']))
        if Path(record['target']).exists():
            private_directory(record['target'])
            empty_target(Path(record['target']))
        drop_cleanup_record()


def try_remove_activation_copies():
    # For runs whose own result must not depend on it.
    try:
        remove_activation_copies()
    except (OSError, ValueError, RecoveryError):
        print('ops-alert: plaintext copies of the secrets remain; run sfctl restore-abort', file=sys.stderr)


def abandon(compose):
    # Preserve named volumes for deliberate inspection; never start a partially
    # restored application on the next reboot. Removing the containers with -v
    # deletes only their anonymous volumes (the sandbox's inherited /opt/data).
    # Every project container goes first, one-offs from 'run --rm' included:
    # compose rm and down skip those, and down cannot remove the network
    # while one still runs.
    remove_containers(compose)
    for args in (('rm', '--force', '--stop', '--volumes'), ('down',)):
        try:
            compose(*args)
        except RecoveryError:
            print('Cleanup step failed: docker compose ' + args[0], file=sys.stderr)


def remove_import_undo(home):
    # --keep-host takes a rollback ZIP of the freshly seeded destination.
    # It is not part of the recovery set and must not remain as plaintext.
    directory = home / 'backups'
    if directory.is_dir() and not directory.is_symlink():
        for path in directory.glob('pre-transfer-*.zip'):
            path.unlink()


def drop_restore_evidence():
    # Issue 99: evidence of an earlier restore must not outlive the data it names.
    path = STATE_DIR / 'last-restore.json'
    if path.exists():
        path.unlink()
        sync_directory(STATE_DIR)


def project_exists(name):
    # By label: also stopped containers and orphan volumes.
    return any(run(['docker', kind, 'ls', *extra, '--quiet', '--filter', 'label=com.docker.compose.project=' + name]).strip()
               for kind, extra in (('container', ['--all']), ('volume', []), ('network', [])))


def volumes_digest(name):
    """One value for exactly these volumes of the project: names and creation times. None when it has no volume."""
    volumes = run(['docker', 'volume', 'ls', '--quiet', '--filter', 'label=com.docker.compose.project=' + name]).split()
    if not volumes:
        return None
    # Docker prints the time in the daemon's time zone, which can change at a restart.
    created = {item['Name']: datetime.fromisoformat(item['CreatedAt'].replace('Z', '+00:00')).astimezone(timezone.utc).isoformat()
               for item in json.loads(run(['docker', 'volume', 'inspect', *volumes]))}
    return hashlib.sha256(json.dumps(created, sort_keys=True).encode()).hexdigest()


def check_restore(args):
    # Every refusal that needs no change. main() runs this before it writes a journal, so a refused restore keeps the
    # record of the one this host already holds.
    # Defense in depth for direct callers as well as argparse's required flag.
    if not args.fenced:
        fail('Restore requires --fenced before any operation')
    private_file(args.identity)
    activate, verify_only = getattr(args, 'activate', False), getattr(args, 'verify_only', False)
    if activate:
        # Issue 127: the restored code must be this kit's, so this kit can run it with the restored secrets.
        if verify_only:
            fail('A verify-only run activates nothing')
        # sfctl manages only this project: the secrets of another one would replace those of a live installation.
        if args.project != PROJECT:
            fail('--activate restores only the managed project ' + PROJECT)
    # Issue 199: a verify-only run must find this too, because the operator deletes the present data after it.
    if activate or verify_only:
        if kit_commit() == 'unknown' or kit_modified() is not False:
            fail('--activate requires an unmodified kit at a known commit')
        private_directory(KIT / '.secrets')
    # Restored files in .secrets-previous, for example, would pass for the secrets that a failed activation puts back.
    target, kit = Path(args.target).absolute(), KIT.resolve()
    target = target.parent.resolve() / target.name
    if target == kit or kit in target.parents:
        fail('Restore target must be outside the installed kit')
    if verify_only:
        return
    # Never restore into a project which has previous durable state.
    if project_exists(args.project):
        fail('Restore requires a fresh Compose project (no containers, volumes or networks)')


def prepare_restore(args, stage, target):
    # Everything that can refuse an archive before the import. It writes only to the private stage and the target.
    with open(stage / 'bundle.tar', 'xb') as stream:
        run(['age', '--decrypt', '--identity', args.identity.resolve(), args.archive.resolve()], output=stream)
    record = unpack_bundle(stage / 'bundle.tar', stage)
    restore_config(stage / 'config.tar', target, record.get('kit_commit', 'unknown'),
                   record.get('kit_modified') is True)
    if image_pins(target) != record.get('image_pins'):
        fail('Restored image pins differ from the manifest')
    if args.hostname and not re.fullmatch(r'[a-z0-9-]+\.[a-z0-9.-]+\.ts\.net', args.hostname):
        fail('Use the destination MagicDNS FQDN ending .ts.net')
    env_file = target / '.secrets/compose.env'
    env_file.write_text(restored_settings(env_file.read_text(), args.hostname))
    validate_config(target)
    # The destination was empty when the first Compose object was
    # constructed. Load the restored profile selection before create.
    compose = Compose(target, args.project)
    if set(compose.services()) != set(record['images']):
        fail('Restored profile selection differs from the backup')
    return record, compose


def restore(args):
    check_restore(args)
    activate = getattr(args, 'activate', False)
    if getattr(args, 'verify_only', False):
        target, work = restore_target(args.target, create=False), args.work_dir.resolve()
        if work == KIT or KIT in work.parents or work == target:
            fail('Verification staging must be outside the kit and the target')
        with staging(work) as stage:
            # The same checks as a real restore, with a target that is deleted together with the stage.
            (stage / 'kit').mkdir(mode=0o700)
            prepare_restore(args, stage, stage / 'kit')
            print('Verified recovery bundle hashes and manifest\nThis kit can restore this backup')
        return
    # No restore is unresolved here, so these are leftovers. Every restore removes them first: this one may reuse the
    # recorded target, and a later cleanup must not find its files there.
    remove_activation_copies()
    target = restore_target(args.target)
    compose = Compose(target, args.project)
    work_dir = args.work_dir.resolve()
    if work_dir == KIT or KIT in work_dir.parents or work_dir == target or target in work_dir.parents:
        fail('Restore staging must be outside both kit directories')
    try:
        clear_stale(work_dir)
    except BaseException:
        hold_signals()
        empty_target(target)
        raise
    with staging(work_dir) as stage:
        try:
            # Before the first plaintext: after a crash, the journal names the target and stage that recovery removes.
            service_operation(args, compose, stage=stage, step='prepare', target=str(target),
                              installed_kit=str(KIT.resolve()) if activate else None)
            record, compose = prepare_restore(args, stage, target)
            # A prepared host's mount marker belongs to this host, never the backup.
            if (KIT / '.secrets/bootstrap-mount').exists():
                shutil.copyfile(KIT / '.secrets/bootstrap-mount', target / '.secrets/bootstrap-mount')
            # Empty volumes must not inherit image-baked defaults before import.
            override = stage / 'restore-volumes.json'
            mounts = {service: [] for service in ('postgres', *SERVICES)}
            for name, (service, destination) in {**VOLUMES, 'hermes': ('hermes', '/opt/data'),
                    'sandbox': ('sandbox', '/workspace'), 'postgres': ('postgres', '/var/lib/postgresql/data')}.items():
                mounts[service].append({'type': 'volume', 'source': name, 'target': destination,
                                        'volume': {'nocopy': True}})
            mounts['paperclip'].append({'type': 'volume', 'source': 'public_ca',
                'target': '/caddy-ca', 'read_only': True, 'volume': {'nocopy': True}})
            override.write_text(json.dumps({'services': {service: {'volumes': volumes}
                                 for service, volumes in mounts.items()}}))
            compose.files = ['-f', 'compose.yaml', '-f', str(override)]
            compose('config', '--quiet')
        except BaseException:
            # Nothing was created yet: remove the decrypted secrets and copied
            # kit so the target holds no plaintext and a retry can reuse it.
            hold_signals()
            try:
                purge(stage)
            finally:
                empty_target(target)
            finish_service_operation(args)
            raise
        home = None
        installed = set(record['images'])
        try:
            update_service_operation(args, step='import')
            intent = getattr(args, '_service_operation', None)
            if intent is not None:
                compose.recovery_run = intent['run_id']
                # Generation label survives the ephemeral volume override.
                override_config = json.loads(override.read_text())
                for item in override_config['services'].values():
                    item['labels'] = {'org.software-factory.recovery-run': intent['run_id']}
                override.write_text(json.dumps(override_config))
            # Before the first data change: a restore that fails from here on may have replaced data.
            drop_restore_evidence()
            compose('create', '--build')
            # The policy is this kit's; defence in depth: check it against the
            # validator's own safety baseline with the pinned image's YAML
            # parser before any service reads it.
            if 'hermes' in installed:
                compose('run', '--rm', '--no-deps', '-T', '--entrypoint', PYTHON, 'hermes',
                        '/kit/validate-hermes-config.py', '/kit-config.yaml')
            for name, (service, destination) in VOLUMES.items():
                if service not in installed:
                    continue
                volume = compose.mount(service, destination)
                if any(volume.iterdir()):
                    fail('Restore refuses a nonempty destination volume')
                run(['tar', '--extract', '--file', stage / (name + '.tar'), '--directory', volume,
                     '--numeric-owner', '--same-owner', '--acls', '--xattrs'])
            # Start only the DB while restoring. No application scheduler exists
            # in any one-shot container: entrypoint is explicitly overridden.
            if 'postgres' in installed:
                compose('up', '-d', '--no-deps', '--wait', '--wait-timeout', '180', 'postgres')
                # Commit restore statements separately to bound schema locks.
                # Applications start only after a successful, checked restore.
                with open(stage / 'database.dump', 'rb') as stream:
                    compose('exec', '-T', 'postgres', 'pg_restore', '--exit-on-error',
                            '--no-owner', '--no-acl', '-U', 'paperclip', '-d', 'paperclip', input_file=stream)
                if schema_state(compose) != record['paperclip_schema']:
                    fail('Restored migration journal differs from the backup')
            if 'hermes' in installed:
                hermes_stage = stage / 'hermes-cli'
                hermes_stage.mkdir(mode=0o700)
                shutil.copyfile(stage / 'hermes.zip', hermes_stage / 'hermes.zip')
                os.chown(hermes_stage, 10000, 10000)
                os.chown(hermes_stage / 'hermes.zip', 10000, 10000)
                # A nocopy volume root is root:root 0755; give the home to the
                # Hermes user as the upstream s6 entrypoint would before import.
                home = compose.mount('hermes', '/opt/data')
                os.chown(home, 10000, 10000)
                os.chmod(home, 0o700)
                # Seed the kit policy before --keep-host merges the portable state.
                compose('run', '--rm', '--no-deps', '-T', '--entrypoint', '/bin/sh', 'hermes',
                        '-ec', '. /kit/hermes-secrets.sh; exec ' + PYTHON + ' /kit/configure-hermes.py')
                try:
                    compose.hermes(hermes_stage, 'import', '/recovery/hermes.zip', '--force', '--keep-host', '--messaging-off')
                finally:
                    # On a signal the import may still be running in its one-off
                    # container; the failure path removes it and repeats this.
                    remove_import_undo(home)
            # The root config.yaml is rewritten from this kit's policy on every
            # start (configure-hermes.py), as on the original host: no archive
            # setting reaches it. KIT_MESSAGING_OFF (restored_settings) makes
            # every start switch off each messaging platform in the root and
            # every profile, whatever credential the restored home holds.
            started = activate_secrets(target, compose) if activate else compose
            started('up', '-d', '--wait', '--wait-timeout', '300')
            if activate:
                args._activated = {'activated': True, 'volumes_sha256': volumes_digest(compose.name)}
            # Only short writes are left. The outcome is recorded before the journal completes: a crash in between
            # leaves an unresolved restore, never restored data without a record.
            hold_signals()
            if activate:
                atomic_json(STATE_DIR / 'restore-cleanup.json',
                            {'protocol': 1, 'installed_kit': str(KIT.resolve()), 'target': str(target), 'stage': str(stage)})
            getattr(args, '_record_outcome', lambda: None)()
            finish_service_operation(args)
        except BaseException:
            hold_signals()
            # abandon() still runs compose with the override file, which
            # holds only volume mounts: keep it until the project is down,
            # and take the project down even if the purge fails. A one-off
            # (validator, configure-hermes, Hermes import) whose compose
            # client a signal killed still runs with the stage and volumes
            # mounted: remove every project container before the purge.
            try:
                try:
                    remove_containers(compose)
                    purge(stage, keep=(override.name,))
                finally:
                    abandon(compose)
            finally:
                try:
                    # Again, now that no import can still be writing the home.
                    if home is not None:
                        remove_import_undo(home)
                finally:
                    if activate:
                        reverse_secrets()
                        empty_target(target)
                        drop_cleanup_record()
            raise
    if activate:
        # The running containers mount this kit now: these copies hold only second sets of plaintext secrets. The
        # staging is already gone here; the record names it for a run that was killed before that.
        try_remove_activation_copies()
    # The manifest was checked before applications started.
    print('Restore complete; messaging is off until you remove KIT_MESSAGING_OFF. '
          'Recovery point: ' + record['completed_at'])
    print('Reauthenticate OAuth logins and reconcile in-flight run IDs before submitting work.')


def interrupted(signum, frame):
    # One signal starts cleanup; later ones must not interrupt it (rmtree,
    # service restart), so every handled signal is ignored from here on.
    hold_signals()
    raise Interrupted('Recovery interrupted; cleaning private staging')


@contextmanager
def staged_inputs(args):
    # --staged consumes the one-use identity whatever happens, and with it the archive only that identity opens.
    # Only a verify-only run keeps them, for the restore that follows it.
    if args.staged and Path('/run') not in args.identity.resolve().parents:
        fail('Staged restore identity must be in /run')
    try:
        yield
    finally:
        if args.staged and not args.verify_only:
            args.identity.unlink(missing_ok=True)
            if args.archive.parent.resolve() == STAGED_DIR.resolve():
                args.archive.unlink(missing_ok=True)


def journaled(args, evidence=None):
    args._track_service_operation = True
    status = {'protocol': 1, 'operation': args.command, 'phase': 'running', 'started_at': utc()}
    old = STATE_DIR / 'last-op.json'
    prior = json.loads(read_private(old)) if old.exists() else {}
    # A verify-only run imports nothing, so it is no restore of this host.
    preserve = (getattr(args, 'verify_only', False) or prior.get('operation') == 'upgrade'
                and prior.get('phase') not in ('complete', 'rolled-back', 'prepare-failed'))
    if not preserve:
        atomic_json(old, status)

    def outcome(phase):
        status['phase'] = phase
        # One completion time for last-op.json and last-restore.json.
        completed = utc()
        if not preserve:
            atomic_json(old, {**status, 'completed_at': completed})
        # The restore evidence lives in its own file, which no backup or upgrade overwrites; it is written
        # even while an unresolved upgrade keeps last-op.json. restore() removes the old one before its first
        # data change, so a restore that fails later, or has no flags, leaves none. 'activated' tells a repeated
        # ph-restore that the installed kit runs the restored project, and volumes_sha256 which data it runs on.
        if evidence is not None and phase == 'complete':
            atomic_json(STATE_DIR / 'last-restore.json', {
                'protocol': 1, **evidence, 'activated': False, **getattr(args, '_activated', {}), 'completed_at': completed})

    args._record_outcome = lambda: outcome('complete')
    try:
        if args.command == 'backup':
            backup(args)
        else:
            restore(args)
        if status['phase'] != 'complete':
            outcome('complete')
    except BaseException:
        recorded = status['phase'] == 'complete'
        if not recorded or (getattr(args, '_service_operation', None) or {}).get('phase') != 'complete':
            if recorded:
                drop_restore_evidence()
            outcome('failed')
        raise


def main(argv=None):
    args = parser().parse_args(argv)
    evidence = restore_evidence(args) if args.command == 'restore' else None
    if os.geteuid() != 0:
        fail('Run the host recovery job as root')
    os.umask(0o077)
    for number in SIGNALS:
        signal.signal(number, interrupted)
    with locked():
        if args.command in ('backup', 'restore'):
            if args.command == 'backup':
                require_no_service_operation()
                require_resolved_upgrade()
                journaled(args)
                return
            with staged_inputs(args):
                # Running the restore again first removes what an interrupted one left, like sfctl recover.
                # A verify-only run changes nothing, so an open journal does not stop it: the operator may need this
                # answer before the deletion that lets sfctl restore-clear close the journal (issue 201).
                if not args.verify_only:
                    unresolved = interrupted_operation(STATE_DIR / 'service-op.json')
                    if unresolved is not None and unresolved['operation'] == 'restore':
                        recover_restore(unresolved)
                    require_no_service_operation()
                check_restore(args)
                journaled(args, evidence)
        elif args.command == 'rollback-point':
            require_no_service_operation()
            prior_path = STATE_DIR / 'last-op.json'
            prior = json.loads(read_private(prior_path)) if prior_path.exists() else {}
            if prior.get('operation') == 'upgrade' and prior.get('phase') not in ('complete', 'rolled-back', 'prepare-failed'):
                fail('Recover the interrupted upgrade before standalone rollback-point actions')
            spec = importlib.util.spec_from_file_location('kit_control', KIT / 'kit-control.py')
            control = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(control)
            control.r.RecoveryError = RecoveryError
            control.rollback_point(args.action, args.path, Compose(KIT, args.project))


GENERIC_FAILURE = ('Recovery failed; no successful result. '
                   'Check prerequisites, private inputs and service state.')


def report_failure(error):
    # The stderr lines for a failed job. Only this job's own messages are
    # rendered: network and subprocess exceptions may embed a signed URL,
    # credential or application configuration. A cleanup failure (such as the
    # service restart) can replace the error that started cleanup, so that one
    # is named too, unless it was deliberately suppressed (raise ... from None).
    lines = [str(error) if isinstance(error, RecoveryError) else GENERIC_FAILURE]
    earlier = None if error.__suppress_context__ else error.__context__
    if isinstance(earlier, RecoveryError):
        lines.append('Earlier error: ' + str(earlier))
    elif earlier is not None:
        lines.append('Earlier error: an unexpected failure before cleanup')
    return lines


if __name__ == '__main__':
    try:
        main()
    except (RecoveryError, OSError, ValueError, tarfile.TarError) as failure:
        print(*report_failure(failure), sep='\n', file=sys.stderr)
        sys.exit(1)
