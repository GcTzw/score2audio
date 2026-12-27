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

_SYNTH_BODY = """import os, pathlib, re, sys, wave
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
    m_b = re.search(r'<beats>(\d+)</beats>', text)
    m_bt = re.search(r'<beat-type>(\d+)</beat-type>', text)
    bar_q = (int(m_b.group(1)) * 4.0 / int(m_bt.group(1))) if (m_b and m_bt) else 4.0
    total_q = max(1.0, n_bars * bar_q)
    if mode == 'short-midi':
        total_q = 1.0
    elif mode == 'long-midi':
        total_q = total_q * 1.5 + 4.0
    total_ticks = max(480, int(round(total_q * 480)))
    n_notes = max(1, text.count('<pitch>'))
    if mode == 'drop-notes':
        n_notes = 1
    def _vlq(val):
        buf = [val & 0x7F]
        val >>= 7
        while val:
            buf.append((val & 0x7F) | 0x80)
            val >>= 7
        buf.reverse()
        return bytes(buf)
    trk = bytearray()
    step = max(1, total_ticks // n_notes)
    used = 0
    for idx in range(n_notes):
        dur = (total_ticks - used) if idx == n_notes - 1 else step
        trk.extend(b'\\x00\\x90\\x3C\\x50')
        trk.extend(_vlq(dur))
        trk.extend(b'\\x80\\x3C\\x00')
        used += dur
    trk.extend(b'\\x00\\xFF\\x2F\\x00')
    hdr = b'MThd' + (6).to_bytes(4, 'big') + (0).to_bytes(2, 'big') + (1).to_bytes(2, 'big') + (480).to_bytes(2, 'big')
    out.write_bytes(hdr + b'MTrk' + len(trk).to_bytes(4, 'big') + bytes(trk))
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
