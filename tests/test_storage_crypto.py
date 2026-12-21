import os
import stat
import subprocess
import tempfile
import uuid
from io import StringIO
from unittest import mock

from django.conf import settings
from django.core.management import call_command
import pytest

from photonix.photos.models import Library
from photonix.storage import crypto
from photonix.storage.crypto import (
    AgeError, StorageNotConfigured, decrypt_file, encrypt_file, ensure_library_keys,
    generate_identity, inspect_file, instance_identity, library_identity, open_secret,
    seal_secret,
)


pytestmark = pytest.mark.django_db


def FakeLibrary():
    """An unsaved Library with no keys (ensure_library_keys needs a saved one)."""
    return Library(name='crypto test')


@pytest.fixture(autouse=True)
def clear_crypto_caches():
    crypto.clear_caches()
    yield
    crypto.clear_caches()


@pytest.fixture
def workdir():
    path = tempfile.mkdtemp(prefix='photonix-crypto-test-')
    yield path
    subprocess.run(['rm', '-rf', path])


def make_library():
    library = Library.objects.create(name='crypto test')
    ensure_library_keys(library)
    return library


def write(path, data):
    with open(path, 'wb') as f:
        f.write(data)
    return path


def read(path):
    with open(path, 'rb') as f:
        return f.read()


def leftovers(directory):
    return sorted(name for name in os.listdir(directory) if name.endswith('.partial'))


def test_generate_identity_is_post_quantum():
    identity, recipient = generate_identity()
    assert identity.startswith('AGE-SECRET-KEY-PQ-1')
    assert recipient.startswith('age1pq1')
    assert crypto.recipient_for(identity) == recipient
    assert generate_identity()[0] != identity


def test_instance_identity_not_set(settings):
    settings.STORAGE_IDENTITY = ''
    with pytest.raises(StorageNotConfigured) as e:
        instance_identity()
    assert str(e.value) == 'PHOTONIX_STORAGE_IDENTITY is not set. Generate one with: python manage.py generate_storage_identity'
    with pytest.raises(StorageNotConfigured):
        seal_secret('secret')


def test_instance_identity_rejects_classic_key(settings):
    # A classic X25519 key, made the way an older age-keygen would
    output = subprocess.run(['age-keygen', '-pq=false'], capture_output=True, text=True, check=True).stdout
    classic = [line for line in output.splitlines() if line.startswith('AGE-SECRET-KEY-')][0]
    assert classic.startswith('AGE-SECRET-KEY-1')
    settings.STORAGE_IDENTITY = classic
    with pytest.raises(StorageNotConfigured) as e:
        instance_identity()
    assert str(e.value) == 'PHOTONIX_STORAGE_IDENTITY must be a post-quantum age identity (AGE-SECRET-KEY-PQ-1...).'


def test_test_settings_identity_is_post_quantum():
    assert instance_identity().startswith('AGE-SECRET-KEY-PQ-1')


def test_seal_and_open_secret(workdir):
    plaintext = 'K005-not-a-real-secret-' + uuid.uuid4().hex
    sealed = seal_secret(plaintext)
    assert sealed.startswith('-----BEGIN AGE ENCRYPTED FILE-----')
    assert plaintext not in sealed
    assert open_secret(sealed) == plaintext

    # Sealed values are post-quantum age files too
    info = inspect_file(write(os.path.join(workdir, 'sealed.age'), sealed.encode()))
    assert info['postquantum'] == 'yes'
    assert info['armor'] is True


def test_open_secret_with_wrong_instance_identity(settings):
    sealed = seal_secret('secret')
    settings.STORAGE_IDENTITY = generate_identity()[0]
    with pytest.raises(AgeError):
        open_secret(sealed)


def test_ensure_library_keys_once():
    library = Library.objects.create(name='crypto test')
    ensure_library_keys(library)
    assert library.age_recipient.startswith('age1pq1')
    assert library.age_identity_enc.startswith('-----BEGIN AGE ENCRYPTED FILE-----')
    stored = Library.objects.get(pk=library.pk)
    assert (stored.age_recipient, stored.age_identity_enc) == (library.age_recipient, library.age_identity_enc)
    identity = library_identity(library)
    assert identity.startswith('AGE-SECRET-KEY-PQ-1')
    assert identity not in library.age_identity_enc
    assert crypto.recipient_for(identity) == library.age_recipient

    recipient = library.age_recipient
    with mock.patch.object(crypto, 'generate_identity', side_effect=AssertionError('regenerated')):
        ensure_library_keys(library)
    assert library.age_recipient == recipient


def test_encrypt_decrypt_round_trip(workdir):
    library = make_library()
    data = os.urandom(300 * 1024)
    src = write(os.path.join(workdir, 'photo.jpg'), data)
    enc = os.path.join(workdir, 'out', 'photo.jpg.age')
    encrypt_file(src, enc, library)
    assert read(enc) != data
    assert data not in read(enc)

    dec = os.path.join(workdir, 'back', 'photo.jpg')
    decrypt_file(enc, dec, library)
    assert read(dec) == data
    assert leftovers(os.path.dirname(enc)) == []
    assert leftovers(os.path.dirname(dec)) == []


def test_encrypt_needs_only_the_recipient(workdir):
    library = make_library()
    public_only = FakeLibrary()
    public_only.age_recipient = library.age_recipient   # no sealed identity at all
    src = write(os.path.join(workdir, 'a'), b'hello')
    encrypt_file(src, os.path.join(workdir, 'a.age'), public_only)
    decrypt_file(os.path.join(workdir, 'a.age'), os.path.join(workdir, 'a.out'), library)
    assert read(os.path.join(workdir, 'a.out')) == b'hello'


def test_encrypt_refuses_classic_or_missing_recipient(workdir):
    library = FakeLibrary()
    src = write(os.path.join(workdir, 'a'), b'hello')
    with pytest.raises(AgeError):
        encrypt_file(src, os.path.join(workdir, 'a.age'), library)
    library.age_recipient = 'age1lvyvwawkr0mcnnnncaghunadrqkmuf9e6507x9y920xxpp866cnql7dp2z'
    with pytest.raises(AgeError):
        encrypt_file(src, os.path.join(workdir, 'a.age'), library)
    assert not os.path.exists(os.path.join(workdir, 'a.age'))
    assert leftovers(workdir) == []


@pytest.mark.parametrize('damage', ['truncate', 'bitflip_payload', 'bitflip_header'])
def test_damaged_file_fails_without_partial_output(workdir, damage):
    library = make_library()
    data = os.urandom(200 * 1024)
    src = write(os.path.join(workdir, 'photo'), data)
    enc = os.path.join(workdir, 'photo.age')
    encrypt_file(src, enc, library)
    blob = bytearray(read(enc))
    if damage == 'truncate':
        blob = blob[:len(blob) - 1000]
    elif damage == 'bitflip_payload':
        blob[-5000] ^= 0x01
    else:
        blob[100] ^= 0x01
    write(enc, bytes(blob))

    dec = os.path.join(workdir, 'out', 'photo')
    with pytest.raises(AgeError):
        decrypt_file(enc, dec, library)
    assert not os.path.exists(dec)
    assert leftovers(os.path.join(workdir, 'out')) == []


def test_failed_decrypt_keeps_existing_destination(workdir):
    library = make_library()
    enc = write(os.path.join(workdir, 'bad.age'), b'not an age file')
    dec = write(os.path.join(workdir, 'existing'), b'previous contents')
    with pytest.raises(AgeError):
        decrypt_file(enc, dec, library)
    assert read(dec) == b'previous contents'
    assert leftovers(workdir) == []


def test_other_library_cannot_decrypt(workdir):
    library_a = make_library()
    library_b = make_library()
    assert library_a.age_recipient != library_b.age_recipient
    src = write(os.path.join(workdir, 'a'), os.urandom(10 * 1024))
    enc = os.path.join(workdir, 'a.age')
    encrypt_file(src, enc, library_a)
    dec = os.path.join(workdir, 'a.out')
    with pytest.raises(AgeError):
        decrypt_file(enc, dec, library_b)
    assert not os.path.exists(dec)
    assert leftovers(workdir) == []


def test_two_libraries_in_one_process(workdir):
    library_a = make_library()
    library_b = make_library()
    files = {}
    for name, library in (('a', library_a), ('b', library_b)):
        src = write(os.path.join(workdir, name), os.urandom(2048))
        encrypt_file(src, src + '.age', library)
        files[name] = (src, library)
    for name in ('a', 'b', 'a'):
        src, library = files[name]
        out = src + '.out'
        decrypt_file(src + '.age', out, library)
        assert read(out) == read(src)
        os.unlink(out)


def test_replaced_identity_on_same_library_id_is_picked_up(workdir):
    library = make_library()
    src = write(os.path.join(workdir, 'a'), os.urandom(2048))
    first = library_identity(library)
    replacement = make_library()
    library.age_recipient = replacement.age_recipient
    library.age_identity_enc = replacement.age_identity_enc
    assert library_identity(library) != first
    encrypt_file(src, src + '.age', library)
    decrypt_file(src + '.age', src + '.out', library)
    assert read(src + '.out') == read(src)


def test_classic_identity_in_library_is_rejected(workdir):
    classic = _run_keygen_classic()
    library = FakeLibrary()
    library.age_identity_enc = seal_secret(classic)
    with pytest.raises(AgeError):
        library_identity(library)
    with pytest.raises(AgeError):
        decrypt_file(write(os.path.join(workdir, 'x.age'), b'x'), os.path.join(workdir, 'x'), library)


def _run_keygen_classic():
    out = subprocess.run([crypto.AGE_KEYGEN, '-pq=false'], capture_output=True, check=True).stdout.decode()
    return next(line.strip() for line in out.splitlines() if line.startswith('AGE-SECRET-KEY-1'))


def test_inspect_reports_post_quantum(workdir):
    library = make_library()
    for size in (0, 10 * 1024, 3 * 1024 * 1024):
        src = write(os.path.join(workdir, f'f{size}'), os.urandom(size))
        enc = src + '.age'
        encrypt_file(src, enc, library)
        info = inspect_file(enc)
        assert info['postquantum'] == 'yes'
        assert info['stanza_types'] == ['mlkem768x25519']
        assert info['sizes']['min_payload'] == size
    # The sealed library identity
    info = inspect_file(write(os.path.join(workdir, 'identity.age'), library.age_identity_enc.encode()))
    assert info['postquantum'] == 'yes'


def _files_containing(roots, needle):
    found = []
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            for filename in filenames:
                path = os.path.join(dirpath, filename)
                try:
                    if os.path.islink(path) or not os.path.isfile(path):
                        continue
                    with open(path, 'rb') as f:
                        if needle in f.read():
                            found.append(path)
                except OSError:
                    pass
    return found


def test_identity_never_in_child_arguments_or_on_disk(workdir):
    calls = []
    real_popen = subprocess.Popen

    def recording_popen(args, *a, **kw):
        calls.append((list(args), kw.get('env')))
        if '-i' in args:
            fd = int(args[args.index('-i') + 1].split('/dev/fd/')[1])
            assert stat.S_ISFIFO(os.fstat(fd).st_mode)
        return real_popen(args, *a, **kw)

    with mock.patch.object(subprocess, 'Popen', side_effect=recording_popen):
        library = make_library()
        identity = library_identity(library)
        crypto.clear_caches()
        src = write(os.path.join(workdir, 'a'), os.urandom(4096))
        encrypt_file(src, src + '.age', library)
        decrypt_file(src + '.age', src + '.out', library)
        open_secret(seal_secret('another secret'))

    assert read(src + '.out') == read(src)
    secrets = [identity, instance_identity()]
    programs = [args[0] for args, env in calls]
    assert 'age' in programs and 'age-keygen' in programs
    decrypts = [args for args, env in calls if args[0] == 'age' and '-d' in args]
    assert decrypts and all(args[args.index('-i') + 1].startswith('/dev/fd/') for args in decrypts)
    for args, env in calls:
        for secret in secrets:
            assert all(secret not in arg for arg in args)
            assert env is None or all(secret not in value for value in env.values())
    for secret in secrets:
        assert secret not in ''.join(os.environ.values())
        assert _files_containing([workdir, settings.DATA_DIR, settings.SCRATCH_DIR, tempfile.gettempdir()], secret.encode()) == []


def test_missing_binary_raises_age_error(workdir):
    with mock.patch.object(crypto, 'AGE_KEYGEN', 'age-keygen-not-installed'):
        with pytest.raises(AgeError):
            generate_identity()


def test_generate_storage_identity_command():
    out = StringIO()
    err = StringIO()
    call_command('generate_storage_identity', stdout=out, stderr=err)
    lines = out.getvalue().splitlines()
    assert len(lines) == 2
    assert lines[0].startswith('# public key: age1pq1')
    assert lines[1].startswith('AGE-SECRET-KEY-PQ-1')
    assert crypto.recipient_for(lines[1]) == lines[0][len('# public key: '):]
    assert 'PHOTONIX_STORAGE_IDENTITY' in err.getvalue()


def test_library_identity_cache_keyed_by_enc_value(workdir):
    library = make_library()
    first = library_identity(library)
    assert crypto._library_identity_cache.keys() == {(library.id, library.age_identity_enc)}
    assert library_identity(library) == first
