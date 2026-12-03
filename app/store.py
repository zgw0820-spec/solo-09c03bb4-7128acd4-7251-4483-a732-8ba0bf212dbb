"""Persistent package store for the intranet Simple index.

Layout::

    <data-dir>/
        state.json                 # metadata, atomically replaced on every change
        locks/store.lock           # flock(2) anchor shared by every worker process
        blobs/<project>/<file>     # immutable, content-addressed by filename+SHA-256
        tmp/<uuid>.part            # staged uploads, never indexed

Multi-process semantics
-----------------------
Two or more worker processes may open the same data directory concurrently.
All mutations (upload commit, yank) are serialised with an exclusive
``flock(2)`` taken on ``locks/store.lock``; read paths take a shared lock so
they observe one consistent, fully committed state.  The lock is reentrant for
the owning thread (nested calls do not drop it early).

Whenever a process acquires the lock it compares ``state.json`` metadata
(mtime + size) with the version it holds in memory and reloads the state when
another process committed in the meantime.  Combined with the atomic
temp-file + ``os.replace`` write of ``state.json``, every process therefore
serves the latest committed index and download metadata.

A version-level yank is a tombstone: it is persisted even if the version has no
files yet.  Uploads which finish after the tombstone was created are recorded
as yanked too.  Blobs are never deleted, so previously published links keep
working and re-uploads of the same filename must carry identical content.

Crash window: the blob is renamed into ``blobs/`` before the metadata is
committed.  A process dying in that window leaves an *unregistered* blob which
is absent from every index and cannot be downloaded (downloads are resolved
through ``state.json`` only).  A retry of the same upload is accepted and
finishes the registration; the verified staged content reclaims the blob path.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

SCHEMA_VERSION = 1
DEFAULT_YANK_REASON = "yanked"


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class FileEntry:
    filename: str
    sha256: str
    size: int
    uploaded_at: str


@dataclass
class VersionEntry:
    version: str
    yanked: bool = False
    reason: Optional[str] = None
    yanked_at: Optional[str] = None
    files: dict[str, FileEntry] = field(default_factory=dict)


@dataclass
class ProjectEntry:
    normalized: str
    display_name: str
    versions: dict[str, VersionEntry] = field(default_factory=dict)


@dataclass
class CommitResult:
    created: bool
    version_yanked: bool
    version: VersionEntry


class StoreError(Exception):
    status_code = 400


class ConflictError(StoreError):
    status_code = 409


class _FileLock:
    """Two-layer reentrant lock: in-process RLock plus cross-process flock.

    ``flock(2)`` locks are tied to the open file description, so all threads of
    one process sharing a descriptor would otherwise pass the flock check
    simultaneously.  A reentrant :class:`threading.RLock` therefore serialises
    threads inside each process while the flock on the shared anchor file
    serialises the worker processes against each other.  Only the outermost
    ``with`` block of a call chain takes/releases the flock, which keeps
    nested store calls reentrant.  Reads take a shared lock, writes an
    exclusive one; an exclusive request nested inside a shared scope upgrades
    the flock and keeps it until the outer scope exits.
    """

    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o600)
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._shared = False

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass

    @contextmanager
    def _lock(self, shared: bool):
        # RLock: same-thread nesting is reentrant; every other in-process
        # thread waits here until the outermost scope releases everything.
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                fcntl.flock(self._fd, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
                self._shared = shared
            elif not shared and self._shared:
                # Nested exclusive request while holding SH: convert the lock.
                # flock conversion waits for other holders, never for our own.
                fcntl.flock(self._fd, fcntl.LOCK_EX)
                self._shared = False
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
                    self._shared = False
        finally:
            self._thread_lock.release()

    def shared(self):
        return self._lock(shared=True)

    def exclusive(self):
        return self._lock(shared=False)


class PackageStore:
    def __init__(self, data_dir: str | Path):
        self.root = Path(data_dir)
        self.blobs_dir = self.root / "blobs"
        self.tmp_dir = self.root / "tmp"
        self.locks_dir = self.root / "locks"
        self.state_path = self.root / "state.json"
        self._projects: dict[str, ProjectEntry] = {}
        # Signature of the state.json content currently reflected in memory.
        self._state_sig: Optional[tuple[int, int]] = None

        self.root.mkdir(parents=True, exist_ok=True)
        self.blobs_dir.mkdir(parents=True, exist_ok=True)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)
        self._lock = _FileLock(self.locks_dir / "store.lock")
        with self._lock.exclusive():
            self._reload_state_locked(force=True)

    def close(self) -> None:
        """Release the flock anchor descriptor (best effort)."""
        self._lock.close()

    # ------------------------------------------------------------------ state
    def _read_state_sig(self) -> Optional[tuple[int, int]]:
        try:
            st = self.state_path.stat()
        except FileNotFoundError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _reload_state_locked(self, *, force: bool = False) -> None:
        """Refresh in-memory metadata when state.json changed on disk.

        Must be called while holding the flock (shared is enough for reads):
        the atomic os.replace writer either left the previous complete file or
        the new complete file, never a partial one.
        """
        sig = self._read_state_sig()
        if not force and sig == self._state_sig:
            return
        if sig is None:
            self._projects = {}
            self._state_sig = None
            return
        raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        if raw.get("schema") != SCHEMA_VERSION:
            raise RuntimeError(
                f"unsupported state schema {raw.get('schema')!r} in {self.state_path}"
            )
        projects: dict[str, ProjectEntry] = {}
        for norm, p in raw.get("projects", {}).items():
            versions: dict[str, VersionEntry] = {}
            for ver, v in p.get("versions", {}).items():
                files = {
                    fn: FileEntry(
                        filename=f["filename"],
                        sha256=f["sha256"],
                        size=int(f["size"]),
                        uploaded_at=f["uploaded_at"],
                    )
                    for fn, f in v.get("files", {}).items()
                }
                versions[ver] = VersionEntry(
                    version=v["version"],
                    yanked=bool(v.get("yanked", False)),
                    reason=v.get("reason"),
                    yanked_at=v.get("yanked_at"),
                    files=files,
                )
            projects[norm] = ProjectEntry(
                normalized=p["normalized"],
                display_name=p.get("display_name", norm),
                versions=versions,
            )
        self._projects = projects
        self._state_sig = sig

    def _serialize_locked(self) -> dict:
        return {
            "schema": SCHEMA_VERSION,
            "projects": {
                norm: {
                    "normalized": p.normalized,
                    "display_name": p.display_name,
                    "versions": {
                        ver: {
                            "version": v.version,
                            "yanked": v.yanked,
                            "reason": v.reason,
                            "yanked_at": v.yanked_at,
                            "files": {
                                fn: {
                                    "filename": f.filename,
                                    "sha256": f.sha256,
                                    "size": f.size,
                                    "uploaded_at": f.uploaded_at,
                                }
                                for fn, f in v.files.items()
                            }
                        }
                        for ver, v in p.versions.items()
                    },
                }
                for norm, p in self._projects.items()
            },
        }

    def _save_locked(self) -> None:
        payload = json.dumps(self._serialize_locked(), indent=2, sort_keys=True)
        fd, tmp_name = _mkstemp_in(self.root, "state.")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.state_path)
            _fsync_dir(self.root)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
            raise
        # The replacement is now the truth we hold in memory.
        self._state_sig = self._read_state_sig()

    # ----------------------------------------------------------------- helpers
    def new_staging_path(self) -> Path:
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        return self.tmp_dir / f"{uuid.uuid4().hex}.part"

    def find_file(self, normalized: str, filename: str) -> Optional[tuple[FileEntry, Path]]:
        with self._lock.shared():
            self._reload_state_locked()
            project = self._projects.get(normalized)
            if project is None:
                return None
            for version in project.versions.values():
                entry = version.files.get(filename)
                if entry is not None:
                    return entry, self.blob_path(normalized, filename)
            return None

    def blob_path(self, normalized: str, filename: str) -> Path:
        return self.blobs_dir / normalized / filename

    # --------------------------------------------------------------- mutations
    def commit_upload(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        filename: str,
        sha256: str,
        size: int,
        staged_path: Path,
        uploaded_at: str,
    ) -> CommitResult:
        """Publish an already checksum-verified staged file.

        The exclusive flock is held across the state refresh, the version-yank
        check, the blob rename and the metadata save, so a yank racing with
        this upload (from any worker process) is always reflected on the
        resulting file, and two processes can never register conflicting
        content under the same filename.
        """
        with self._lock.exclusive():
            self._reload_state_locked()
            project = self._projects.get(normalized)
            existing: Optional[FileEntry] = None
            existing_version: Optional[VersionEntry] = None
            if project is not None:
                for v in project.versions.values():
                    if filename in v.files:
                        existing = v.files[filename]
                        existing_version = v
                        break

            if existing is not None:
                if existing.sha256 != sha256:
                    raise ConflictError(
                        "filename already published with different content; "
                        "only a byte-identical re-upload is accepted"
                    )
                if existing_version is not None and existing_version.version != version:
                    raise ConflictError("filename is already attributed to another version")
                blob = self.blob_path(normalized, filename)
                if not blob.exists():
                    # Metadata survived but the blob did not: restore it from the
                    # verified re-upload rather than silently leaving a dead link.
                    blob.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(staged_path, blob)
                    _fsync_dir(blob.parent)
                else:
                    staged_path.unlink(missing_ok=True)
                return CommitResult(
                    created=False,
                    version_yanked=bool(existing_version and existing_version.yanked),
                    version=existing_version,  # type: ignore[arg-type]
                )

            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
                self._projects[normalized] = project

            version_entry = project.versions.get(version)
            if version_entry is None:
                version_entry = VersionEntry(version=version)
                project.versions[version] = version_entry

            blob = self.blob_path(normalized, filename)
            blob.parent.mkdir(parents=True, exist_ok=True)
            # Blob lands first: if the process dies before the metadata commit
            # below, the file stays unregistered (invisible, not downloadable)
            # and a later retry reclaims exactly this path.
            os.replace(staged_path, blob)
            _fsync_dir(blob.parent)

            version_entry.files[filename] = FileEntry(
                filename=filename,
                sha256=sha256,
                size=size,
                uploaded_at=uploaded_at,
            )
            try:
                self._save_locked()
            except BaseException:
                # Keep memory consistent with the previously committed disk
                # state; the orphaned blob is harmless and a later identical
                # upload will reclaim the same path.
                version_entry.files.pop(filename, None)
                self._reload_state_locked(force=True)
                raise

            return CommitResult(
                created=True,
                version_yanked=version_entry.yanked,
                version=version_entry,
            )

    def yank(
        self,
        *,
        normalized: str,
        display_name: str,
        version: str,
        reason: Optional[str],
    ) -> VersionEntry:
        with self._lock.exclusive():
            self._reload_state_locked()
            project = self._projects.get(normalized)
            if project is None:
                project = ProjectEntry(normalized=normalized, display_name=display_name)
                self._projects[normalized] = project
            entry = project.versions.get(version)
            if entry is None:
                # Tombstone: no files yet, possibly an upload is still in flight
                # in this or another worker process.
                entry = VersionEntry(version=version)
                project.versions[version] = entry
            if not entry.yanked:
                entry.yanked = True
                entry.yanked_at = utcnow()
                entry.reason = reason or DEFAULT_YANK_REASON
            elif reason:
                entry.reason = reason
            self._save_locked()
            return entry

    # ------------------------------------------------------------------- reads
    def project_snapshot(self, normalized: str) -> Optional[dict]:
        with self._lock.shared():
            self._reload_state_locked()
            project = self._projects.get(normalized)
            if project is None:
                return None
            return {
                "project": project.normalized,
                "display_name": project.display_name,
                "versions": [
                    {
                        "version": v.version,
                        "yanked": v.yanked,
                        "reason": v.reason,
                        "yanked_at": v.yanked_at,
                        "files": [
                            {
                                "filename": f.filename,
                                "sha256": f.sha256,
                                "size": f.size,
                                "uploaded_at": f.uploaded_at,
                            }
                            for f in sorted(v.files.values(), key=lambda f: f.filename)
                        ],
                    }
                    for v in sorted(
                        project.versions.values(), key=lambda v: version_key(v.version)
                    )
                ],
            }

    def public_projects(self) -> list[dict]:
        with self._lock.shared():
            self._reload_state_locked()
            out = []
            for norm, p in sorted(self._projects.items()):
                versions = [v for v in p.versions.values() if v.files]
                if not versions:
                    continue
                out.append(
                    {
                        "project": p.normalized,
                        "display_name": p.display_name,
                        "versions": sorted(
                            [v.version for v in versions], key=version_key
                        ),
                    }
                )
            return out

    def simple_versions(self, normalized: str) -> Optional[list[VersionEntry]]:
        """Snapshot of versions that have files, newest first."""
        with self._lock.shared():
            self._reload_state_locked()
            project = self._projects.get(normalized)
            if project is None:
                return None
            versions = [v for v in project.versions.values() if v.files]
            return sorted(versions, key=lambda v: version_key(v.version), reverse=True)


def version_key(version: str):
    from packaging.version import InvalidVersion, Version

    try:
        return (1, Version(version))
    except InvalidVersion:
        return (0, version)


def _mkstemp_in(directory: Path, prefix: str) -> tuple[int, str]:
    import tempfile

    fd, name = tempfile.mkstemp(dir=str(directory), prefix=prefix, suffix=".tmp")
    return fd, name


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(str(directory), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
