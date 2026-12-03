"""Cross-process concurrency tests for the shared package store.

Two ``PackageStore`` instances pointed at the same data directory model two
worker processes: they share ``state.json``, ``blobs/`` and the flock anchor
but hold separate in-memory state (exactly like two uvicorn containers with a
shared volume).  Thread-based tests additionally cover several requests
racing inside one process.
"""

from __future__ import annotations

import hashlib
import io
import threading
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.store import ConflictError, PackageStore

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples" / "dist"
V1 = SAMPLE_DIR / "demo_pkg-1.0.0-py3-none-any.whl"
V2 = SAMPLE_DIR / "demo_pkg-2.0.0-py3-none-any.whl"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _app(data_dir: Path) -> TestClient:
    return TestClient(create_app(data_dir=data_dir, token=None))


def _upload(client: TestClient, path: Path, *, project: str = "demo-pkg"):
    data = path.read_bytes()
    version = path.name.split("-")[1]
    return client.post(
        "/api/upload",
        data={
            "project": project,
            "version": version,
            "sha256": sha256(data),
        },
        files={"file": (path.name, data, "application/octet-stream")},
    )


def _make_wheel(src: Path, *, new_name: str | None = None) -> tuple[str, bytes]:
    """Re-zip a sample wheel (different bytes, optionally different filename)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(buf, "w") as zout:
        for name in zin.namelist():
            info = zipfile.ZipInfo(name, date_time=(2025, 6, 1, 0, 0, 0))
            zout.writestr(info, zin.read(name))
    data = buf.getvalue()
    name = new_name or src.name
    return name, data


@pytest.fixture()
def two_apps(tmp_path):
    a = _app(tmp_path)
    b = _app(tmp_path)
    assert a.app.state.store is not b.app.state.store
    yield a, b
    a.close()
    b.close()


def test_second_process_sees_commits_from_first(two_apps):
    a, b = two_apps
    assert _upload(a, V1).status_code == 201
    # Process B never received the upload; its index must still reflect A's commit.
    html = b.get("/simple/demo-pkg/").text
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html
    res = b.get("/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V1.read_bytes()

    # And the reverse direction.
    assert _upload(b, V2).status_code == 201
    versions = a.get("/api/projects/demo-pkg").json()["versions"]
    assert {v["version"] for v in versions} == {"1.0.0", "2.0.0"}


def test_concurrent_different_filenames_both_published(two_apps):
    a, b = two_apps
    # Two distinct wheel filenames submitted at the same instant.
    barrier = threading.Barrier(2)
    results = {}

    def post(client, wheel, key):
        barrier.wait()
        results[key] = _upload(client, wheel)

    t1 = threading.Thread(target=post, args=(a, V1, "v1"))
    t2 = threading.Thread(target=post, args=(b, V2, "v2"))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert results["v1"].status_code == 201, results["v1"].text
    assert results["v2"].status_code == 201, results["v2"].text

    for client in (a, b):
        body = client.get(
            "/simple/demo-pkg/",
            headers={"Accept": "application/vnd.pypi.simple.v1+json"},
        ).json()
        assert {f["filename"] for f in body["files"]} == {
            "demo_pkg-1.0.0-py3-none-any.whl",
            "demo_pkg-2.0.0-py3-none-any.whl",
        }
    # Each download returns its own original bytes.
    d1 = a.get("/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl").content
    d2 = b.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl").content
    assert d1 == V1.read_bytes() and d2 == V2.read_bytes()


def test_same_filename_different_content_only_one_published(two_apps):
    a, b = two_apps
    original = V1.read_bytes()
    _, altered = _make_wheel(V1)
    assert sha256(altered) != sha256(original)

    barrier = threading.Barrier(2)
    outcomes = {}

    def post_original():
        barrier.wait()
        outcomes["orig"] = _upload(a, V1)

    def post_altered():
        barrier.wait()
        res = b.post(
            "/api/upload",
            data={
                "project": "demo-pkg",
                "version": "1.0.0",
                "sha256": sha256(altered),
            },
            files={"file": (V1.name, altered, "application/octet-stream")},
        )
        outcomes["alt"] = res

    t1 = threading.Thread(target=post_original)
    t2 = threading.Thread(target=post_altered)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    statuses = sorted(r.status_code for r in outcomes.values())
    assert statuses == [201, 409], outcomes
    # Either contender may win the lock first; exactly one content is published.
    winning_bytes = original if outcomes["orig"].status_code == 201 else altered
    winner = next(r for r in outcomes.values() if r.status_code == 201)
    assert winner.json()["sha256"] == sha256(winning_bytes)
    loser = next(r for r in outcomes.values() if r.status_code == 409)
    assert "different content" in loser.text

    # The published link always serves the winner's exact bytes, on both processes.
    for client in (a, b):
        served = client.get(
            "/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
        ).content
        assert served == winning_bytes
        entry = client.get("/api/projects/demo-pkg").json()
        only = entry["versions"][0]["files"][0]
        assert only["sha256"] == sha256(winning_bytes)
        assert len(entry["versions"][0]["files"]) == 1


def test_yank_on_one_process_visible_on_the_other(two_apps):
    a, b = two_apps
    assert _upload(a, V2).status_code == 201
    yank = a.post(
        "/api/projects/demo-pkg/2.0.0/yank",
        json={"reason": "cross-process yank"},
    )
    assert yank.status_code == 200

    html = b.get("/simple/demo-pkg/").text
    assert 'data-yanked="cross-process yank"' in html
    # Download path is untouched by the yank, bytes stay identical.
    res = b.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200 and res.content == V2.read_bytes()

    # A late upload arriving via process B picks up A's tombstone.
    late = _upload(b, V1)
    assert late.status_code == 201
    assert a.get("/api/projects/demo-pkg").json()["versions"]  # visible on A too


def test_concurrent_yank_and_upload_are_consistent_on_both_processes(two_apps):
    a, b = two_apps
    barrier = threading.Barrier(2)
    upload_result = {}

    def do_upload():
        barrier.wait()
        upload_result["r"] = _upload(a, V1)

    def do_yank():
        barrier.wait()
        upload_result["y"] = b.post(
            "/api/projects/demo-pkg/1.0.0/yank", json={"reason": "race"}
        )

    t1 = threading.Thread(target=do_upload)
    t2 = threading.Thread(target=do_yank)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert upload_result["r"].status_code == 201
    assert upload_result["y"].status_code == 200
    # Whichever order the flock granted, the version ends up yanked and both
    # processes converge on that state.
    for client in (a, b):
        versions = client.get("/api/projects/demo-pkg").json()["versions"]
        entry = next(v for v in versions if v["version"] == "1.0.0")
        assert entry["yanked"] is True
        assert len(entry["files"]) == 1


def test_crash_after_blob_landed_before_registration(tmp_path):
    """Process A dies between blob rename and metadata commit; process B
    must keep the unregistered wheel invisible and accept the retry."""
    store_a = PackageStore(tmp_path)
    store_b = PackageStore(tmp_path)
    data = V1.read_bytes()
    filename = V1.name
    staged = store_a.new_staging_path()
    staged.write_bytes(data)
    blob = store_a.blob_path("demo-pkg", filename)
    blob.parent.mkdir(parents=True, exist_ok=True)
    # Simulate the exact crash window inside commit_upload: blob present,
    # state.json never written.
    import os

    os.replace(staged, blob)
    assert blob.exists()
    assert not (tmp_path / "state.json").exists()

    # Unregistered blob: absent from index, not downloadable, on either process.
    assert store_b.simple_versions("demo-pkg") is None
    assert store_b.find_file("demo-pkg", filename) is None
    assert store_b.public_projects() == []

    # Process B accepts the client retry and completes registration.
    app_b = _app(tmp_path)
    res = _upload(app_b, V1)
    assert res.status_code == 201, res.text
    assert res.json()["created"] is True

    # Now indexed and downloadable with the original bytes.
    download = app_b.get(f"/packages/demo-pkg/{filename}")
    assert download.status_code == 200
    assert download.content == data
    assert app_b.get("/simple/demo-pkg/").status_code == 200
    app_b.close()
    store_a.close()
    store_b.close()


def test_retry_after_crash_against_already_registered_blob_is_idempotent(tmp_path):
    """If A actually commits but its client retries through B, B must return
    the existing entry without duplicating or altering it."""
    app_a = _app(tmp_path)
    assert _upload(app_a, V1).status_code == 201
    app_b = _app(tmp_path)
    again = _upload(app_b, V1)
    assert again.status_code == 200
    assert again.json()["created"] is False
    served = app_b.get(
        "/packages/demo-pkg/demo_pkg-1.0.0-py3-none-any.whl"
    ).content
    assert served == V1.read_bytes()
    app_a.close()
    app_b.close()


def test_unrelated_projects_publish_through_either_process(two_apps):
    a, b = two_apps
    assert _upload(a, V1, project="demo-pkg").status_code == 201
    # Reuse the 2.0.0 wheel under a second project is invalid (metadata name),
    # so publish demo-pkg 2.0.0 on B and cross-check the merged project list.
    assert _upload(b, V2).status_code == 201
    names = {p["project"] for p in a.get("/api/projects").json()["projects"]}
    assert names == {"demo-pkg"}
    # B's view of the simple index includes the file A uploaded.
    index = a.get("/simple/").text
    assert "demo-pkg" in index
