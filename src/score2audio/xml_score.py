"""Safe MusicXML / MXL loading, exact rational timeline analysis, and serialization."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path, PurePosixPath
import re
from xml.etree import ElementTree as ET
import zipfile

from score2audio.errors import ExitCode, Score2AudioError

MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_PDF_PAGES = 100
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_CONTAINER_BYTES = 64 * 1024
MAX_MXL_ENTRIES = 256
MAX_MXL_COMPRESSION_RATIO = 100

_FORBIDDEN_DTD_CONSTRUCT_RE = re.compile(
    rb"<!\s*(ENTITY|ELEMENT|ATTLIST|NOTATION)\b",
    re.IGNORECASE,
)
_DOCTYPE_INTERNAL_SUBSET_RE = re.compile(
    rb"<!\s*DOCTYPE\b[^>]*\[",
    re.IGNORECASE | re.DOTALL,
)
_SAFE_DOCTYPE_RE = re.compile(
    rb"<!\s*DOCTYPE\b[^>\[]*>",
    re.IGNORECASE | re.DOTALL,
)
_STEP_TO_SEMITONE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}


def validate_pdf_input(path: Path) -> None:
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"輸入 PDF 不存在或內容為空：{p}")
    if p.stat().st_size > MAX_PDF_BYTES:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "PDF 超過 100 MiB 上限。")
    with p.open("rb") as f:
        header = f.read(5)
    if header != b"%PDF-":
        raise Score2AudioError(ExitCode.INPUT_ERROR, "輸入並非標準 PDF。")


def parse_xml_bytes_safe(data: bytes, *, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    """Parse XML bytes safely by rejecting DTD/ENTITY/internal subsets across the entire payload."""
    if len(data) == 0 or len(data) > max_bytes:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "XML 為空或超過大小上限。")
    if b"\x00" in data:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "拒絕含空位元組（NUL）的 XML 檔案。")
    if _FORBIDDEN_DTD_CONSTRUCT_RE.search(data) or _DOCTYPE_INTERNAL_SUBSET_RE.search(data):
        raise Score2AudioError(
            ExitCode.AUDIT_OR_OMR_BLOCKED,
            "拒絕含 XML ENTITY、自訂 DTD 或內部子集宣告的檔案。",
        )
    # Strip standard external-reference-only DOCTYPE declarations (e.g. Recordare MusicXML DTD)
    cleaned = _SAFE_DOCTYPE_RE.sub(b"", data)
    try:
        return ET.fromstring(cleaned)  # nosec B314 - DTD/ENTITY/internal subsets rejected above
    except ET.ParseError as exc:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"無法解析 XML：{exc}") from exc


_parse_xml_bytes_safe = parse_xml_bytes_safe


def parse_xml_file_safe(path: Path, *, max_bytes: int = MAX_XML_BYTES) -> ET.Element:
    """Read and parse an XML file safely with size limit and DTD/ENTITY blocking."""
    p = Path(path)
    if not p.is_file():
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"找不到 XML 檔案：{p}")
    size = p.stat().st_size
    if size == 0 or size > max_bytes:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"XML 檔案為空或超過大小上限：{p}")
    return parse_xml_bytes_safe(p.read_bytes(), max_bytes=max_bytes)


def _validate_zip_entry_path(entry_path: str) -> str:
    if not entry_path or "\x00" in entry_path or "\\" in entry_path or entry_path.startswith("/"):
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"MXL 內含不安全的曲譜路徑：{entry_path!r}")
    parts = PurePosixPath(entry_path).parts
    if not parts or any(part in ("..", "") for part in parts):
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"MXL 內含路徑穿越：{entry_path!r}")
    return entry_path


def _read_zip_member_limited(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
) -> bytes:
    """Stream-read a zip entry up to `max_bytes`, defending against spoofed headers and zip bombs."""
    if info.file_size > max_bytes:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 內部檔案超過解壓大小上限。")
    chunks: list[bytes] = []
    total = 0
    with zf.open(info, "r") as stream:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 實際解壓大小超過上限（疑似壓縮炸彈）。")
            chunks.append(chunk)
    out = b"".join(chunks)
    if info.compress_size > 0 and len(out) > 1_000_000:
        if (len(out) / info.compress_size) > MAX_MXL_COMPRESSION_RATIO:
            raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 壓縮比異常過高（疑似壓縮炸彈）。")
    return out


def split_ns(tag: str) -> tuple[str, str]:
    if tag.startswith("{"):
        uri, local = tag[1:].split("}", 1)
        return "{" + uri + "}", local
    return "", tag


def read_score_bytes(data: bytes, *, is_mxl: bool = False) -> tuple[ET.Element, str, int]:
    """Read score-partwise MusicXML (or compressed MXL) and return (root, ns, measure_count)."""
    if is_mxl:
        import io

        if len(data) == 0 or len(data) > MAX_XML_BYTES:
            raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 大小不合法。")
        try:
            with zipfile.ZipFile(io.BytesIO(data), "r") as zf:
                if len(zf.infolist()) > MAX_MXL_ENTRIES:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 內含過多檔案項目。")
                try:
                    c_info = zf.getinfo("META-INF/container.xml")
                except KeyError as exc:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 缺少曲譜索引。") from exc
                c_bytes = _read_zip_member_limited(zf, c_info, max_bytes=MAX_CONTAINER_BYTES)
                c_root = parse_xml_bytes_safe(c_bytes, max_bytes=MAX_CONTAINER_BYTES)
                roots: list[str] = []
                for elem in c_root.iter():
                    _, local = split_ns(elem.tag)
                    if local != "rootfile":
                        continue
                    mt = elem.attrib.get("media-type")
                    if mt not in (None, "application/vnd.recordare.musicxml+xml"):
                        continue
                    fp = elem.attrib.get("full-path", "").strip()
                    if fp and fp not in roots:
                        roots.append(fp)
                if len(roots) != 1:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 必須包含唯一一份 MusicXML 樂譜。")
                safe_root_path = _validate_zip_entry_path(roots[0])
                try:
                    score_info = zf.getinfo(safe_root_path)
                except KeyError as exc:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "找不到 MXL 內的樂譜。") from exc
                xml_bytes = _read_zip_member_limited(zf, score_info, max_bytes=MAX_XML_BYTES)
        except zipfile.BadZipFile as exc:
            raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"MXL 壓縮檔損毀：{exc}") from exc
    else:
        xml_bytes = data

    root = parse_xml_bytes_safe(xml_bytes)
    ns, local = split_ns(root.tag)
    if local != "score-partwise":
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "只支援 score-partwise MusicXML。")
    parts = root.findall(ns + "part")
    if len(parts) != 1:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"預期單一鋼琴聲部，實際找到 {len(parts)} 個聲部。")
    measures = parts[0].findall(ns + "measure")
    if not measures:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "樂譜沒有任何小節。")
    has_pitch = any(m.find(f".//{ns}note/{ns}pitch") is not None for m in measures)
    if not has_pitch:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "樂譜沒有可播放的音符。")
    return root, ns, len(measures)


def read_score_file(path: Path) -> tuple[ET.Element, str, int]:
    p = Path(path)
    if not p.is_file() or p.stat().st_size == 0:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"輸入樂譜不存在或為空：{p}")
    if p.stat().st_size > MAX_XML_BYTES:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "樂譜檔超過 32 MiB 上限。")
    ext = p.suffix.lower()
    if ext not in (".musicxml", ".xml", ".mxl"):
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"不支援的樂譜副檔名：{ext}")
    return read_score_bytes(p.read_bytes(), is_mxl=(ext == ".mxl"))


def get_measures(root: ET.Element, ns: str) -> list[ET.Element]:
    part = root.find(ns + "part")
    if part is None:
        return []
    return part.findall(ns + "measure")


def serialize_score(root: ET.Element, ns: str) -> bytes:
    if ns:
        ET.register_namespace("", ns[1:-1])
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def has_playable_tempo(root: ET.Element, ns: str) -> bool:
    for s in root.iter(ns + "sound"):
        val = s.attrib.get("tempo")
        if val is not None:
            try:
                if float(val) > 0:
                    return True
            except ValueError:
                pass
    for m in root.iter(ns + "metronome"):
        pm = m.findtext(ns + "per-minute")
        if pm:
            try:
                if float(pm) > 0:
                    return True
            except ValueError:
                pass
    return False


def apply_fallback_tempo(root: ET.Element, ns: str, fallback_bpm: int) -> bool:
    """Insert a fallback tempo in measure 1 only if the score has no playable tempo."""
    if has_playable_tempo(root, ns):
        return False
    measures = get_measures(root, ns)
    if not measures:
        return False
    m1 = measures[0]
    insert_idx = 0
    for i, child in enumerate(m1):
        _, local = split_ns(child.tag)
        if local in ("print", "attributes"):
            insert_idx = i + 1
    direction = ET.Element(ns + "direction", {"placement": "above"})
    dt = ET.SubElement(direction, ns + "direction-type")
    metro = ET.SubElement(dt, ns + "metronome")
    ET.SubElement(metro, ns + "beat-unit").text = "quarter"
    ET.SubElement(metro, ns + "per-minute").text = str(fallback_bpm)
    ET.SubElement(direction, ns + "sound", {"tempo": str(fallback_bpm)})
    m1.insert(insert_idx, direction)
    return True


def _safe_int_duration(text: str | None) -> int:
    if not text:
        return 0
    try:
        val = float(text.strip())
    except ValueError:
        return 0
    if not math.isfinite(val) or val < 0 or val > 10_000_000:
        return 0
    return int(val)


def _safe_positive_divisions(text: str | None) -> int | None:
    if not text:
        return None
    try:
        val = float(text.strip())
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    d_val = int(val)
    return d_val if 0 < d_val <= 1_000_000 else None


def parse_fraction(text: str | int | float) -> Fraction:
    raw = str(text).strip()
    if not raw or len(raw) > 32:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的分數值：{text}")
    try:
        frac = Fraction(raw)
    except (ValueError, ZeroDivisionError) as exc:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的分數值：{text}") from exc
    if abs(frac.denominator) > 16384 or abs(frac.numerator) > 10_000_000:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"分數值超出合理範圍：{text}")
    return frac


@dataclass(frozen=True)
class NoteEvent:
    ordinal: int
    onset: Fraction
    duration: Fraction
    midi_pitch: int | None
    step: str | None
    alter: int
    octave: int | None
    staff: str
    voice: str
    grace: bool
    chord: bool
    element: ET.Element


@dataclass
class MeasureState:
    ordinal: int
    number: str
    page: int
    divisions: int
    beats: int
    beat_type: int
    fifths: int
    implicit: bool
    element: ET.Element

    @property
    def expected_quarters(self) -> Fraction:
        return Fraction(self.beats * 4, self.beat_type)


def iter_measure_states(root: ET.Element, ns: str) -> list[MeasureState]:
    """Walk all measures, propagating divisions, time signature, key signature, and page breaks."""
    measures = get_measures(root, ns)
    states: list[MeasureState] = []
    divisions = 1
    beats = 4
    beat_type = 4
    fifths = 0
    page = 1
    for idx, m in enumerate(measures, 1):
        if idx > 1 and any(p.attrib.get("new-page") == "yes" for p in m.findall(ns + "print")):
            page += 1
        for attr in m.findall(ns + "attributes"):
            d_val = _safe_positive_divisions(attr.findtext(ns + "divisions"))
            if d_val is not None:
                divisions = d_val
            key_el = attr.find(ns + "key")
            if key_el is not None:
                f_text = key_el.findtext(ns + "fifths")
                if f_text:
                    try:
                        fifths = int(f_text)
                    except ValueError:
                        pass
            time_el = attr.find(ns + "time")
            if time_el is not None:
                b_text = time_el.findtext(ns + "beats")
                bt_text = time_el.findtext(ns + "beat-type")
                if b_text and bt_text and b_text.isdigit() and bt_text.isdigit():
                    b_val, bt_val = int(b_text), int(bt_text)
                    if b_val > 0 and bt_val > 0:
                        beats, beat_type = b_val, bt_val
        states.append(
            MeasureState(
                ordinal=idx,
                number=m.attrib.get("number", str(idx)),
                page=page,
                divisions=divisions,
                beats=beats,
                beat_type=beat_type,
                fifths=fifths,
                implicit=(m.attrib.get("implicit") == "yes"),
                element=m,
            )
        )
    return states


def extract_measure_events(
    measure: ET.Element,
    ns: str,
    divisions: int,
    *,
    ordinal: int = 1,
    forward_ends: list[Fraction] | None = None,
    direction_times: dict[ET.Element, Fraction] | None = None,
) -> tuple[list[NoteEvent], int]:
    """Extract ordered NoteEvents in exact quarter-note Fractions for one measure."""
    div = max(1, divisions)
    t = Fraction(0)
    prev_t = Fraction(0)
    events: list[NoteEvent] = []
    for child in measure:
        _, local = split_ns(child.tag)
        if local == "attributes":
            d_val = _safe_positive_divisions(child.findtext(ns + "divisions"))
            if d_val is not None:
                div = d_val
        elif local == "direction" and direction_times is not None:
            try:
                offset = Fraction(child.findtext(ns + "offset") or "0")
            except (ValueError, ZeroDivisionError):
                offset = Fraction(0)
            direction_times[child] = t + offset / div
        elif local == "backup":
            dur = _safe_int_duration(child.findtext(ns + "duration"))
            t -= Fraction(dur, div)
        elif local == "forward":
            dur = _safe_int_duration(child.findtext(ns + "duration"))
            t += Fraction(dur, div)
            if forward_ends is not None:
                forward_ends.append(t)
        elif local == "note":
            is_chord = child.find(ns + "chord") is not None
            is_grace = child.find(ns + "grace") is not None
            dur_val = _safe_int_duration(child.findtext(ns + "duration"))
            dur_q = Fraction(dur_val, div) if not is_grace else Fraction(0)
            onset = prev_t if is_chord else t
            staff = child.findtext(ns + "staff", "1") or "1"
            voice = child.findtext(ns + "voice", "1") or "1"
            pitch_el = child.find(ns + "pitch")
            midi_pitch: int | None = None
            step: str | None = None
            alter = 0
            octave: int | None = None
            if pitch_el is not None:
                step = (pitch_el.findtext(ns + "step") or "").strip().upper() or None
                alter_txt = pitch_el.findtext(ns + "alter")
                if alter_txt:
                    try:
                        alter_f = float(alter_txt)
                        alter = int(round(alter_f)) if math.isfinite(alter_f) else 0
                    except ValueError:
                        alter = 0
                oct_txt = pitch_el.findtext(ns + "octave")
                if oct_txt is not None:
                    try:
                        octave = int(oct_txt)
                    except ValueError:
                        octave = None
                if step in _STEP_TO_SEMITONE and octave is not None:
                    midi_pitch = 12 * (octave + 1) + _STEP_TO_SEMITONE[step] + alter
            events.append(
                NoteEvent(
                    ordinal=ordinal,
                    onset=onset,
                    duration=dur_q,
                    midi_pitch=midi_pitch,
                    step=step,
                    alter=alter,
                    octave=octave,
                    staff=staff,
                    voice=voice,
                    grace=is_grace,
                    chord=is_chord,
                    element=child,
                )
            )
            if not is_chord:
                prev_t = t
                if not is_grace:
                    t += dur_q
    return events, div


def voice_durations_in_measure(
    measure: ET.Element,
    ns: str,
    divisions: int,
) -> dict[str, Fraction]:
    """Compute exact total quarter-note duration per voice in a measure (excluding grace/chord)."""
    div = max(1, divisions)
    totals: dict[str, Fraction] = {}
    for child in measure:
        _, local = split_ns(child.tag)
        if local == "attributes":
            d_val = _safe_positive_divisions(child.findtext(ns + "divisions"))
            if d_val is not None:
                div = d_val
        elif local == "note":
            if child.find(ns + "chord") is not None or child.find(ns + "grace") is not None:
                continue
            voice = child.findtext(ns + "voice", "1") or "1"
            dur = _safe_int_duration(child.findtext(ns + "duration"))
            totals[voice] = totals.get(voice, Fraction(0)) + Fraction(dur, div)
    return totals


def voice_timeline_ends_in_measure(
    measure: ET.Element,
    ns: str,
    divisions: int,
) -> dict[str, Fraction]:
    """Compute each voice's furthest quarter-note end position tracking `<backup>` and `<forward>`."""
    events, _ = extract_measure_events(measure, ns, divisions)
    ends: dict[str, Fraction] = {}
    for ev in events:
        if ev.grace:
            continue
        end_pos = ev.onset + ev.duration
        prev = ends.get(ev.voice)
        if prev is None or end_pos > prev:
            ends[ev.voice] = end_pos
    return ends


def expected_playback_quarters(root: ET.Element, ns: str) -> tuple[Fraction, Fraction, bool]:
    """Estimate straight-through quarter-note length, last sounding note end, and repeat/ending presence."""
    states = iter_measure_states(root, ns)
    straight_total = Fraction(0)
    last_sounding_end = Fraction(0)
    for st in states:
        events, _ = extract_measure_events(st.element, ns, st.divisions, ordinal=st.ordinal)
        actual_span = max((ev.onset + ev.duration for ev in events if not ev.grace), default=Fraction(0))
        if actual_span <= 0:
            bar_len = st.expected_quarters
        elif st.implicit or st.number == "0" or actual_span < st.expected_quarters:
            bar_len = actual_span
        else:
            bar_len = st.expected_quarters

        sounding_in_bar = max(
            (ev.onset + ev.duration for ev in events if not ev.grace and ev.midi_pitch is not None),
            default=Fraction(0),
        )
        if sounding_in_bar > 0:
            capped_sound = min(sounding_in_bar, bar_len)
            last_sounding_end = straight_total + capped_sound
        straight_total += bar_len

    has_repeats_or_endings = any(True for _ in root.iter(ns + "repeat")) or any(
        True for _ in root.iter(ns + "ending")
    )
    return straight_total, last_sounding_end, has_repeats_or_endings


def expected_sounding_note_ons(root: ET.Element, ns: str) -> int:
    """Count expected MIDI NoteOn events in a straight-through playthrough (excluding rests, grace, and tie stops)."""
    count = 0
    for m in get_measures(root, ns):
        for n in m.findall(ns + "note"):
            if n.find(ns + "pitch") is None:
                continue
            if n.find(ns + "grace") is not None:
                continue
            if n.attrib.get("print-object") == "no":
                continue
            if any(t.attrib.get("type") == "stop" for t in n.findall(ns + "tie")):
                continue
            count += 1
    return count


