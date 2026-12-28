"""MuseScore 4 CLI adapter with headless support, MIDI validation, and audio checks."""
from __future__ import annotations

import os
from pathlib import Path
import platform
import re
import struct
import time
import wave

from score2audio.adapters.base import run_external_tool
from score2audio.config import locate_tool
from score2audio.errors import ExitCode, Score2AudioError


MAX_MIDI_BYTES = 16_000_000
MAX_WAV_FALLBACK_READ_BYTES = 524_288
MAX_LOG_SCAN_BYTES = 262_144

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MS_ERR_LINE_RE = re.compile(
    r"(?:failed load notation|Element outside measure|\[\d{4}\]|failed convert)",
    re.IGNORECASE,
)
_MS_MEASURE_RE = re.compile(r"\bmeasure\s+(\d+)(?:\s*,\s*staff\s+(\d+))?", re.IGNORECASE)


def parse_musescore_error_text(text: str) -> str | None:
    """Extract a concise failing-measure diagnostic summary from MuseScore log output."""
    if not text:
        return None
    for line in reversed(text.splitlines()):
        if "Spanner::setTick2" in line and "ASSERT FAILED" in line:
            return f"MuseScore 跨音符記號終點早於起點，請核對八度線與漸強弱線。日誌摘錄 {line.strip()[:240]}"
    matched_lines = [
        _HTML_TAG_RE.sub("", line).strip()
        for line in text.splitlines()
        if _MS_ERR_LINE_RE.search(line)
    ]
    if not matched_lines:
        return None
    # Prefer the line containing a measure number / 2009 detail over generic [1320]
    best = next((ln for ln in reversed(matched_lines) if _MS_MEASURE_RE.search(ln)), matched_lines[-1])
    m_loc = _MS_MEASURE_RE.search(best)
    if len(best) > 240:
        best = best[-240:]
    if m_loc:
        m_num = m_loc.group(1)
        s_num = m_loc.group(2)
        loc_hint = f"第 {m_num} 小節" + (f"譜表 {s_num}" if s_num else "")
        return f"MuseScore 指向{loc_hint}：{best}"
    return f"MuseScore 日誌摘錄：{best}"


def _default_musescore_app_log_dir() -> Path | None:
    sys_name = platform.system().lower()
    if sys_name == "windows":
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app) / "MuseScore" / "MuseScore4" / "logs"
    elif sys_name == "darwin":
        return Path.home() / "Library" / "Logs" / "MuseScore"
    else:
        return Path.home() / ".local" / "share" / "MuseScore" / "MuseScore4" / "logs"
    return None


def _read_tail_bounded(path: Path, max_bytes: int = MAX_LOG_SCAN_BYTES) -> str:
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return ""
        size = path.stat().st_size
        with path.open("rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            return f.read(max_bytes).decode("utf-8", errors="replace")
    except OSError:
        return ""


def extract_musescore_failure_hint(
    log_dir: Path,
    label: str,
    input_score: Path,
    *,
    started_at: float | None = None,
    app_log_dir: Path | None = None,
) -> str | None:
    """Inspect process stderr/stdout logs first, then recent MuseScore application logs on Windows/desktop."""
    for suffix in (".stderr.log", ".stdout.log"):
        hint = parse_musescore_error_text(_read_tail_bounded(log_dir / f"{label}{suffix}"))
        if hint:
            return hint

    logs_root = app_log_dir if app_log_dir is not None else _default_musescore_app_log_dir()
    if logs_root is None or not logs_root.is_dir():
        return None
    try:
        candidates = sorted(
            (p for p in logs_root.glob("MuseScore*.log") if p.is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:3]
    except OSError:
        return None
    cutoff = (started_at - 5.0) if started_at is not None else (time.time() - 60.0)
    score_name = input_score.name.lower()
    for log_file in candidates:
        try:
            if log_file.stat().st_mtime < cutoff:
                continue
        except OSError:
            continue
        tail = _read_tail_bounded(log_file)
        if score_name in tail.lower() or _MS_MEASURE_RE.search(tail):
            hint = parse_musescore_error_text(tail)
            if hint:
                return f"{hint} ({log_file.name})"
    return None


def validate_midi_file(path: Path) -> None:
    if not path.is_file():
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MIDI 輸出檔缺失或內容過小。")
    size = path.stat().st_size
    if size < 18 or size > MAX_MIDI_BYTES:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MIDI 輸出檔缺失、過小或超過大小上限。")
    data = path.read_bytes()
    if data[:4] != b"MThd" or b"MTrk" not in data:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MIDI 檔頭或軌道結構無效。")


def validate_audio_file(path: Path, fmt: str) -> None:
    """Validate basic WAV (header + non-silent PCM/float) or MP3 (frame sync / ID3 header)."""
    if not path.is_file() or path.stat().st_size < 128:
        raise Score2AudioError(ExitCode.RENDER_FAILED, f"輸出的 {fmt} 音檔不存在或內容過小。")
    if fmt == "mp3":
        with path.open("rb") as f:
            head = f.read(16)
        has_id3 = head[:3] == b"ID3"
        has_sync = len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0
        if not (has_id3 or has_sync):
            raise Score2AudioError(ExitCode.RENDER_FAILED, "MP3 檔案標頭無效。")
        return

    if fmt == "wav":
        with path.open("rb") as f:
            head = f.read(12)
        if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
            raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 檔案標頭無效。")
        try:
            with wave.open(str(path), "rb") as wf:
                nframes = wf.getnframes()
                sampwidth = wf.getsampwidth()
                if nframes <= 0:
                    raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 沒有任何音訊幀。")
                raw = wf.readframes(min(nframes, 200_000))
                if sampwidth == 2:
                    samples = struct.unpack(f"<{len(raw)//2}h", raw)
                    if not any(abs(s) > 0 for s in samples):
                        raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 音訊為全靜音。")
                elif not any(b != 0 for b in raw):
                    raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 音訊為全靜音。")
        except wave.Error:
            # Handle IEEE float WAV (format tag 3) fallback check with bounded read
            with path.open("rb") as f:
                prefix = f.read(MAX_WAV_FALLBACK_READ_BYTES)
            idx = prefix.find(b"data")
            if idx < 0 or idx + 8 >= len(prefix):
                raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 資料區塊無效。")
            chunk_size = struct.unpack("<I", prefix[idx + 4 : idx + 8])[0]
            payload = prefix[idx + 8 : idx + 8 + min(chunk_size, 400_000)]
            if not any(b != 0 for b in payload):
                raise Score2AudioError(ExitCode.RENDER_FAILED, "WAV 音訊為全靜音。")
        return

    raise Score2AudioError(ExitCode.INPUT_ERROR, f"不支援的音訊格式：{fmt}")


class MuseScoreAdapter:
    def __init__(self, executable: str | Path | None = None) -> None:
        exe, _ = locate_tool("musescore", supplied=executable, required=True)
        assert exe is not None
        self.exe = exe

    def _headless_env(self) -> dict[str, str]:
        if platform.system().lower() == "linux":
            return {"QT_QPA_PLATFORM": "offscreen"}
        return {}

    def export(
        self,
        input_score: Path,
        output_path: Path,
        *,
        log_dir: Path,
        label: str = "musescore",
        dpi: int | None = None,
        timeout: int = 300,
        error_code: int = ExitCode.RENDER_FAILED,
    ) -> Path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        cmd = [str(self.exe)]
        if dpi is not None:
            cmd += ["-r", str(dpi)]
        cmd += ["-o", str(output_path), str(input_score.resolve())]
        started = time.time()
        try:
            run_external_tool(
                cmd,
                cwd=output_path.parent,
                log_dir=log_dir,
                label=label,
                timeout=timeout,
                error_code=error_code,
                extra_env=self._headless_env(),
            )
        except Score2AudioError as exc:
            hint = extract_musescore_failure_hint(log_dir, label, input_score, started_at=started)
            if hint:
                raise Score2AudioError(exc.code, f"{exc.message}（{hint}）") from exc
            raise
        return output_path
