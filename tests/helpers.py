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
elif out.suffix == '.mid':
    trk = bytes([0x00, 0x90, 0x3C, 0x50, 0x83, 0x60, 0x80, 0x3C, 0x00, 0x00, 0xFF, 0x2F, 0x00])
    hdr = b'MThd' + (6).to_bytes(4, 'big') + (0).to_bytes(2, 'big') + (1).to_bytes(2, 'big') + (480).to_bytes(2, 'big')
    out.write_bytes(hdr + b'MTrk' + len(trk).to_bytes(4, 'big') + trk)
elif out.suffix == '.wav':
    with wave.open(str(out), 'wb') as f:
        f.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        f.writeframes((b'\\x00\\x00' if mode == 'silent' else b'\\x01\\x00') * 800)
else:
    out.write_bytes(bytes([255, 251, 144, 100]) + bytes(400))
"""


def make_fake_engines(d: Path) -> tuple[Path, Path]:
    """Create cross-platform fake OMR and MuseScore executables (POSIX shebang or Windows .cmd)."""
    is_win = platform.system().lower() == "windows"
    if not is_win:
        omr = d / "fake omr"
        synth = d / "fake synth"
        omr.write_text(f"#!{sys.executable}\n{_OMR_BODY}", encoding="utf-8")
        synth.write_text(f"#!{sys.executable}\n{_SYNTH_BODY}", encoding="utf-8")
        omr.chmod(0o755)
        synth.chmod(0o755)
        return omr, synth

    omr_py = d / "fake_omr_impl.py"
    synth_py = d / "fake_synth_impl.py"
    omr_py.write_text(_OMR_BODY, encoding="utf-8")
    synth_py.write_text(_SYNTH_BODY, encoding="utf-8")

    omr_cmd = d / "fake omr.cmd"
    synth_cmd = d / "fake synth.cmd"
    omr_cmd.write_text(
        f'@echo off\r\nchcp 65001 >nul\r\n"{sys.executable}" -X utf8 "{omr_py}" %*\r\n',
        encoding="utf-8",
    )
    synth_cmd.write_text(
        f'@echo off\r\nchcp 65001 >nul\r\n"{sys.executable}" -X utf8 "{synth_py}" %*\r\n',
        encoding="utf-8",
    )
    return omr_cmd, synth_cmd
