#!/usr/bin/env bash
# Rebuild a Photonix library's original files from a copy of its bucket,
# with no Photonix code and no database. Needs only: bash 4+, age (v1.3.0 or
# newer, or an older age with the age-plugin-pq plugin), sha256sum, base64,
# and a JSON reader (jq, or python3 as a fallback).
#
#   rclone copy remote:bucket/prefix /path/to/copy        # the whole prefix
#   system/recover_library.sh /path/to/copy/<library-id> key.txt /path/to/restore
#
# <library-id> is the directory under the copied prefix named after the
# library's UUID. key.txt holds the library key printed by
# `manage.py export_library_key` (one line, AGE-SECRET-KEY-PQ-1...). For a
# library stored without encryption (`--plain`) the key file is not read, but
# the argument must still name an existing file.
#
# The newest manifest in <library-id>/manifest/ that decrypts and lists
# originals is used (older ones are tried if it does not, and the one used is
# printed). Every original it lists is decrypted to <restore>/<its original
# path> and checked against the sha256 in the manifest. Originals the manifest
# does not list (the manifest is up to a day old) are decrypted to
# <restore>/_unmapped/<id><extension if an older manifest knows it>; they
# cannot be checked against a hash, but age authenticates what it decrypts.
# Objects that `storage_fsck --delete-orphans --yes` quarantined (under
# <library-id>/quarantine/<date>/) are decrypted the same way to
# <restore>/_quarantine/<date>/<id><extension>, and counted. After a database
# restore, look there before the quarantine is purged. Unsafe paths go to <restore>/_unsafe-paths/<id>/, and a path that collides
# with another (same name, ignoring case) to <restore>/_collisions/<id>/.
# Existing files that already match are skipped, nothing is ever overwritten
# or deleted. Exits 1 if any file failed, and always prints the unmapped count.
set -euo pipefail

if [ "$#" -ne 3 ]; then
    echo "usage: $0 <copied library dir> <identity file> <restore dir>" >&2
    exit 2
fi
LIBDIR=${1%/}
IDENTITY=$2
OUT=$3

[ -d "$LIBDIR" ] || { echo "no such directory: $LIBDIR" >&2; exit 2; }
[ -f "$IDENTITY" ] || { echo "no such identity file: $IDENTITY" >&2; exit 2; }
command -v age >/dev/null || { echo "age is not installed" >&2; exit 2; }
BASE=$(dirname "$LIBDIR")
LIBID=$(basename "$LIBDIR")
ID_RE='^[0-9a-fA-F-]{32,36}$'

mkdir -p "$OUT" || exit 2
OUT=$(cd "$OUT" && pwd -P)
WORK=$(mktemp -d "$OUT/.recover-XXXXXX") || exit 2
trap 'rm -rf "$WORK"' EXIT

# --- helpers ------------------------------------------------------------------

sha_of() {  # stdin, so no file name (backslash, newline) can change the command
    local out
    out=$(sha256sum < "$1") || return 1
    printf '%s' "${out%% *}"
}

# One line per original: key, sha256, photofile id, base64(path). Reads the
# whole manifest first so a malformed one fails before anything is restored.
parse_manifest() {  # $1 manifest jsonl, $2 tsv to write
    if command -v jq >/dev/null; then
        jq -r 'select(.role == "original") | [.key, (.sha256 // "-"), .photofile_id, (.path | @base64)] | @tsv' \
            "$1" > "$2" || return 1
    elif command -v python3 >/dev/null; then
        python3 -I -c '
import base64, json, sys
clean = lambda s: str(s).replace("\t", "?").replace("\n", "?").replace("\r", "?")
for line in open(sys.argv[1], encoding="utf-8"):
    e = json.loads(line)
    if e.get("role") == "original":
        print("\t".join([clean(e["key"]), clean(e["sha256"] or "-"), clean(e["photofile_id"]),
                         base64.b64encode(e["path"].encode()).decode()]))
' "$1" > "$2" || return 1
    else
        echo "need jq or python3 to read the manifest" >&2
        return 1
    fi
}

# Decrypt (or copy, for a plain library) one manifest and parse it into $2
load_manifest() {  # $1 manifest file, $2 tsv to write
    rm -f "$WORK/m.jsonl" "$2"
    case "$1" in
        *.age)
            if ! age -d -i "$IDENTITY" -o "$WORK/m.jsonl" "$1" 2>"$WORK/err"; then
                echo "cannot decrypt $1: $(head -c 200 "$WORK/err")" >&2
                return 1
            fi ;;
        *) cp -- "$1" "$WORK/m.jsonl" || return 1 ;;
    esac
    if ! parse_manifest "$WORK/m.jsonl" "$2"; then
        echo "cannot read $1 (malformed)" >&2
        rm -f "$2"
        return 1
    fi
}

fetch_object() {  # $1 key (under BASE), $2 destination file
    case "$1" in
        *.age) age -d -i "$IDENTITY" -o "$2" "$BASE/$1" 2>"$WORK/err" ;;
        *) cp -- "$BASE/$1" "$2" 2>"$WORK/err" ;;
    esac
}

safe_name() {
    local n=${1##*/}
    n=${n//$'\n'/_}
    case "$n" in ''|.|..) n=file ;; esac
    printf '%s' "$n"
}

# True when the nearest existing ancestor of $1's directory is inside $OUT
# once symlinks are resolved
contained() {
    local d real
    d=$(dirname -- "$1")
    while [ ! -d "$d" ]; do d=$(dirname -- "$d"); done
    real=$(cd "$d" 2>/dev/null && pwd -P) || return 1
    case "$real/" in "$OUT"/*) return 0 ;; esac
    return 1
}

# --- choose a manifest --------------------------------------------------------

shopt -s nullglob
mapfile -t MANIFESTS < <(printf '%s\n' "$LIBDIR"/manifest/manifest-*.jsonl.age "$LIBDIR"/manifest/manifest-*.jsonl | LC_ALL=C sort -r)
shopt -u nullglob
[ -n "${MANIFESTS[0]:-}" ] || { echo "no manifest in $LIBDIR/manifest/" >&2; exit 2; }

USED=""
for m in "${MANIFESTS[@]}"; do
    if load_manifest "$m" "$WORK/originals.tsv"; then
        if [ -s "$WORK/originals.tsv" ]; then USED=$m; break; fi
        echo "$m lists no originals" >&2
    fi
done
[ -n "$USED" ] || { echo "no manifest could be decrypted and read; nothing restored" >&2; exit 1; }
echo "Using manifest $USED"

# Older manifests tell the extension of originals the chosen one does not list
: > "$WORK/older.tsv"
after=0
for m in "${MANIFESTS[@]}"; do
    if [ "$m" = "$USED" ]; then after=1; continue; fi
    [ "$after" -eq 1 ] || continue
    if load_manifest "$m" "$WORK/one.tsv" 2>/dev/null; then cat "$WORK/one.tsv" >> "$WORK/older.tsv"; fi
done

# --- restore every original the manifest lists --------------------------------

ok=0; skipped=0; failed=0; collisions=0; unmapped_ok=0; unmapped_skipped=0
declare -A seen=()
declare -A mapped=()

fail() {  # $1 label, $2 reason
    printf 'FAILED  %q: %s\n' "$1" "$2" >&2
    failed=$((failed + 1))
}

while IFS=$'\t' read -r key sha id b64; do
    if ! [[ $id =~ $ID_RE ]]; then fail "$id" "not a valid photofile id"; continue; fi
    mapped[${id,,}]=1
    if ! path=$(printf '%s' "$b64" | base64 -d && printf x); then fail "$id" "cannot decode the stored path"; continue; fi
    path=${path%x}   # the sentinel keeps trailing newlines of the name
    case "/$key/" in
        */../*|*/./*|*//*) fail "$path" "unsafe object key"; continue ;;
    esac
    case "$key" in "$LIBID"/originals/*) ;; *) fail "$path" "key outside the library"; continue ;; esac
    unsafe=0
    case "/$path/" in */../*|//*) unsafe=1 ;; esac
    case "$path" in */) unsafe=1 ;; esac
    if [ "$unsafe" -eq 1 ]; then
        dest="$OUT/_unsafe-paths/$id/$(safe_name "$path")"
    else
        dest="$OUT/$path"
    fi
    # Two entries for the same name (ignoring case): the second goes aside
    norm=$(printf '%s' "${dest,,}" | sha256sum)
    if [ -n "${seen[$norm]+x}" ]; then
        dest="$OUT/_collisions/$id/$(safe_name "$path")"
        norm=$(printf '%s' "${dest,,}" | sha256sum)
        collisions=$((collisions + 1))
    fi
    seen[$norm]=1
    if ! contained "$dest"; then fail "$path" "destination resolves outside the restore directory"; continue; fi
    if [ -L "$dest" ]; then fail "$path" "$dest is a symbolic link; left alone"; continue; fi
    if [ -f "$dest" ] && [ "$sha" != "-" ] && [ "$(sha_of "$dest")" = "$sha" ]; then
        skipped=$((skipped + 1)); continue
    fi
    if [ -e "$dest" ]; then
        fail "$path" "$dest exists with different content; left alone"; continue
    fi
    if [ "$sha" = "-" ]; then fail "$path" "the manifest has no sha256 for it, cannot verify"; continue; fi
    tmp="$WORK/file"
    rm -f "$tmp"
    if ! fetch_object "$key" "$tmp"; then
        fail "$path" "$(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if [ "$(sha_of "$tmp")" != "$sha" ]; then
        fail "$path" "decrypted content does not match the manifest sha256"; rm -f "$tmp"; continue
    fi
    if ! mkdir -p -- "$(dirname -- "$dest")" 2>"$WORK/err"; then
        fail "$path" "cannot create the directory: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if ! contained "$dest"; then fail "$path" "destination resolves outside the restore directory"; rm -f "$tmp"; continue; fi
    if ! mv -n -- "$tmp" "$dest" 2>"$WORK/err" || [ -e "$tmp" ]; then
        fail "$path" "cannot move it into place: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    ok=$((ok + 1))
done < "$WORK/originals.tsv"

# --- originals the manifest does not list -------------------------------------

declare -A older_path=()
while IFS=$'\t' read -r _ _ oid ob64; do
    if [[ $oid =~ $ID_RE ]]; then older_path[${oid,,}]=$ob64; fi
done < "$WORK/older.tsv"

for object in "$LIBDIR"/originals/*; do
    [ -f "$object" ] || continue
    name=${object##*/}
    oid=${name%.age}
    if ! [[ $oid =~ $ID_RE ]]; then echo "ignoring $name: not an original object name" >&2; continue; fi
    [ -z "${mapped[${oid,,}]+x}" ] || continue
    ext=""
    if [ -n "${older_path[${oid,,}]+x}" ] && p=$(printf '%s' "${older_path[${oid,,}]}" | base64 -d 2>/dev/null && printf x); then
        p=${p%x}; p=${p##*/}
        if [[ $p == *.* ]]; then
            ext=.${p##*.}
            [[ $ext =~ ^\.[A-Za-z0-9]{1,10}$ ]] || ext=""
        fi
    fi
    dest="$OUT/_unmapped/$oid$ext"
    if [ -e "$dest" ] || [ -L "$dest" ]; then unmapped_skipped=$((unmapped_skipped + 1)); continue; fi
    tmp="$WORK/file"
    rm -f "$tmp"
    if ! fetch_object "$LIBID/originals/$name" "$tmp"; then
        fail "_unmapped/$oid" "$(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if ! mkdir -p -- "$OUT/_unmapped" 2>"$WORK/err"; then
        fail "_unmapped/$oid" "cannot create the directory: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if ! contained "$dest"; then
        fail "_unmapped/$oid" "destination resolves outside the restore directory"; rm -f "$tmp"; continue
    fi
    if ! mv -n -- "$tmp" "$dest" 2>"$WORK/err" || [ -e "$tmp" ]; then
        fail "_unmapped/$oid" "cannot move it into place: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    unmapped_ok=$((unmapped_ok + 1))
done

# --- quarantined originals ------------------------------------------------------

quarantine_ok=0; quarantine_skipped=0
for object in "$LIBDIR"/quarantine/*/originals/*; do
    [ -f "$object" ] || continue
    name=${object##*/}
    day=${object#"$LIBDIR"/quarantine/}; day=${day%%/*}
    oid=${name%.age}
    if ! [[ $day =~ ^[0-9]{8}$ ]]; then echo "ignoring $object: not a quarantine date folder" >&2; continue; fi
    if ! [[ $oid =~ $ID_RE ]]; then echo "ignoring $object: not an original object name" >&2; continue; fi
    ext=""
    if [ -n "${older_path[${oid,,}]+x}" ] && p=$(printf '%s' "${older_path[${oid,,}]}" | base64 -d 2>/dev/null && printf x); then
        p=${p%x}; p=${p##*/}
        if [[ $p == *.* ]]; then
            ext=.${p##*.}
            [[ $ext =~ ^\.[A-Za-z0-9]{1,10}$ ]] || ext=""
        fi
    fi
    dest="$OUT/_quarantine/$day/$oid$ext"
    if [ -e "$dest" ] || [ -L "$dest" ]; then quarantine_skipped=$((quarantine_skipped + 1)); continue; fi
    tmp="$WORK/file"
    rm -f "$tmp"
    if ! fetch_object "$LIBID/quarantine/$day/originals/$name" "$tmp"; then
        fail "_quarantine/$day/$oid" "$(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if ! mkdir -p -- "$OUT/_quarantine/$day" 2>"$WORK/err"; then
        fail "_quarantine/$day/$oid" "cannot create the directory: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    if ! contained "$dest"; then
        fail "_quarantine/$day/$oid" "destination resolves outside the restore directory"; rm -f "$tmp"; continue
    fi
    if ! mv -n -- "$tmp" "$dest" 2>"$WORK/err" || [ -e "$tmp" ]; then
        fail "_quarantine/$day/$oid" "cannot move it into place: $(head -c 200 "$WORK/err")"; rm -f "$tmp"; continue
    fi
    quarantine_ok=$((quarantine_ok + 1))
done

echo "Recovered $ok file(s), skipped $skipped already present, $failed failed"
echo "Unmapped originals (not listed in the manifest) restored to $OUT/_unmapped: $unmapped_ok" \
     "($unmapped_skipped already present)"
echo "Quarantined originals restored to $OUT/_quarantine: $quarantine_ok ($quarantine_skipped already present)"
[ "$collisions" -eq 0 ] || echo "Placed under $OUT/_collisions because another file had the same name: $collisions"
[ "$failed" -eq 0 ]
