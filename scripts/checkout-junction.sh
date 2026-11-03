#!/usr/bin/env bash
# Recreate the pinned upstream checkout without installing dependencies.
set -euo pipefail

project_dir=$(cd "$(dirname "$0")/.." && pwd)
destination=${1:-"$project_dir/vendor/junction"}
lock_file="$project_dir/junction.lock.json"
revision=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["junction"]["commit"])' "$lock_file")
repository=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["junction"]["repository"])' "$lock_file")

if [[ -e "$destination/.git" ]]; then
  actual_repository=$(git -C "$destination" remote get-url origin)
  if [[ "$actual_repository" != "$repository" ]]; then
    printf 'Refusing to change a checkout with a different origin: %s\n' "$destination" >&2
    exit 1
  fi
  if [[ -n $(git -C "$destination" status --porcelain --untracked-files=all --ignore-submodules=none) ]]; then
    printf 'Refusing to change a checkout containing local/submodule changes: %s\n' "$destination" >&2
    exit 1
  fi
elif [[ -e "$destination" ]] && [[ -n $(ls -A "$destination") ]]; then
  printf 'Destination must be empty or the existing upstream checkout: %s\n' "$destination" >&2
  exit 1
else
  git init "$destination"
  git -C "$destination" remote add origin "$repository"
fi

if ! git -C "$destination" cat-file -e "$revision^{commit}" 2>/dev/null; then
  git -C "$destination" fetch --depth 1 origin "$revision"
fi
git -C "$destination" checkout --detach "$revision"
printf 'Pinned Junction: %s\n' "$(git -C "$destination" rev-parse HEAD)"
printf 'Submodules are initialized by the upstream installer on the Linux build node.\n'
