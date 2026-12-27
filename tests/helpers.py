"""Cross-platform simulated external engine binaries for Windows, macOS, and Linux tests."""
from __future__ import annotations

from pathlib import Path
import platform
import sys

_OMR_BODY = """import os, pathlib, shutil, sys, time
assert sys.argv[-2] == '--', sys.argv
out = pathlib.Path(sys.argv[sys.argv.index('-output') + 1])
mode = os.environ.get('MODE', '')
if mode == 'timeout':
    time.sleep(10)
if mode == 'error':
    sys.exit(42)
shutil.copyfile(os.environ['TEST_SCORE'], out / 'score.musicxml')
if mode == 'split':
    shutil.copyfile(os.environ['TEST_SCORE'], out / 'second.musicxml')
"""

_SYNTH_BODY = """import os, pathlib, sys, wave
out = pathlib.Path(sys.argv[sys.argv.index('-o') + 1])
inp = pathlib.Path(sys.argv[-1])
assert inp.exists(), inp
mode = os.environ.get('MODE', '')
if mode == 'bad-audio':
    out.write_bytes(b'not an audio file')
elif out.suffix == '.mid' and mode == 'midi-error':
    sys.exit(42)
elif out.suffix == '.mid' and mode == 'missing-midi':
    pass
elif out.suffix == '.mid' and mode == 'bad-midi':
    out.write_bytes(b'MThd' + bytes(10) + b'MTrk' + bytes(4))
elif out.suffix == '.mid':
    text = inp.read_text('utf-8', errors='ignore')
    n_bars = max(1, text.count('<measure'))
    quarters = 1 if mode == 'short-midi' else n_bars * 4
    ticks = quarters * 480
    vlq = [ticks & 0x7F]
    ticks >>= 7
    while ticks:
        vlq.append((ticks & 0x7F) | 0x80)
        ticks >>= 7
    vlq.reverse()
    trk = bytes([0x00, 0x90, 0x3C, 0x50]) + bytes(vlq) + bytes([0x80, 0x3C, 0x00, 0x00, 0xFF, 0x2F, 0x00])
    hdr = b'MThd' + (6).to_bytes(4, 'big') + (0).to_bytes(2, 'big') + (1).to_bytes(2, 'big') + (480).to_bytes(2, 'big')
    out.write_bytes(hdr + b'MTrk' + len(trk).to_bytes(4, 'big') + trk)
elif out.suffix == '.wav':
    with wave.open(str(out), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes((b'\\x00\\x00' if mode == 'silent' else b'\\x01\\x00') * 800)
else:
    out.write_bytes(bytes([255, 251, 144, 100]) + bytes(400))
"""

_FFMPEG_BODY = """import sys
sys.stderr.write("Duration: 00:00:04.20, start: 0.000000\\nmax_volume: -6.5 dB\\n")
sys.exit(0)
"""


def _write_exec(d: Path, name: str, body: str) -> Path:
    is_win = platform.system().lower() == "windows"
    if not is_win:
        p = d / name
        p.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        p.chmod(0o755)
        return p
    py_file = d / f"{name}.py"
    py_file.write_text(body, encoding="utf-8")
    return py_file


def make_fake_engines(d: Path) -> tuple[Path, Path]:
    """Create cross-platform fake OMR and MuseScore executables."""
    return _write_exec(d, "fake omr", _OMR_BODY), _write_exec(d, "fake synth", _SYNTH_BODY)


def make_fake_ffmpeg(d: Path) -> Path:
    """Create a cross-platform fake FFmpeg executable returning valid volumedetect output."""
    return _write_exec(d, "fake ffmpeg", _FFMPEG_BODY)
