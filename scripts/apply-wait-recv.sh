#!/usr/bin/env bash
# Recreate the native prototype in an explicit source destination.
set -euo pipefail
if [[ $# -ne 1 ]]; then
  printf 'Usage: bash scripts/apply-wait-recv.sh CLEAN_DESTINATION\n' >&2
  exit 2
fi
project_dir=$(cd "$(dirname "$0")/.." && pwd)
destination=$1
patch="$project_dir/patches/junction/wait-recv-v1.patch"
manifest="$project_dir/patches/junction/wait-recv-v1.json"
python3 - "$destination" "$project_dir" "$patch" "$manifest" <<'PY'
import hashlib, json, sys
from pathlib import Path
destination, project, patch, manifest = map(Path, sys.argv[1:])
if destination.resolve() == (project / 'vendor/junction').resolve():
    raise SystemExit('Choose another destination to preserve the upstream baseline.')
inputs = json.loads(manifest.read_text())
base = json.loads((project / 'junction.lock.json').read_text())['junction']['commit']
if inputs['base_revision'] != base:
    raise SystemExit('Prototype base differs from junction.lock.json.')
if hashlib.sha256(patch.read_bytes()).hexdigest() != inputs['patch_sha256']:
    raise SystemExit('Patch checksum differs from its manifest.')
PY
bash "$project_dir/scripts/checkout-junction.sh" "$destination"
git -C "$destination" apply --check "$patch"
git -C "$destination" apply "$patch"
# Include new sources in subsequent diffs/evidence without making a commit.
git -C "$destination" add -N junction/net/wait_recv.cc junction/net/wait_recv.h \
  junction/net/wait_recv_core.h junction/net/wait_recv_core_test.cc \
  junction/net/wait_recv_test.cc
printf 'Applied wait_recv v1 to %s; Linux build/runtime validation is still required.\n' "$destination"
