# Store libraries in encrypted S3-compatible object storage (Backblaze B2 first)

**Status:** In progress (`feat/object-storage`) · **Ticket:** [#12](https://github.com/photonixapp/photonix/issues/12) · **Date:** 2026-12-20

Photonix can only keep photos on a local filesystem. `LibraryPath.backend_type` has had an
`'S3'` choice since the first migration (`photonix/photos/models.py:69-72`) and the model
carries plaintext `s3_access_key_id` / `s3_secret_key` columns (`models.py:83-84`), but no code
reads or writes a bucket: there is no S3 client in `requirements.txt`, the importer, thumbnailer,
tile view, download view and every classifier open an absolute `/data/...` path
(`models.py:303-309`, `views.py:52-64`, `views.py:134`, `classifiers/runners.py:58`), and the
`createLibrary` mutation will still create an `'S3'` library row that nothing can serve
(`schema.py:1290-1295`). Ticket #12 has asked for object storage since 2018.

The first user is the founder: about 8 TB of high-resolution and raw photos, today held only as
a restic repository in a US-region Backblaze B2 account, to be served from a Photonix instance on
the Epix Infra cluster (Hetzner). After that it ships to self-hosters who want more storage than
their server has, and it is the storage layer for a later hosted service, where many libraries
share one bucket and a customer may instead bring their own.

This plan adds a storage layer with a local and an S3 backend, keeps originals and derivatives
(thumbnails and a 4K working copy) in object storage as [age](https://age-encryption.org)
ciphertext, makes the app work from an empty local disk, and adds the commands to import,
migrate, verify and export a library. It ends with the founder's instance holding all 8 TB,
verified, with the existing restic repository in the US-region B2 account kept as the second copy.

---

## Progress log

Implementing agents: append one line here per completed milestone (date, milestone, commit),
and tick the checkboxes in place. Keep milestone order — each is independently committable.
If reality forces a deviation from the design, record it here with the reason — never
silently implement something else.

<!-- - YYYY-MM-DD — M1: <one-line summary> — commit <hash> -->
- 2026-12-21 — M0: gates checked. `ml-improvement` on `master` (#519); B2 EU Central dev bucket
  `epix-photonix-dev` (endpoint `s3.eu-central-003.backblazeb2.com`) lists with the dev key from
  the git-ignored `docker/storage.dev.env`. §0 answered (§2 rows dated 2026-12-21): AWS second
  copy dropped, so M9 loses its Deep Archive bucket, IAM user, budget change and CronJob, and M10
  its Deep Archive checks; first import is `photos_to_import`. The model-hosting box stays open:
  it doesn't block this plan.
- 2026-12-21 — M1: storage package (`backends.py`, `crypto.py`, `generate_storage_identity`),
  age v1.4.0 pinned by SHA-256 in the dev, prd and ml images, boto3 1.45.5 and moto 5.2.7 —
  commit `9cf9f0b1`. age gate, run in the dev image: `age-keygen` defaults to post-quantum
  (`AGE-SECRET-KEY-PQ-1…` 77 chars, `age1pq1…` recipient 1,959 chars; `-pq=false` gives classic),
  so the §6 fallback is unused. Identity supplied through an `os.pipe()` passed as
  `-i /dev/fd/N` (written and closed before the child starts; never argv, env or disk); `-i -`
  also works but then the ciphertext can't come on stdin. Overhead: +1,659 B on 10 KiB (header
  1,627), +18,027 B on 64 MiB (64 MiB encrypt 0.05 s, decrypt 0.04 s). 100 × 10 KiB, one process
  each: encrypt 0.25 s, decrypt 0.30 s, under the 2 s stop line. `age-inspect --json` reports
  `"postquantum":"yes"`, stanza `mlkem768x25519`. Deviations: `get_backend` builds only `S3`
  (a location has no local root; `LocalBackend(root)` is built directly); `delete` issues one
  `DeleteObject` per version (explicit `VersionId='null'` for pre-versioning objects) instead of
  `DeleteObjects`, whose required checksum header providers treat differently; a wrong-MD5 test
  was dropped because moto doesn't check `Content-MD5`; tests use a fake library until M2 adds
  the fields. `ensure_library_keys` race moved to M2 (box added). Multipart reads a 64 MiB part
  into memory per worker — size `STORAGE_WORKERS` with that in mind in M3. The ml image's age
  step wasn't built (host disk full); its block is byte-identical to prd's, which built.
- 2026-12-21 — M2: migration `0023_object_storage`, `StorageLocation` admin, §4.4 guards, the
  four §4.7 commands, race-safe `ensure_library_keys` — commit `92ba2119`. Implemented on Sonnet
  (founder instruction for all code-writing agents) despite the `Model: session` line; four
  session-model lenses plus a confirmation backed it. Live check on `epix-photonix-dev`:
  `test_storage_location` passed and `list_object_versions` on its prefix showed 0 versions and
  0 delete markers. Beyond the plan: the migration's reverse refuses while any row is not `'L'`
  (a rollback would make remote rows look local and old housekeeping would delete them — never
  roll the image back past 0023 once remote rows exist; M6's `docs/storage.md` must say so);
  `Library.save` on update never writes the two age fields, so a stale instance can't blank
  keys; guards also cover inotify DELETE and `delete_child_dir_all_photos`; `delete_all_photos`
  needs `--include-remote` when remote rows exist; `LibraryType` hides `age_identity_enc` and
  `PhotoFileType` hides `spool_path`; new commands reject abbreviated flags (argparse read
  `--secret-access-key X` as `--secret-access-key-file X`) and raise `CommandError`; the
  settings mutations refuse changing an S3 library's source folder or watch flag; admin locks
  a location's key-deriving fields once a path uses it; onboarding `step3.tsx` lost its hidden
  S3 form; `Photo.download_url` returns `/download/{id}/` for remote files;
  `attach_library_storage` converts an empty local `St` path to S3. Demo fixtures and
  `import_demo_photos` dropped `LibraryPath.url`. For M9: `bytes` → bigint rewrites
  `photos_photofile` under an exclusive lock (slow on a big DB) and the dropped columns break
  old pods, so use the `Recreate` strategy. Deleting a library whose own location is in use
  is likely blocked by `PROTECT` (fails safe; not changed).
- 2026-12-21 — M3: remote ingest (`photonix/storage/library.py`, `storage_processor`,
  `record_remote_photo`, remote `import_photos` with `--delete-after-import`, raw/derivative
  tasks, spool sweep) — commit `a4ac0281`. Implemented on Sonnet (founder instruction) despite
  `Model: session`; four lenses and four confirmation rounds, each of which found another way a
  source could be deleted, now all closed. Live check on `epix-photonix-dev`, re-run on the final code:
  10 files (7 JPEG, 3 DNG) → 10 rows `V`, 0 failed tasks, source folder empty, 40 objects, prefix then emptied.
  The final source-delete rule, one helper (`source_safe_to_delete` / `_check_source`) used by
  both the sweep and the duplicate branch: the row is `V` with its object HEAD-verified; no other
  row in any library still depends on the file (not `V`, or `V` but derivatives not current or a
  `process_raw` pending/started/failed), matched by name, sha256 or size and then compared by
  string, realpath and device/inode (symlinks, hardlinks, local `L` rows); a fresh size+sha256
  re-hash matches; the dependency check runs again after the hash. Deviations: migration `0024`
  adds `PhotoFile.delete_source` (the sweep runs in another process) and `stored_multipart`
  (verify method recorded at upload, not re-derived from the current threshold); uploads hash
  and encrypt one staged copy, so the bytes stored are the bytes hashed; remote imports take a
  per-library `redis_lock` around dedup and logical-path choice; spool paths are stored as
  realpath; a `V` row whose spool now holds other bytes keeps the file and releases the path; the
  sweep walks rows by id past skipped ones with a 60 s in-memory backoff; failed `store_original`
  tasks requeue after 1 h, started after 24 h; `storage_processor` clears its own stale
  `scratch/tmp/store-orig-*` on start; `STORAGE_WORKERS` defaults to cpu/4 (min 1, `LOW_MEMORY`
  1) via `worker_count`, not a fixed 4, and left `settings.py`; `/data/scratch` is created in
  the init service of all three compose files; undated files fall back to mtime;
  `--delete-after-import` on a local library exits 1; `import_photos` rejects abbreviated flags;
  `SavePhotoFileRotation` updates only its field. For later milestones: swept files have no
  local base image, so M4's `analysis_source` must land before any real import and must cover
  the `photonix-ml` sidecar (no spool or scratch mounts there); a thumbnail-version bump on a
  swept file needs M4's fetch-back; multipart verification needs the instance identity in
  `storage_processor`, at odds with §4.2's "ingest workers hold no secret key" (fails safe:
  >128 MiB stays `U`); add a B2 lifecycle rule aborting incomplete multipart uploads (M8/M9);
  M10's import staging must sit outside `SCRATCH_DIR`. When two libraries import one path, the
  file goes once both rows are swept-ready if either asked for deletion (tested).
- 2026-12-21 — M4: read paths — `analysis_source` for every classifier (incl. CLIP, faces,
  the `photonix-ml` sidecar), remote `get_thumbnail`, `derivative_fetch` and remote downloads
  behind nginx `X-Accel-Redirect`, remote `photoFileMetadata`, cache pruning in `housekeeping` —
  commit `6415e177`. Four lenses plus two confirmation rounds. Deviations and additions: the
  3840 working copy carries no EXIF (it's served unauthenticated), so for a derivative source
  rotation comes from `exif_rotation + user_rotation` and the location/event classifiers read
  `Photo.latitude/longitude/taken_at` from the DB (event keeps existing tags when there's no
  date); fetches stage in `.fetch-*` beside their destination (the sidecar has no scratch) and
  are hashed before the atomic rename; web requests never fetch an original — a thumbnail with
  no stored derivative queues `generate_thumbnails` and 404s, and an uncached download queues
  a `fetch_original` task (run by `storage_processor`) and answers 202 with an auto-refreshing
  "Preparing your download…" page (errors are a generic 503); B2 outages can't starve gunicorn:
  a separate read client (5 s connect, 20 s read, 3 attempts), a 15 s fetch-lock wait, a 60 s
  per-key negative cache and a 60 s per-location breaker; `X-Accel-Redirect` only when the file's
  realpath sits under the nginx alias, otherwise Django streams it; pruning exits early with no
  remote rows, is isolated from the rest of housekeeping, streams its scan, and also clears
  `.fetch-*`/`fetch-*` leftovers older than 1 h; analysis pins its source with a hard link so the
  sweep can't pull it mid-run; regeneration converts raws into a private temp file, deletes
  originals it fetched itself, and works by resetting `derivatives_stored_version` to 0;
  transient storage errors delay classification tasks 300 s instead of failing them. Known
  limits: mirrored EXIF orientations (2/4/5/7) aren't flipped on the derivative path (pre-existing
  `exif_rotation` mapping); an undated file's import-time `taken_at` can't be told from a real
  date; a failed download fetch is retried on the next visit, not on a timer; deep-zoom tiles of
  swept files are M5 (`tile_source`).
  Walkthrough on an isolated stack (`objstore-qa`, own Postgres/Redis, dev bucket prefix
  `m4-qa/`): 12 JPEGs imported with `--delete-after-import` → 12 `V`, source folder empty; in
  Chromium the grid (12/12 thumbnails), a detail view and the download (202 "preparing", then 200
  with the original file name, SHA-256 equal to the source) all held, then again after deleting
  `cache/thumbnails` and `scratch` and restarting (cache refilled from the bucket). `nginx -t`
  passes on the new config.
- 2026-12-21 — M5: zoom cap and "Load original" — `tile_source` in `photo_tile`,
  `Photo.tileMaxDimension`, the `loadOriginal` mutation, the viewer cap and the toolbar button —
  commit `ecf06844`. Three lenses plus two confirmation rounds. Deviation from §4.6:
  `loadOriginal` does not call `ensure_original_local` inside the request (M4's rule that web
  requests never fetch an original); it queues one `load_original` task per file for
  `storage_processor` and returns `{ok, pending, tileMaxDimension}` at once, and the viewer polls
  every 1.5 s (up to ~5 min) — a separate task type from `fetch_original` because a raw original is
  also converted to the scratch JPEG tiles are cut from; a failed load reports `ok: false` and is
  retried by the next call after 60 s. The 3840 working copy is still fetched inside the tile
  request (a few MB, behind the per-object lock and the breaker). The viewer caps max scale at
  `cap / fitted long side` and tile level at `ceil(log2(cap/256))` only when `tileMaxDimension <
  max(w, h)`; local photos keep the old constants (16, 5), double-click is clamped to the cap, and
  tile URLs carry `&v=N` after a load. Load polling is tied to the photo id on screen and
  `fetchPhoto` drops stale responses, so a swipe mid-load can't leave the toolbar (and Delete)
  acting on the previous photo. (The swipe e2e asserts no request for the previous photo and that Delete
  targets the shown one, but didn't fail when the guard was reverted: the race isn't reliably hit.) Swept raw JPEGs in `SCRATCH_DIR/raw` are pruned with the originals
  budget (originals first). The button is icon-only below `sm` so the toolbar fits 375 px.
  `ui/playwright.config.ts` takes `E2E_BASE_URL` (default unchanged) so e2e can target an isolated
  stack. Known: just after a swipe, before the new photo's data arrives, a remote photo is briefly
  uncapped (the viewer can't yet tell remote from local).
  Walkthrough on `objstore-qa` with a 6000×4000 JPEG and a 4800×3200 DNG imported into the
  remote library and swept: each showed "Load original", zoom stopped at a 3840 px tile grid
  (level 4); after clicking, "Loading original…" then the button went (2 s JPEG, 4 s raw incl.
  conversion) and zoom reached level 5 with visibly finer detail; all 112 tile requests 200.
  (The stack's `storage_processor` had to be restarted first: it predated the `load_original`
  task type — a harness note, not a defect; a release restarts every process.)
- 2026-12-21 — M6: integrity tools — `storage_fsck` (`--deep`, `--delete-orphans`), `storage_manifest`
  and its nightly `housekeeping` call, `export_library`, `docs/storage.md` and
  `system/recover_library.sh` — commit `943c36e1`. Three lenses (C with mutation testing) plus three
  confirmation rounds. Live check: `storage_fsck --deep` on the `objstore-qa` remote library (14 files,
  14 originals re-hashed) exits 0. Deviations, all toward never losing a photo: `--delete-orphans`
  quarantines instead of deleting — a verified server-side copy to `<lib>/quarantine/<YYYYMMDD>/…`,
  then the original is removed — and only `--purge-quarantine-older-than DAYS` (≥ 30, `--yes`)
  deletes for good, because no database-based rule can tell a genuine orphan from a photo a
  database restore forgot; an object is quarantinable only with no row, no retained manifest
  listing it (unless `--include-manifest-listed`, for deliberate deletions), older than 24 h, and
  created before a readable, non-shrunken manifest, and the command refuses if any manifest is
  unreadable; manifests are named `manifest-YYYYMMDDTHHMMSSZ` so a same-day re-run can't overwrite
  one, and an old manifest rotates only when everything it lists is in the new one or gone from the
  bucket (newest 7 and the monthly oldest for 12 months always kept); fsck holds only key → size and
  skips rows changed during the listing, and `--deep` aborts after repeated backend errors and
  takes `--resume-after`; `export_library` takes a lock in `--to`, falls back from hard links to a
  rename (exFAT/SMB), puts collisions under `_collisions/` and copies local rows under `_local/`;
  the recovery script lives in `system/` (only that folder ships in the images), needs `jq` or
  `python3` besides `rclone` and `age`, restores unmapped and quarantined originals under
  `_unmapped/` and `_quarantine/`, supports plain locations, and refuses manifest paths that would
  escape the restore dir; `import_photos --library` takes an id or a name. Known: `--deep` at 8 TB
  is a long run (resumable); derivatives are checked for presence, not size.
- 2026-12-21 — M7: `migrate_library_storage` — local → remote, remote → local and remote → remote,
  resumable, `--dry-run` with counts and bytes, `--delete-source` — commit `273aee3b`. Four lenses
  (C with two mutation runs, 60 then 27 mutants) plus four fix and confirmation rounds. Deviations,
  all toward never losing a photo: migration `0025` adds `PhotoFile.migration_source_path` and
  `migration_owned`, written in the same conditional update that flips a row to S, so a later
  `--delete-source` run (or a back-out to local) knows the original path; a back-out uses it only
  when it is still the same file. `--delete-source` removes a local source only after a HEAD at the
  current location and a fresh re-hash (the spool sweep's own check), and is skipped for the run
  when an unfinished remote → remote move did not verify cleanly; in remote → remote and remote →
  local moves the old objects are quarantined (as fsck does), not deleted, after every row's new
  copy is downloaded and hashed (single-part ETag match where possible) and re-checked; the old
  location stays recorded until that finishes, and a missing or broken old location stops the
  command unless `--abandon-old-location --yes`; `storage_fsck --location` purges quarantine left
  in a location the library no longer uses; a canary write proves the destination first;
  `--to local:` refuses the thumbnail, scratch, raw-processed and cache folders and other
  libraries' folders; derivatives whose encryption flag differs from the originals are refused;
  the watcher's library-path check needs a path separator; `Photo.download_url` falls back to
  `/download/<id>/` outside every local library folder. Thumbnail generation for libraries that are
  half local, half remote fixed in `thumbnails.py`.
  Walkthrough on `objstore-qa` with a 5-photo local library: dry-run, migrate to the dev bucket,
  `--delete-source` (5 sources removed after verify), `storage_fsck --deep` exit 0, browsed (grid 5/5,
  viewer, 5/5 downloads hash-match the originals); migrated back to a new local directory (restored
  hashes match) and browsed again, 5/5. It found that a move back to local without `--delete-source`
  left no way to clean the bucket objects later; fixed in the next commit (the old location stays
  recorded and a later `--delete-source` run quarantines each object once its restored file verifies).
- 2026-12-21 — M8: real-provider smoke test on B2 EU Central (`epix-photonix-dev`, from the
  `objstore-qa` stack) and operator docs — commit `30b6caf8`. Ten-file import (synthetic
  4000×3000 JPEGs, 34.2 MB) into the remote library: `import_photos` 2.2 s, all ten `V` 9.5 s
  after the start (≈ 0.95 s per file, ≈ 3.6 MB/s, polled every 3 s). The library then held 97
  objects, 93.3 MB: 24 originals 69.8 MB (plaintext 69.7 MB, so age adds < 0.1 %), 72 derivatives
  23.5 MB, 1 manifest. Empty-cache walkthrough (thumbnail cache and scratch originals wiped): grid
  24/24 thumbnails, viewer, 10/10 downloads hash-match the sources after one 202, 36 s for the
  whole script. `storage_fsck --deep`: 24 originals re-hashed in 7.9 s, exit 0. `export_library`:
  24 files, 69.7 MB in 3.9 s, hashes match. Versions: an object written twice had two versions and
  `delete()` left none (no hidden versions, no delete marker). `checksum_mode=when_supported`:
  single-part and 11 MiB multipart uploads both succeed on B2, so either mode works there; the
  default stays `when_required`. README "Storage" section, the commented environment variables in
  `docker/docker-compose.example.yml` (`photonix` and the `photonix-ml` sidecar) and an environment
  variable table in `docs/storage.md`. There is no `STORAGE_WORKERS` variable (earlier notes named
  one); the variables are `PHOTONIX_STORAGE_IDENTITY`, `SCRATCH_DIR`, `DERIVATIVE_CACHE_MAX_BYTES`,
  `SCRATCH_ORIGINALS_MAX_BYTES` and `STORAGE_MULTIPART_THRESHOLD`. Also in this commit: the M7
  walkthrough's fix for leftover objects after a move back to local (checked live: a move back without
  `--delete-source` prints the follow-up command, which quarantined all 20 of the library's objects
  once the restored files verified).
- 2026-12-21 — M9: `epix-infra` PR damianmoore/epix-infra#164 (commits `306c45d`, `5373ee3`), not
  applied. `apps/photonix/` modelled on `photonix-demo`: `Recreate`, the image pinned by digest
  (`PHOTONIX_IMAGE`, validated), `LOW_MEMORY=1`, requests 3Gi/500m and limits 4Gi/3 CPU on the existing
  node pool, the `photonix` database on the shared Postgres (primary, not the pooler), Redis DB 4,
  Ingress/TLS and a `photos` CNAME, Secrets for the identity and the B2 key, a 300Gi `/data` PVC
  (`photonix_data_size`), and a suspended restic restore CronJob (optional `--host`/`--path`, fails on
  an empty restore). Deviations: everything sits behind `PHOTONIX_ENABLED` (default false), so an
  unrelated whole-root apply after the merge creates nothing before M10; replicas come from `.env`
  (`PHOTONIX_REPLICAS`), so the restore procedure (replicas 0, apply, run the job, replicas 1, apply)
  isn't undone by its own apply; the B2 buckets aren't managed in that repo, so the abort-incomplete-
  multipart lifecycle rule is a manual M10 step. Targeted plan, with the module on: 11 to add, 1 to
  change (the shared Postgres Cluster gains the `photonix` managed role, which CNPG reconciles without
  a restart), 0 to destroy. The additions outside the `photonix` namespace are the DNS record and the
  database objects in `postgres`. One lens round (A, B and D with the KB lessons), then a fix round.
- 2026-12-28 — PR review fixes. (1) The toolbar's download link saved the 202 "Preparing your
  download" page as the file; it is now a button that polls with `HEAD` and downloads when the
  original is ready (it also follows the photo swiped to, which the link did not). (2) Importing a
  file again called it a duplicate even when the library had lost its own copy (source gone before
  the upload, or object missing from the bucket); it now becomes the row's new source and is
  uploaded (`reattach_lost_original`). The cost is one `HEAD` per duplicate of a verified file.
  (3) Deleting a library with remote files destroyed the only stored copy of its key; that is now
  refused. `LibraryPath.storage_location` is `RESTRICT` instead of `PROTECT` (changed in `0023`, no
  schema effect), so a library without remote files can be deleted together with its own location.
  Also added §7.1.

---

## 0. Open questions (ask before implementing)

- [x] **Decision needed:** What hostname does the founder's instance use? — **Default:**
      `photos.epixstudios.co.uk`; any other name only changes M10's Terraform variables.
- [x] **Decision needed:** Where does analysis of 8 TB run? The demo plan measured the object
      classifier at 2.6–2.7 GB RSS per process and more than 5 GiB for a full default layout
      (`docs/plans/demo-memory.md`, Progress log M5), and the cluster's cx33 nodes have 8 GB
      shared with other services. — **Default:** a dedicated autoscaled node with at least
      16 GB for the `photonix` pod, `LOW_MEMORY=1`, all classifiers on; a smaller node means
      turning the object classifier off for the import and running it afterwards.
- [x] **Decision needed:** The AWS budget is $25/month with a freeze offer at $75. Deep Archive
      for 8 TB is about $8/month (price from memory, verify on the AWS pricing page in M10).
      Raise the budget, and does the backup IAM user join `s3_freeze_users`? — **Default:**
      budget to $40; the backup user joins the freeze list, since a freeze only pauses new
      backup writes.
- [x] **Decision needed:** How many photos are in the 8 TB? Nobody knows until the first year
      is restored, and it sizes the derivative storage (three JPEGs per photo). — **Default:**
      measure after the first year in M10 and record bytes per photo in the Progress log; no
      design change unless derivatives exceed 15% of original bytes.

---

## 1. Goal & non-goals

**Goal:** a library can keep its originals and derivatives in an S3-compatible bucket as age
ciphertext, with the app serving everything from an empty local disk, and the founder's 8 TB is
imported from restic into Backblaze B2 (EU) and deep-verified; the restic repository in the US B2
account stays as the second copy.

**Non-goals:**

- **No change for local-filesystem libraries.** They keep their paths, watcher, rescan,
  thumbnails on disk, full-resolution tiles and classifiers reading the original. Using the 4K
  copy for analysis on local libraries (#336) stays open.
- **No settings UI, onboarding form or GraphQL mutations for storage.** Storage is configured
  with management commands in this plan. The dead S3 form in onboarding step 3 stays hidden;
  #252 covers the UI and will call the connection test this plan adds.
- **No end-to-end encryption.** The server holds the keys (it has to, to analyse photos). People
  who do not trust a hosted operator self-host. #59 is re-scoped in §7.
- **No upload API.** `specs/upload-api.md` stays a separate piece of work and keeps returning
  501 for remote libraries until its own S3 slice.
- **No storage classes, lifecycle rules or restore flow.** B2 has one class. A cold tier is a
  second location in a later plan (§7).
- **No user-facing permanent delete.** `Photo.deleted` stays a soft flag; purge belongs to
  `specs/favorites-archive-trash.md`.
- **No video.** `PhotoFile.bytes` becomes 64-bit so video is not blocked later, nothing more.
- **No quotas, usage accounting, shared-bucket provisioning or tenant deletion** (#258, hosted
  slice in §7). The key layout in §4.2 is already per-library, so they need no re-keying.
- **No index-in-place of an existing bucket of plain files** (§7).

---

## 2. Decisions (locked)

| Area | Decision |
|------|----------|
| **Default provider** | Backblaze B2 through its S3-compatible API is the first tested provider, in an EU-region account. B2 fixes the region per account, so the founder creates a new account; the existing US account only holds the restic repo. Hetzner Object Storage was rejected for originals (a roughly 145-hour outage in 2026 with failed redundancy recovery, no SLA, 50M objects per bucket) but stays a candidate for the community provider list. |
| **One location by default** | A library's originals and derivatives go to one storage location, under one prefix. Two different locations per library (one for originals, one for derivatives) are supported by the data model and the commands, and nothing in this plan uses that split. |
| **Encryption** | Every object Photonix writes to a remote location is a standard [age](https://age-encryption.org) file encrypted to the library's recipient. The plaintext of an original object is exactly the original file's bytes, so the stock `age -d -i key.txt` command recovers it with no Photonix code. A location can be created with `encrypted=False` for people who want plain objects; the default is `True`. |
| **Post-quantum by default** | All keys are age's native hybrid post-quantum type (ML-KEM-768 combined with X25519: recipients `age1pq1...`, identities `AGE-SECRET-KEY-PQ-1...`), which age ships since v1.3.0 and generates by default since v1.4.0. Reason: the ciphertext sits with a third-party provider for decades, and a recorded copy could be opened later by a quantum computer if the file keys were wrapped with X25519 alone (elliptic-curve keys fall to the same attack as RSA). The bulk cipher, ChaCha20-Poly1305 with 256-bit keys, is not affected. No classic-only keys are ever generated. |
| **Encryption tool** | Photonix calls the reference `age` binary (pinned at v1.4.0 or newer, checksum-verified in the Docker image) through one module, `photonix/storage/crypto.py`. The Python binding `pyrage` 1.4.0 was rejected because it has no native post-quantum identity type (§3.6). Identities are passed to the binary on a pipe or memory file, never on the command line and never written to disk. |
| **Key custody** | Each library has its own age identity. It is stored in the database encrypted to an instance identity that comes from the `PHOTONIX_STORAGE_IDENTITY` environment variable. Losing both the instance identity and the exported library keys loses the photos, so `export_library_key` exists and M10 requires the founder to store its output before importing. |
| **Hosted threat model** | A hosted operator can read photos. This is stated in the docs, and self-hosting is the answer for anyone who needs more. No client-side key mode in this plan; §7.1 keeps the way open for one. |
| **Object keys** | Opaque: `{prefix}{library_id}/originals/{photofile_id}.age`, `{prefix}{library_id}/derived/{photofile_id}/{W}x{H}_{crop}_q{Q}.jpg.age`, `{prefix}{library_id}/manifest/manifest-{YYYYMMDD}.jsonl.age`. File names never appear in keys; a nightly encrypted manifest maps keys to original paths. With `encrypted=False` the `.age` suffix is dropped. |
| **Bring your own bucket** | A `StorageLocation` row holds endpoint, bucket, prefix and credentials. A location with `library` set belongs to that library only; one with `library` null is instance-wide and can be attached to any library by an admin. Secrets are stored age-encrypted to the instance identity. |
| **Local libraries** | Unchanged in behaviour. Whether a file is local or remote is decided per `PhotoFile` (`storage_state`), so a library can be part-migrated and still work. |
| **Derivatives for remote files** | Three JPEGs per photo, all made at ingest while the original is on local disk: 256×256 cover q50, 1920 contain q75, 3840 contain q75 (the working copy). These are the existing `THUMBNAIL_SIZES` entries (`settings.py:196-203`). |
| **Never re-read originals** | For remote files, classifiers, tiles and smaller thumbnails read the 3840 working copy. The original is fetched only for download, "Load original", regenerating the working copy, export, migration and deep verification. |
| **Raw files** | For remote files the full-resolution JPEG from raw conversion lives in scratch only and is never uploaded. Persisting it would add roughly a fifth to storage for no feature the zoom cap allows. |
| **Zoom cap** | Deep zoom on a remote photo stops at the working copy's resolution. A "Load original" action fetches and decrypts the original into scratch, after which tiles use it. Local photos keep full-resolution tiles. |
| **Serving** | URLs do not change. Thumbnails stay under `/thumbnails/...`: nginx serves the local cache file and falls back to an app view that fetches, decrypts and caches it. Downloads stay at `/download/<photo_id>/`. Both remain unauthenticated capability URLs, as today. No presigned URLs in this plan, because the objects are ciphertext; §7.1 describes how a browser could use them later. |
| **Local disk role** | For remote files `THUMBNAIL_ROOT` is a bounded cache and `SCRATCH_DIR` holds transient originals and raw conversions. Both can be an `emptyDir`. Defaults: `DERIVATIVE_CACHE_MAX_BYTES` 20 GiB, `SCRATCH_ORIGINALS_MAX_BYTES` 5 GiB. |
| **Ingest path** | Remote libraries ingest through `import_photos <dir> --library <id>` reading a local directory (for the founder, staged restic restores). The watcher and periodic rescan keep ignoring remote libraries. |
| **Upload integrity** | Objects up to 128 MiB are sent with one `PutObject` carrying `ContentMD5`, then `HeadObject` must report the expected size before the file is marked verified. Larger objects use multipart and must pass a download-decrypt-hash check before they are marked verified. The source file is never deleted before `storage_state='V'`. |
| **Checksums** | Every `PhotoFile` gets `sha256` of the plaintext. Remote clients are built with `request_checksum_calculation='when_required'` and `response_checksum_validation='when_required'` unless the location overrides it, because S3-compatible providers differ on the newer checksum headers. |
| **Deletes on object storage** | `delete()` removes every version of a key, because B2 keeps hidden versions that still bill. Only `storage_fsck --delete-orphans` and `migrate_library_storage --delete-source` delete objects in this plan. |
| **Legacy S3 stubs** | `LibraryPath.s3_access_key_id`, `s3_secret_key` and `url` are dropped. `createLibrary` rejects `backend_type` other than `'Lo'`. |
| **Second copy** | No AWS copy (founder, 2026-12-21, §0 answer c). The existing restic repository in the separate US-region B2 account is the second copy and is kept after import. Derivatives are not backed up; they can be rebuilt. |
| **Sequencing** | `ml-improvement` ([#518](https://github.com/photonixapp/photonix/issues/518)) merges to master before this branch is cut (M0). It rewrites the classifier, thumbnail and supervisord code this plan changes, and it means CLIP embeddings are computed during the one-off 8 TB analysis. |
| **Done** | All 8 TB imported and `storage_fsck --deep` clean for the library. The restic repo is kept as the second copy. |
| **Hostname** (§0, 2026-12-21) | `photos.epixstudios.co.uk`. |
| **Analysis node** (§0, 2026-12-21) | The `photonix` pod runs on the existing node pool, no dedicated node. So the object classifier is off during bulk imports (`LOW_MEMORY=1`) and run afterwards; requests and limits in M9 fit a cx33 node shared with other services. |
| **AWS** (§0, 2026-12-21) | Dropped. No Deep Archive bucket, IAM user, budget change or rclone CronJob; the restic repo in the US B2 account is the second copy (see *Second copy*). |
| **Photo count and first import** (§0, 2026-12-21) | Deferred: the NAS holding the full library is not mounted. The initial import is `/home/damian/damian-xps/photos_to_import` (1.4 GB, a mixed JPEG/raw/GIF folder on the founder's machine), copied to the instance's scratch volume in M10. Bytes per photo and derivative overhead are measured on it; the 15% derivative threshold still applies when the full library is imported. |
| **Tests** | Unit tests use `moto` for S3. One manual smoke run against a real B2 bucket closes M9. A CI matrix against a self-hosted S3 server is in §7 (MinIO's community edition was archived in 2026, so it would be Garage or SeaweedFS). |

---

## 3. Current state (verified 2026-12-20)

Checked against `master` at `7947ff62`. `ml-improvement` (24 commits ahead of master, last
commit 2026-07-19) is not merged; line numbers below will move when it lands, so use them to
find the code, not as edit instructions.

### 3.1 Data model

- `Library` has no storage fields beyond its `paths` relation; `get_library_path_store()`
  returns the first `type='St'` path (`photonix/photos/models.py:40-60`).
- `LibraryPath` (`models.py:75-90`): `type` St/Im/Th, `backend_type` Lo/S3, `path` (128),
  `url`, `delete_after_import`, `watch_for_changes`, `s3_access_key_id` (20),
  `s3_secret_key` (40). `rescan()` only acts on `St` + `Lo`.
  - `'Th'` is never read: the only uses are the choices and a demo onboarding stage
    (`models.py:18`, `models.py:66`, `management/commands/import_demo_photos.py:48`).
  - `'Im'` is only read and written by the settings GraphQL (`schema.py:252`,
    `schema.py:1053-1068`). No importer consumes an `Im` path.
- `PhotoFile` (`models.py:270-309`): `path` (512, absolute), `mimetype`, `file_modified_at`,
  `bytes` (`PositiveIntegerField`, 2 GiB ceiling), raw-processing fields, rotation. No checksum.
  `base_image_path` returns `PHOTO_RAW_PROCESSED_DIR/{id}.jpg` for raw mimetypes and `path`
  otherwise (`models.py:303-309`).
- `Photo.download_url` returns `/download/{id}/` when the path starts with `/data`, otherwise
  rewrites the path with `LibraryPath.url` (`models.py:232-243`).
- Latest migrations: `photos/0020_libraryinvitation`. `ml-improvement` adds its own.
- `StorageLocation` does not exist. `photonix/photos/admin.py:102-105` registers Library,
  Camera, Lens, Photo and Tag.

### 3.2 Every place that assumes a local file

Reads of the original or its raw-converted JPEG:

| Call site | What it does |
|---|---|
| `photos/utils/db.py:38-235` `record_photo` | `get_mimetype`, `is_image`, `dcraw -i`, `os.stat`, `PhotoMetadata(path)` (exiftool); sets `PhotoFile.path` and `bytes` (`db.py:216-222`); queues `ensure_raw_processed` |
| `photos/utils/raw.py:59-87` `process_raw_task` | `generate_jpeg(photo_file.path)` copies to a temp dir, runs exiftool/dcraw/heif-convert, moves the JPEG to `PHOTO_RAW_PROCESSED_DIR/{id}.jpg` |
| `photos/utils/thumbnails.py:63-122` `get_thumbnail` | returns the cached file if present (`:75`), else `Image.open(photo_file.base_image_path)` (`:84-86`) and writes `THUMBNAIL_ROOT/photofile/{W}x{H}_{crop}_q{Q}/{id}.jpg` |
| `photos/views.py:79-238` `photo_tile` | opens `base_image_path` on every tile request (`:134`), no cache (`Cache-Control: no-cache`, `:237`) |
| `photos/views.py:46-65` `photo_download` | 404 unless the path starts with `/data`; `X-Accel-Redirect` to the internal nginx `/photos` location |
| `classifiers/runners.py:54-61` | `model.predict(photo.base_image_path, ...)` for every classifier |
| `classifiers/face/model.py:293` | reads `photo.base_image_path` directly |
| `photos/schema.py:722-731` `resolve_photo_file_metadata` | `os.path.exists(path)` then exiftool on the original |
| `photos/schema.py:124-125` | `baseFilePath` returns `base_file.path` |

Paths that **delete database rows when a file is missing on disk**. Each of these would wipe a
remote library if left as it is:

| Call site | Trigger |
|---|---|
| `photos/utils/db.py:297-315` `cleanup_orphaned_photofiles` | run by `housekeeping` (`management/commands/housekeeping.py:19-22`) over every `PhotoFile` |
| `photos/utils/db.py:194-197` inside `record_photo` | deletes sibling `PhotoFile`s whose path no longer exists |
| `photos/utils/db.py:45-51`, `:237-263` | inotify DELETE / MOVED_FROM and directory deletes |
| `management/commands/delete_all_photos.py:25-37` | clears DB tables and local directories |

Other filesystem assumptions:

- Ingest: `watch_photos` watches only `St` + `Lo` paths (`management/commands/watch_photos.py:34`);
  `rescan_photo_libraries` filters the same way (`utils/organise.py:190-195`).
  `import_photos` calls `import_photos_from_dir`, which copies into `settings.PHOTO_OUTPUT_DIRS`
  (`utils/organise.py:97-156`, `utils/fs.py:21-26`), not into the library's store path.
- Thumbnail serving: `/thumbnailer/photo|photofile/...` redirects to `/thumbnails/photofile/...`
  with a 7-day immutable cache header (`views.py:16-43`); nginx serves `/thumbnails` from
  `/data/cache` (`system/nginx_prd.conf:43-49`). Under `ENV=test` a Django view stands in
  (`web/urls.py:25-28`, `views.py:68-72`).
- Housekeeping removes every directory under `THUMBNAIL_ROOT` except `photofile`
  (`housekeeping.py:24-32`) and re-queues thumbnails when `THUMBNAILER_VERSION` rises (`:34-41`).
- Other state on disk: face index files under `MODEL_DIR/face/{library_id}_*`
  (`classifiers/face/model.py:140-141`, `:215-217`), model weights under `MODEL_DIR`, avatars
  under `DATA_DIR/cache/avatars` (`accounts/models.py:17-21`).
- Settings: `DATA_DIR`, `CACHE_DIR`, `MODEL_DIR`, `THUMBNAIL_ROOT`, `PHOTO_RAW_PROCESSED_DIR`
  (`web/settings.py:181-217`), mirrored in `web/test_settings.py:19-22`.

### 3.3 Task pipeline

`record_photo` → `ensure_raw_processed` (spawns `process_raw` children for raw files,
`utils/raw.py:36-50`) → `generate_thumbnails` (`utils/thumbnails.py:22-50`, makes the sizes
flagged "required from the start", today only 256) → `classify_images` → `classify.*`
(`utils/classification.py:29`, `:71`). Tasks are claimed with a conditional UPDATE so several
replicas can run (`models.py:402-415`). Processors are supervisord programs in
`system/conf/programs-core.conf` (`raw_processor` at `:54`, worker count from
`worker_count('RAW_WORKERS', 4)`, `utils/tasks.py:10-17`).

### 3.4 Frontend

- Grid, albums and map build `/thumbnailer/photo/256x256_cover_q50/{id}/`
  (`ui/src/components/thumbnails/Thumbnails.tsx:45`, `albums/AlbumGrid.tsx:61`,
  `map/MapView.tsx:33`); the detail view builds `/thumbnailer/photo/{n}x{n}_contain_q75/{id}/`
  (`ui/src/lib/photos/image-cache-store.ts:43`).
- Tiles: `/thumbnailer/tile/{id}/{z}/{x}/{y}.jpg` (`photo-detail/PhotoViewer.tsx:367`). Zoom
  level is `min(5, ceil(log2(displayedGridSize / 256)))` from the photo's own dimensions
  (`PhotoViewer.tsx:82`), with `MAX_SCALE = 16` (`PhotoViewer.tsx:29`). The tile view works in
  a square space relative to the source image (`views.py:160-185`), so a smaller source gives
  the same geometry at lower detail.
- Download uses the `downloadUrl` field (`schema.py:149-150`).

### 3.5 Conventions to reuse

- Management command with a Redis lock: `management/commands/rescan_photos.py:23-31`.
- Threaded task processor: `management/commands/raw_processor.py:17-72`.
- Authorisation: `ForUserQuerySet.for_user()` (`models.py:22-33`); tests in
  `tests/test_authorization.py`.
- Tests: `tests/test_thumbnails.py`, `tests/test_raw_processing.py`, `tests/test_organise.py`,
  `tests/test_task_queue.py`, factories in `tests/factories.py`. Backend tests run with
  `make test` (`Makefile:35-36`); UI tests with `cd ui && npm run test:e2e` against the dev
  stack, tile pattern in `ui/e2e/tile-zoom.spec.ts`.
- Infra: `epix-infra/apps/photonix-demo/main.tf` (image pinned by digest, `fsGroup` 2000,
  `LOW_MEMORY`-style env vars), bucket and IAM-user pattern in `epix-infra/s3/main.tf:159-190`,
  freeze list at `epix-infra/main.tf:1147-1158`.

### 3.6 Library checks made for this plan

- age: the Go package docs for `filippo.io/age` v1.3.0 describe native hybrid post-quantum
  keys (`age-keygen -pq`, recipients `age1pq1...` of about 2,000 characters, identities
  `AGE-SECRET-KEY-PQ-1...`) and an `age-inspect` command that reports recipient types without
  decrypting; the v1.4.0 release notes say `age-keygen` now generates post-quantum keys by
  default and `age` warns on classic keys. **Not run in this session** (the binary is not
  installed on the authoring machine), so M1 starts by confirming the flags and measuring it.
- `pyrage` 1.4.0 (installed and inspected): `encrypt_file` / `decrypt_file` / `encrypt_io` /
  `decrypt_io` work with `x25519` identities (64 MB encrypts in 0.08 s, decrypts in 0.11 s,
  overhead 16,675 bytes; a 10 KB file gains 314 bytes), but the package exposes only
  `x25519`, `ssh`, `passphrase`, `plugin`, `tag` and `tagpq` modules, and `tagpq` has a
  `Recipient` with no `Identity`. It cannot generate or decrypt with native post-quantum keys,
  which is why §2 uses the binary. The X25519 timings show the stream cipher is not a
  bottleneck.
- boto3: checksum behaviour is set with `botocore.config.Config(request_checksum_calculation=...,
  response_checksum_validation=...)`, values `when_supported` (default) or `when_required`;
  botocore no longer fills `Content-MD5` by itself. Custom endpoints use `endpoint_url`;
  path-style addressing is `Config(s3={'addressing_style': 'path'})`.
- B2's S3 API has no object tagging, IAM roles, SSE-KMS or presigned POST, drops checksums on
  copy, and its docs conflict on lifecycle rules. Region is fixed per account.

---

## 4. Design

### 4.1 Data model

One migration in `photos` (next free number after `ml-improvement` lands), schema plus a data
step that fills `storage_state='L'` for existing rows.

```python
STORAGE_BACKEND_CHOICES = (('Lo', 'Local filesystem'), ('S3', 'S3-compatible object storage'))

class StorageLocation(UUIDModel, VersionedModel):
    name = models.CharField(max_length=128)
    backend = models.CharField(max_length=2, choices=STORAGE_BACKEND_CHOICES)
    library = models.ForeignKey(Library, null=True, blank=True, related_name='storage_locations',
                                on_delete=models.CASCADE)   # null = instance-wide
    endpoint_url = models.CharField(max_length=256, blank=True)   # blank = AWS
    region = models.CharField(max_length=64, blank=True)
    bucket = models.CharField(max_length=128, blank=True)
    prefix = models.CharField(max_length=256, blank=True)         # '' or ends with '/'
    addressing_style = models.CharField(max_length=8, default='auto')   # auto | path | virtual
    access_key_id = models.CharField(max_length=128, blank=True)
    secret_access_key_enc = models.TextField(blank=True)          # age-armored, to the instance recipient
    encrypted = models.BooleanField(default=True)
    checksum_mode = models.CharField(max_length=16, default='when_required')  # or when_supported
```

`LibraryPath`: add `storage_location = ForeignKey(StorageLocation, null=True, on_delete=PROTECT)`;
drop `s3_access_key_id`, `s3_secret_key`, `url`. A remote library has a `type='St'` path with
`backend_type='S3'` and `storage_location` set, and optionally a `type='Th'` path pointing at a
different location for derivatives. With no `Th` path, derivatives use the `St` location.

`Library`: add `age_recipient = TextField(blank=True)` (public, `age1pq1...`, about 2,000
characters) and `age_identity_enc = TextField(blank=True)` (age-armored to the instance
recipient). Both are filled the first time a remote location is attached.

`PhotoFile`:

```python
bytes = models.BigIntegerField()
sha256 = models.CharField(max_length=64, blank=True, db_index=True)   # plaintext
storage_state = models.CharField(max_length=1, default='L', db_index=True, choices=(
    ('L', 'Local file'),        # path is an absolute local path; today's behaviour
    ('S', 'Spooled'),           # remote-bound; original still only at spool_path
    ('U', 'Uploaded'),          # PutObject succeeded, not yet verified
    ('V', 'Verified'),          # object confirmed present and intact
))
stored_bytes = models.BigIntegerField(null=True)            # size of the stored object
spool_path = models.CharField(max_length=1024, blank=True)  # local source while it exists
derivatives_stored_version = models.PositiveIntegerField(default=0)   # THUMBNAILER_VERSION once all three are uploaded
```

For remote files `path` holds the logical path `YYYY/MM/DD/<filename>` (the layout the folder
importer already uses), unique per library store path through the same collision renaming
(`find_new_file_name` semantics, checked against the database instead of the disk). The object
key is derived, never stored: `originals/{photofile.id}.age`.

`is_remote` is a property: `storage_state != 'L'`.

### 4.2 `photonix/storage/` package

```python
# backends.py
@dataclass
class ObjectInfo: key: str; size: int; etag: str | None

class StorageBackend(Protocol):
    def put_file(self, local_path: str, key: str) -> ObjectInfo: ...    # ContentMD5 single PUT up to 128 MiB, multipart above
    def get_to_file(self, key: str, local_path: str) -> None: ...        # writes to a temp name, then renames
    def head(self, key: str) -> ObjectInfo | None: ...
    def delete(self, key: str) -> None: ...                              # every version of the key
    def list(self, prefix: str) -> Iterator[ObjectInfo]: ...
    def test_connection(self) -> tuple[bool, str]: ...                   # put, head, get, delete of a random key

class LocalBackend: ...   # root directory; used by tests and by migrate to/from disk
class S3Backend: ...      # boto3 client built from a StorageLocation; keys are prefixed with location.prefix

def get_backend(location: StorageLocation) -> StorageBackend   # one cached client per location id
```

```python
# crypto.py — the only module that runs the age binary
def generate_identity() -> tuple[str, str]           # (identity 'AGE-SECRET-KEY-PQ-1...', recipient 'age1pq1...')
def instance_identity() -> str                       # settings.STORAGE_IDENTITY; raises StorageNotConfigured; rejects non-PQ keys
def seal_secret(plaintext: str) -> str               # armored (age -a), to the instance recipient
def open_secret(armored: str) -> str
def ensure_library_keys(library) -> None             # generates and stores recipient + sealed identity once
def library_identity(library) -> str                 # opened once per process and cached in memory
def encrypt_file(src: str, dst: str, library) -> None   # age -R <recipient> -o dst src
def decrypt_file(src: str, dst: str, library) -> None   # age -d -i <pipe or memfd> -o dst src
```

`encrypt_file` needs only the public recipient, so ingest workers never hold a secret key.
Every call checks the binary's exit code and removes a partial `dst` on failure. Swapping the
binary for a Python binding later means changing this module only.

```python
# library.py — the only module the rest of the app calls
def object_key(library_id, role: str, photo_file_id, size: tuple | None = None, encrypted=True) -> str
def store_original(photo_file) -> None               # spool_path -> encrypt -> put -> state U -> verify -> state V
def store_derivative(photo_file, size: tuple, local_path: str) -> None
def ensure_derivative_local(photo_file, size: tuple) -> str | None   # cache path; fetch + decrypt on miss
def ensure_original_local(photo_file) -> str         # scratch path; fetch + decrypt on miss; raw files also converted
@contextmanager
def analysis_source(photo_file) -> Iterator[str]     # local: base_image_path; remote: spool/raw JPEG if present, else the 3840 copy
def tile_source(photo_file) -> tuple[str, int]       # (path, max dimension); see §4.6
```

Fetches write to `SCRATCH_DIR/tmp/` and rename into place, guarded by a Redis lock per object
key (pattern: `rescan_photos.py:30`) so concurrent requests for one thumbnail download it once.

Settings (all overridable by environment variable of the same name):
`STORAGE_IDENTITY` (`PHOTONIX_STORAGE_IDENTITY`), `SCRATCH_DIR` (default `DATA_DIR/scratch`),
`DERIVATIVE_CACHE_MAX_BYTES`, `SCRATCH_ORIGINALS_MAX_BYTES`, `STORAGE_WORKERS` (default 4),
`STORAGE_MULTIPART_THRESHOLD` (128 MiB).

### 4.3 Remote ingest

`import_photos <paths...> --library <id> [--delete-after-import]` detects a remote store
(`St` path with `backend_type='S3'`) and, for each file not blacklisted (`organise.py:89-95`):

1. Hash the file. If a `PhotoFile` with the same `sha256` exists in the library, count it as a
   duplicate and skip (delete the source only when `--delete-after-import`).
2. Run today's `record_photo` metadata logic against the local file, creating `Photo` and
   `PhotoFile` with `storage_state='S'`, `spool_path=<absolute source path>`,
   `path=<logical path>`, `sha256`, `bytes`. `record_photo` is refactored so the metadata and
   grouping code is shared and only the path handling differs; the local behaviour must not
   change.
3. Queue `ensure_raw_processed` (as today) and a new `store_original` task for the `PhotoFile`.

Then, by task:

- `process_raw` for a remote file reads `spool_path` and leaves the JPEG at
  `SCRATCH_DIR/raw/{photofile_id}.jpg`; `base_image_path` returns that path for remote raw files.
- `generate_thumbnails` for a remote file makes all three sizes into `THUMBNAIL_ROOT` and calls
  `store_derivative` for each, then sets `derivatives_stored_version`.
- `store_original` is processed by a new `storage_processor` command (threads, pattern:
  `raw_processor.py`), added to `system/conf/programs-core.conf`.
- `storage_processor` also sweeps: a `PhotoFile` with `spool_path` set, `storage_state='V'`,
  `derivatives_stored_version == THUMBNAILER_VERSION` and no pending raw task has its scratch
  raw JPEG removed, its source deleted if the import asked for it, and `spool_path` cleared.

When `THUMBNAILER_VERSION` rises later, 256 and 1920 are remade from the working copy; the
working copy itself is remade from `ensure_original_local`.

### 4.4 Guards on destructive paths

- `cleanup_orphaned_photofiles` and the sibling cleanup at `db.py:194-197` only consider
  `storage_state='L'` rows.
- `delete_all_photos` refuses when any remote `PhotoFile` exists unless `--include-remote` is
  passed; with it, it deletes the database rows and leaves the bucket alone, saying so.
- `housekeeping`'s cache-directory cleanup keeps `photofile` as today; nothing else under
  `THUMBNAIL_ROOT` is used by this plan.
- `createLibrary` with `backend_type != 'Lo'` raises
  `GraphQLError('Only local filesystem libraries can be created here. Object storage is set up with the attach_library_storage command.')`.

### 4.5 Serving

| Entry point | Local file | Remote file |
|---|---|---|
| `/thumbnailer/photo/...` redirect | unchanged | unchanged (redirect to `/thumbnails/...`) |
| `/thumbnails/photofile/{size}/{id}.jpg` | nginx static | nginx `try_files $uri @derivative_fetch`; the app view calls `ensure_derivative_local` and answers with `X-Accel-Redirect` to an internal alias of the same directory. 404 if the derivative does not exist remotely. |
| `/download/<photo_id>/` | unchanged | `ensure_original_local`, then `X-Accel-Redirect` to an internal `/_scratch/originals/` location with `Content-Disposition` carrying the original file name |
| `/thumbnailer/tile/...` | unchanged (original) | `tile_source` (§4.6) |
| `photoFileMetadata` query | unchanged | `{'ok': False}` unless the original is already in scratch (exiftool needs the file) |
| `downloadUrl` field | unchanged | `/download/{id}/` |

Both nginx configs (`system/nginx_prd.conf`, `system/nginx_dev.conf`) get the fallback and the
internal locations. Under `ENV=test`, `dummy_thumbnail_response` calls
`ensure_derivative_local` first.

Cache pruning runs in `housekeeping`: for remote files only, delete least-recently-accessed
files under `THUMBNAIL_ROOT` until the total is under `DERIVATIVE_CACHE_MAX_BYTES`, and the
same for `SCRATCH_DIR/originals`. A file belonging to a `PhotoFile` in state `S` or `U`, or with
`derivatives_stored_version` behind, is never pruned.

### 4.6 Zoom cap and "Load original"

- `tile_source(photo_file)`: local → `(base_image_path, max(width, height))`. Remote → the
  scratch original (or its raw JPEG) when present, else `ensure_derivative_local(3840)` and
  `min(3840, max(width, height))`.
- GraphQL: `Photo.tileMaxDimension: Int` and mutation
  `loadOriginal(photoId: ID!): { ok: Boolean!, tileMaxDimension: Int }`, resolved through
  `for_user`. The mutation calls `ensure_original_local` and returns the new dimension.
- `PhotoViewer.tsx`: the zoom level and maximum scale derive from `tileMaxDimension`
  instead of the constants at `:29` and `:82`, so a remote photo cannot zoom past 1:1 of its
  tile source. When `tileMaxDimension < max(width, height)` the toolbar shows a button,
  label **"Load original"**, tooltip **"Fetch the full-resolution file for deeper zoom"**;
  while pending it reads **"Loading original…"**; on failure a toast
  **"Couldn't load the original. Try again."** After success the viewer refetches the photo
  and tiles carry a cache-busting query parameter.

### 4.7 Commands

| Command | Behaviour |
|---|---|
| `create_storage_location --name --backend S3 --endpoint-url --region --bucket --prefix --access-key-id [--library ID] [--plain]` | Reads the secret from `--secret-access-key-file` or stdin, never from argv. Seals it, saves, runs `test_connection`, prints the result. |
| `test_storage_location <id>` | put/head/get/delete round trip; exit code 0 or 1 with the provider's error. This is the function #252 will call. |
| `attach_library_storage <library> --originals <location> [--derivatives <location>]` | Creates the `St` (and `Th`) paths, calls `ensure_library_keys`, prints the recipient. Refuses if the library already has local photos (that is `migrate_library_storage`'s job). |
| `export_library_key <library>` | Prints the library's `AGE-SECRET-KEY-...` with a warning line. |
| `import_photos` | §4.3. |
| `storage_fsck <library> [--deep] [--delete-orphans]` | Compares the bucket listing under the library prefix with the database: missing objects, size mismatches, orphans, rows stuck in `S`/`U`. `--deep` downloads, decrypts and hashes every original against `sha256`. Prints counts and the first 20 of each class; exits non-zero when anything is wrong. |
| `storage_manifest <library>` | Writes `manifest/manifest-{YYYYMMDD}.jsonl.age`: one line per object with `key`, `role`, `photo_id`, `photofile_id`, `path`, `sha256`, `bytes`, `mimetype`, `taken_at`. Keeps the newest 7. Run nightly from `housekeeping`. |
| `export_library <library> --to <dir>` | Fetches and decrypts every original into `<dir>/<path>`; resumable (skips files whose hash already matches). |
| `migrate_library_storage <library> --to <location\|local:/path> [--delete-source] [--dry-run]` | File by file, resumable. Local → remote: treat the existing file as the spool, hash it, upload original and derivatives (making 1920 and 3840 from the local original), verify, then flip the row. Remote → local: fetch, decrypt, write to `<path>/<logical path>`, flip to `'L'`. Remote → remote: copy ciphertext objects as they are, verify sizes, repoint the library paths at the end. Existing tags and analysis are untouched. |

`docs/storage.md` (new) documents setup, the threat model, and recovery without Photonix:
`rclone copy` the prefix, `age -d -i key.txt` the newest manifest, then decrypt and rename each
original from it. It states the minimum tool version (age v1.3.0, or an older age with the
`age-plugin-pq` plugin) and ships the recovery loop as a short shell script.

---

## 5. Milestones

**Process:** build with `plan-implement`, test by effect with `qa-verify`, review with
`pr-review`, open the PR with `pr-open`, release with none configured — see the rollout
milestone. Those skills carry the steps; this plan holds only what is specific to this work.
**Branch:** `feat/object-storage`.

**Process notes:** cut the branch only after [#518](https://github.com/photonixapp/photonix/issues/518)
(`ml-improvement`) has merged; take the migration number after its migrations. M9 is a PR
against the `epix-infra` repo, not this one.

### M0 — Prerequisites (founder)

- [x] [#518](https://github.com/photonixapp/photonix/issues/518) merged: `ml-improvement` is on
      `master` (PR #519, 2026-12-20), so this branch starts from it.
- [ ] The `20260719` model files from `MODELS_HOSTING.md` are hosted and listed in
      `https://photonix.org/models.json` (on 2026-12-20 it still only had the old versions).
- [x] Create a Backblaze B2 account in the EU Central region, a private bucket for the
      founder's instance and a small second bucket for development, with one bucket-scoped
      application key each. Note the S3 endpoint and region shown for the bucket.
- [x] Hand the development bucket's endpoint, bucket name and key to the implementing session
      through the dev stack's environment file, not the repository.

**Done when:** `master` contains `ml-improvement`, and `aws s3 ls --endpoint-url <endpoint>
s3://<dev bucket>` succeeds with the development key.

### M1 — Storage package: backends and encryption

**Model:** session — encryption, key handling and upload integrity are the parts §6 flags.

- [x] Install the reference `age` release (v1.4.0 or newer: `age`, `age-keygen`,
      `age-inspect`) in `docker/Dockerfile.prd`, `docker/Dockerfile.dev` and
      `docker/Dockerfile.ml` (the classification sidecar image added in #519), downloaded by
      version with its SHA-256 checked in the Dockerfile. Before writing `crypto.py`, confirm in
      the dev image and record in the Progress log: `age-keygen` output is an
      `AGE-SECRET-KEY-PQ-1...` identity and `age1pq1...` recipient; how an identity can be
      supplied without a disk file (`-i -` on stdin, or a `/proc/self/fd` path to a memory
      file); bytes of overhead on a 10 KB and a 64 MB file; seconds for 100 encrypts and 100
      decrypts of a 10 KB file. If 100 small decrypts take more than 2 seconds, stop and raise
      it: the thumbnail fetch path (§4.5) depends on this being cheap.
- [x] Add `boto3` and (test only) `moto[s3]` to `requirements.txt`, pinned to the current
      releases; confirm `pip check` is clean in the dev image.
- [x] `photonix/storage/backends.py`: `ObjectInfo`, `LocalBackend`, `S3Backend`, `get_backend`
      per §4.2. `S3Backend` builds its client with `endpoint_url`, `region_name`,
      `Config(s3={'addressing_style': ...}, request_checksum_calculation=...,
      response_checksum_validation=...)`. `put_file` sends `ContentMD5` on single PUTs up to
      `STORAGE_MULTIPART_THRESHOLD` and uses multipart above. `delete` removes every version.
- [x] `photonix/storage/crypto.py` per §4.2, plus the settings in §4.2 in `web/settings.py` and
      `web/test_settings.py` (a fixed test identity in test settings only).
- [x] `StorageNotConfigured` raised with the message
      `PHOTONIX_STORAGE_IDENTITY is not set. Generate one with: python manage.py generate_storage_identity`
      and that one-line command, which prints a new `AGE-SECRET-KEY-PQ-1...` and its recipient.
      A classic `AGE-SECRET-KEY-1...` value is rejected with
      `PHOTONIX_STORAGE_IDENTITY must be a post-quantum age identity (AGE-SECRET-KEY-PQ-1...).`
- [x] Tests in `tests/test_storage_backends.py` and `tests/test_storage_crypto.py` (pattern:
      `tests/test_thumbnails.py`): round trip on both backends with `moto`; prefix is applied
      and never doubled; delete removes all versions on a versioned bucket; a truncated or
      bit-flipped age file fails to decrypt and leaves no partial output; a file encrypted for
      library A does not decrypt with library B's identity; `seal_secret` output does not
      contain the plaintext; `age-inspect` reports every file Photonix writes as post-quantum;
      the identity never appears in the child process's arguments.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_backends test_storage_crypto`.
**Done when:** those tests pass and no existing module imports `photonix.storage` yet.

### M2 — Data model, guards and setup commands

**Model:** session — the migration and the delete-on-missing-file guards protect existing data.

- [x] Migration per §4.1: `StorageLocation`, the `LibraryPath`, `Library` and `PhotoFile`
      changes, data step setting `storage_state='L'`; reverse restores the dropped columns
      empty. Register `StorageLocation` in `photos/admin.py` with `secret_access_key_enc`
      excluded from the form and list.
- [x] Guards per §4.4: `cleanup_orphaned_photofiles` (`db.py:297`), the sibling cleanup in
      `record_photo` (`db.py:194`), `delete_all_photos`, and the `createLibrary` rejection with
      the exact error string (`schema.py:1286-1295`); remove the S3 arguments from the
      mutation input and from `ui/src/lib/onboarding/graphql.ts` and `types.ts` so the client
      still type-checks.
- [x] `ensure_library_keys` (`crypto.py`) generates keys at most once per library: a
      conditional `UPDATE … WHERE age_recipient = ''` (or `select_for_update`), then re-read,
      and callers encrypt only to the recipient read back from the database. Two concurrent
      first calls otherwise each generate a pair and the loser's objects are encrypted to a
      recipient whose identity is never stored. Note `VersionedModel.save`
      (`common/models.py`) drops `update_fields`, so don't rely on it. Test it with two calls
      racing on a real `Library`.
- [x] Commands per §4.7: `create_storage_location`, `test_storage_location`,
      `attach_library_storage`, `export_library_key`.
- [x] Tests in `tests/test_storage_setup.py`: migration leaves existing rows `'L'`; a
      `PhotoFile` in state `V` with a non-existent `path` survives `housekeeping`; a local one
      with a missing file is still removed (today's behaviour); `createLibrary` with `'S3'`
      returns the error; the secret never appears in command output, admin HTML or any GraphQL
      type; `attach_library_storage` refuses a library that already has photos.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_setup test_graphql test_authorization`; `cd ui && npx tsc --noEmit`.
**Done when:** those pass, and `manage.py test_storage_location <id>` against the M0 development
bucket prints success and leaves no object behind.

### M3 — Remote ingest pipeline

**Model:** session — the state machine decides when a source file may be deleted.

- [x] Refactor `record_photo` (`db.py:38`) so metadata extraction and photo grouping are shared
      and a remote variant creates the row per §4.3 step 2; local callers and their results
      must be unchanged (`tests/test_organise.py` and the watcher tests are the guard).
- [x] `import_photos` handles a remote library per §4.3, with `--delete-after-import`, sha256
      de-duplication and logical-path collision renaming.
- [x] `store_original` in `photonix/storage/library.py` and the `storage_processor` command
      with its supervisord program; states move `S` → `U` → `V` exactly as in §2 "Upload
      integrity", and a failed upload leaves the row in `S` with the task failed and retried by
      `requeue_stuck_tasks`.
- [x] Raw and thumbnail tasks for remote files per §4.3: raw JPEG to scratch, three derivatives
      generated and uploaded, `derivatives_stored_version` set.
- [x] The spool sweep per §4.3, including the rule that nothing is deleted before `V`.
- [x] Tests in `tests/test_storage_ingest.py` with `moto`: a JPEG and a raw file imported end
      to end leave one original object and three derivative objects each, all age files;
      importing the same bytes twice creates one `PhotoFile`; a simulated PUT failure keeps the
      source file and the `S` state; a size mismatch on HEAD keeps `U` and the source; the
      source is deleted only with the flag and only after `V`; a local library's import is
      byte-for-byte the old behaviour.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_ingest test_organise test_raw_processing test_thumbnails test_task_queue`.
**Done when:** those pass, and importing a folder of ten mixed JPEG and raw files into a library
attached to the M0 development bucket ends with ten rows in state `V` and an empty source folder.

### M4 — Read paths: analysis, thumbnails, downloads, cache

- [x] `analysis_source` used by `classifiers/runners.py:54-61` and `classifiers/face/model.py:293`
      (and whatever `ml-improvement` added that reads `base_image_path`, including CLIP); local
      files keep the exact path they get today. A spool or scratch path is used only if it
      exists on this machine, so the optional `photonix-ml` sidecar container (README "Running
      classification in a separate container"), which does not share the main container's
      scratch volume, falls back to fetching the 3840 copy with its own cache. Add a test that
      runs a classifier with `SCRATCH_DIR` and the cache pointed at empty directories while
      `spool_path` is set.
- [x] `get_thumbnail` (`thumbnails.py:63`) for remote files: cache hit, else
      `ensure_derivative_local`, else regenerate from the source named in §4.3.
- [x] Thumbnail fallback and download per §4.5: the fetch view, `photo_download`, both nginx
      configs, the `ENV=test` stand-in, and `Photo.download_url`.
- [x] `photoFileMetadata` behaviour for remote files per §4.5.
- [x] Cache pruning in `housekeeping` per §4.5.
- [x] Tests in `tests/test_storage_serving.py`: with the cache directory emptied, a thumbnail
      URL for a remote photo returns the JPEG and re-creates the cache file; two concurrent
      requests fetch the object once; download returns bytes identical to the imported file
      with the original file name; pruning removes old remote files, never a local library's
      thumbnails and never a file in state `S`/`U`; a classifier run on a remote photo with an
      empty cache succeeds.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_serving test_classifier_runners test_thumbnails`. Walkthrough on the dev stack with the M3 library: log in, open the timeline; stop the stack, delete `data/cache/thumbnails` and `data/scratch`, start it; the grid and a detail view load again, and the download button returns a file whose `sha256sum` matches the source.
**Done when:** the walkthrough holds with the local cache deleted.

### M5 — Zoom cap and "Load original"

- [x] `tile_source` and its use in `photo_tile` (`views.py:134`); `Photo.tileMaxDimension` and
      the `loadOriginal` mutation per §4.6, with a `for_user` authorisation test in
      `tests/test_authorization.py`.
- [x] `PhotoViewer.tsx` derives zoom level and maximum scale from `tileMaxDimension`
      (`:29`, `:82`); local photos must behave as before (`ui/e2e/tile-zoom.spec.ts` is the guard).
- [x] Toolbar button, pending state and failure toast with the strings in §4.6, in
      `ui/src/components/photo-detail/PhotoToolbar.tsx`, following the existing button pattern
      there.
- [x] e2e test in `ui/e2e/tile-zoom.spec.ts`: a remote photo larger than 3840 px shows the
      button and stops zooming at the cap; after clicking, the button disappears and deeper
      tiles load; a local photo never shows the button.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_serving test_authorization`; `cd ui && npx tsc --noEmit && npx playwright test tile-zoom`. Walkthrough: open a remote raw photo, zoom until it stops, click "Load original", zoom further and see more detail.
**Done when:** the walkthrough holds and the existing tile-zoom tests pass unchanged.

### M6 — Integrity, manifest and export

**Model:** session — these are the tools that prove nothing was lost.

- [x] `storage_fsck` per §4.7, including `--deep` and `--delete-orphans`.
- [x] `storage_manifest` per §4.7 and its nightly call from `housekeeping`.
- [x] `export_library` per §4.7.
- [x] `docs/storage.md`: setup, threat model (a hosted operator can read photos; self-host if
      that matters), key backup, and recovery with only `rclone` and `age`.
- [x] Tests in `tests/test_storage_fsck.py`: fsck reports a deleted object, a truncated object,
      an orphan and a row stuck in `U`, each with a non-zero exit; `--deep` catches an object
      replaced by another valid age file; the manifest decrypts with the library identity and
      lists every object; a recovery test rebuilds the original tree from a `moto` bucket using
      only the manifest and the `age` binary, with no database access and no import of
      `photonix`.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_fsck`.
**Done when:** those pass, and `storage_fsck --deep` on the M3 development library exits 0.

### M7 — `migrate_library_storage`

**Model:** session — it moves existing users' only copy of their photos.

- [x] Local → remote per §4.7, resumable, with `--dry-run` printing counts and bytes.
- [x] Remote → local and remote → remote per §4.7.
- [x] `--delete-source` only after the destination copy is verified, per file.
- [x] Tests in `tests/test_storage_migrate.py`: each direction leaves tags and analysis rows
      untouched and every file readable; killing the command halfway and re-running finishes
      without duplicates; a library that is half local and half remote serves every thumbnail;
      without `--delete-source` no source file or object is removed.

**Verify:** `docker compose -f docker/docker-compose.dev.yml run -e PYTHONDONTWRITEBYTECODE=1 --rm photonix python test.py test_storage_migrate`. Walkthrough: migrate the dev stack's sample library to the development bucket, browse it, migrate it back to a new local directory, browse it again.
**Done when:** the walkthrough holds and `storage_fsck --deep` exits 0 between the two migrations.

### M8 — Real-provider smoke test and operator docs

- [x] Run M3's ten-file import, M4's empty-cache walkthrough, `storage_fsck --deep` and
      `export_library` against the B2 development bucket; record object counts, bytes stored,
      and seconds per file in the Progress log.
- [x] Confirm on B2 that deleting a key leaves no hidden version (`aws s3api
      list-object-versions`), and that the `when_required` checksum default uploads cleanly;
      record what `when_supported` does there.
- [x] README "Storage" section linking `docs/storage.md`, and the new environment variables in
      `docker/docker-compose.example.yml` as commented lines, for both the `photonix` service
      and the commented `photonix-ml` sidecar (it needs `PHOTONIX_STORAGE_IDENTITY` too, but
      not the photo or raw volumes for remote libraries).

**Verify:** the commands above; no test module.
**Done when:** the Progress log carries the B2 measurements and `storage_fsck --deep` exits 0
on the B2 development library.

### M9 — `epix-infra` changes (PR only, not applied)

- [x] `apps/photonix/` module modelled on `apps/photonix-demo/main.tf`: Deployment with the
      image pinned by digest, database on the shared Postgres, Redis, the §0 hostname,
      `PHOTONIX_STORAGE_IDENTITY` and the B2 key as Secrets, a scratch volume for `/data`
      sized for one restored year plus caches, resource requests per the §0 node answer.
- [x] A suspended Job template that runs `restic restore --include <year path>` from the US B2
      repository into `/data/import/<year>` on the scratch volume.

**Verify:** the attached `terraform plan` shows only additions in the `photonix` namespace.
(The Deep Archive bucket, IAM user, budget change and rclone CronJob were dropped by §0 answer c.)
**Done when:** the PR is open with that plan and nothing has been applied.

### M10 — Production rollout

**Released by:** founder

- [ ] Pre-flight: cut a release image from `master` containing this branch and pin its digest
      in `apps/photonix/`; generate the instance identity and store it in the password manager
      before it goes into Terraform; apply the M9 PR.
- [ ] Create the location and library on the instance (`create_storage_location`,
      `attach_library_storage`), run `export_library_key` and store the output next to the
      instance identity. Do not import anything before both keys are stored.
- [ ] First import: copy `/home/damian/damian-xps/photos_to_import` (§2 *Photo count and first
      import*) to `/data/import/initial` on the scratch volume, `import_photos --delete-after-import`,
      wait for tasks to drain, then check: timeline and search work; delete the pod and confirm
      everything loads from an empty cache; a downloaded original matches `sha256sum` of the
      source file; on a laptop, recover one file with only `rclone`, `age` and the stored key,
      following `docs/storage.md`. Record photos, bytes, derivative bytes and hours taken.
- [ ] When the NAS is available: the remaining library, one restic year at a time, watching scratch volume usage and B2 spend after each.
- [ ] When all years are in: `storage_fsck --deep` exits 0.
- [ ] Back-out, at any point before the restic repo is deleted: the restic repository is
      untouched by this plan and remains the source of truth; scale the Deployment to 0 and
      delete the B2 bucket to stop spend. First-hour watch after each import starts: pod
      memory against its limit, `storage_processor` errors in the logs, tasks stuck in `S`.
- [ ] Close out per `ticket-update` (card to Released) and `plan-implement` §3 (archive the plan).

**Done when:** the founder's instance serves the whole library from B2, `storage_fsck --deep`
is clean, the restic repository is still intact, and both keys are stored outside the cluster.

---

## 6. Risks & edge cases

- **Losing the keys loses the library.** Mitigated by `export_library_key`, the M10 ordering
  (keys stored before any import), and the recovery drill in M10's first year.
- **The age binary's post-quantum behaviour is taken from its docs, not from a run.** M1's
  first box confirms it before any code depends on it. If v1.4.0 behaves differently, the
  fallback is still age: `age-keygen -pq` on v1.3.x.
- **One process per object.** Each encrypt or decrypt starts the age binary. That is noise for
  a 30 MB original and may matter for a burst of thumbnail cache misses; M1 measures it with a
  stop condition. A post-quantum header also adds roughly 1.5–2 KB per object (measure in M1),
  which is about a fifth on a 10 KB thumbnail and nothing on an original.
- **Post-quantum covers stored objects, not the connection.** Traffic to the provider is
  ordinary TLS. That is acceptable because everything sent is already age ciphertext.
- **A cleanup path deletes rows for remote files.** The three paths in §3.2 are guarded in M2
  with a test that a `V` row with no local file survives housekeeping.
- **Source deleted before the upload is safe.** Only the sweep deletes, and only at `V`; the
  failure cases are tests in M3. Multipart uploads need a full read-back before `V`.
- **Cold-cache load.** Each cache miss is a GET and a decrypt in a gunicorn worker; a fast
  scroll over an empty cache queues hundreds. Accepted for v1 with a per-object lock so nothing
  is fetched twice; measure in M8 and M10. If it is too slow, the fix is a worker pool for the
  fetch view, not a design change.
- **Scratch volume fills during import.** A restored year plus raw conversions can exceed the
  volume. The sweep frees space as files verify; M10 imports one year at a time and watches usage.
- **Analysis throughput.** Unknown photo count and a memory-hungry object classifier (§0). The
  import can outrun analysis safely: tasks queue in the database and derivatives are already
  stored.
- **B2 hidden versions keep billing after a delete.** `delete` removes all versions; M8 checks
  it on the real provider.
- **Provider checksum differences.** `when_required` plus our own `ContentMD5` is the
  conservative default; `checksum_mode` per location is the escape hatch.
- **Raw originals and "Load original".** Loading a raw original means fetching it and running
  the raw converter, which can take tens of seconds. The button shows its pending state;
  accepted for v1.
- **Unencrypted locations.** `encrypted=False` goes through the same fetch-and-cache path, so it
  works, but it gets only one test (round trip in M3). Accepted for v1.
- **The second copy is the restic repo, not a live replica.** It is in a separate B2 account
  and region, so it protects against losing the EU account or bucket, but files imported only
  from `photos_to_import` (not in restic) have no second copy until replica locations (§7) or a
  new restic snapshot cover them.
- **Half-migrated libraries.** Read paths decide per file, and M7 tests a mixed library.
- **`ml-improvement` moves the code.** §3 line numbers are from before the merge (#519); every
  box names the function as well as the line.
- **The ML sidecar holds the storage identity too.** Running classification in a separate
  container means a second place holds `PHOTONIX_STORAGE_IDENTITY`. Accepted; `docs/storage.md`
  says so.

## 7. Out of scope / future ideas

Follow-up slices, each a ticket in its own right:

- **Upload API on object storage** — the S3 branch of `specs/upload-api.md` (#137, #229):
  spool uploads locally, then the §4.3 pipeline. Depends on this plan.
- **Storage settings UI** — un-hide the onboarding form, storage section in the settings area,
  connection test (#252), GraphQL mutations with owner and staff authorisation. Depends on this
  plan.
- **Community rollout** — provider matrix (B2, AWS, Hetzner, Cloudflare R2, a self-hosted
  server), CI against Garage or SeaweedFS, migration guide. Depends on the settings UI.
- **Hosted storage** — quotas and usage per library (#258), provisioning libraries into a
  shared instance-wide location, tenant deletion by prefix, CDN. Depends on this plan.
- **Replica locations** — the app writes each original to a second location, giving a
  second copy without restic. Depends on this plan.
- **Cold tier** — a second originals location with a storage class, archive-after-N-days, and
  a restore flow for classes that are not instant. Depends on replica locations.
- **Index an existing bucket in place** — read-only originals left as plain files. Depends on
  this plan.

Other ideas:

- Re-scope #59 from client-side encryption of public buckets to an opt-in library mode with
  client-held keys, which needs client-side ingest and on-device analysis.
- Presigned GET redirects for `encrypted=False` locations, so large downloads skip the app.
- Use the 4K working copy for analysis on local libraries too (#336).
- Persist the face index and other `MODEL_DIR` state to the derivatives location so a fresh
  pod does not rebuild it.
- Avatars (`DATA_DIR/cache/avatars`) are still local files.

### 7.1 Key rotation, direct upload and browser decryption

None of this is built. It is written down so that nothing in this plan, or after it, closes the
way. Everything stored so far is one format (age v1, one post-quantum key per library), so each
part can be added later without re-encrypting what exists.

**Changing keys or algorithms per file.**

- An age header names its own recipient types, so files under old and new keys can sit side by
  side. The bulk cipher (ChaCha20-Poly1305) is fixed by the age v1 format; replacing it means a
  second container format.
- Add `enc_format` and `key_id` to `PhotoFile` and to the manifest lines, and a `LibraryKey` table
  (recipient, sealed identity, created, retired) in place of the two fields on `Library`. Backfill
  is one constant value. Derivatives need the same record, or are remade under the new key.
- Then a resumable re-encrypt command: decrypt, encrypt to the current key, upload, verify, and
  only then change the row. `export_library_key` and `recover_library.sh` must handle several keys.
- Cheapest before the 8 TB import (M10), but not required for it.

**Direct upload from the browser.**

- The browser encrypts to the library's public recipient (`ageRecipient`, already in the API), so
  it holds no secret, and sends the ciphertext to a presigned `PUT`. B2 has no presigned `POST`.
  The bucket needs CORS rules.
- New storage state "uploaded by a client". The server downloads, decrypts and hashes the object
  itself before `V`: a verified row with a sha256 is what allows other copies of those bytes to be
  deleted, so a hash claimed by a client must never be enough.
- Clients write to `incoming/`, and the server copies the object to its final key once verified. A
  presigned URL for the final key could overwrite a verified original until it expires.
- The server still reads each original once, for metadata, derivatives and analysis. That halves
  its traffic (no upload leg); derivatives made in the browser would save most of the rest.
- Builds on the upload API slice above.

**Direct download and decryption in the browser.**

- `typage` (the age author's TypeScript implementation) reads these post-quantum files as a stream.
- Never send the library identity to a browser: it opens every photo of the library, for ever. The
  server unwraps one object's age header and sends that file key, after the usual permission
  check, with a short-lived presigned `GET`. The `age` command can't output a file key, so this
  needs a small helper on the Go library or `typage`.
- Start with originals and the 3840 copy. Grid thumbnails stay on the server cache, where one
  request each is cheaper than a presigned URL, a key and a decryption each.
- This saves bandwidth, not trust: the server still holds the keys. Keys that only the client has
  are #59, and rule out server-side analysis, thumbnails and search.
