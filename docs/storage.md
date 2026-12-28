# Object storage

A library can keep its originals and derivatives (a 256 px cover, a 1920 px and a 3840 px
JPEG) in an S3-compatible bucket, such as Backblaze B2, instead of on the local disk. Everything
Photonix writes there is an [age](https://age-encryption.org) file encrypted to the library's own
post-quantum key. The app still serves from an empty local disk: the cache and scratch
directories are rebuilt from the bucket on demand.

## Threat model

- The bucket provider sees only age ciphertext and opaque keys
  (`<library id>/originals/<id>.age`); file names never appear in keys. This holds only for
  encrypted locations: a location created with `--plain` stores the files, derivatives and the
  manifest (with every original path) as readable objects, so the provider sees everything.
- **Photonix holds the keys.** It has to, to analyse your photos. A hosted operator can read
  the photos of libraries it hosts; if that matters to you, self-host.
- Post-quantum keys (ML-KEM-768 with X25519) are used so a copy of the ciphertext stored today
  can't be opened later by a quantum computer. Traffic to the provider is ordinary TLS.
- Every library has its own key. Its secret half is stored in the database, encrypted to the
  instance identity (`PHOTONIX_STORAGE_IDENTITY`).

## Setup

```
python manage.py generate_storage_identity          # once; set PHOTONIX_STORAGE_IDENTITY to the identity
python manage.py create_storage_location --name b2 --backend S3 --endpoint-url https://s3.<region>.backblazeb2.com \
    --region <region> --bucket <bucket> --prefix photos/ --access-key-id <key id> --secret-access-key-file key.txt
python manage.py attach_library_storage <library> --originals <location>
python manage.py export_library_key <library> > library-key.txt     # store this now
python manage.py import_photos <dir> --library <library id or name> [--delete-after-import]
```

`--delete-after-import` (libraries kept in object storage only) deletes each source file once its
upload has been verified and the row is safe, so the bucket holds the only copy. Test the
recovery below first.

Importing a file whose bytes the library already has is skipped as a duplicate, unless the library
has lost its own copy: the source went away before it was uploaded, or the object is missing from
the bucket. The file then becomes that photo's new source and is uploaded, so importing again from
any good copy is how to repair what `storage_fsck` reports as a missing original. (This check asks
the bucket about every duplicate, so importing a large folder again takes a while.)

Never roll the image back past migration `0023_object_storage` once remote files exist: the
reverse migration refuses while any file is remote, because older code would treat remote rows as
missing local files.

## Key backup

You need **two** things to read your photos without a working Photonix: the library key (printed
by `export_library_key`) and the bucket. The instance identity only matters to a running
Photonix. **Losing both the instance identity and the exported library key loses the photos.**
Store the library key in a password manager before importing anything, and test the recovery
below once.

A library with files in object storage can't be deleted, because its key would go with it. Move the
files out first (`migrate_library_storage <library> --to local:<directory>`), or export the key and
delete the photos.

## Checking and exporting

- `storage_fsck <library> [--deep] [--stuck-minutes N] [--resume-after <photofile id>]`: compares
  the bucket with the database and reports missing objects, size mismatches, orphans, objects
  that only a manifest knows, and rows stuck in `S`/`U` for more than `--stuck-minutes`
  (default 60). It never changes or deletes a database row, and exits non-zero when anything is
  wrong. Rows that changed while the check ran are reported as such, not as problems. `--deep`
  downloads, decrypts and hashes every original against its recorded sha256; it stops with the
  count so far after 10 consecutive bucket errors instead of marking every file unreadable, and
  `--resume-after` (rows are checked in id order; the abort message prints the id) continues it.
- `storage_fsck <library> --delete-orphans [--yes]` lists the orphan objects it would
  **quarantine**. Nothing moves without `--yes`. With it, each orphan is copied server-side to
  `<library id>/quarantine/<YYYYMMDD>/<original key without the library id>`, the copy's size is
  checked, and only then the original (every version) is deleted; if the check fails the original
  stays and the object is reported. Only the current version is copied to quarantine; noncurrent
  versions of the original key are removed. If a delete fails partway, the message says the
  quarantine copy exists and the original may be partly deleted: re-run to finish. An object is quarantined only if **all** of these hold:
  no file row (any state, any library) refers to it now; no retained manifest lists it; **every**
  manifest in the bucket could be read (one that cannot, including a transient download failure,
  refuses the whole run: retry); it is older than 24 hours; and it was already at least an hour
  old when some retained manifest that is not "shrunken" was written. A manifest written after an
  object existed that does not list it shows that no stored file row referred to the object
  then. A manifest is shrunken when it lists fewer files than an earlier retained manifest: that
  is what the night after a database restore looks like, so it proves nothing. Objects not
  covered by a usable (non-shrunken) manifest are reported as "not covered by a usable (non-shrunken) manifest; not quarantined".
  Objects that a manifest lists but the database does not know are reported as "in a manifest but
  not in the database" (non-zero exit), never quarantined, so you can restore or re-import first.
  If you deliberately deleted remote photos (for example `delete_all_photos --include-remote`),
  their objects stay listed by retained manifests, are never quarantined, and keep those manifests
  from rotating. Add `--include-manifest-listed` (only with `--delete-orphans`, still needs `--yes`)
  to quarantine them too: the 24 hour grace and every other rule still apply, except "no retained
  manifest lists it" and the manifest coverage cutoff. It is reversible until purged, but **unsafe
  right after a database restore** (those objects are your real photos): run without it and read the
  list first.
  **Limit of this protection:** it infers a lost database from a smaller manifest. If rows are
  lost but the next manifest is not smaller than an earlier retained one (for example a restore
  point newer than the newest manifest, with photos imported after that point), objects of the
  lost rows can look like real orphans once they are 24 hours old and a later manifest was written.
  Such objects are **quarantined, recoverable until purged**, not lost. After any restore, still
  run `storage_fsck` without `--delete-orphans` first and read the list.
- **Quarantine.** `storage_fsck` reports the quarantine per date (object count and bytes); that
  is information, not a problem, and does not change the exit code. Quarantined objects are never
  treated as orphans, never listed in a manifest and never read by the app. Quarantined objects
  keep billing until purged. `storage_fsck <library> --purge-quarantine-older-than DAYS [--yes]`
  permanently deletes quarantined objects whose date folder is more than DAYS days old. DAYS must
  be at least 30; without `--yes` it only lists what it would delete. It cannot be combined with
  the other checks, and nothing else ever deletes from `quarantine/`. **After a database restore,
  check `_quarantine` (see Recovery below, or copy and decrypt the objects yourself) for photos
  you still need before purging.** To undo a quarantine, copy the object back to its original key
  (drop `quarantine/<date>/` from the key) and re-import or restore its row.
- `storage_manifest <library>` writes `manifest/manifest-YYYYMMDDTHHMMSSZ.jsonl.age` (older
  libraries have date-only names; both are read), one JSON line per object (`key`, `role`,
  `photo_id`, `photofile_id`, `path`, `sha256`, `bytes`, `mimetype`, `taken_at`). A second run on
  the same day writes another file and never overwrites one. It runs nightly from housekeeping,
  so **the newest manifest can be up to a day old**: photos imported since are in the bucket but
  not in it. Retention keeps the newest seven and the oldest of each of the last twelve months.
  Any other old manifest is deleted only if every file it lists is in the new manifest or no
  longer has any object in the bucket, so after a database loss the old manifests stay for as
  long as their objects do. Each manifest run costs one bucket listing and also downloads and decrypts the rotation
  candidates to read what they list.
- `export_library <library> --to <dir>` decrypts every original into `<dir>/<original path>`,
  verifying each sha256, and copies files still on local disk under `<dir>/_local/`. It can be
  re-run, writes only under `--to`, never deletes or overwrites a file, and cleans up the
  leftovers of an interrupted run. It takes a lock file (`.photonix-export.lock`) in `--to` and
  refuses to start while another export holds it; the leftovers are cleaned only once it has the
  lock, and the running export refreshes the lock's modification time (every 100 files or 5 minutes), and a lock not
  touched for 24 hours is taken over. Release removes the lock only if it is still ours. Two files that would share a name (ignoring case) put the
  second under `_collisions/<photofile id>/`; unsafe stored paths go under `_unsafe-paths/`.
  It works on file systems without hard links (exFAT, FAT, SMB).

## Moving a library: `migrate_library_storage`

```
migrate_library_storage <library> --to <storage location id or name> [--delete-source] [--dry-run]
migrate_library_storage <library> --to local:/absolute/directory [--delete-source] [--dry-run]
migrate_library_storage <library> --to local                       # back out, see below
```

Directions:

- **Local to remote** (`--to <location>` on a library with local files): each file is hashed, given
  its logical path (`YYYY/MM/DD/name`), uploaded encrypted, verified, and its derivatives are
  stored. Tags and analysis are not touched.
- **Remote to local** (`--to local:/dir`; not inside the thumbnail, cache, scratch or raw-conversion
  directories or another library's folder): each original is fetched, decrypted, written under the
  directory at its logical path (never replacing an existing file: a taken name gets `_1`, `_2`, ...),
  checked against its sha256 and only then flipped to a local file. When no remote file is left the
  library's store path becomes the directory. The directory's path can be at most 128 characters.
- **Remote to remote** (`--to <other location>`): the encrypted objects are copied as they are,
  verified, and the library is repointed. The two locations must be different storage: the command
  refuses a destination that is the same bucket and prefix, the library's derivatives location, or
  another spelling of the same bucket (it writes a test object through the destination and looks for
  it through the old location).

`--dry-run` prints counts and bytes and changes nothing.

**Resumable.** Everything is per file and idempotent. If the command is interrupted (or stops, see
below), run the same command again: it continues from the files not done. A library that is part way
(some files local, some in object storage) works normally: thumbnails and downloads are decided per
file. While it is part way, the watcher stops watching the old folder (it is a bucket path now),
and new imports go to object storage.

**Copy first, delete later.** Without `--delete-source` nothing is removed: not a local file, not an
object. The usual way is to migrate, check the library (`storage_fsck --deep`, browse it), and then run
the same command again with `--delete-source`. That second run removes the sources of the files the
first run moved, under the rules below. For local to remote the original path of every moved file is
kept on its database row (`migration_source_path`) for that. For remote to remote the old location is
remembered until the old copies are dealt with, so a re-run also copies anything that an upload still
running against the old location wrote after the switch. **Keep the old storage location (its record
and working keys) until a `--delete-source` run has finished.** If it is gone or its keys fail, the
command stops and names it; restore it, or run with `--abandon-old-location --yes` to forget it
(nothing is deleted there, and its copies are then never moved to quarantine). The same goes for remote
to local: a `--to local:<dir>` run without `--delete-source` remembers the old location, and the old
objects stay in the bucket until `--to local:<dir> --delete-source` (or `--to local --delete-source`)
quarantines them. Keep the storage location until then. While they are remembered, a move of the
library to object storage again is refused (finish with `--delete-source`, or forget them with
`--abandon-old-location --yes`), as is a second `--to local:<dir>` while another move's old copies
are still recorded.

**`--delete-source` rules.** A source goes only when its copy is verified and durable, one file at a
time:

- local file (local to remote): the row is verified in the bucket (HEAD, size), its derivatives are
  stored, no other row uses the file, and the file is re-hashed right before it is removed. A run
  without the flag clears the intent again, so a killed `--delete-source` run followed by a plain run
  removes nothing.
- bucket object (remote to local and remote to remote): the object is never deleted outright. It is
  moved to the library's quarantine (`<library id>/quarantine/<YYYYMMDD>/...`, a server-side copy that
  is checked, then the delete), the same step `storage_fsck` uses. It stays recoverable until
  `storage_fsck <library> --purge-quarantine-older-than DAYS --yes` removes it. For remote to remote the
  quarantine is in the OLD bucket, which `storage_fsck` no longer lists once the library points at the new
  one: purge it with `storage_fsck <library> --location <old location id or name>
  --purge-quarantine-older-than DAYS [--yes]` (same 30 day minimum), which lists that location's
  `<library id>/quarantine/` directly. The same works after remote to local.
- a file restored to local disk: the file and its directories are fsynced, then the file is read
  back from the disk (not from memory) and its sha256 must equal the row's, both before the row is
  flipped and again just before the object is quarantined. A network share may still answer from its
  own client cache; for the strongest check run `storage_fsck` against the share after the move, or
  verify with `sha256sum` from another machine before the delete run. The delete-source run after a
  plain restore (the library is already local and its old location is only remembered) does the same
  check for every file again, and keeps the object of any file whose local copy is missing or
  differs; the remembered location is forgotten only when every object has been quarantined.
- remote to remote: the old objects are moved only when every file of the library is present at the
  new location (size, and the ETag when both are single-part objects, otherwise the object is
  downloaded and hashed once per run, then only HEADed) and no file is still in state S or U. If one is
  missing nothing is moved, the next run copies it again.

**Backout.** `--to local` (no directory) puts files that this command had started to move (state S
or U, original still on disk and byte-identical) back as ordinary local files at their original path.
Files already uploaded stay in object storage; `--to local:/dir` restores those too. If every file
is local again and the library's path still points at the bucket, run `--to local:<the old folder>` once to
turn it back into a local path.

**Outages.** The command stops (exit code 1, counts printed) when the backend reports an outage or
10 files fail in a row. Local to remote does not start moving the next file while uploads are failing.
Fix the cause and run it again.

**Leftovers.** Raw files keep the converted JPEG that was made for them (local to remote seeds the
remote conversion from it; remote to local converts again with the ordinary raw task). The old local
directory stays as it is, including empty subdirectories. Remote to local leaves the manifests in
the bucket, and without `--delete-source` also the old objects until the follow-up `--delete-source`
run (the end-of-run note prints the command). Staging directories (`.photonix-migrate-<library id>-*` and `.*.photonix-migrate-partial`
in the target, `migrate-*` in the scratch directory) from a killed run are removed by the next run
or the housekeeping prune.

## Recovery with only rclone and age

You need [age](https://github.com/FiloSottile/age) v1.3.0 or newer (the key type is
post-quantum; an older age works with the `age-plugin-pq` plugin installed), `rclone`, bash 4+,
`sha256sum`, `base64` and either `jq` or `python3`.

```
rclone copy remote:bucket/prefix /backup/copy                       # the whole prefix
system/recover_library.sh /backup/copy/<library-id> library-key.txt /restore
```

The script (`system/recover_library.sh`) decrypts the newest manifest that reads (older ones are
tried if it does not, and it says which it used), then for each original runs
`age -d -i library-key.txt`, checks the sha256 from the manifest and moves the file to its
original path under `/restore`. It never overwrites a file. Originals that the manifest does not
list (imported after the newest manifest) are also decrypted, to `/restore/_unmapped/<id>`
(with the extension when an older manifest knows it); they can't be checked against a hash, and
the script prints how many it restored. Quarantined originals
(`<library-id>/quarantine/<date>/originals/`) are decrypted the same way to
`/restore/_quarantine/<date>/<id>` and counted; look there after a database restore, before
purging the quarantine. It exits 1 if any file failed. Libraries created with
`--plain` work too (the key file is not read). By hand, for a single file:

```
age -d -i library-key.txt /backup/copy/<library-id>/manifest/manifest-<timestamp>.jsonl.age | grep <name>
age -d -i library-key.txt -o photo.jpg /backup/copy/<key from that line>
```

## Environment variables

All optional except the identity. Sizes are in bytes.

| Variable | Default | Meaning |
| --- | --- | --- |
| `PHOTONIX_STORAGE_IDENTITY` | empty | Instance identity (`generate_storage_identity`). Required for any remote library; also set on `photonix-ml`. |
| `SCRATCH_DIR` | `$DATA_DIR/scratch` (`/data/scratch`) | Transient originals and raw conversions for remote files. |
| `SCRATCH_ORIGINALS_MAX_BYTES` | `5368709120` (5 GiB) | Cap on fetched originals kept in scratch. |
| `DERIVATIVE_CACHE_MAX_BYTES` | `21474836480` (20 GiB) | Cap on the local derivative cache; pruned by housekeeping. |
| `STORAGE_MULTIPART_THRESHOLD` | `134217728` (128 MiB) | Uploads above this size use multipart. |

The `storage_processor` process (started by supervisord next to the other processors) uploads,
verifies and sweeps files, and runs `fetch_original` tasks.

## Running classification in a separate container

The `photonix-ml` sidecar needs `PHOTONIX_STORAGE_IDENTITY` too, so a second place holds the
instance identity.
