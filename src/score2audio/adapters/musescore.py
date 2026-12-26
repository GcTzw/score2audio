"""MuseScore 4 CLI adapter with headless support, MIDI validation, and audio checks."""
from __future__ import annotations

from pathlib import Path
import platform
import struct
import wave

from score2audio.adapters.base import run_external_tool
from score2audio.config import locate_tool
from score2audio.errors import ExitCode, Score2AudioError


MAX_MIDI_BYTES = 16_000_000
MAX_WAV_FALLBACK_READ_BYTES = 524_288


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
        run_external_tool(
            cmd,
            cwd=output_path.parent,
            log_dir=log_dir,
            label=label,
            timeout=timeout,
            error_code=error_code,
            extra_env=self._headless_env(),
        )
        return output_path
