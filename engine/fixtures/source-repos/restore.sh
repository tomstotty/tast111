#!/usr/bin/env sh
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

for name in chunk-tail error-wrap; do
  bundle="$ROOT/$name.bundle"
  target="$ROOT/$name"
  if [ -e "$target" ]; then
    if [ ! -d "$target/.git" ]; then
      echo "fixture target exists but is not a Git checkout: $target" >&2
      exit 2
    fi
    git -C "$target" fsck --no-dangling >/dev/null
    continue
  fi
  git clone --quiet "$bundle" "$target"
  git -C "$target" fsck --no-dangling >/dev/null
done

echo "fixture repositories are ready"
