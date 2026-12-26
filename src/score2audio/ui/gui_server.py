"""Local-first, zero-external-dependency studio web GUI for Score2Audio v2.

Security model:
- Binds strictly to 127.0.0.1 (never exposed to LAN).
- Enforces Host header check (DNS-rebinding defense).
- Enforces per-session CSRF token (X-Score2Audio-Token) + Origin check on all POST requests.
- Enforces strict Content-Security-Policy (no unsafe-inline), X-Frame-Options: DENY, nosniff.
- Confines all workspaces, uploads, and file downloads via safe_child_path / resolve_internal.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
from pathlib import Path
import re
import secrets
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse
import uuid
import webbrowser

from score2audio import __version__
from score2audio.config import run_doctor
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import AuditReport, IssueBundleV1, SemanticsSummary, VerificationReport
from score2audio.pipeline import (
    apply_patch_to_job,
    audit_job,
    ingest_job,
    pack_job,
    panel_job,
    render_and_verify_job,
    semantics_job,
)
from score2audio.selftest import run_selftest
from score2audio.workspace import (
    JobWorkspace,
    _reject_json_constant,
    new_job_id,
    read_json_limited,
    safe_child_path,
    utc_now_iso,
    validate_safe_token,
    write_json_atomic,
)
from score2audio.xml_score import MAX_PDF_BYTES, MAX_XML_BYTES

ASSETS_DIR = Path(__file__).resolve().parent / "gui_assets"
MAX_PATCH_UPLOAD_BYTES = 2 * 1024 * 1024
MAX_JSON_BODY_BYTES = 2_500_000

ALLOWED_UPLOAD_EXTS: dict[str, int] = {
    ".pdf": MAX_PDF_BYTES,
    ".musicxml": MAX_XML_BYTES,
    ".xml": MAX_XML_BYTES,
    ".mxl": MAX_XML_BYTES,
    ".json": MAX_PATCH_UPLOAD_BYTES,
}

ALLOWED_DOWNLOAD_EXTS = frozenset(
    {".png", ".mp3", ".wav", ".mid", ".zip", ".html", ".json", ".musicxml"}
)

_SAFE_FILENAME_STRIP_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def _sanitize_upload_filename(raw_name: str) -> tuple[str, str]:
    decoded = unquote(raw_name or "").strip()
    base = Path(decoded).name if decoded else ""
    cleaned = _SAFE_FILENAME_STRIP_RE.sub("_", base).strip(". ")
    if not cleaned:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "上傳檔名無效。")
    p = Path(cleaned)
    ext = p.suffix.lower()
    if ext not in ALLOWED_UPLOAD_EXTS:
        raise Score2AudioError(
            ExitCode.INPUT_ERROR,
            f"不支援的檔案類型：{ext or '(無副檔名)'}（僅支援 .pdf/.musicxml/.xml/.mxl/.json）。",
        )
    stem = p.stem[:80].strip() or "score"
    return stem, ext


@dataclass
class BackgroundTask:
    task_id: str
    kind: str
    status: str = "running"  # running | done | error
    message: str = "處理中..."
    job_id: str | None = None
    created_at_utc: str = field(default_factory=utc_now_iso)
    result: dict[str, Any] | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "kind": self.kind,
            "status": self.status,
            "message": self.message,
            "job_id": self.job_id,
            "created_at_utc": self.created_at_utc,
            "result": self.result,
            "error": self.error,
        }


class GuiAppState:
    """Thread-safe workspace, upload, and background-task state for the local GUI server."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        musescore_exe: str | Path | None = None,
        audiveris_exe: str | Path | None = None,
        ffmpeg_exe: str | Path | None = None,
    ) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self.uploads_dir = self.workspace_root / "_uploads"
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.session_token = secrets.token_urlsafe(32)
        self.musescore_exe = musescore_exe
        self.audiveris_exe = audiveris_exe
        self.ffmpeg_exe = ffmpeg_exe

        self._lock = threading.Lock()
        self._tasks: dict[str, BackgroundTask] = {}
        self._uploads: dict[str, Path] = {}
        self._doctor_cache: tuple[float, dict[str, Any]] | None = None
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="s2a-gui")

    def shutdown(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)

    def get_doctor(self, *, refresh: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            if not refresh and self._doctor_cache and (now - self._doctor_cache[0]) < 30.0:
                return self._doctor_cache[1]
        rep = run_doctor(probe_versions=True).model_dump(mode="json")
        with self._lock:
            self._doctor_cache = (now, rep)
        return rep

    def register_upload(self, raw_filename: str, payload: bytes) -> dict[str, Any]:
        stem, ext = _sanitize_upload_filename(raw_filename)
        max_bytes = ALLOWED_UPLOAD_EXTS[ext]
        if len(payload) == 0 or len(payload) > max_bytes:
            raise Score2AudioError(
                ExitCode.INPUT_ERROR,
                f"檔案為空或超過大小上限（{max_bytes // (1024 * 1024)} MiB）。",
            )
        upload_id = uuid.uuid4().hex[:16]
        stored_name = f"{upload_id}-{stem}{ext}"
        dest = safe_child_path(self.uploads_dir, stored_name)
        dest.write_bytes(payload)
        with self._lock:
            self._uploads[upload_id] = dest
        return {
            "upload_id": upload_id,
            "filename": f"{stem}{ext}",
            "ext": ext,
            "size": len(payload),
        }

    def resolve_upload(self, upload_id: str | None) -> Path | None:
        if not upload_id:
            return None
        safe_id = validate_safe_token(upload_id, field_name="upload_id", max_length=64)
        with self._lock:
            p = self._uploads.get(safe_id)
        if p is None or not p.is_file():
            raise Score2AudioError(ExitCode.INPUT_ERROR, "找不到已上傳的檔案，請重新選擇。")
        return p

    def get_workspace(self, job_id: str) -> JobWorkspace:
        safe_id = validate_safe_token(job_id, field_name="job_id", max_length=128)
        job_dir = safe_child_path(self.workspace_root, safe_id)
        return JobWorkspace(job_dir)

    def list_jobs(self) -> list[dict[str, Any]]:
        jobs: list[dict[str, Any]] = []
        for entry in self.workspace_root.iterdir():
            if not entry.is_dir() or entry.name.startswith("_") or entry.name.startswith("."):
                continue
            manifest_file = entry / JobWorkspace.MANIFEST_NAME
            if not manifest_file.is_file():
                continue
            try:
                ws = JobWorkspace(entry)
                m = ws.load_manifest()
                jobs.append(
                    {
                        "job_id": entry.name,
                        "manifest_job_id": m.job_id,
                        "created_at_utc": m.created_at_utc,
                        "state": m.state,
                        "source_name": Path(m.source_input).name,
                        "source_kind": m.source_kind,
                        "version": m.version,
                        "has_bundle": bool(m.latest_bundle),
                        "has_verification": bool(m.latest_verification),
                    }
                )
            except Exception:
                continue
        jobs.sort(key=lambda item: item["created_at_utc"], reverse=True)
        return jobs

    def get_job_detail(self, job_id: str) -> dict[str, Any]:
        ws = self.get_workspace(job_id)
        manifest = ws.load_manifest()

        audit_data: dict[str, Any] | None = None
        if manifest.latest_audit_report:
            ap = ws.resolve_internal(manifest.latest_audit_report)
            if ap and ap.is_file():
                audit_data = AuditReport.model_validate(read_json_limited(ap)).model_dump(mode="json")

        bundle_data: dict[str, Any] | None = None
        bundle_rel_dir: str | None = None
        zip_rel_path: str | None = None
        if manifest.latest_bundle:
            bp = ws.resolve_internal(manifest.latest_bundle)
            if bp and bp.is_file():
                bundle_obj = IssueBundleV1.model_validate(read_json_limited(bp))
                bundle_data = bundle_obj.model_dump(mode="json")
                bundle_rel_dir = bp.parent.relative_to(ws.root).as_posix()
                zp = bp.parent / "ai-review-pack.zip"
                if zp.is_file():
                    zip_rel_path = zp.relative_to(ws.root).as_posix()

        semantics_data: dict[str, Any] | None = None
        sem_path = ws.audits_dir / f"semantics-v{manifest.version:03d}.json"
        if sem_path.is_file():
            semantics_data = SemanticsSummary.model_validate(read_json_limited(sem_path)).model_dump(
                mode="json"
            )

        verification_data: dict[str, Any] | None = None
        if manifest.latest_verification:
            vp = ws.resolve_internal(manifest.latest_verification)
            if vp and vp.is_file():
                verification_data = VerificationReport.model_validate(read_json_limited(vp)).model_dump(
                    mode="json"
                )

        panel_rel_path: str | None = None
        panel_file = ws.root / "review-panel.html"
        if panel_file.is_file():
            panel_rel_path = "review-panel.html"

        return {
            "job_id": job_id,
            "manifest": manifest.model_dump(mode="json"),
            "audit": audit_data,
            "bundle": bundle_data,
            "bundle_dir": bundle_rel_dir,
            "zip_path": zip_rel_path,
            "panel_path": panel_rel_path,
            "semantics": semantics_data,
            "verification": verification_data,
        }

    def start_task(
        self,
        kind: str,
        fn,
        *,
        job_id: str | None = None,
        initial_message: str = "處理中...",
    ) -> BackgroundTask:
        task_id = uuid.uuid4().hex[:16]
        task = BackgroundTask(
            task_id=task_id,
            kind=kind,
            message=initial_message,
            job_id=job_id,
        )
        with self._lock:
            self._tasks[task_id] = task

        def _runner() -> None:
            try:
                res = fn(task)
                with self._lock:
                    task.result = res
                    task.status = "done"
                    task.message = "完成"
            except Score2AudioError as exc:
                with self._lock:
                    task.status = "error"
                    task.error = exc.message
                    task.message = f"失敗（代碼 {exc.code}）"
            except Exception as exc:
                with self._lock:
                    task.status = "error"
                    task.error = f"{type(exc).__name__}: {exc}"
                    task.message = "發生未預期錯誤"

        self._executor.submit(_runner)
        return task

    def get_task(self, task_id: str) -> dict[str, Any]:
        safe_id = validate_safe_token(task_id, field_name="task_id", max_length=64)
        with self._lock:
            task = self._tasks.get(safe_id)
        if task is None:
            raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到任務：{safe_id}")
        return task.to_dict()


class Score2AudioGuiServer(ThreadingHTTPServer):
    """Localhost-only HTTP server hosting the Score2Audio v2 Studio GUI."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        state: GuiAppState,
    ) -> None:
        self.state = state
        super().__init__(server_address, _GuiRequestHandler)

    @property
    def base_url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"


class _GuiRequestHandler(BaseHTTPRequestHandler):
    server: Score2AudioGuiServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy access logs in user terminal.
        return

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        return {f"127.0.0.1:{port}", f"localhost:{port}"}

    def _check_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _check_post_security(self) -> bool:
        if not self._check_host():
            return False
        token = (self.headers.get("X-Score2Audio-Token") or "").strip()
        if not hmac.compare_digest(token, self.server.state.session_token):
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            port = self.server.server_address[1]
            if origin not in {f"http://127.0.0.1:{port}", f"http://localhost:{port}"}:
                return False
        return True

    def _send_security_headers(self, *, csp: str | None = None) -> None:
        self.send_header(
            "Content-Security-Policy",
            csp
            or (
                "default-src 'self'; img-src 'self' data:; media-src 'self' blob:; "
                "style-src 'self'; script-src 'self'; object-src 'none'; "
                "base-uri 'none'; form-action 'self'; frame-ancestors 'none';"
            ),
        )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self._send_security_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(
        self,
        status: int,
        data: bytes,
        content_type: str,
        *,
        extra_headers: dict[str, str] | None = None,
        csp: str | None = None,
    ) -> None:
        self.send_response(status)
        self._send_security_headers(csp=csp)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length") or "0")
        except ValueError as exc:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "無效的 Content-Length。") from exc
        if length < 0 or length > MAX_JSON_BODY_BYTES:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "請求內容過大。")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的 JSON 請求：{exc}") from exc
        if not isinstance(data, dict):
            raise Score2AudioError(ExitCode.INPUT_ERROR, "預期 JSON 物件。")
        return data

    def _serve_job_file(self, job_id: str, rel_path: str, *, download: bool = False) -> None:
        ws = self.server.state.get_workspace(job_id)
        ws.load_manifest()
        target = ws.resolve_internal(rel_path)
        if target is None or not target.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到檔案。"})
            return
        ext = target.suffix.lower()
        if ext not in ALLOWED_DOWNLOAD_EXTS:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": f"不允許存取此副檔名：{ext}"})
            return

        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if ext == ".musicxml":
            content_type = "application/xml; charset=utf-8"
        file_size = target.stat().st_size
        extra: dict[str, str] = {"Accept-Ranges": "bytes"}
        if download:
            safe_ascii = re.sub(r"[^A-Za-z0-9._-]", "_", target.name)
            extra["Content-Disposition"] = f'attachment; filename="{safe_ascii}"'

        csp_override: str | None = None
        if ext == ".html":
            if target.name != "review-panel.html" or target.parent != ws.root:
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "僅允許開啟系統生成的 review-panel.html。"})
                return
            html_bytes = target.read_bytes()
            m_csp = re.search(
                rb'<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"',
                html_bytes[:4096],
            )
            if m_csp:
                csp_override = m_csp.group(1).decode("ascii", errors="ignore") + " frame-ancestors 'none';"
            self._send_bytes(
                HTTPStatus.OK,
                html_bytes,
                "text/html; charset=utf-8",
                extra_headers=extra,
                csp=csp_override,
            )
            return

        range_hdr = self.headers.get("Range")
        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",", 1)[0].strip()
            start_s, _, end_s = spec.partition("-")
            try:
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else file_size - 1
            except ValueError:
                self._send_json(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, {"error": "無效的 Range。"})
                return
            if start < 0 or end >= file_size or start > end:
                self._send_json(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, {"error": "Range 超出範圍。"})
                return
            length = end - start + 1
            with target.open("rb") as f:
                f.seek(start)
                chunk = f.read(length)
            extra["Content-Range"] = f"bytes {start}-{end}/{file_size}"
            self._send_bytes(HTTPStatus.PARTIAL_CONTENT, chunk, content_type, extra_headers=extra)
            return

        data = target.read_bytes()
        self._send_bytes(HTTPStatus.OK, data, content_type, extra_headers=extra)

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "拒絕非本機 Host 存取。"})
            return
        parsed = urlparse(self.path)
        path = parsed.path
        qs = parse_qs(parsed.query)

        try:
            if path == "/":
                html_text = (ASSETS_DIR / "index.html").read_text(encoding="utf-8")
                html_text = html_text.replace("__S2A_TOKEN__", self.server.state.session_token)
                html_text = html_text.replace("__S2A_VERSION__", __version__)
                self._send_bytes(HTTPStatus.OK, html_text.encode("utf-8"), "text/html; charset=utf-8")
                return

            if path == "/assets/styles.css":
                data = (ASSETS_DIR / "styles.css").read_bytes()
                self._send_bytes(HTTPStatus.OK, data, "text/css; charset=utf-8")
                return

            if path == "/assets/app.js":
                data = (ASSETS_DIR / "app.js").read_bytes()
                self._send_bytes(HTTPStatus.OK, data, "application/javascript; charset=utf-8")
                return

            if path == "/api/doctor":
                refresh = qs.get("refresh", ["0"])[0] == "1"
                self._send_json(HTTPStatus.OK, self.server.state.get_doctor(refresh=refresh))
                return

            if path == "/api/jobs":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "workspace_root": str(self.server.state.workspace_root),
                        "jobs": self.server.state.list_jobs(),
                    },
                )
                return

            m_task = re.fullmatch(r"/api/tasks/([A-Za-z0-9._-]+)", path)
            if m_task:
                self._send_json(HTTPStatus.OK, self.server.state.get_task(m_task.group(1)))
                return

            m_file = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/file", path)
            if m_file:
                rel = qs.get("path", [""])[0]
                download = qs.get("download", ["0"])[0] == "1"
                self._serve_job_file(m_file.group(1), rel, download=download)
                return

            m_job = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)", path)
            if m_job:
                self._send_json(HTTPStatus.OK, self.server.state.get_job_detail(m_job.group(1)))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到路徑。"})
        except Score2AudioError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.message, "code": exc.code})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:
        if not self._check_post_security():
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "CSRF 權杖或來源驗證失敗。"})
            return
        parsed = urlparse(self.path)
        path = parsed.path
        state = self.server.state

        try:
            if path == "/api/upload":
                raw_name = self.headers.get("X-Filename") or ""
                _, ext = _sanitize_upload_filename(raw_name)
                max_bytes = ALLOWED_UPLOAD_EXTS[ext]
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError as exc:
                    raise Score2AudioError(ExitCode.INPUT_ERROR, "無效的 Content-Length。") from exc
                if length <= 0 or length > max_bytes:
                    raise Score2AudioError(
                        ExitCode.INPUT_ERROR,
                        f"檔案為空或超過大小上限（{max_bytes // (1024 * 1024)} MiB）。",
                    )
                payload = self.rfile.read(length)
                info = state.register_upload(raw_name, payload)
                self._send_json(HTTPStatus.OK, info)
                return

            if path == "/api/jobs/ingest":
                body = self._read_json_body()
                input_file = state.resolve_upload(body.get("upload_id"))
                if input_file is None:
                    raise Score2AudioError(ExitCode.INPUT_ERROR, "請先上傳 PDF 或 MusicXML 檔案。")
                source_pdf = state.resolve_upload(body.get("source_pdf_upload_id"))
                reference_path = state.resolve_upload(body.get("reference_upload_id"))
                omr_engine = str(body.get("omr_engine") or "audiveris").strip().lower()
                pdf_dpi = int(body.get("pdf_dpi") or 300)
                auto_vector_ref = bool(body.get("auto_vector_ref", True))
                job_id = new_job_id()
                job_dir = safe_child_path(state.workspace_root, job_id)

                def _run_ingest(task: BackgroundTask) -> dict[str, Any]:
                    task.message = "正在匯入樂譜並執行 OMR／解析..."
                    ws, _ = ingest_job(
                        input_file,
                        job_dir,
                        source_pdf=source_pdf,
                        reference_path=reference_path,
                        omr_engine=omr_engine,
                        omr_exe=state.audiveris_exe if omr_engine == "audiveris" else None,
                        pdf_dpi=pdf_dpi,
                        auto_vector_ref=auto_vector_ref,
                    )
                    task.message = "正在執行確定性稽核（音頭、八度、節奏）..."
                    audit_job(ws)
                    return state.get_job_detail(job_id)

                task = state.start_task("ingest", _run_ingest, job_id=job_id, initial_message="排程匯入樂譜...")
                self._send_json(HTTPStatus.ACCEPTED, task.to_dict())
                return

            m_pack = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/pack", path)
            if m_pack:
                job_id = m_pack.group(1)
                ws = state.get_workspace(job_id)
                ws.load_manifest()

                def _run_pack(task: BackgroundTask) -> dict[str, Any]:
                    task.message = "正在產生原譜與 MuseScore 並排裁圖與 AI 檢核包..."
                    pack_job(ws, musescore_exe=state.musescore_exe, create_zip=True)
                    task.message = "正在建立離線 HTML 校譜面板..."
                    panel_job(ws, musescore_exe=state.musescore_exe)
                    return state.get_job_detail(job_id)

                task = state.start_task("pack", _run_pack, job_id=job_id, initial_message="準備產生裁圖與檢核包...")
                self._send_json(HTTPStatus.ACCEPTED, task.to_dict())
                return

            m_patch = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/apply-patch", path)
            if m_patch:
                job_id = m_patch.group(1)
                ws = state.get_workspace(job_id)
                ws.load_manifest()
                body = self._read_json_body()
                min_conf = float(body.get("min_confidence", 0.85))
                if not 0.0 <= min_conf <= 1.0:
                    raise Score2AudioError(ExitCode.INPUT_ERROR, "信心門檻須介於 0.0 與 1.0。")
                require_human = bool(body.get("require_human", False))
                enforce_duration = bool(body.get("enforce_duration", True))

                upload_id = body.get("upload_id")
                patch_text = body.get("patch_text")
                cleanup_tmp: Path | None = None
                if upload_id:
                    patch_file = state.resolve_upload(upload_id)
                    assert patch_file is not None
                elif isinstance(patch_text, str) and patch_text.strip():
                    if len(patch_text.encode("utf-8")) > MAX_PATCH_UPLOAD_BYTES:
                        raise Score2AudioError(ExitCode.INPUT_ERROR, "補丁 JSON 超過 2 MB 上限。")
                    try:
                        parsed_patch = json.loads(patch_text, parse_constant=_reject_json_constant)
                    except (ValueError, json.JSONDecodeError) as exc:
                        raise Score2AudioError(ExitCode.INPUT_ERROR, f"補丁 JSON 格式錯誤：{exc}") from exc
                    if not isinstance(parsed_patch, dict):
                        raise Score2AudioError(ExitCode.INPUT_ERROR, "補丁必須為 JSON 物件。")
                    cleanup_tmp = ws.patches_dir / f"gui-incoming-{uuid.uuid4().hex[:8]}.json"
                    write_json_atomic(cleanup_tmp, parsed_patch)
                    patch_file = cleanup_tmp
                else:
                    raise Score2AudioError(ExitCode.INPUT_ERROR, "請貼上補丁 JSON 或上傳補丁檔案。")

                try:
                    apply_rep, _ = apply_patch_to_job(
                        ws,
                        patch_file,
                        min_confidence=min_conf,
                        require_human=require_human,
                        enforce_duration=enforce_duration,
                    )
                    if apply_rep.status == "applied":
                        audit_job(ws)
                finally:
                    if cleanup_tmp is not None:
                        cleanup_tmp.unlink(missing_ok=True)

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "apply_report": apply_rep.model_dump(mode="json"),
                        "job": state.get_job_detail(job_id),
                    },
                )
                return

            m_sem = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/semantics", path)
            if m_sem:
                job_id = m_sem.group(1)
                ws = state.get_workspace(job_id)
                summary, _ = semantics_job(ws)
                self._send_json(
                    HTTPStatus.OK,
                    {"semantics": summary.model_dump(mode="json"), "job": state.get_job_detail(job_id)},
                )
                return

            m_render = re.fullmatch(r"/api/jobs/([A-Za-z0-9._-]+)/render", path)
            if m_render:
                job_id = m_render.group(1)
                ws = state.get_workspace(job_id)
                ws.load_manifest()
                body = self._read_json_body()
                fmt = str(body.get("format") or "mp3").lower().strip()
                tempo = int(body.get("tempo") or 88)
                strict = bool(body.get("strict", True))

                def _run_render(task: BackgroundTask) -> dict[str, Any]:
                    task.message = f"正在使用 MuseScore 4 渲染 {fmt.upper()} 與驗證音檔..."
                    render_and_verify_job(
                        ws,
                        fmt=fmt,
                        fallback_tempo=tempo,
                        strict=strict,
                        musescore_exe=state.musescore_exe,
                        ffmpeg_exe=state.ffmpeg_exe,
                    )
                    return state.get_job_detail(job_id)

                task = state.start_task("render", _run_render, job_id=job_id, initial_message="準備渲染音檔...")
                self._send_json(HTTPStatus.ACCEPTED, task.to_dict())
                return

            if path == "/api/selftest":
                body = self._read_json_body()
                include_omr = bool(body.get("include_omr", False))

                def _run_st(task: BackgroundTask) -> dict[str, Any]:
                    task.message = "正在執行跨平台實機自測（SelfTest）..."
                    rep = run_selftest(
                        musescore_exe=state.musescore_exe,
                        ffmpeg_exe=state.ffmpeg_exe,
                        audiveris_exe=state.audiveris_exe,
                        include_omr=include_omr,
                    )
                    return rep.model_dump(mode="json")

                task = state.start_task("selftest", _run_st, initial_message="排程實機自測...")
                self._send_json(HTTPStatus.ACCEPTED, task.to_dict())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "找不到 API 端點。"})
        except Score2AudioError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": exc.message, "code": exc.code})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"{type(exc).__name__}: {exc}"})


def create_gui_server(
    *,
    workspace_root: Path,
    port: int = 8765,
    musescore_exe: str | Path | None = None,
    audiveris_exe: str | Path | None = None,
    ffmpeg_exe: str | Path | None = None,
) -> Score2AudioGuiServer:
    """Instantiate a localhost-bound Score2Audio GUI HTTP server."""
    state = GuiAppState(
        workspace_root,
        musescore_exe=musescore_exe,
        audiveris_exe=audiveris_exe,
        ffmpeg_exe=ffmpeg_exe,
    )
    try:
        return Score2AudioGuiServer(("127.0.0.1", port), state)
    except OSError:
        if port != 0:
            # Automatically fall back to an ephemeral localhost port if default port is occupied.
            return Score2AudioGuiServer(("127.0.0.1", 0), state)
        raise


def serve_gui(
    *,
    workspace_root: Path | None = None,
    port: int = 8765,
    open_browser: bool = True,
    musescore_exe: str | Path | None = None,
    audiveris_exe: str | Path | None = None,
    ffmpeg_exe: str | Path | None = None,
) -> int:
    root = workspace_root or (Path.cwd() / "score2audio-gui-jobs")
    srv = create_gui_server(
        workspace_root=root,
        port=port,
        musescore_exe=musescore_exe,
        audiveris_exe=audiveris_exe,
        ffmpeg_exe=ffmpeg_exe,
    )
    url = srv.base_url + "/"
    print(f"Score2Audio v2 本機圖形介面已啟動：{url}")
    print(f"工作目錄：{srv.state.workspace_root}")
    print("僅綁定於 127.0.0.1（完全本機執行），按 Ctrl+C 結束。")
    if open_browser:
        threading.Timer(0.35, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n正在關閉 Score2Audio GUI...")
    finally:
        srv.state.shutdown()
        srv.server_close()
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    return serve_gui()


if __name__ == "__main__":
    sys.exit(main())
