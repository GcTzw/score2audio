"""Immutable job workspace management, SHA-256 helpers, and atomic JSON writes."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid

from pydantic import BaseModel

from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import JobManifest

_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"不允許非標準 JSON 常數：{token}")


def validate_safe_token(value: str, *, field_name: str, max_length: int = 128) -> str:
    if not value or len(value) > max_length or not _SAFE_ID_RE.fullmatch(value) or value in (".", ".."):
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的 {field_name}：{value!r}")
    return value


def safe_child_path(root: Path, rel: str | Path) -> Path:
    """Resolve `rel` strictly inside `root`, rejecting absolute paths, drive prefixes, NUL bytes, and traversal."""
    raw = str(rel)
    if not raw or "\x00" in raw:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "路徑為空或包含不合法字元。")
    if _WINDOWS_DRIVE_RE.match(raw) or raw.startswith(("/", "\\")) or Path(raw).is_absolute():
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"工作目錄內不允許絕對路徑：{raw}")
    root_resolved = Path(root).resolve()
    candidate = (root_resolved / raw).resolve()
    if candidate == root_resolved or not candidate.is_relative_to(root_resolved):
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"偵測到路徑穿越，已拒絕存取：{raw}")
    return candidate


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_job_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]


def write_json_atomic(path: Path, data: dict | BaseModel) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        data.model_dump(mode="json")
        if isinstance(data, BaseModel)
        else data
    )
    encoded = (
        json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    ).encode("utf-8")
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_BINARY"):
        flags |= os.O_BINARY
    fd = os.open(str(tmp), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(encoded)
        tmp.replace(path)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return path


def read_json_limited(path: Path, *, max_bytes: int = 5_000_000) -> dict:
    p = Path(path)
    if not p.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到 JSON 檔案：{p}")
    if p.stat().st_size > max_bytes:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"JSON 檔案超過大小上限：{p}")
    try:
        data = json.loads(
            p.read_text(encoding="utf-8-sig"),
            parse_constant=_reject_json_constant,
        )
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無法解析 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"預期 JSON 物件：{p}")
    return data


class JobWorkspace:
    """Manages an immutable, auditable per-score working directory."""

    MANIFEST_NAME = "job-manifest.json"

    def __init__(self, root: Path) -> None:
        self.root = Path(root).resolve()

    @property
    def manifest_path(self) -> Path:
        return self.root / self.MANIFEST_NAME

    @property
    def versions_dir(self) -> Path:
        return self.root / "versions"

    @property
    def audits_dir(self) -> Path:
        return self.root / "audits"

    @property
    def bundles_dir(self) -> Path:
        return self.root / "bundles"

    @property
    def patches_dir(self) -> Path:
        return self.root / "patches"

    @property
    def runs_dir(self) -> Path:
        return self.root / "runs"

    @property
    def inbox_dir(self) -> Path:
        return self.root / "inbox"

    @property
    def review_ack_path(self) -> Path:
        return self.root / "review-ack.json"

    def create(
        self,
        *,
        source_input: Path,
        source_kind: str,
        pdf_path: Path | None = None,
        reference_path: Path | None = None,
        job_id: str | None = None,
    ) -> JobManifest:
        if self.manifest_path.exists():
            raise Score2AudioError(ExitCode.IO_ERROR, f"工作目錄已存在且不允許覆寫：{self.root}")
        effective_job_id = (
            validate_safe_token(job_id, field_name="job_id", max_length=128)
            if job_id is not None
            else new_job_id()
        )
        self.root.mkdir(parents=True, exist_ok=True)
        for sub in (
            self.versions_dir,
            self.audits_dir,
            self.bundles_dir,
            self.patches_dir,
            self.runs_dir,
            self.inbox_dir,
        ):
            sub.mkdir(parents=True, exist_ok=True)

        resolved_input = source_input.resolve()
        manifest = JobManifest(
            job_id=effective_job_id,
            created_at_utc=utc_now_iso(),
            state="INGESTED",
            source_input=str(resolved_input),
            source_kind=source_kind,  # type: ignore[arg-type]
            source_sha256=sha256_file(resolved_input),
            pdf_path=str(pdf_path.resolve()) if pdf_path else None,
            pdf_sha256=sha256_file(pdf_path) if pdf_path else None,
            reference_path=str(reference_path.resolve()) if reference_path else None,
            reference_sha256=sha256_file(reference_path) if reference_path else None,
        )
        self.save_manifest(manifest)
        return manifest

    def load_manifest(self) -> JobManifest:
        if not self.manifest_path.is_file():
            raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到工作描述檔：{self.manifest_path}")
        return JobManifest.model_validate(read_json_limited(self.manifest_path))

    def save_manifest(self, manifest: JobManifest) -> Path:
        return write_json_atomic(self.manifest_path, manifest)

    def resolve_internal(self, rel: str | None) -> Path | None:
        """Resolve a workspace-internal relative path strictly confined within `self.root`."""
        if not rel:
            return None
        return safe_child_path(self.root, rel)

    def resolve_rel(self, rel_or_abs: str | None, *, allow_external: bool = False) -> Path | None:
        """Resolve a manifest path. Confined to `self.root` unless `allow_external=True`."""
        if not rel_or_abs:
            return None
        if "\x00" in rel_or_abs:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "路徑包含不合法字元。")
        p = Path(rel_or_abs)
        if allow_external and (p.is_absolute() or _WINDOWS_DRIVE_RE.match(rel_or_abs)):
            return p.resolve()
        return safe_child_path(self.root, rel_or_abs)

    def save_version(self, manifest: JobManifest, xml_bytes: bytes, *, label: str) -> tuple[Path, str]:
        """Persist an immutable MusicXML version and update active pointers."""
        safe_label = validate_safe_token(label, field_name="version label", max_length=64)
        manifest.version += 1
        filename = f"v{manifest.version:03d}-{safe_label}.musicxml"
        target = safe_child_path(self.versions_dir, filename)
        with target.open("xb") as f:
            f.write(xml_bytes)
        digest = sha256_bytes(xml_bytes)
        rel = str(target.relative_to(self.root))
        manifest.active_musicxml = rel
        manifest.active_sha256 = digest
        manifest.history.append(
            {
                "timestamp": utc_now_iso(),
                "event": f"version:{safe_label}",
                "version": manifest.version,
                "path": rel,
                "sha256": digest,
            }
        )
        self.save_manifest(manifest)
        return target, digest

    def new_run_dir(self, prefix: str = "run") -> Path:
        safe_prefix = validate_safe_token(prefix, field_name="run prefix", max_length=32)
        run_dir = safe_child_path(self.runs_dir, f"{safe_prefix}-{new_job_id()}")
        run_dir.mkdir(parents=True, exist_ok=False)
        return run_dir

    def copy_immutable(self, src: Path, dst: Path) -> Path:
        dst.parent.mkdir(parents=True, exist_ok=True)
        with src.open("rb") as s, dst.open("xb") as d:
            shutil.copyfileobj(s, d)
        return dst
