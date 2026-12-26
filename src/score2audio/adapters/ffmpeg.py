"""FFmpeg adapter for audio decode verification and volumedetect."""
from __future__ import annotations

from pathlib import Path
import re
import subprocess

from score2audio.adapters.base import build_popen_args
from score2audio.config import locate_tool
from score2audio.errors import ExitCode, Score2AudioError


class FFmpegAdapter:
    def __init__(self, executable: str | Path | None = None) -> None:
        exe, _ = locate_tool("ffmpeg", supplied=executable, required=True)
        assert exe is not None
        self.exe = exe

    def check_audible(self, audio_path: Path, *, timeout: int = 120) -> dict:
        cmd = [
            str(self.exe),
            "-nostdin",
            "-v",
            "info",
            "-i",
            str(audio_path),
            "-af",
            "volumedetect",
            "-f",
            "null",
            "-",
        ]
        proc = subprocess.run(
            build_popen_args(cmd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        level = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", proc.stderr)
        duration = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
        if proc.returncode != 0 or not level or not duration:
            raise Score2AudioError(ExitCode.RENDER_FAILED, "FFmpeg 無法完整解碼音檔或取得音量。")
        h, m, s = duration.groups()
        seconds = int(h) * 3600 + int(m) * 60 + float(s)
        peak_db = float(level.group(1))
        if seconds <= 0.2 or peak_db <= -85.0:
            raise Score2AudioError(ExitCode.RENDER_FAILED, "音檔過短或近乎靜音。")
        return {
            "seconds": round(seconds, 3),
            "peakDb": peak_db,
            "verification": "decodes and has audible peak; not proof of note fidelity",
        }
