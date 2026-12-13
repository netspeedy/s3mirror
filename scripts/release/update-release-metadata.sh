#!/usr/bin/env bash
set -euo pipefail

release_tag="${1:?stable release tag is required}"

if [[ ! "${release_tag}" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]]; then
  echo "expected a stable release tag like v1.2.3, got: ${release_tag}" >&2
  exit 1
fi

target_version="${BASH_REMATCH[1]}"

python3 - "${target_version}" <<'PY'
import re
import sys
from pathlib import Path

path = Path("s3mirror.py")
text, count = re.subn(
    r'(?m)^__version__ = "[^"]+"$',
    f'__version__ = "{sys.argv[1]}"',
    path.read_text(encoding="utf-8"),
    count=1,
)
if count != 1:
    raise SystemExit("could not update __version__ in s3mirror.py")
path.write_text(text, encoding="utf-8")
PY

bash scripts/release/check-version-consistency.sh "${release_tag}"
