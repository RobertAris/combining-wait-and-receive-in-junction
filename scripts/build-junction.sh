#!/usr/bin/env bash
# Run one logged phase on an allocated Linux x86_64 node. No scheduler/NIC setup.
set -euo pipefail

if [[ $# -ne 3 ]] || [[ "$3" != install && "$3" != build ]]; then
  printf 'Usage: bash scripts/build-junction.sh SOURCE EVIDENCE_DIRECTORY install|build\n' >&2
  exit 2
fi
if [[ $(uname -s) != Linux || $(uname -m) != x86_64 ]]; then
  printf 'This build requires the allocated Linux x86_64 node.\n' >&2
  exit 2
fi

project_dir=$(cd "$(dirname "$0")/.." && pwd)
source_dir=$(cd "$1" && pwd)
evidence_dir=$2
phase=$3
revision=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["junction"]["commit"])' "$project_dir/junction.lock.json")
toolchain=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["build"]["initial_rust_toolchain"])' "$project_dir/junction.lock.json")
if [[ $(git -C "$source_dir" rev-parse HEAD) != "$revision" ]]; then
  printf 'Source HEAD does not match junction.lock.json.\n' >&2
  exit 2
fi
if [[ -n $(git -C "$source_dir" status --porcelain --untracked-files=no --ignore-submodules=all) ]]; then
  printf 'Refusing to call this an upstream baseline with modified top-level source.\n' >&2
  exit 2
fi

mkdir -p "$evidence_dir"
evidence_dir=$(cd "$evidence_dir" && pwd)
if [[ -e "$evidence_dir/$phase.log" || -e "$evidence_dir/$phase-source-lock.json" ]]; then
  printf 'Use a fresh evidence directory; phase output already exists.\n' >&2
  exit 2
fi
cp "$project_dir/junction.lock.json" "$evidence_dir/$phase-source-lock.json"
export PATH="$HOME/.cargo/bin:$PATH"
export RUSTUP_TOOLCHAIN="$toolchain"

if [[ "$phase" == install ]]; then
  if [[ -n $(git -C "$source_dir" status --porcelain --untracked-files=all --ignore-submodules=none) ]]; then
    printf 'Dependency installation resets submodules; use a fresh clean source checkout.\n' >&2
    exit 2
  fi
  # Missing kernel headers can break the upstream ksched module compile.
  if [[ ! -e "/lib/modules/$(uname -r)/build/Makefile" ]]; then
    printf 'Install headers for the running kernel before dependency setup: %s\n' "$(uname -r)" >&2
    exit 2
  fi
  sudo -n true
  command=(bash scripts/install.sh)
else
  # Check the pinned toolchain explicitly before CMake invokes Rust.
  rustup run "$toolchain" rustc --version
  expected_cmake=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["build"]["cmake_executable_sha256"])' "$project_dir/junction.lock.json")
  actual_cmake=$(sha256sum "$source_dir/bin/bin/cmake" | awk '{print $1}')
  if [[ "$actual_cmake" != "$expected_cmake" ]]; then
    printf 'Repository CMake binary does not match the pinned installer checksum.\n' >&2
    exit 2
  fi
  command=(bash scripts/build.sh)
fi

verification_args=()
if [[ "$phase" == build ]]; then verification_args=(--installed); fi
python3 "$project_dir/scripts/verify-junction.py" "$source_dir" "$project_dir/junction.lock.json" "${verification_args[@]}" > "$evidence_dir/$phase-verify-before.txt" 2>&1
python3 "$project_dir/scripts/record-build.py" "$source_dir" "$evidence_dir/$phase-before"
printf '%s\n' "${command[*]}" > "$evidence_dir/$phase-command.txt"
cd "$source_dir"
set +e
"${command[@]}" 2>&1 | tee "$evidence_dir/$phase.log"
phase_status=("${PIPESTATUS[@]}")
set -e
status=${phase_status[0]}
if [[ $status -eq 0 && ${phase_status[1]} -ne 0 ]]; then status=${phase_status[1]}; fi
printf '%s\n' "$status" > "$evidence_dir/$phase-exit-code.txt"
metadata_status=0
python3 "$project_dir/scripts/record-build.py" "$source_dir" "$evidence_dir/$phase-after" || metadata_status=$?
printf '%s\n' "$metadata_status" > "$evidence_dir/$phase-metadata-exit-code.txt"
verification_status=0
python3 "$project_dir/scripts/verify-junction.py" "$source_dir" "$project_dir/junction.lock.json" --installed > "$evidence_dir/$phase-verify-after.txt" 2>&1 || verification_status=$?
printf '%s\n' "$verification_status" > "$evidence_dir/$phase-verification-exit-code.txt"
if [[ $status -eq 0 && $metadata_status -ne 0 ]]; then
  printf 'Build phase completed, but evidence collection failed; inspect the logs.\n' >&2
  exit "$metadata_status"
fi
if [[ $status -eq 0 && $verification_status -ne 0 ]]; then
  printf 'Build phase completed, but source verification failed; inspect the logs.\n' >&2
  exit "$verification_status"
fi
exit "$status"
