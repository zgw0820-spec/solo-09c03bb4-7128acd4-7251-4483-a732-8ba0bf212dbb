#!/usr/bin/env bash
# Multi-worker end-to-end trial for the shared package source.
#
# Two independently addressable API processes mount/open the SAME data
# directory.  The script exercises:
#   1. cross-process visibility (upload on A, index + download on B)
#   2. concurrent uploads of different wheel filenames -> both published
#   3. same filename, different content -> only one copy, 409 on the loser
#   4. yank on one process -> visible on the other, download bytes unchanged
#   5. crash between blob landing and metadata registration -> unregistered
#      wheel is invisible/undownloadable, retry through the other process works
#   6. pip Simple-API consumption through either process
#
# Modes:
#   MODE=compose (default if docker is available):
#       docker compose up --build, workers on 127.0.0.1:8080 / :8081
#   MODE=local:
#       two real uvicorn processes on PYPILAB_PORT_A / PYPILAB_PORT_B sharing
#       one local data directory (no Docker required)
#
# Usage:
#   MODE=local PYTHON=/path/to/venv/bin/python bash scripts/e2e-multiprocess.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
MODE="${MODE:-auto}"
PORT_A="${PYPILAB_PORT_A:-8080}"
PORT_B="${PYPILAB_PORT_B:-8081}"
BASE_A="http://127.0.0.1:$PORT_A"
BASE_B="http://127.0.0.1:$PORT_B"
DIST="$ROOT/samples/dist"
V1="$DIST/demo_pkg-1.0.0-py3-none-any.whl"
V2="$DIST/demo_pkg-2.0.0-py3-none-any.whl"
WORK="$(mktemp -d)"
DATA_DIR="${DATA_DIR:-$ROOT/.e2e-mp-data}"
PIDS=()

say()  { printf '\n== %s ==\n' "$*"; }
fail() { echo "FAIL: $*" >&2; exit 1; }
sha()  { sha256sum "$1" | cut -d' ' -f1; }

wait_http() {  # wait_http <base>
  local base="$1"
  for _ in $(seq 1 100); do
    curl -fsS "$base/healthz" >/dev/null 2>&1 && return 0
    sleep 0.2
  done
  fail "worker at $base never became healthy"
}

post_wheel() {  # post_wheel <base> <file> [project] [version]
  local base="$1" wheel="$2" project="${3:-demo-pkg}" version="${4:-}"
  [[ -z "$version" ]] && version="$(basename "$wheel" | cut -d- -f2)"
  curl -fsS -X POST "$base/api/upload" \
    -F "project=$project" \
    -F "version=$version" \
    -F "sha256=$(sha "$wheel")" \
    -F "file=@$wheel;type=application/octet-stream"
  echo
}

cleanup_local() {
  if (( ${#PIDS[@]} > 0 )); then
    for pid in "${PIDS[@]}"; do
      kill "$pid" 2>/dev/null || true
    done
  fi
}

start_local() {  # start_local <port>
  # Redirect server output to a log so the servers never hold the script's
  # stdout pipe open after the script exits.
  PYPILAB_DATA_DIR="$DATA_DIR" "$PY" -m uvicorn app.main:create_app --factory \
    --host 127.0.0.1 --port "$1" --log-level warning \
    >>"$WORK/uvicorn-$1.log" 2>&1 &
  PIDS+=("$!")
}

# ---------------------------------------------------------------- mode setup
if [[ "$MODE" == "auto" ]]; then
  if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    MODE=compose
  else
    MODE=local
  fi
fi
echo "mode: $MODE (workers: $BASE_A , $BASE_B)"

if [[ "$MODE" == "compose" ]]; then
  trap 'docker compose -f "$ROOT/docker-compose.yml" down -v' EXIT
  docker compose -f "$ROOT/docker-compose.yml" down -v >/dev/null 2>&1 || true
  docker compose -f "$ROOT/docker-compose.yml" up --build -d
  wait_http "$BASE_A"; wait_http "$BASE_B"
  # Where the shared volume lives inside the containers.
  VOL_DATA="/data"
elif [[ "$MODE" == "local" ]]; then
  trap cleanup_local EXIT
  rm -rf "$DATA_DIR"
  start_local "$PORT_A"
  start_local "$PORT_B"
  wait_http "$BASE_A"; wait_http "$BASE_B"
  VOL_DATA="$DATA_DIR"
else
  fail "unknown MODE=$MODE (use 'compose' or 'local')"
fi

# --------------------------- 1. concurrent different-filename publications
say "1. concurrent uploads: 1.0.0 via A and 2.0.0 via B (different filenames)"
post_wheel "$BASE_A" "$V1" >"$WORK/up-a.json" &
P1=$!
post_wheel "$BASE_B" "$V2" >"$WORK/up-b.json" &
P2=$!
wait "$P1" "$P2"
grep -q '"created":true' "$WORK/up-a.json" || fail "A did not publish 1.0.0: $(cat "$WORK/up-a.json")"
grep -q '"created":true' "$WORK/up-b.json" || fail "B did not publish 2.0.0: $(cat "$WORK/up-b.json")"
echo "both concurrent commits returned 201"

# --------------------------------------------- 2. cross-process read visibility
say "2. each worker serves the other worker's committed index and downloads"
curl -fsS "$BASE_B/simple/demo-pkg/" | tee "$WORK/index-b.html"
grep -q "demo_pkg-1.0.0-py3-none-any.whl" "$WORK/index-b.html" \
  || fail "B did not see A's upload in the index"
grep -q "demo_pkg-2.0.0-py3-none-any.whl" "$WORK/index-b.html" \
  || fail "B's own 2.0.0 upload missing from its index"
curl -fsS -o "$WORK/dl-b.whl" "$BASE_B/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
cmp "$WORK/dl-b.whl" "$V1" && echo "B downloads A's wheel, byte-identical"
curl -fsS -o "$WORK/dl-a.whl" "$BASE_A/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
cmp "$WORK/dl-a.whl" "$V2" && echo "A downloads B's wheel, byte-identical"
for base in "$BASE_A" "$BASE_B"; do
  count="$(curl -fsS "$base/simple/demo-pkg/" | grep -c '<a href=')"
  [[ "$count" == "2" ]] || fail "expected 2 files on $base, got $count"
done
echo "both wheels published and visible on both workers"

# --------------------------------------------- 3. same name, different content
say "3. same filename with different content -> 409, one immutable copy only"
# Keep the canonical wheel filename so the request passes filename validation
# and reaches the content-conflict check inside the store.
ALTERED="$WORK/demo_pkg-1.0.0-py3-none-any.whl"
"$PY" - "$V1" "$ALTERED" <<'PY'
import sys, zipfile
src, dst = sys.argv[1], sys.argv[2]
with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
    for info in zin.infolist():
        zi = zipfile.ZipInfo(info.filename, date_time=(2025, 6, 1, 0, 0, 0))
        zout.writestr(zi, zin.read(info.filename))
PY
ALTERED_SHA="$(sha "$ALTERED")"
ORIG_SHA="$(sha "$V1")"
[[ "$ALTERED_SHA" != "$ORIG_SHA" ]] || fail "test wheel was not altered"
code="$(curl -s -o "$WORK/conflict.json" -w '%{http_code}' -X POST "$BASE_B/api/upload" \
  -F "project=demo-pkg" -F "version=1.0.0" -F "sha256=$ALTERED_SHA" \
  -F "file=@$ALTERED;type=application/octet-stream")"
[[ "$code" == "409" ]] || fail "expected 409 conflict, got $code: $(cat "$WORK/conflict.json")"
echo "conflict rejected: $(cat "$WORK/conflict.json")"
curl -fsS -o "$WORK/after-conflict.whl" \
  "$BASE_A/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
cmp "$WORK/after-conflict.whl" "$V1" || fail "published bytes changed after conflict"
echo "published link still returns the original bytes (sha256 $ORIG_SHA)"

# --------------------------------------------------- 4. cross-process yanking
say "4. yank 2.0.0 on A; B's index must show the yank, download still works"
curl -fsS -X POST "$BASE_A/api/projects/demo-pkg/2.0.0/yank" \
  -H 'content-type: application/json' -d '{"reason":"cross-process yank"}' >/dev/null
curl -fsS "$BASE_B/simple/demo-pkg/" | tee "$WORK/yanked-b.html" | grep -q \
  'data-yanked="cross-process yank"' || fail "B did not observe A's yank"
curl -fsS -o "$WORK/dl-yanked.whl" \
  "$BASE_B/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl"
cmp "$WORK/dl-yanked.whl" "$V2" && echo "yanked version still downloads with original bytes"

# ----------------------------- 5. crash window: blob landed, not yet registered
say "5. simulate crash between blob landing and metadata registration"
WHEEL_NAME="demo_pkg-1.0.0-py3-none-any.whl"
if [[ "$MODE" == "compose" ]]; then
  CID="$(docker compose -f "$ROOT/docker-compose.yml" ps -q pypilab-a)"
  # Copy a verified wheel straight into the blob tree, bypassing state.json —
  # exactly the on-disk residue of a process dying mid-commit. Use a NEW
  # project/filename so the earlier uploads do not interfere.
  CRASH_PROJECT="crash-demo"
  CRASH_FILE="crash_demo-1.0.0-py3-none-any.whl"
  docker compose -f "$ROOT/docker-compose.yml" exec -T pypilab-a \
    mkdir -p "$VOL_DATA/blobs/$CRASH_PROJECT"
  docker cp "$V1" "$CID:$VOL_DATA/blobs/$CRASH_PROJECT/$CRASH_FILE"
else
  CRASH_PROJECT="crash-demo"
  CRASH_FILE="crash_demo-1.0.0-py3-none-any.whl"
  mkdir -p "$DATA_DIR/blobs/$CRASH_PROJECT"
  cp "$V1" "$DATA_DIR/blobs/$CRASH_PROJECT/$CRASH_FILE"
fi
echo "unregistered blob planted: blobs/$CRASH_PROJECT/$CRASH_FILE"

# It must not be indexed and must not be downloadable through either worker.
for base in "$BASE_A" "$BASE_B"; do
  [[ "$(curl -s -o /dev/null -w '%{http_code}' "$base/simple/$CRASH_PROJECT/")" == "404" ]] \
    || fail "unregistered blob leaked into the index on $base"
  [[ "$(curl -s -o /dev/null -w '%{http_code}' "$base/packages/$CRASH_PROJECT/$CRASH_FILE")" == "404" ]] \
    || fail "unregistered blob is downloadable on $base"
done
echo "unregistered wheel: not indexed, not downloadable on either worker"

# Retry through worker B (the process that did not "crash"). The retry wheel
# needs matching metadata; build a valid wheel named for the crash project.
RETRY_DIR="$WORK/retry-pkg"
mkdir -p "$RETRY_DIR/crash_demo"
printf '__version__ = "1.0.0"\n' > "$RETRY_DIR/crash_demo/__init__.py"
cat > "$RETRY_DIR/pyproject.toml" <<'TOML'
[build-system]
requires = ["setuptools>=61"]
build-backend = "setuptools.build_meta"

[project]
name = "crash-demo"
version = "1.0.0"
TOML
"$PY" -m build --wheel --no-isolation --outdir "$WORK/retry-dist" "$RETRY_DIR" >/dev/null
RETRY_WHEEL="$(ls "$WORK/retry-dist"/crash_demo-1.0.0-*.whl)"
# Rename to the exact filename of the orphaned blob so the retry reclaims it.
mv "$RETRY_WHEEL" "$WORK/$CRASH_FILE"
RETRY_WHEEL="$WORK/$CRASH_FILE"
post_wheel "$BASE_B" "$RETRY_WHEEL" "$CRASH_PROJECT" "1.0.0" | tee "$WORK/retry.json"
grep -q '"created":true' "$WORK/retry.json" || fail "retry was not registered as created"
curl -fsS "$BASE_A/simple/$CRASH_PROJECT/" | grep -q "$CRASH_FILE" \
  || fail "retry registration not visible on worker A"
curl -fsS -o "$WORK/retry-dl.whl" "$BASE_B/packages/$CRASH_PROJECT/$CRASH_FILE"
cmp "$WORK/retry-dl.whl" "$RETRY_WHEEL" && echo "retry published; download returns the wheel bytes"

# ----------------------------------------------------------- 6. pip smoke test
say "6. pip consumption through the Simple API of each worker"
if "$PY" -m pip --version >/dev/null 2>&1; then
  idx=0
  for base in "$BASE_A" "$BASE_B"; do
    idx=$((idx + 1))
    target="$WORK/pip-worker-$idx"
    "$PY" -m pip install -q --disable-pip-version-check --no-cache-dir \
      --index-url "$base/simple/" --target "$target" \
      'demo-pkg==1.0.0' 2>"$WORK/pip-$idx.err" \
      || { cat "$WORK/pip-$idx.err"; fail "pip install via $base failed"; }
    PYTHONPATH="$target" "$PY" -c \
      "import demo_pkg;print('$base installed demo-pkg', demo_pkg.__version__)"
  done
  echo "pip resolved and installed through both workers"
else
  echo "pip unavailable in this interpreter; skipping live pip install (curl checks above cover the Simple API)"
fi

say "all multi-worker checks passed (mode=$MODE)"
