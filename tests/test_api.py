from __future__ import annotations

import hashlib
import io
import re
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.main import create_app

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "samples" / "dist"
V1 = SAMPLE_DIR / "demo_pkg-1.0.0-py3-none-any.whl"
V2 = SAMPLE_DIR / "demo_pkg-2.0.0-py3-none-any.whl"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload(
    client: TestClient,
    path: Path,
    *,
    project: str = "demo-pkg",
    version: str | None = None,
    declared: str | None = None,
    filename: str | None = None,
):
    data = path.read_bytes()
    if version is None:
        version = re.search(r"-(\d+\.\d+\.\d+)-py3", path.name).group(1)
    return client.post(
        "/api/upload",
        data={
            "project": project,
            "version": version,
            "sha256": declared or sha256(data),
        },
        files={"file": (filename or path.name, data, "application/octet-stream")},
    )


def anchors(html: str) -> list[tuple[str, str | None]]:
    return re.findall(
        r'<a href="([^"]+)"(?: data-yanked="([^"]*)")?>([^<]+)</a>', html
    )


@pytest.fixture()
def client(tmp_path):
    return TestClient(create_app(data_dir=tmp_path, token=None))


@pytest.fixture()
def v1_bytes() -> bytes:
    return V1.read_bytes()


def test_simple_index_links_carry_sha256(client, v1_bytes):
    res = upload(client, V1)
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["sha256"] == sha256(v1_bytes)

    html = client.get("/simple/demo-pkg/").text
    hrefs = re.findall(r'<a href="([^"]+)"', html)
    assert len(hrefs) == 1
    assert f"#sha256={sha256(v1_bytes)}" in hrefs[0]

    json_body = client.get(
        "/simple/demo-pkg/", headers={"Accept": "application/vnd.pypi.simple.v1+json"}
    ).json()
    assert json_body["files"][0]["hashes"]["sha256"] == sha256(v1_bytes)


def test_checksum_mismatch_is_not_indexed(client, v1_bytes):
    res = upload(client, V1, declared="0" * 64)
    assert res.status_code == 400
    assert "sha256 mismatch" in res.text
    assert client.get("/simple/demo-pkg/").status_code == 404
    # No blob leaked into the published tree.
    assert not list((client.app.state.store.blobs_dir).rglob("*.whl"))


def test_wheel_identity_must_match_form(client):
    res = upload(client, V1, project="other-pkg")
    assert res.status_code == 400
    assert client.get("/simple/other-pkg/").status_code == 404

    res = upload(client, V1, version="9.9.9")
    assert res.status_code == 400


def test_reupload_same_content_is_idempotent_different_content_conflicts(client, v1_bytes):
    assert upload(client, V1).status_code == 201
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["created"] is False

    # Same filename, different bytes (re-zipped): must be rejected.
    buf = io.BytesIO()
    with zipfile.ZipFile(V1) as src, zipfile.ZipFile(buf, "w") as dst:
        for name in src.namelist():
            info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
            dst.writestr(info, src.read(name))
    altered = buf.getvalue()
    assert sha256(altered) != sha256(v1_bytes)
    res = upload(client, V1, declared=sha256(altered))
    # Payload still contains the original wheel bytes; simulate by raw call.
    res = client.post(
        "/api/upload",
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(altered)},
        files={"file": (V1.name, altered, "application/octet-stream")},
    )
    assert res.status_code == 409


def test_yank_hides_from_selection_but_exact_pin_works(client):
    assert upload(client, V1).status_code == 201
    assert upload(client, V2).status_code == 201

    yank = client.post("/api/projects/demo-pkg/2.0.0/yank", json={"reason": "bad build"})
    assert yank.status_code == 200
    assert yank.json()["yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    lines = anchors(html)
    assert len(lines) == 2
    yanked = [x for x in lines if x[1]]
    assert len(yanked) == 1
    assert yanked[0][1] == "bad build"
    assert "demo_pkg-2.0.0-py3-none-any.whl" in yanked[0][2]

    # The file itself is still downloadable, with the same checksum.
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())


def test_yank_during_upload_marks_late_arrival(client, monkeypatch, v1_bytes):
    """Simulate a yank that lands while the upload body is still streaming."""
    store = client.app.state.store
    real_commit = store.commit_upload
    seen = {}

    def commit_after_yank(**kwargs):
        # Yank happens "mid-flight", before the upload is published.
        store.yank(
            normalized="demo-pkg",
            display_name="demo-pkg",
            version="1.0.0",
            reason="upload interrupted the release",
        )
        result = real_commit(**kwargs)
        seen.update(result.__dict__)
        return result

    monkeypatch.setattr(store, "commit_upload", commit_after_yank)
    res = upload(client, V1)
    assert res.status_code == 201
    assert res.json()["version_yanked"] is True
    assert seen["version_yanked"] is True

    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="upload interrupted the release"' in html
    assert "demo_pkg-1.0.0-py3-none-any.whl" in html

    monkeypatch.setattr(store, "commit_upload", real_commit)
    # A re-upload of the same file after the fact reports the yanked state too.
    again = upload(client, V1)
    assert again.status_code == 200
    assert again.json()["version_yanked"] is True


def test_yank_before_any_upload_tombstones_future_version(client):
    res = client.post("/api/projects/demo-pkg/1.0.0/yank", json={"reason": "do not ship"})
    assert res.status_code == 200
    assert res.json()["files"] == []
    assert res.json()["yanked"] is True
    # Empty tombstone is invisible in the public index.
    assert client.get("/simple/demo-pkg/").status_code == 404
    assert client.get("/simple/").text.count("<a href=") == 0

    late = upload(client, V1)
    assert late.status_code == 201
    assert late.json()["version_yanked"] is True
    html = client.get("/simple/demo-pkg/").text
    assert 'data-yanked="do not ship"' in html


def test_restart_preserves_yank_and_old_links(tmp_path):
    first = TestClient(create_app(data_dir=tmp_path))
    assert upload(first, V1).status_code == 201
    assert upload(first, V2).status_code == 201
    assert first.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200

    second = TestClient(create_app(data_dir=tmp_path))
    html = second.get("/simple/demo-pkg/").text
    assert 'data-yanked' in html
    res = second.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["x-checksum-sha256"] == sha256(V2.read_bytes())

    # Same-content re-upload after restart is still idempotent.
    again = upload(second, V2)
    assert again.status_code == 200
    assert again.json()["created"] is False


def test_token_protects_writes(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path, token="s3cret"))
    res = upload(client, V1)
    assert res.status_code == 403
    res = client.post(
        "/api/upload",
        headers={"X-API-Token": "s3cret"},
        data={"project": "demo-pkg", "version": "1.0.0", "sha256": sha256(V1.read_bytes())},
        files={"file": (V1.name, V1.read_bytes(), "application/octet-stream")},
    )
    assert res.status_code == 201
    # Reads stay open.
    assert client.get("/simple/demo-pkg/").status_code == 200


def test_rejected_upload_leaves_no_staging_files(tmp_path):
    client = TestClient(create_app(data_dir=tmp_path))
    upload(client, V1, declared="0" * 64)
    store = client.app.state.store
    assert list(store.tmp_dir.iterdir()) == []
    assert list(store.blobs_dir.rglob("*")) == []


def test_missing_project_is_404_and_index_is_well_formed(client):
    assert client.get("/simple/nope/").status_code == 404
    index = client.get("/simple/").text
    assert 'meta name="pypi:repository-version"' in index


def test_download_after_yank_still_served(client):
    assert upload(client, V2).status_code == 201
    assert client.post("/api/projects/demo-pkg/2.0.0/yank", json={}).status_code == 200
    res = client.get("/packages/demo-pkg/demo_pkg-2.0.0-py3-none-any.whl")
    assert res.status_code == 200
    assert res.content == V2.read_bytes()
    assert res.headers["etag"] == f'"sha256={sha256(V2.read_bytes())}"'
