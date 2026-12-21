"""age encryption for object storage.

This is the only module that runs the age binaries (`age`, `age-keygen`,
`age-inspect`, installed in the Docker images). Every object Photonix writes
to a remote location is a standard age file, so the stock
`age -d -i key.txt` recovers it without Photonix.

All keys are age's native hybrid post-quantum type (ML-KEM-768 + X25519):
identities `AGE-SECRET-KEY-PQ-1...`, recipients `age1pq1...`.

Identities never go on a child's command line, in its environment or on
disk: they are written into an anonymous pipe and handed to `age` as
`-i /dev/fd/N`. That leaves stdin free for the input and stdout for the
output where a caller needs them.
"""

import json
import os
import subprocess
import tempfile
import threading

from django.conf import settings


AGE = 'age'
AGE_KEYGEN = 'age-keygen'
AGE_INSPECT = 'age-inspect'

PQ_IDENTITY_PREFIX = 'AGE-SECRET-KEY-PQ-1'
PQ_RECIPIENT_PREFIX = 'age1pq1'

NOT_CONFIGURED_MESSAGE = (
    'PHOTONIX_STORAGE_IDENTITY is not set. Generate one with: '
    'python manage.py generate_storage_identity'
)
NOT_POST_QUANTUM_MESSAGE = (
    'PHOTONIX_STORAGE_IDENTITY must be a post-quantum age identity '
    '(AGE-SECRET-KEY-PQ-1...).'
)


class StorageNotConfigured(Exception):
    pass


class AgeError(Exception):
    """The age binary exited non-zero or produced unexpected output."""


_recipient_cache = {}
_library_identity_cache = {}
_cache_lock = threading.Lock()


def _run(args, input=None, identity=None):
    """Run an age binary and return its stdout as bytes.

    `identity`, if given, is passed through a pipe as `-i /dev/fd/N`. The
    identity is a single short line, far below the pipe buffer size, so it is
    written and the write end closed before the child starts; the child
    reads it and sees EOF.
    """
    args = list(args)
    pass_fds = ()
    read_fd = None
    if identity is not None:
        read_fd, write_fd = os.pipe()
        try:
            os.write(write_fd, identity.encode('ascii') + b'\n')
        finally:
            os.close(write_fd)
        args[1:1] = ['-i', f'/dev/fd/{read_fd}']
        pass_fds = (read_fd,)
    try:
        result = subprocess.run(
            args,
            input=input,
            stdin=None if input is not None else subprocess.DEVNULL,
            capture_output=True,
            pass_fds=pass_fds,
        )
    except FileNotFoundError as e:
        raise AgeError(f'{args[0]} is not installed: {e}') from e
    finally:
        if read_fd is not None:
            os.close(read_fd)
    if result.returncode != 0:
        stderr = result.stderr.decode('utf-8', 'replace').strip()
        raise AgeError(f'{args[0]} exited with {result.returncode}: {stderr}')
    return result.stdout


def _is_pq_identity(value):
    return isinstance(value, str) and value.startswith(PQ_IDENTITY_PREFIX)


def _is_pq_recipient(value):
    return isinstance(value, str) and value.startswith(PQ_RECIPIENT_PREFIX)


def generate_identity():
    """Return a new (identity, recipient) post-quantum key pair."""
    output = _run([AGE_KEYGEN]).decode('ascii')
    identity = None
    recipient = None
    for line in output.splitlines():
        line = line.strip()
        if line.startswith('AGE-SECRET-KEY-'):
            identity = line
        elif line.startswith('# public key: '):
            recipient = line[len('# public key: '):].strip()
    if not _is_pq_identity(identity) or not _is_pq_recipient(recipient):
        raise AgeError('age-keygen did not produce a post-quantum key pair')
    return identity, recipient


def recipient_for(identity):
    """Return the public recipient for an identity (`age-keygen -y`)."""
    with _cache_lock:
        cached = _recipient_cache.get(identity)
    if cached:
        return cached
    recipient = _run([AGE_KEYGEN, '-y'], input=identity.encode('ascii') + b'\n').decode('ascii').strip()
    if not recipient.startswith('age1'):
        raise AgeError('age-keygen -y did not produce a recipient')
    with _cache_lock:
        _recipient_cache[identity] = recipient
    return recipient


def instance_identity():
    """Return the instance identity from settings.STORAGE_IDENTITY."""
    value = (getattr(settings, 'STORAGE_IDENTITY', '') or '').strip()
    if not value:
        raise StorageNotConfigured(NOT_CONFIGURED_MESSAGE)
    if not _is_pq_identity(value):
        raise StorageNotConfigured(NOT_POST_QUANTUM_MESSAGE)
    return value


def instance_recipient():
    return recipient_for(instance_identity())


def seal_secret(plaintext):
    """Encrypt a short secret to the instance recipient, ASCII-armored."""
    recipient = instance_recipient()
    return _run([AGE, '-a', '-r', recipient], input=plaintext.encode('utf-8')).decode('ascii')


def open_secret(armored):
    """Decrypt a value made by seal_secret with the instance identity."""
    return _run([AGE, '-d'], input=armored.encode('ascii'), identity=instance_identity()).decode('utf-8')


def ensure_library_keys(library):
    """Give the library its own key pair, at most once.

    The recipient is stored in the clear; the identity is sealed to the
    instance recipient. Both are written by one conditional UPDATE that only
    matches while no recipient is stored, so of several concurrent first
    calls exactly one wins. Every caller then re-reads the row and takes the
    stored recipient, so nothing is ever encrypted to a key whose identity
    was not saved. (A plain save() is no use here: VersionedModel.save drops
    update_fields and would write every stale field back.)
    """
    from django.utils import timezone

    from photonix.photos.models import Library

    if not (library.age_recipient and library.age_identity_enc):
        identity, recipient = generate_identity()
        sealed = seal_secret(identity)
        Library.objects.filter(pk=library.pk, age_recipient='').update(
            age_recipient=recipient, age_identity_enc=sealed, updated_at=timezone.now())
        stored = Library.objects.values('age_recipient', 'age_identity_enc').get(pk=library.pk)
        library.age_recipient = stored['age_recipient']
        library.age_identity_enc = stored['age_identity_enc']
    if not (library.age_recipient and library.age_identity_enc):
        raise AgeError(f'Library {library.id} has a recipient but no stored identity')


def library_identity(library):
    """Return the library's identity, opened once per process."""
    if not library.age_identity_enc:
        raise StorageNotConfigured(f'Library {library.id} has no storage keys')
    cache_key = (library.id, library.age_identity_enc)
    with _cache_lock:
        cached = _library_identity_cache.get(cache_key)
    if cached:
        return cached
    identity = open_secret(library.age_identity_enc).strip()
    if not _is_pq_identity(identity):
        raise AgeError(f'Library {library.id} identity is not a post-quantum age identity')
    with _cache_lock:
        for stale in [k for k in _library_identity_cache if k[0] == library.id]:
            del _library_identity_cache[stale]
        _library_identity_cache[cache_key] = identity
    return identity


def clear_caches():
    with _cache_lock:
        _recipient_cache.clear()
        _library_identity_cache.clear()


def _run_to_file(args, dst, identity=None):
    """Run age writing to a temporary file beside dst, then rename it into
    place, so a failed run never leaves a partial dst behind."""
    dst_dir = os.path.dirname(os.path.abspath(dst))
    os.makedirs(dst_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dst_dir, prefix='.' + os.path.basename(dst) + '.', suffix='.partial')
    os.close(fd)
    try:
        _run(args[:1] + ['-o', tmp] + args[1:], identity=identity)
        os.replace(tmp, dst)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def encrypt_file(src, dst, library):
    """Encrypt src to dst for the library. Needs only the public recipient."""
    recipient = library.age_recipient
    if not _is_pq_recipient(recipient):
        raise AgeError(f'Library {library.id} has no post-quantum recipient')
    _run_to_file([AGE, '-r', recipient, src], dst)


def decrypt_file(src, dst, library):
    """Decrypt src to dst with the library's identity."""
    _run_to_file([AGE, '-d', src], dst, identity=library_identity(library))


def inspect_file(path):
    """Return `age-inspect --json` for a file as a dict (no key needed)."""
    return json.loads(_run([AGE_INSPECT, '--json', path]))
