"""Pluggable OMR engine adapters: Audiveris (primary) and optional homr/oemer (secondary)."""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from score2audio.adapters.base import run_external_tool
from score2audio.config import locate_tool
from score2audio.errors import ExitCode, Score2AudioError


class OMREngine(Protocol):
    name: str

    def transcribe(
        self,
        pdf_path: Path,
        out_dir: Path,
        *,
        dpi: int = 300,
        timeout: int = 600,
    ) -> Path:
        """Transcribe PDF into a single MusicXML/MXL file inside out_dir."""
        ...


def _find_single_score(out_dir: Path, engine_name: str) -> Path:
    scores = sorted(
        p
        for p in out_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in (".musicxml", ".mxl", ".xml")
    )
    if len(scores) != 1:
        raise Score2AudioError(
            ExitCode.AUDIT_OR_OMR_BLOCKED,
            f"{engine_name} 預期輸出 1 份樂譜，實際找到 {len(scores)} 份。請檢查讀譜日誌。",
        )
    return scores[0]


class AudiverisAdapter:
    name = "audiveris"

    def __init__(self, executable: str | Path | None = None) -> None:
        exe, _ = locate_tool("audiveris", supplied=executable, required=True)
        assert exe is not None
        self.exe = exe

    def transcribe(
        self,
        pdf_path: Path,
        out_dir: Path,
        *,
        dpi: int = 300,
        timeout: int = 600,
    ) -> Path:
        if dpi not in (300, 350, 400):
            raise Score2AudioError(ExitCode.INPUT_ERROR, "--pdf-dpi 只能使用 300、350 或 400。")
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [
            str(self.exe),
            "-batch",
            "-constant",
            f"org.audiveris.omr.image.ImageLoading.pdfResolution={dpi}",
            "-transcribe",
            "-export",
            "-output",
            str(out_dir),
            "--",
            str(pdf_path.resolve()),
        ]
        run_external_tool(
            cmd,
            cwd=out_dir,
            log_dir=out_dir,
            label="audiveris",
            timeout=timeout,
            error_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
        )
        return _find_single_score(out_dir, self.name)


class HomrAdapter:
    """Optional secondary OMR adapter wrapping `homr` (install via `score2audio[alt-omr-homr]`)."""

    name = "homr"

    def __init__(self, executable: str | Path | None = None) -> None:
        exe, _ = locate_tool("homr", supplied=executable, required=True)
        assert exe is not None
        self.exe = exe

    def transcribe(
        self,
        pdf_path: Path,
        out_dir: Path,
        *,
        dpi: int = 300,
        timeout: int = 600,
    ) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        # Render PDF pages to PNG if pdfium is available, or pass PDF directly if homr supports it.
        cmd = [str(self.exe), str(pdf_path.resolve())]
        run_external_tool(
            cmd,
            cwd=out_dir,
            log_dir=out_dir,
            label="homr",
            timeout=timeout,
            error_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
        )
        return _find_single_score(out_dir, self.name)


class OemerAdapter:
    """Optional secondary OMR adapter wrapping `oemer` (install via `score2audio[alt-omr-oemer]`)."""

    name = "oemer"

    def __init__(self, executable: str | Path | None = None) -> None:
        exe, _ = locate_tool("oemer", supplied=executable, required=True)
        assert exe is not None
        self.exe = exe

    def transcribe(
        self,
        pdf_path: Path,
        out_dir: Path,
        *,
        dpi: int = 300,
        timeout: int = 600,
    ) -> Path:
        out_dir.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.exe), "-o", str(out_dir), str(pdf_path.resolve())]
        run_external_tool(
            cmd,
            cwd=out_dir,
            log_dir=out_dir,
            label="oemer",
            timeout=timeout,
            error_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
        )
        return _find_single_score(out_dir, self.name)


def build_omr_adapter(name: str, executable: str | Path | None = None) -> OMREngine:
    key = name.lower().strip()
    if key == "audiveris":
        return AudiverisAdapter(executable)
    if key == "homr":
        return HomrAdapter(executable)
    if key == "oemer":
        return OemerAdapter(executable)
    raise Score2AudioError(ExitCode.INPUT_ERROR, f"不支援的 OMR 引擎：{name}（支援 audiveris / homr / oemer）")
