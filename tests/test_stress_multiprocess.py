"""OS-process stress test for the cross-process flock and state reload.

Spawns real worker processes (via :mod:`multiprocessing`), each opening its
own :class:`~app.store.PackageStore` against the same data directory — the
same situation as two uvicorn containers sharing a volume.  The workers
concurrently publish distinct wheels, retry identical content (idempotent),
attempt conflicting content (must fail), and run reads while writes happen.
Final assertions cover state consistency, blob integrity and convergence of
every process on the same committed view.
"""

from __future__ import annotations

import hashlib
import multiprocessing as mp
import os
from pathlib import Path

from app.store import ConflictError, PackageStore


def _stage(store: PackageStore, data: bytes) -> Path:
    p = store.new_staging_path()
    p.write_bytes(data)
    return p


def writer_worker(data_dir: str, project: str, filenames: list[str], queue) -> None:
    store = PackageStore(data_dir)
    try:
        for i, filename in enumerate(filenames):
            # Deterministic content per filename, shared by every process, so
            # same-name uploads carry identical bytes (idempotent).
            payload = f"wheel-content::{filename}".encode()
            version = "1.0.0"
            staged = _stage(store, payload)
            try:
                result = store.commit_upload(
                    normalized=project,
                    display_name=project,
                    version=version,
                    filename=filename,
                    sha256=hashlib.sha256(payload).hexdigest(),
                    size=len(payload),
                    staged_path=staged,
                    uploaded_at="2026-12-03T00:00:00+00:00",
                )
                queue.put(("ok", filename, result.created))
            except ConflictError:
                queue.put(("conflict", filename, False))
            finally:
                staged.unlink(missing_ok=True)
            # Interleave a read to stress the shared-lock path.
            if i % 3 == 0:
                store.public_projects()
                store.simple_versions(project)
    finally:
        store.close()


def conflicting_worker(data_dir: str, project: str, filename: str, queue) -> None:
    """Tries to publish different bytes under an already-used filename."""
    store = PackageStore(data_dir)
    try:
        payload = b"definitely-different-bytes"
        staged = _stage(store, payload)
        try:
            store.commit_upload(
                normalized=project,
                display_name=project,
                version="1.0.0",
                filename=filename,
                sha256=hashlib.sha256(payload).hexdigest(),
                size=len(payload),
                staged_path=staged,
                uploaded_at="2026-12-03T00:00:00+00:00",
            )
            queue.put(("conflict-won", filename, True))
        except ConflictError:
            queue.put(("conflict-lost", filename, False))
        finally:
            staged.unlink(missing_ok=True)
    finally:
        store.close()


def reader_worker(data_dir: str, project: str, stop_after: int, queue) -> None:
    store = PackageStore(data_dir)
    try:
        seen = 0
        while seen < stop_after:
            snap = store.project_snapshot(project)
            if snap is not None:
                for ver in snap["versions"]:
                    for f in ver["files"]:
                        found = store.find_file(project, f["filename"])
                        if found is None:
                            queue.put(("read-inconsistency", f["filename"], False))
                            return
                        entry, blob = found
                        if not blob.exists():
                            queue.put(("missing-blob", f["filename"], False))
                            return
            seen += 1
        queue.put(("reader-ok", project, True))
    finally:
        store.close()


def test_cross_process_stress(tmp_path):
    ctx = mp.get_context("fork")
    queue = ctx.Queue()
    project = "stress-pkg"
    n_files = 12
    filenames = [
        f"stress_pkg-1.0.0-py3-none-any-{i:02d}.whl" for i in range(n_files)
    ]
    n_writers = 6
    writers = [
        ctx.Process(
            target=writer_worker,
            args=(str(tmp_path), project, filenames, queue),
        )
        for _ in range(n_writers)
    ]
    readers = [
        ctx.Process(target=reader_worker, args=(str(tmp_path), project, 200, queue))
        for _ in range(3)
    ]
    for p in writers + readers:
        p.start()
    for p in writers:
        p.join(timeout=120)
        assert p.exitcode == 0, f"writer exited {p.exitcode}"

    # Now race conflicting-content commits against one registered filename.
    target = filenames[0]
    conf_procs = [
        ctx.Process(
            target=conflicting_worker, args=(str(tmp_path), project, target, queue)
        )
        for _ in range(4)
    ]
    for p in conf_procs:
        p.start()
    for p in conf_procs:
        p.join(timeout=60)
        assert p.exitcode == 0
    for p in readers:
        p.join(timeout=120)
        assert p.exitcode == 0, f"reader exited {p.exitcode}"

    events = []
    while not queue.empty():
        events.append(queue.get())

    # No reader ever observed a registered file whose blob was missing.
    bad = [e for e in events if e[0] in {"read-inconsistency", "missing-blob"}]
    assert not bad, f"torn/inconsistent reads: {bad}"
    assert sum(1 for e in events if e[0] == "reader-ok") == 3

    # Every distinct filename was created exactly once; all other commits
    # (n_writers - 1 per filename) were idempotent re-uploads, never conflicts.
    created = sorted(fn for kind, fn, ok in events if kind == "ok" and ok)
    assert created == sorted(filenames)
    idempotent = [e for e in events if e[0] == "ok" and not e[2]]
    assert len(idempotent) == n_files * (n_writers - 1)
    assert not any(kind == "conflict" for kind, _, _ in events)

    # Every conflicting-content attempt lost; the original bytes remain.
    conflicts = [e for e in events if e[0].startswith("conflict")]
    assert len(conflicts) == 4
    assert all(kind == "conflict-lost" for kind, _, _ in conflicts)

    # A freshly opened process converges on the exact same committed state.
    verifier = PackageStore(tmp_path)
    try:
        snap = verifier.project_snapshot(project)
        assert snap is not None
        files = [f for v in snap["versions"] for f in v["files"]]
        assert sorted(f["filename"] for f in files) == sorted(filenames)
        for f in files:
            expected = f"wheel-content::{f['filename']}".encode()
            assert f["sha256"] == hashlib.sha256(expected).hexdigest()
            entry, blob = verifier.find_file(project, f["filename"])
            assert entry is not None and blob.read_bytes() == expected
    finally:
        verifier.close()

    # Nothing leaked into staging; every blob is a registered one.
    assert list((tmp_path / "tmp").iterdir()) == []
    on_disk = sorted(
        p.name for p in (tmp_path / "blobs" / project).iterdir() if p.is_file()
    )
    assert on_disk == sorted(filenames)
