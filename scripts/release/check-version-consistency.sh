#!/usr/bin/env bash
set -euo pipefail

release_ref="${1:-}"

cli_version="$(sed -n 's/^__version__ = "\([^"]*\)"$/\1/p' s3mirror.py)"
if [[ ! "${cli_version}" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "could not parse a single X.Y.Z __version__ from s3mirror.py" >&2
  exit 1
fi

if [ -z "${release_ref}" ]; then
  release_ref="$(
    git tag --points-at HEAD --list 'v*' \
      | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+(-rc\.[0-9]+)?$' \
      | head -n1 || true
  )"
fi

if [ -n "${release_ref}" ]; then
  if [[ ! "${release_ref}" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)(-rc\.[0-9]+)?$ ]]; then
    echo "unsupported release tag format: ${release_ref}" >&2
    exit 1
  fi

  expected_version="${BASH_REMATCH[1]}"
  if [ "${cli_version}" != "${expected_version}" ]; then
    echo "version mismatch: ${release_ref} expects ${expected_version}, s3mirror.py has ${cli_version}" >&2
    exit 1
  fi
fi

printf 'version consistency OK: %s\n' "${cli_version}"
