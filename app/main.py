from __future__ import annotations

import hashlib
import html
import os
import re
import zipfile
from datetime import datetime, timezone
from email.parser import BytesParser
from email.policy import default as email_policy
from pathlib import Path
from typing import Any, Optional

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from packaging.utils import InvalidWheelFilename, canonicalize_name, parse_wheel_filename
from starlette.responses import FileResponse

from .store import PackageStore, StoreError, version_key

DEFAULT_DATA_DIR = "/data"
DEFAULT_MAX_UPLOAD_BYTES = 512 * 1024 * 1024
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
PROJECT_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")


def create_app(
    data_dir: Optional[str | Path] = None,
    token: Optional[str] = None,
    max_upload_bytes: Optional[int] = None,
) -> FastAPI:
    """Build the ASGI app. Environment variables are only defaults."""
    data_dir = str(data_dir or os.environ.get("PYPILAB_DATA_DIR", DEFAULT_DATA_DIR))
    token = token if token is not None else os.environ.get("PYPILAB_TOKEN", "")
    if max_upload_bytes is None:
        max_upload_bytes = int(
            os.environ.get("PYPILAB_MAX_UPLOAD_BYTES", str(DEFAULT_MAX_UPLOAD_BYTES))
        )

    app = FastAPI(
        title="Intranet Simple index",
        description="Private wheel index compatible with pip's Simple API (PEP 503 / PEP 592 / PEP 691).",
        version="1.0.0",
    )
    store = PackageStore(data_dir)
    app.state.store = store
    app.state.token = token
    app.state.max_upload_bytes = max_upload_bytes

    # ------------------------------------------------------------------ auth
    def require_write_token(
        x_api_token: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ) -> None:
        if not token:
            return
        supplied = x_api_token
        if supplied is None and authorization and authorization.lower().startswith("bearer "):
            supplied = authorization[7:].strip()
        if supplied != token:
            raise HTTPException(status_code=403, detail="missing or invalid API token")

    # --------------------------------------------------------------- helpers
    def _normalize(name: str) -> str:
        name = name.strip()
        if not PROJECT_NAME.match(name):
            raise HTTPException(status_code=400, detail=f"invalid project name: {name!r}")
        return canonicalize_name(name)

    def _wheel_metadata(path: Path) -> tuple[str, str]:
        """Return (normalized name, version) from the wheel's core METADATA."""
        try:
            with zipfile.ZipFile(path) as zf:
                bad = zf.testzip()
                if bad is not None:
                    raise HTTPException(status_code=400, detail=f"corrupt wheel member: {bad}")
                candidates = [n for n in zf.namelist() if n.endswith(".dist-info/METADATA")]
                if len(candidates) != 1:
                    raise HTTPException(
                        status_code=400,
                        detail="wheel must contain exactly one .dist-info/METADATA",
                    )
                raw = zf.read(candidates[0])
        except zipfile.BadZipFile as exc:
            raise HTTPException(status_code=400, detail=f"not a valid zip/wheel: {exc}")
        msg = BytesParser(policy=email_policy).parsebytes(raw)
        name = msg.get("Name")
        version = msg.get("Version")
        if not name or not version:
            raise HTTPException(status_code=400, detail="wheel METADATA lacks Name/Version")
        return canonicalize_name(name), version

    def _want_json(request: Request) -> bool:
        accept = request.headers.get("accept", "")
        return "application/vnd.pypi.simple.v1+json" in accept or (
            "application/json" in accept and "text/html" not in accept
        )

    def _file_url(request: Request, normalized: str, filename: str, sha256: str) -> str:
        url = str(request.url_for("download", name=normalized, filename=filename))
        return f"{url}#sha256={sha256}"

    def _render_project_html(
        request: Request, normalized: str, display_name: str, versions
    ) -> str:
        title = html.escape(display_name)
        rows = []
        for v in versions:
            for f in sorted(v.files.values(), key=lambda x: x.filename):
                yanked_attr = ""
                if v.yanked:
                    reason = v.reason or ""
                    yanked_attr = f' data-yanked="{html.escape(reason, quote=True)}"'
                url = html.escape(_file_url(request, normalized, f.filename, f.sha256), quote=True)
                rows.append(f'    <a href="{url}"{yanked_attr}>{html.escape(f.filename)}</a><br>')
        body = "\n".join(rows)
        return (
            "<!DOCTYPE html>\n"
            "<html>\n"
            "  <head>\n"
            '    <meta name="pypi:repository-version" content="1.0">\n'
            f"    <title>Links for {title}</title>\n"
            "  </head>\n"
            "  <body>\n"
            f"    <h1>Links for {title}</h1>\n"
            f"{body}\n"
            "  </body>\n"
            "</html>\n"
        )

    def _project_json(request: Request, normalized: str, display_name: str, versions) -> dict[str, Any]:
        files = []
        for v in versions:
            for f in sorted(v.files.values(), key=lambda x: x.filename):
                url = str(request.url_for("download", name=normalized, filename=f.filename))
                item: dict[str, Any] = {
                    "filename": f.filename,
                    "url": url,
                    "hashes": {"sha256": f.sha256},
                    "size": f.size,
                    "upload-time": f.uploaded_at,
                }
                if v.yanked:
                    item["yanked"] = v.reason or True
                files.append(item)
        versions_sorted = sorted(versions, key=lambda v: version_key(v.version), reverse=True)
        return {
            "meta": {"api-version": "1.0"},
            "name": normalized,
            "versions": [v.version for v in versions_sorted],
            "files": files,
        }

    def _simple_index_json() -> dict[str, Any]:
        return {
            "meta": {"api-version": "1.0"},
            "projects": [{"name": p["project"]} for p in store.public_projects()],
        }

    # ------------------------------------------------------------------ routes
    @app.get("/", include_in_schema=False)
    def root() -> RedirectResponse:
        return RedirectResponse(url="/simple/", status_code=307)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/simple/", response_class=HTMLResponse, name="simple_index")
    def simple_index(request: Request) -> Response:
        projects = store.public_projects()
        if _want_json(request):
            return JSONResponse(
                _simple_index_json(), media_type="application/vnd.pypi.simple.v1+json"
            )
        title = "Simple index"
        links = "\n".join(
            f'    <a href="{html.escape(str(request.url_for("simple_project", name=p["project"])))}">'
            f"{html.escape(p['display_name'])}</a><br>"
            for p in projects
        )
        body = (
            "<!DOCTYPE html>\n<html>\n  <head>\n"
            '    <meta name="pypi:repository-version" content="1.0">\n'
            f"    <title>{title}</title>\n"
            "  </head>\n  <body>\n"
            f"    <h1>{title}</h1>\n{links}\n"
            "  </body>\n</html>\n"
        )
        return HTMLResponse(body)

    @app.get("/simple/{name}/", name="simple_project")
    def simple_project(request: Request, name: str) -> Response:
        normalized = _normalize(name)
        versions = store.simple_versions(normalized)
        if not versions:
            raise HTTPException(status_code=404, detail="project not found")
        snapshot = store.project_snapshot(normalized)
        assert snapshot is not None
        display_name = snapshot["display_name"]
        if _want_json(request):
            return JSONResponse(
                _project_json(request, normalized, display_name, versions),
                media_type="application/vnd.pypi.simple.v1+json",
            )
        return HTMLResponse(_render_project_html(request, normalized, display_name, versions))

    @app.get("/packages/{name}/{filename}", name="download")
    def download(name: str, filename: str) -> Response:
        normalized = _normalize(name)
        found = store.find_file(normalized, filename)
        if found is None:
            raise HTTPException(status_code=404, detail="file not found")
        entry, path = found
        if not path.exists():
            raise HTTPException(status_code=404, detail="file missing from storage")
        headers = {
            "ETag": f'"sha256={entry.sha256}"',
            "X-Checksum-Sha256": entry.sha256,
            "Cache-Control": "public, max-age=31536000, immutable",
            "Content-Disposition": f'attachment; filename="{entry.filename}"',
        }
        return FileResponse(path, media_type="application/octet-stream", headers=headers)

    @app.post("/api/upload", name="upload", dependencies=[Depends(require_write_token)])
    def upload(
        project: str = Form(...),
        version: str = Form(...),
        sha256: str = Form(...),
        file: UploadFile = File(...),
    ) -> JSONResponse:
        normalized = _normalize(project)
        version = version.strip()
        if not version:
            raise HTTPException(status_code=400, detail="version is required")
        expected = sha256.strip().lower()
        if not SHA256_HEX.match(expected):
            raise HTTPException(status_code=400, detail="sha256 must be 64 lowercase hex chars")

        filename = os.path.basename(file.filename or "")
        if not filename or not filename.endswith(".whl"):
            raise HTTPException(status_code=400, detail="only .whl uploads are accepted")
        try:
            wheel_name, wheel_version, _build, _tags = parse_wheel_filename(filename)
        except InvalidWheelFilename as exc:
            raise HTTPException(status_code=400, detail=f"invalid wheel filename: {exc}")
        if wheel_name != normalized:
            raise HTTPException(
                status_code=400,
                detail=f"wheel is for project {wheel_name!r}, not {normalized!r}",
            )
        if str(wheel_version) != version:
            raise HTTPException(
                status_code=400,
                detail=f"wheel is version {wheel_version!s}, not {version!r}",
            )

        staged = store.new_staging_path()
        digest = hashlib.sha256()
        size = 0
        try:
            with staged.open("wb") as out:
                while True:
                    chunk = file.file.read(1024 * 1024)
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > max_upload_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"upload exceeds limit of {max_upload_bytes} bytes",
                        )
                    digest.update(chunk)
                    out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            actual = digest.hexdigest()
            if actual != expected:
                raise HTTPException(
                    status_code=400,
                    detail=f"sha256 mismatch: declared {expected}, computed {actual}",
                )
            meta_name, meta_version = _wheel_metadata(staged)
            if meta_name != normalized or meta_version != version:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "wheel METADATA does not match upload: "
                        f"metadata says {meta_name!r} {meta_version!r}"
                    ),
                )

            result = store.commit_upload(
                normalized=normalized,
                display_name=project.strip(),
                version=version,
                filename=filename,
                sha256=actual,
                size=size,
                staged_path=staged,
                uploaded_at=_utcnow(),
            )
        finally:
            staged.unlink(missing_ok=True)

        payload = {
            "project": normalized,
            "version": version,
            "filename": filename,
            "sha256": expected,
            "size": size,
            "created": result.created,
            "version_yanked": result.version_yanked,
            "url": f"/packages/{normalized}/{filename}",
        }
        return JSONResponse(payload, status_code=201 if result.created else 200)

    @app.post(
        "/api/projects/{name}/{version}/yank",
        name="yank",
        dependencies=[Depends(require_write_token)],
    )
    def yank(
        name: str,
        version: str,
        payload: Optional[dict[str, Any]] = None,
    ) -> JSONResponse:
        normalized = _normalize(name)
        version = version.strip()
        reason = None
        if payload:
            reason = payload.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise HTTPException(status_code=400, detail="reason must be a string")
        store.yank(
            normalized=normalized,
            display_name=name.strip(),
            version=version,
            reason=reason,
        )
        snapshot = store.project_snapshot(normalized)
        assert snapshot is not None
        entry = next(v for v in snapshot["versions"] if v["version"] == version)
        return JSONResponse({"project": normalized, **entry})

    @app.get("/api/projects", name="list_projects")
    def list_projects() -> dict[str, Any]:
        return {"projects": store.public_projects()}

    @app.get("/api/projects/{name}", name="get_project")
    def get_project(name: str) -> dict[str, Any]:
        normalized = _normalize(name)
        snapshot = store.project_snapshot(normalized)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="project not found")
        return snapshot

    @app.exception_handler(StoreError)
    def _store_error_handler(request: Request, exc: StoreError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": str(exc)})

    return app


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

