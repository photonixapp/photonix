"""Storage backends: a local directory and S3-compatible object storage.

Keys passed to and returned by a backend are relative to the backend: an
S3Backend adds its location's prefix on the way out and strips it on the way
in, so a key from list() can be passed straight back to head(), get or
delete without the prefix being applied twice.
"""

import base64
import hashlib
import os
import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Optional, Protocol

from django.conf import settings

from photonix.web.utils import logger


COPY_CHUNK_SIZE = 1024 * 1024
DEFAULT_PART_SIZE = 64 * 1024 * 1024
MAX_PARTS = 10000
S3_MIN_PART_SIZE = 5 * 1024 * 1024
READ_CONNECT_TIMEOUT = 5
READ_READ_TIMEOUT = 20
READ_MAX_RETRIES = 2


class ObjectNotFound(Exception):
    pass


class BucketUnreachable(Exception):
    """The bucket is missing or cannot be reached; never means a missing key."""


@dataclass
class ObjectInfo:
    key: str
    size: int
    etag: Optional[str] = None
    last_modified: Optional[datetime] = None


class StorageBackend(Protocol):
    def put_file(self, local_path: str, key: str) -> ObjectInfo: ...
    def get_to_file(self, key: str, local_path: str) -> None: ...
    def head(self, key: str) -> Optional[ObjectInfo]: ...
    def delete(self, key: str) -> None: ...
    def copy(self, src_key: str, dst_key: str) -> None: ...
    def list(self, prefix: str = '') -> Iterator[ObjectInfo]: ...
    def test_connection(self) -> tuple[bool, str]: ...


def _check_key(key):
    if not key or key.startswith('/') or '\\' in key or any(part in ('', '.', '..') for part in key.split('/')):
        raise ValueError(f'Invalid object key: {key!r}')


def normalise_prefix(prefix):
    """'' stays ''; anything else has no leading slash and one trailing one."""
    prefix = (prefix or '').strip('/')
    return prefix + '/' if prefix else ''


def _temp_beside(path):
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.' + os.path.basename(path) + '.', suffix='.partial')
    return fd, tmp


def _remove_quietly(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _round_trip(backend):
    """put, head, get and delete a random key; the body of test_connection."""
    key = f'.photonix-connection-test/{uuid.uuid4().hex}'
    payload = os.urandom(1024)
    workdir = tempfile.mkdtemp(prefix='photonix-storage-test-')
    put = False
    try:
        src = os.path.join(workdir, 'up')
        dst = os.path.join(workdir, 'down')
        with open(src, 'wb') as f:
            f.write(payload)
        backend.put_file(src, key)
        put = True
        info = backend.head(key)
        if info is None or info.size != len(payload):
            return False, f'Uploaded test object {key} but HEAD reported {info!r}'
        backend.get_to_file(key, dst)
        with open(dst, 'rb') as f:
            if f.read() != payload:
                return False, f'Downloaded test object {key} does not match what was uploaded'
        backend.delete(key)
        put = False
        if backend.head(key) is not None:
            return False, f'Test object {key} is still present after delete'
        return True, 'OK: put, head, get and delete succeeded'
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'
    finally:
        if put:
            try:
                backend.delete(key)
            except Exception:
                pass
        shutil.rmtree(workdir, ignore_errors=True)


class LocalBackend:
    """Objects as files under a root directory."""

    def __init__(self, root):
        self.root = os.path.abspath(root)

    def _path(self, key):
        _check_key(key)
        return os.path.join(self.root, *key.split('/'))

    def put_file(self, local_path, key):
        path = self._path(key)
        fd, tmp = _temp_beside(path)
        try:
            with os.fdopen(fd, 'wb') as out, open(local_path, 'rb') as src:
                shutil.copyfileobj(src, out, COPY_CHUNK_SIZE)
            os.replace(tmp, path)
        except BaseException:
            _remove_quietly(tmp)
            raise
        return ObjectInfo(key=key, size=os.path.getsize(path), etag=None)

    def get_to_file(self, key, local_path):
        path = self._path(key)
        if not os.path.isfile(path):
            raise ObjectNotFound(key)
        fd, tmp = _temp_beside(local_path)
        try:
            with os.fdopen(fd, 'wb') as out, open(path, 'rb') as src:
                shutil.copyfileobj(src, out, COPY_CHUNK_SIZE)
            os.replace(tmp, local_path)
        except BaseException:
            _remove_quietly(tmp)
            raise

    def head(self, key):
        path = self._path(key)
        if not os.path.isfile(path):
            return None
        stat = os.stat(path)
        return ObjectInfo(key=key, size=stat.st_size, etag=None,
                          last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))

    def delete(self, key):
        _remove_quietly(self._path(key))

    def copy(self, src_key, dst_key):
        src = self._path(src_key)
        if not os.path.isfile(src):
            raise ObjectNotFound(src_key)
        self.put_file(src, dst_key)

    def list(self, prefix=''):
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames.sort()
            for filename in sorted(filenames):
                if filename.startswith('.') and filename.endswith('.partial'):
                    continue
                path = os.path.join(dirpath, filename)
                key = os.path.relpath(path, self.root).replace(os.sep, '/')
                if key.startswith(prefix):
                    stat = os.stat(path)
                    yield ObjectInfo(key=key, size=stat.st_size, etag=None,
                                     last_modified=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc))

    def test_connection(self):
        return _round_trip(self)


def _is_not_found(error):
    """True only for the error codes of a missing key. NoSuchBucket and every
    other error, whatever its HTTP status, is not "missing"."""
    code = str(error.response.get('Error', {}).get('Code', ''))
    return code in ('404', 'NoSuchKey', 'NotFound')


def _md5_b64(data):
    return base64.b64encode(hashlib.md5(data).digest()).decode('ascii')


def _file_md5_b64(path):
    digest = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(COPY_CHUNK_SIZE), b''):
            digest.update(chunk)
    return base64.b64encode(digest.digest()).decode('ascii')


class S3Backend:
    """An S3-compatible bucket, with every key under `prefix`."""

    def __init__(self, bucket, prefix='', endpoint_url='', region='', access_key_id='',
                 secret_access_key='', addressing_style='auto', checksum_mode='when_required',
                 multipart_threshold=None, part_size=DEFAULT_PART_SIZE, client=None):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.prefix = normalise_prefix(prefix)
        self.multipart_threshold = multipart_threshold or settings.STORAGE_MULTIPART_THRESHOLD
        self.part_size = part_size
        read_client = None
        if client is None:
            def make_client(**timeouts):
                config = Config(
                    s3={'addressing_style': addressing_style or 'auto'},
                    request_checksum_calculation=checksum_mode or 'when_required',
                    response_checksum_validation=checksum_mode or 'when_required',
                    **timeouts,
                )
                # Sessions are not thread-safe but the client they make is
                return boto3.session.Session().client(
                    's3',
                    endpoint_url=endpoint_url or None,
                    region_name=region or None,
                    aws_access_key_id=access_key_id or None,
                    aws_secret_access_key=secret_access_key or None,
                    config=config,
                )

            # Writes (including 64 MiB multipart parts) get the generous
            # default timeouts and standard retries. Reads can sit in a web
            # request, so a provider outage must fail fast: connect and read
            # timeouts of a few seconds and at most two retries
            client = make_client(retries={'mode': 'standard'}, connect_timeout=10, read_timeout=120)
            read_client = make_client(
                retries={'mode': 'standard', 'max_attempts': READ_MAX_RETRIES},
                connect_timeout=READ_CONNECT_TIMEOUT, read_timeout=READ_READ_TIMEOUT)
        self.client = client
        self.read_client = read_client or client

    @classmethod
    def from_location(cls, location):
        from photonix.storage.crypto import open_secret

        secret = open_secret(location.secret_access_key_enc) if location.secret_access_key_enc else ''
        return cls(
            bucket=location.bucket,
            prefix=location.prefix,
            endpoint_url=location.endpoint_url,
            region=location.region,
            access_key_id=location.access_key_id,
            secret_access_key=secret,
            addressing_style=location.addressing_style,
            checksum_mode=location.checksum_mode,
        )

    def _full_key(self, key):
        _check_key(key)
        return self.prefix + key

    def _relative_key(self, full_key):
        return full_key[len(self.prefix):]

    def put_file(self, local_path, key):
        full_key = self._full_key(key)
        size = os.path.getsize(local_path)
        if size <= self.multipart_threshold:
            with open(local_path, 'rb') as f:
                response = self.client.put_object(
                    Bucket=self.bucket, Key=full_key, Body=f,
                    ContentLength=size, ContentMD5=_file_md5_b64(local_path),
                )
            etag = response.get('ETag')
        else:
            etag = self._put_multipart(local_path, full_key, size)
        return ObjectInfo(key=key, size=size, etag=etag.strip('"') if etag else None)

    def _put_multipart(self, local_path, full_key, size):
        part_size = max(self.part_size, S3_MIN_PART_SIZE, -(-size // MAX_PARTS))
        upload_id = self.client.create_multipart_upload(Bucket=self.bucket, Key=full_key)['UploadId']
        try:
            parts = []
            with open(local_path, 'rb') as f:
                number = 1
                while True:
                    data = f.read(part_size)
                    if not data:
                        break
                    response = self.client.upload_part(
                        Bucket=self.bucket, Key=full_key, UploadId=upload_id, PartNumber=number,
                        Body=data, ContentLength=len(data), ContentMD5=_md5_b64(data),
                    )
                    parts.append({'PartNumber': number, 'ETag': response['ETag']})
                    number += 1
            response = self.client.complete_multipart_upload(
                Bucket=self.bucket, Key=full_key, UploadId=upload_id,
                MultipartUpload={'Parts': parts},
            )
            return response.get('ETag')
        except BaseException:
            try:
                self.client.abort_multipart_upload(Bucket=self.bucket, Key=full_key, UploadId=upload_id)
            except Exception as abort_error:
                logger.warning(
                    'Failed to abort multipart upload %s of %s in bucket %s (orphaned parts may bill): %s',
                    upload_id, full_key, self.bucket, abort_error)
            raise

    def get_to_file(self, key, local_path):
        from botocore.exceptions import ClientError

        full_key = self._full_key(key)
        try:
            response = self.read_client.get_object(Bucket=self.bucket, Key=full_key)
        except ClientError as e:
            if _is_not_found(e):
                raise ObjectNotFound(key) from e
            raise
        expected = response.get('ContentLength')
        fd, tmp = _temp_beside(local_path)
        try:
            written = 0
            with os.fdopen(fd, 'wb') as out:
                for chunk in response['Body'].iter_chunks(COPY_CHUNK_SIZE):
                    out.write(chunk)
                    written += len(chunk)
            if expected is not None and written != expected:
                raise IOError(f'Downloaded {written} bytes of {key}, expected {expected}')
            os.replace(tmp, local_path)
        except BaseException:
            _remove_quietly(tmp)
            raise

    def head(self, key):
        from botocore.exceptions import ClientError

        try:
            response = self.read_client.head_object(Bucket=self.bucket, Key=self._full_key(key))
        except ClientError as e:
            if _is_not_found(e):
                # HeadObject answers a bare 404 for a missing bucket too
                self._require_bucket()
                return None
            raise
        etag = response.get('ETag')
        return ObjectInfo(key=key, size=response['ContentLength'], etag=etag.strip('"') if etag else None,
                          last_modified=response.get('LastModified'))

    def _require_bucket(self):
        from botocore.exceptions import ClientError

        try:
            self.read_client.head_bucket(Bucket=self.bucket)
        except ClientError as e:
            raise BucketUnreachable(f'Bucket {self.bucket!r} is not reachable: {e}') from e

    def delete(self, key):
        """Delete every version and delete marker of the key.

        B2 keeps hidden versions that still bill, so a plain DeleteObject is
        not enough. One DeleteObject per version also avoids DeleteObjects,
        which requires a request checksum that providers handle differently.
        """
        full_key = self._full_key(key)
        paginator = self.client.get_paginator('list_object_versions')
        versions = []
        for page in paginator.paginate(Bucket=self.bucket, Prefix=full_key):
            for item in page.get('Versions', []) + page.get('DeleteMarkers', []):
                if item['Key'] == full_key:
                    versions.append(item.get('VersionId'))
        # Nothing listed for the exact key: nothing to delete. A plain
        # DeleteObject here would only add a delete marker.
        for version_id in versions:
            # A null version (object written before versioning) is addressed
            # explicitly; omitting VersionId would add a delete marker instead
            self.client.delete_object(
                Bucket=self.bucket, Key=full_key,
                VersionId=version_id if version_id else 'null',
            )

    def copy(self, src_key, dst_key):
        """Server-side copy of the current version of src_key to dst_key. boto3's managed
        copy switches to multipart copy for objects over its threshold (the 5 GB single-call limit)."""
        from botocore.exceptions import ClientError

        try:
            self.client.copy({'Bucket': self.bucket, 'Key': self._full_key(src_key)},
                             self.bucket, self._full_key(dst_key))
        except ClientError as e:
            if _is_not_found(e):
                raise ObjectNotFound(src_key) from e
            raise

    def list(self, prefix=''):
        paginator = self.read_client.get_paginator('list_objects_v2')
        for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix + prefix):
            for item in page.get('Contents', []):
                etag = item.get('ETag')
                yield ObjectInfo(
                    key=self._relative_key(item['Key']),
                    size=item['Size'],
                    etag=etag.strip('"') if etag else None,
                    last_modified=item.get('LastModified'),
                )

    def test_connection(self):
        return _round_trip(self)


_backends = {}
_backends_lock = threading.Lock()


def get_backend(location):
    """One cached backend per storage location, rebuilt when it is edited."""
    if location.backend != 'S3':
        raise ValueError(f'Unsupported storage backend {location.backend!r}')
    cache_key = (location.id, getattr(location, 'updated_at', None))
    with _backends_lock:
        backend = _backends.get(cache_key)
        if backend is None:
            for stale in [k for k in _backends if k[0] == location.id]:
                del _backends[stale]
            backend = S3Backend.from_location(location)
            _backends[cache_key] = backend
        return backend
