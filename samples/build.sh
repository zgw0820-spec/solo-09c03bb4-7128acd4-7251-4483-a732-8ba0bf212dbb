#!/usr/bin/env bash
# Rebuild the two sample wheels (1.0.0 and 2.0.0) into samples/dist/.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
python_bin="${PYTHON:-python3}"

for version in 1.0.0 2.0.0; do
  workdir="$here/.work-$version"
  rm -rf "$workdir"
  cp -R "$here/demo-pkg" "$workdir"
  "$python_bin" - "$workdir" "$version" <<'PY'
import pathlib, sys

workdir, version = pathlib.Path(sys.argv[1]), sys.argv[2]
pyproject = workdir / "pyproject.toml"
pyproject.write_text(
    pyproject.read_text().replace('version = "1.0.0"', f'version = "{version}"')
)
init = workdir / "demo_pkg" / "__init__.py"
init.write_text(init.read_text().replace('__version__ = "1.0.0"', f'__version__ = "{version}"'))
PY
  "$python_bin" -m build --wheel --no-isolation --outdir "$here/dist" "$workdir" >/dev/null
  rm -rf "$workdir"
done

ls -l "$here/dist"
