import base64
import hashlib
import os
import shutil
import tempfile
import uuid
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

import boto3
from moto import mock_aws
from botocore.exceptions import ClientError
import pytest

from photonix.storage import backends
from photonix.storage.backends import (
    BucketUnreachable, LocalBackend, ObjectInfo, ObjectNotFound, S3Backend, get_backend, normalise_prefix,
)
from photonix.storage.crypto import seal_secret


BUCKET = 'photonix-test'


@pytest.fixture
def workdir():
    path = tempfile.mkdtemp(prefix='photonix-backend-test-')
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.fixture
def aws(monkeypatch):
    # Never let real credentials or endpoints reach the mocked client
    for name in list(os.environ):
        if name.startswith('AWS_'):
            monkeypatch.delenv(name)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-east-1')
    with mock_aws():
        client = boto3.client('s3', region_name='us-east-1')
        client.create_bucket(Bucket=BUCKET)
        yield client


@pytest.fixture
def versioned_aws(aws):
    aws.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={'Status': 'Enabled'})
    return aws


def s3_backend(prefix='', **kwargs):
    return S3Backend(bucket=BUCKET, prefix=prefix, region='us-east-1', **kwargs)


def write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(data)
    return path


def read(path):
    with open(path, 'rb') as f:
        return f.read()


@pytest.fixture(params=['local', 's3'])
def backend(request, workdir):
    if request.param == 'local':
        yield LocalBackend(os.path.join(workdir, 'store'))
    else:
        request.getfixturevalue('aws')
        yield s3_backend(prefix='lib/')


def test_round_trip(backend, workdir):
    data = os.urandom(50 * 1024)
    src = write(os.path.join(workdir, 'src', 'photo.jpg'), data)
    key = '1/originals/abc.age'

    info = backend.put_file(src, key)
    assert info.key == key
    assert info.size == len(data)

    head = backend.head(key)
    assert head.last_modified is not None and head.last_modified.tzinfo is not None
    assert replace(head, last_modified=None) == ObjectInfo(key=key, size=len(data), etag=info.etag)
    assert backend.head('1/originals/missing.age') is None

    dst = os.path.join(workdir, 'dst', 'deep', 'photo.jpg')
    backend.get_to_file(key, dst)
    assert read(dst) == data
    assert [name for name in os.listdir(os.path.dirname(dst)) if name.endswith('.partial')] == []

    write(os.path.join(workdir, 'src', 'other'), b'x')
    backend.put_file(os.path.join(workdir, 'src', 'other'), '1/derived/abc/256x256_cover_q50.jpg.age')
    backend.put_file(os.path.join(workdir, 'src', 'other'), '2/originals/def.age')
    assert sorted(o.key for o in backend.list('1/')) == ['1/derived/abc/256x256_cover_q50.jpg.age', '1/originals/abc.age']
    assert sorted(o.key for o in backend.list()) == [
        '1/derived/abc/256x256_cover_q50.jpg.age', '1/originals/abc.age', '2/originals/def.age']

    backend.delete(key)
    assert backend.head(key) is None
    backend.delete(key)   # deleting a missing key is not an error
    with pytest.raises(ObjectNotFound):
        backend.get_to_file(key, os.path.join(workdir, 'dst', 'gone'))
    assert not os.path.exists(os.path.join(workdir, 'dst', 'gone'))


def test_test_connection(backend):
    ok, message = backend.test_connection()
    assert ok, message
    assert list(backend.list()) == []


def test_invalid_keys_rejected(backend, workdir):
    src = write(os.path.join(workdir, 'src', 'a'), b'a')
    for key in ('', '/abs', '../escape', 'a//b', 'a/./b', 'a/../../b'):
        with pytest.raises(ValueError):
            backend.put_file(src, key)


@pytest.mark.parametrize('prefix', ['tenant/', 'tenant', '/tenant/', 'tenant//'])
def test_prefix_applied_once(aws, workdir, prefix):
    backend = s3_backend(prefix=prefix)
    assert backend.prefix == 'tenant/'
    src = write(os.path.join(workdir, 'a'), b'hello')
    backend.put_file(src, '7/originals/x.age')

    raw_keys = [o['Key'] for o in aws.list_objects_v2(Bucket=BUCKET)['Contents']]
    assert raw_keys == ['tenant/7/originals/x.age']

    listed = list(backend.list())
    assert [o.key for o in listed] == ['7/originals/x.age']
    # Keys from list() go straight back in without the prefix doubling
    assert backend.head(listed[0].key).size == 5
    backend.get_to_file(listed[0].key, os.path.join(workdir, 'back'))
    assert read(os.path.join(workdir, 'back')) == b'hello'
    backend.delete(listed[0].key)
    assert aws.list_objects_v2(Bucket=BUCKET).get('KeyCount') == 0


def test_list_does_not_leak_other_prefixes(aws, workdir):
    src = write(os.path.join(workdir, 'a'), b'a')
    s3_backend(prefix='one/').put_file(src, 'k')
    s3_backend(prefix='one-two/').put_file(src, 'k')
    assert [o.key for o in s3_backend(prefix='one/').list()] == ['k']
    assert [o.key for o in s3_backend().list()] == ['one-two/k', 'one/k']


def test_empty_prefix(aws, workdir):
    backend = s3_backend(prefix='')
    backend.put_file(write(os.path.join(workdir, 'a'), b'a'), '1/originals/a.age')
    assert [o['Key'] for o in aws.list_objects_v2(Bucket=BUCKET)['Contents']] == ['1/originals/a.age']


def test_normalise_prefix():
    assert normalise_prefix('') == ''
    assert normalise_prefix(None) == ''
    assert normalise_prefix('/') == ''
    assert normalise_prefix('a/b') == 'a/b/'
    assert normalise_prefix('/a/b/') == 'a/b/'


def test_single_put_sends_content_md5(aws, workdir):
    data = os.urandom(20 * 1024)
    src = write(os.path.join(workdir, 'a'), data)
    backend = s3_backend()
    with mock.patch.object(backend.client, 'put_object', wraps=backend.client.put_object) as put:
        info = backend.put_file(src, 'a')
    assert put.call_count == 1
    assert put.call_args.kwargs['ContentMD5'] == base64.b64encode(hashlib.md5(data).digest()).decode()
    assert info.etag == hashlib.md5(data).hexdigest()


def test_multipart_above_threshold(aws, workdir):
    data = os.urandom(12 * 1024 * 1024)
    src = write(os.path.join(workdir, 'big'), data)
    backend = s3_backend(multipart_threshold=1024 * 1024, part_size=5 * 1024 * 1024)
    with mock.patch.object(backend.client, 'upload_part', wraps=backend.client.upload_part) as upload_part, \
            mock.patch.object(backend.client, 'put_object', wraps=backend.client.put_object) as put:
        info = backend.put_file(src, 'big.age')
    assert put.call_count == 0
    assert upload_part.call_count == 3
    for call in upload_part.call_args_list:
        body = call.kwargs['Body']
        assert call.kwargs['ContentMD5'] == base64.b64encode(hashlib.md5(body).digest()).decode()
    assert info.size == len(data)
    assert info.etag.endswith('-3')
    assert backend.head('big.age').size == len(data)
    backend.get_to_file('big.age', os.path.join(workdir, 'big.out'))
    assert read(os.path.join(workdir, 'big.out')) == data


def test_multipart_failure_aborts_upload(aws, workdir):
    src = write(os.path.join(workdir, 'big'), os.urandom(11 * 1024 * 1024))
    backend = s3_backend(multipart_threshold=1024 * 1024, part_size=5 * 1024 * 1024)
    real_upload_part = backend.client.upload_part
    calls = []

    def failing_upload_part(**kwargs):
        calls.append(kwargs['PartNumber'])
        if kwargs['PartNumber'] == 2:
            raise IOError('connection reset')
        return real_upload_part(**kwargs)

    with mock.patch.object(backend.client, 'upload_part', side_effect=failing_upload_part):
        with pytest.raises(IOError):
            backend.put_file(src, 'big.age')
    assert calls == [1, 2]
    assert backend.head('big.age') is None
    assert aws.list_multipart_uploads(Bucket=BUCKET).get('Uploads', []) == []


def test_threshold_boundary(aws, workdir, settings):
    settings.STORAGE_MULTIPART_THRESHOLD = 1024 * 1024
    backend = s3_backend()
    assert backend.multipart_threshold == 1024 * 1024
    backend.part_size = 5 * 1024 * 1024
    exact = write(os.path.join(workdir, 'exact'), os.urandom(1024 * 1024))
    over = write(os.path.join(workdir, 'over'), os.urandom(1024 * 1024 + 1))
    with mock.patch.object(backend.client, 'put_object', wraps=backend.client.put_object) as put, \
            mock.patch.object(backend.client, 'create_multipart_upload',
                              wraps=backend.client.create_multipart_upload) as create:
        backend.put_file(exact, 'exact')
        assert put.call_count == 1 and create.call_count == 0
        assert 'ContentMD5' in put.call_args.kwargs
        backend.put_file(over, 'over')
        assert put.call_count == 1 and create.call_count == 1
    assert backend.head('over').size == 1024 * 1024 + 1


def test_threshold_defaults_to_setting(settings):
    settings.STORAGE_MULTIPART_THRESHOLD = 1234
    with mock_aws():
        assert s3_backend().multipart_threshold == 1234


def test_delete_removes_all_versions(versioned_aws, workdir):
    backend = s3_backend(prefix='lib/')
    for i in range(3):
        backend.put_file(write(os.path.join(workdir, f'v{i}'), f'version {i}'.encode()), 'a.age')
    # A delete marker on top, as a plain DeleteObject would leave on B2
    versioned_aws.delete_object(Bucket=BUCKET, Key='lib/a.age')
    backend.put_file(write(os.path.join(workdir, 'other'), b'other'), 'a.age.keep')

    versions = versioned_aws.list_object_versions(Bucket=BUCKET)
    assert len([v for v in versions['Versions'] if v['Key'] == 'lib/a.age']) == 3
    assert len(versions['DeleteMarkers']) == 1

    backend.delete('a.age')
    versions = versioned_aws.list_object_versions(Bucket=BUCKET)
    assert [v['Key'] for v in versions.get('Versions', [])] == ['lib/a.age.keep']
    assert versions.get('DeleteMarkers', []) == []


def test_delete_unversioned_bucket(aws, workdir):
    backend = s3_backend()
    backend.put_file(write(os.path.join(workdir, 'a'), b'a'), 'a')
    backend.delete('a')
    assert aws.list_object_versions(Bucket=BUCKET).get('Versions', []) == []


def test_get_to_file_keeps_destination_on_failure(aws, workdir):
    backend = s3_backend()
    dst = write(os.path.join(workdir, 'dst'), b'previous')
    with pytest.raises(ObjectNotFound):
        backend.get_to_file('missing', dst)
    assert read(dst) == b'previous'
    assert [n for n in os.listdir(workdir) if n.endswith('.partial')] == []


class _BrokenBody:
    def __init__(self, chunks, fail=True):
        self.chunks = chunks
        self.fail = fail

    def iter_chunks(self, size):
        yield from self.chunks
        if self.fail:
            raise IOError('connection reset')


def _stub_get_object(backend, body, content_length):
    real = backend.read_client.get_object

    def get_object(**kwargs):
        response = real(**kwargs)
        response['Body'] = body
        response['ContentLength'] = content_length
        return response
    return mock.patch.object(backend.read_client, 'get_object', side_effect=get_object)


@pytest.mark.parametrize('body,length', [
    (_BrokenBody([b'abc'], fail=True), 6),
    (_BrokenBody([b'abc'], fail=False), 100),
])
def test_get_to_file_stream_failure_keeps_destination(aws, workdir, body, length):
    backend = s3_backend()
    backend.put_file(write(os.path.join(workdir, 'src'), b'0123456789'), 'a')
    dst = write(os.path.join(workdir, 'dst'), b'previous')
    with _stub_get_object(backend, body, length):
        with pytest.raises(IOError):
            backend.get_to_file('a', dst)
    assert read(dst) == b'previous'
    assert [n for n in os.listdir(workdir) if n.endswith('.partial')] == []


def test_missing_bucket_is_an_error_not_missing(aws, workdir):
    backend = S3Backend(bucket='no-such-bucket', region='us-east-1')
    # moto names the bucket error; real S3 and B2 answer a bare 404 to HeadObject
    with pytest.raises((BucketUnreachable, ClientError)):
        backend.head('a')
    bare_404 = ClientError({'Error': {'Code': '404'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'HeadObject')
    with mock.patch.object(backend.read_client, 'head_object', side_effect=bare_404):
        with pytest.raises(BucketUnreachable):
            backend.head('a')
    with pytest.raises(ClientError) as excinfo:
        backend.get_to_file('a', os.path.join(workdir, 'out'))
    assert excinfo.value.response['Error']['Code'] == 'NoSuchBucket'


def test_missing_key_is_none_or_not_found(aws, workdir):
    backend = s3_backend()
    assert backend.head('missing') is None
    with pytest.raises(ObjectNotFound):
        backend.get_to_file('missing', os.path.join(workdir, 'out'))


def test_other_errors_are_not_missing(aws):
    backend = s3_backend()
    error = ClientError({'Error': {'Code': 'InternalError'}, 'ResponseMetadata': {'HTTPStatusCode': 500}}, 'HeadObject')
    with mock.patch.object(backend.read_client, 'head_object', side_effect=error):
        with pytest.raises(ClientError):
            backend.head('a')
    error = ClientError({'Error': {'Code': 'AccessDenied'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'GetObject')
    with mock.patch.object(backend.read_client, 'get_object', side_effect=error):
        with pytest.raises(ClientError):
            backend.get_to_file('a', '/nonexistent/out')


def test_failed_abort_is_logged_and_original_error_raised(aws, workdir):
    src = write(os.path.join(workdir, 'big'), os.urandom(6 * 1024 * 1024))
    backend = s3_backend(multipart_threshold=1024 * 1024, part_size=5 * 1024 * 1024)
    with mock.patch.object(backend.client, 'upload_part', side_effect=IOError('boom')), \
            mock.patch.object(backend.client, 'abort_multipart_upload', side_effect=RuntimeError('abort failed')), \
            mock.patch.object(backends.logger, 'warning') as warning:
        with pytest.raises(IOError, match='boom'):
            backend.put_file(src, 'big.age')
    assert warning.call_count == 1
    logged = ' '.join(str(a) for a in warning.call_args.args)
    assert BUCKET in logged and 'big.age' in logged


def test_delete_null_version_object(versioned_aws, workdir):
    # Written before versioning was enabled, so its VersionId is null
    versioned_aws.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={'Status': 'Suspended'})
    versioned_aws.put_object(Bucket=BUCKET, Key='lib/a.age', Body=b'old')
    versioned_aws.put_bucket_versioning(Bucket=BUCKET, VersioningConfiguration={'Status': 'Enabled'})
    versions = versioned_aws.list_object_versions(Bucket=BUCKET)['Versions']
    assert [v['VersionId'] for v in versions] == ['null']

    s3_backend(prefix='lib/').delete('a.age')
    listing = versioned_aws.list_object_versions(Bucket=BUCKET)
    assert listing.get('Versions', []) == []
    assert listing.get('DeleteMarkers', []) == []


def test_delete_missing_key_leaves_no_delete_marker(versioned_aws):
    s3_backend().delete('never-existed')
    listing = versioned_aws.list_object_versions(Bucket=BUCKET)
    assert listing.get('Versions', []) == []
    assert listing.get('DeleteMarkers', []) == []


def test_test_connection_reports_failure(aws):
    ok, message = S3Backend(bucket='no-such-bucket', region='us-east-1').test_connection()
    assert not ok
    assert 'NoSuchBucket' in message


def test_client_config():
    with mock_aws():
        backend = S3Backend(bucket=BUCKET, endpoint_url='https://s3.eu-central-003.backblazeb2.com',
                            region='eu-central-003', access_key_id='id', secret_access_key='secret',
                            addressing_style='path')
    config = backend.client.meta.config
    assert backend.client.meta.endpoint_url == 'https://s3.eu-central-003.backblazeb2.com'
    assert backend.client.meta.region_name == 'eu-central-003'
    assert config.s3['addressing_style'] == 'path'
    assert config.request_checksum_calculation == 'when_required'
    assert config.response_checksum_validation == 'when_required'

    with mock_aws():
        backend = S3Backend(bucket=BUCKET, region='us-east-1', checksum_mode='when_supported')
    assert backend.client.meta.config.request_checksum_calculation == 'when_supported'
    assert backend.client.meta.config.response_checksum_validation == 'when_supported'


def fake_location(**overrides):
    values = dict(
        id=uuid.uuid4(), backend='S3', bucket=BUCKET, prefix='p/', endpoint_url='', region='us-east-1',
        access_key_id='testing', secret_access_key_enc=seal_secret('testing'),
        addressing_style='auto', checksum_mode='when_required', updated_at=1,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def test_get_backend_from_location(aws, workdir):
    location = fake_location()
    backend = get_backend(location)
    assert isinstance(backend, S3Backend)
    assert backend.prefix == 'p/'
    assert backend.client.meta.config.request_checksum_calculation == 'when_required'
    assert get_backend(location) is backend   # cached per location

    backend.put_file(write(os.path.join(workdir, 'a'), b'a'), 'k')
    assert [o['Key'] for o in aws.list_objects_v2(Bucket=BUCKET)['Contents']] == ['p/k']

    location.updated_at = 2
    location.prefix = 'q/'
    rebuilt = get_backend(location)
    assert rebuilt is not backend
    assert rebuilt.prefix == 'q/'


def test_get_backend_rejects_unknown_backend():
    with pytest.raises(ValueError):
        get_backend(SimpleNamespace(id=uuid.uuid4(), backend='Lo', updated_at=None))


def test_s3_copy_is_server_side_and_respects_prefix(aws, workdir):
    backend = s3_backend(prefix='p/')
    path = os.path.join(workdir, 'f')
    write(path, b'hello')
    backend.put_file(path, 'lib/originals/a')
    backend.copy('lib/originals/a', 'lib/quarantine/20260101/originals/a')
    assert backend.head('lib/quarantine/20260101/originals/a').size == 5
    assert backend.head('lib/originals/a').size == 5
    assert aws.get_object(Bucket=BUCKET, Key='p/lib/quarantine/20260101/originals/a')['Body'].read() == b'hello'
    with pytest.raises(ObjectNotFound):
        backend.copy('lib/originals/missing', 'lib/quarantine/x')
