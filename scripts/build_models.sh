#!/usr/bin/env bash
# Rebuild every model file Photonix downloads at runtime (the files listed in
# https://photonix.org/models.json), from pinned upstream sources, ready to host.
#
#   make build-models                      # or: scripts/build_models.sh [OUT_DIR]
#
# Needs: docker, curl, unzip, xz, sha256sum. Runs offline conversions in the
# tensorflow/tensorflow:2.15.0 image (the app image's TF/numpy are too new for
# tf2onnx). Takes several minutes; the object model conversion is the slow part.
#
# Output (default data/models-build/):
#   <model>/<file>      the files the app uses, uncompressed
#   <model>/<file>.xz   what to upload (models.json entries use "decompress": true)
#   models.json.snippet  entries with sha256s of the .xz files; fill in "locations"
#                        with the upload URLs and merge into the website repo's
#                        static/models.json (photonixapp/photonix-website)
#
# What each model is built from:
#   object   - SSD MobileNet v2 OID v4 frozen graph (our hosted 20190407 copy) ->
#              control-flow-free ONNX backbone + anchors (scripts/convert_models_to_onnx.py)
#   style    - our retrained MobileNet frozen graph (hosted 20180624 copy) -> ONNX
#   location - GeoNames cities1000.txt (hosted 20190109 copy) -> cities.bin
#              (scripts/build_location_cities.py); border shapefiles are unchanged
#   face     - InsightFace buffalo_s v0.7 release: det_500m.onnx + w600k_mbf.onnx,
#              used as published (weights are "non-commercial research" licensed;
#              see MODELS_HOSTING.md)
#   clip     - immich-app/ViT-B-32__openai (MIT) at a pinned revision: textual model,
#              vocab and merges as published; visual model int8-quantised with
#              onnxruntime quantize_dynamic
#   event, color - no model files
#
# ONNX files rebuilt with different tf2onnx/onnx/onnxruntime versions can differ
# byte-for-byte while giving the same results, so models.json always records the
# sha256 of the files actually uploaded. Downloads of upstream sources are checked
# against the sha256s below.

set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
OUT="$(mkdir -p "${1:-$REPO/data/models-build}" && cd "${1:-$REPO/data/models-build}" && pwd)"
DL="$OUT/_sources"
mkdir -p "$DL" "$OUT"/{object,style,location,face,clip}

CLIP_REPO=immich-app/ViT-B-32__openai
CLIP_REV=a857c8de2c07bbcfa6646adfcf31b798845afa1e

fetch() {  # url dest sha256
  if [ -f "$2" ] && echo "$3  $2" | sha256sum -c --status; then return; fi
  echo "Downloading $1"
  curl -fL --retry 3 -o "$2.part" "$1"
  echo "$3  $2.part" | sha256sum -c --quiet
  mv "$2.part" "$2"
}

# --- sources --------------------------------------------------------------
fetch https://epixstudios.co.uk/filer/canonical/1562586896/7/ "$DL/ssd.pb.xz" \
  a61f3dd215fffe4b44a3ca3d9feb58020a2356230dd8b4aaeaf039b2001033ea
fetch https://epixstudios.co.uk/filer/canonical/1562587365/11/ "$DL/style_graph.pb" \
  01065730eda536877d6d8b8e033d4e5702331f052d8a3d2ef6b5a174e6ca3093
fetch https://epixstudios.co.uk/filer/canonical/1562587729/15/ "$DL/cities1000.txt.xz" \
  5adb1005378c1e9034f34583319177f1eeacdcc1555ec33cd8b3aad72ad64e74
fetch https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_s.zip "$DL/buffalo_s.zip" \
  d85a87f503f691807cd8bb97128bdf7a0660326cd9cd02657127fa978bab8b5e
HF="https://huggingface.co/$CLIP_REPO/resolve/$CLIP_REV"
fetch "$HF/textual/model.onnx" "$DL/clip_textual.onnx" b80cf0af751533a6712d92247f0ddc0c95208748bc59a1a27f33e67be6864e3b
fetch "$HF/textual/vocab.json" "$DL/clip_vocab.json" 5047b556ce86ccaf6aa22b3ffccfc52d391ea4accdab9c2f2407da5b742d4363
fetch "$HF/textual/merges.txt" "$DL/clip_merges.txt" 9fd691f7c8039210e0fced15865466c65820d09b63988b0174bfe25de299051a
fetch "$HF/visual/model.onnx" "$DL/clip_visual.onnx" 33a3df41ceef21acdf371af00f6dd0456ec1f9eba24d03a7720f9c3734e40859

# --- inputs where the conversion script expects them ------------------------
xz -dc "$DL/ssd.pb.xz" > "$OUT/object/ssd_mobilenet_v2_oid_v4_2018_12_12_frozen_inference_graph.pb"
cp "$DL/style_graph.pb" "$OUT/style/graph.pb"
xz -dc "$DL/cities1000.txt.xz" > "$DL/cities1000.txt"
unzip -o -q -j "$DL/buffalo_s.zip" det_500m.onnx w600k_mbf.onnx -d "$OUT/face"
cp "$DL/clip_textual.onnx" "$OUT/clip/textual.onnx"
cp "$DL/clip_vocab.json" "$OUT/clip/vocab.json"
cp "$DL/clip_merges.txt" "$OUT/clip/merges.txt"

# --- conversions (throwaway TF 2.15 container) ------------------------------
docker run --rm \
  -v "$OUT":/data/models \
  -v "$DL":/sources:ro \
  -v "$REPO/scripts":/work:ro \
  -v "$REPO/tests":/tests:ro \
  -v "$REPO/photonix/classifiers/location":/r/photonix/classifiers/location:ro \
  tensorflow/tensorflow:2.15.0 bash -euc "
    pip install -q 'tf2onnx==1.16.1' onnxruntime pillow sympy
    mkdir -p /r/scripts && cp /work/build_location_cities.py /r/scripts/
    python /r/scripts/build_location_cities.py /sources/cities1000.txt /data/models/location/cities.bin
    python - <<'PY'
import importlib.util, sys
sys.argv = ['convert']
spec = importlib.util.spec_from_file_location('convert', '/work/convert_models_to_onnx.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print('style', m.do_style(), flush=True)
print('object', m.do_object(), flush=True)        # full graph, used as the backbone's parity reference
print('backbone', m.do_object_backbone(), flush=True)
from onnxruntime.quantization import quantize_dynamic
import shutil
shutil.copy('/sources/clip_visual.onnx', '/tmp/clip_visual.onnx')  # quantize_dynamic writes a temp file beside its input
quantize_dynamic('/tmp/clip_visual.onnx', '/data/models/clip/visual.int8.onnx')
PY
    chown -R $(id -u):$(id -g) /data/models"

# --- compress, hash, models.json entries ------------------------------------
PUBLISH=(
  object/object_backbone.onnx object/object_anchors.npy
  style/style.onnx
  location/cities.bin
  face/det_500m.onnx face/w600k_mbf.onnx
  clip/visual.int8.onnx clip/textual.onnx clip/vocab.json clip/merges.txt
)
for f in "${PUBLISH[@]}"; do xz -T0 -9 -k -f "$OUT/$f"; done

python3 - "$OUT" "${PUBLISH[@]}" <<'PY'
import hashlib, json, sys
from collections import defaultdict
out, files = sys.argv[1], sys.argv[2:]
entries = defaultdict(list)
for rel in files:
    model, name = rel.split('/')
    xz = f'{out}/{rel}.xz'
    sha = hashlib.sha256(open(xz, 'rb').read()).hexdigest()
    entries[model].append({'filename': f'{name}.xz', 'sha256': sha, 'locations': ['UPLOAD_URL'], 'decompress': True})
# location also needs the unchanged border shapefiles from version 20190109
snippet = {m: {'VERSION': {'files': f}} for m, f in entries.items()}
open(f'{out}/models.json.snippet', 'w').write(json.dumps(snippet, indent=2) + '\n')
print(json.dumps(snippet, indent=2))
PY
echo
echo "Done. Upload the .xz files under $OUT, put their URLs in models.json.snippet,"
echo "set VERSION to each model class's 'version', and add location's two"
echo "TM_WORLD_BORDERS-0.3 entries from its previous version."
