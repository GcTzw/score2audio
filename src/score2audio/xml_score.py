"""Safe MusicXML / MXL loading, exact rational timeline analysis, and serialization."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
import re
from xml.etree import ElementTree as ET
import zipfile

from score2audio.errors import ExitCode, Score2AudioError

MAX_PDF_BYTES = 100 * 1024 * 1024
MAX_XML_BYTES = 32 * 1024 * 1024
MAX_CONTAINER_BYTES = 64 * 1024

_FORBIDDEN_ENTITY_RE = re.compile(rb"<!\s*ENTITY\b", re.IGNORECASE)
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


def _parse_xml_bytes_safe(data: bytes) -> ET.Element:
    if len(data) == 0 or len(data) > MAX_XML_BYTES:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MusicXML 為空或超過 32 MiB 上限。")
    if _FORBIDDEN_ENTITY_RE.search(data[:65536]):
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "拒絕含外部或自訂 XML ENTITY 宣告的檔案。")
    # Strip DOCTYPE declaration safely (MusicXML files often declare standard Recordare DTD)
    cleaned = re.sub(rb"<!DOCTYPE[^>]*>", b"", data, count=1, flags=re.IGNORECASE | re.DOTALL)
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError as exc:
        raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"無法解析 MusicXML：{exc}") from exc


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
                try:
                    c_info = zf.getinfo("META-INF/container.xml")
                except KeyError as exc:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 缺少曲譜索引。") from exc
                if c_info.file_size > MAX_CONTAINER_BYTES:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "MXL 曲譜索引異常過大。")
                c_root = _parse_xml_bytes_safe(zf.read(c_info))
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
                try:
                    score_info = zf.getinfo(roots[0])
                except KeyError as exc:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "找不到 MXL 內的樂譜。") from exc
                if score_info.file_size > MAX_XML_BYTES:
                    raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, "解壓後 MusicXML 超過 32 MiB 上限。")
                xml_bytes = zf.read(score_info)
        except zipfile.BadZipFile as exc:
            raise Score2AudioError(ExitCode.AUDIT_OR_OMR_BLOCKED, f"MXL 壓縮檔損毀：{exc}") from exc
    else:
        xml_bytes = data

    root = _parse_xml_bytes_safe(xml_bytes)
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


def parse_fraction(text: str | int | float) -> Fraction:
    try:
        return Fraction(str(text).strip())
    except (ValueError, ZeroDivisionError) as exc:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無效的分數值：{text}") from exc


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
            div_text = attr.findtext(ns + "divisions")
            if div_text:
                try:
                    d_val = int(float(div_text))
                    if d_val > 0:
                        divisions = d_val
                except ValueError:
                    pass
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
) -> tuple[list[NoteEvent], int]:
    """Extract ordered NoteEvents in exact quarter-note Fractions for one measure."""
    div = max(1, divisions)
    t = Fraction(0)
    prev_t = Fraction(0)
    events: list[NoteEvent] = []
    for child in measure:
        _, local = split_ns(child.tag)
        if local == "attributes":
            d_text = child.findtext(ns + "divisions")
            if d_text:
                try:
                    d_val = int(float(d_text))
                    if d_val > 0:
                        div = d_val
                except ValueError:
                    pass
        elif local == "backup":
            dur = int(float(child.findtext(ns + "duration", "0") or 0))
            t -= Fraction(dur, div)
        elif local == "forward":
            dur = int(float(child.findtext(ns + "duration", "0") or 0))
            t += Fraction(dur, div)
        elif local == "note":
            is_chord = child.find(ns + "chord") is not None
            is_grace = child.find(ns + "grace") is not None
            dur_val = int(float(child.findtext(ns + "duration", "0") or 0))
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
                        alter = int(round(float(alter_txt)))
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
            d_text = child.findtext(ns + "divisions")
            if d_text:
                try:
                    d_val = int(float(d_text))
                    if d_val > 0:
                        div = d_val
                except ValueError:
                    pass
        elif local == "note":
            if child.find(ns + "chord") is not None or child.find(ns + "grace") is not None:
                continue
            voice = child.findtext(ns + "voice", "1") or "1"
            dur = int(float(child.findtext(ns + "duration", "0") or 0))
            totals[voice] = totals.get(voice, Fraction(0)) + Fraction(dur, div)
    return totals
