"""Independent, source-only transcription packs and exact playback timelines."""
from __future__ import annotations

from collections import defaultdict
from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from score2audio.adapters.omr import AudiverisAdapter
from score2audio.bundle.packer import (
    _extract_source_boxes,
    _render_omr_source_crops,
    _render_source_crop,
)
from score2audio.patch.engine import _parse_pitch_token
from score2audio.workspace import read_json_limited, sha256_file, utc_now_iso, write_json_atomic
from score2audio.xml_score import validate_pdf_input


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)


Quarter = Annotated[str, Field(coerce_numbers_to_str=True, pattern=r"^[0-9]{1,8}(/[1-9][0-9]{0,6})?$")]
Pitch = Annotated[int, Field(ge=0, le=127, strict=True)]
Channel = Annotated[int, Field(ge=0, le=15, strict=True)]
Label = Annotated[str, Field(min_length=1, max_length=120)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class Event(Record):
    staff: Label
    voice: Label
    onset: Quarter
    duration: Quarter
    pitch: str | None = None
    rest: bool = False
    tie: Literal["start", "stop", "both"] | None = None
    channel: Channel = 0
    confidence: float = Field(ge=0, le=1)
    release_early: Quarter | None = None


class Arpeggio(Record):
    onset: Quarter
    pitches: list[Pitch] = Field(min_length=2, max_length=32)
    direction: Literal["up", "down"]
    max_spread: Quarter


class Measure(Record):
    measure: int = Field(ge=1, le=5000)
    source_crop: str
    crop_sha256: Digest
    time_signature: str | None = Field(default=None, pattern=r"^[1-9][0-9]?/(1|2|4|8|16|32|64)$")
    key_fifths: int | None = Field(default=None, ge=-7, le=7)
    length: Quarter | None = None
    review_status: Literal["pending", "independent", "human_confirmed"] = "pending"
    reviewer: Label | None = None
    arpeggios: list[Arpeggio] = Field(default_factory=list, max_length=64)
    events: list[Event] = Field(default_factory=list, max_length=1024)

    def span(self) -> Fraction:
        if not self.time_signature:
            raise ValueError(f"第 {self.measure} 小節缺少拍號。")
        capacity = 4 * Fraction(self.time_signature)
        length = Fraction(self.length) if self.length else capacity
        if not 0 < length <= capacity:
            raise ValueError(f"第 {self.measure} 小節實際長度不符拍號。")
        return length


class Reading(Record):
    schema_version: Literal["score2audio-reading-v1"] = "score2audio-reading-v1"
    pdf_sha256: Digest
    author: Label | None = None
    source: Literal["human", "independent_ai", "editor"] | None = None
    measures: list[Measure] = Field(min_length=1, max_length=5000)
    playback_order: list[int] = Field(max_length=20000)
    requireTempo: list[tuple[Quarter, float]] = Field(default_factory=list)
    pedalTransitions: list[tuple[Quarter, Literal[0, 1], Channel]] | None = None
    velocityStable: list[tuple[tuple[Quarter, Pitch], tuple[Quarter, Pitch], Pitch]] = Field(default_factory=list)
    velocityGap: list[tuple[tuple[Quarter, Pitch], tuple[Quarter, Pitch], Pitch]] = Field(default_factory=list)
    release_early: Quarter | None = None


def prepare(pdf: Path, out: Path) -> dict:
    validate_pdf_input(pdf)
    if out.exists():
        raise ValueError("請指定全新輸出目錄。")
    out.parent.mkdir(parents=True, exist_ok=True)
    digest = sha256_file(pdf)
    with TemporaryDirectory(dir=out.parent) as tmp:
        staging = Path(tmp) / "pack"
        crops = staging / "crops"
        crops.mkdir(parents=True)
        boxes = _extract_source_boxes(pdf)
        if boxes:
            if len(boxes) > 5000:
                raise ValueError("小節數超過 5000。")
            for n, box in enumerate(boxes, 1):
                if not _render_source_crop(pdf, box, crops / f"m{n:04d}-source.png"):
                    raise ValueError(f"第 {n} 小節裁圖失敗，請確認 pdf-vision 套件。")
            count = len(boxes)
        else:
            # Only geometry and page pixels leave this temporary OMR workspace.
            work = Path(tmp) / "omr"
            AudiverisAdapter().transcribe(pdf, work)
            archives = list(work.rglob("*.omr"))
            if len(archives) != 1:
                raise ValueError("找不到唯一的 Audiveris .omr 座標來源。")
            images = _render_omr_source_crops(archives[0], None, None, crops)
            count = len(images)
            if not count or sorted(images) != list(range(1, count + 1)):
                raise ValueError("原譜裁圖不完整。")
        rows = []
        for n in range(1, count + 1):
            name = f"crops/m{n:04d}-source.png"
            rows.append(Measure(measure=n, source_crop=name, crop_sha256=sha256_file(staging / name)))
        if sha256_file(pdf) != digest:
            raise ValueError("處理期間 PDF 已變更。")
        reading = Reading(pdf_sha256=digest, measures=rows, playback_order=list(range(1, count + 1)))
        write_json_atomic(staging / "reading.json", reading)
        write_json_atomic(staging / "source.json", {
            "pdf_sha256": digest, "crops": [row.crop_sha256 for row in rows],
            "geometry": "vector" if boxes else "audiveris", "created": utc_now_iso(),
        })
        staging.rename(out)
    return {"reading": str(out / "reading.json"), "measure_count": count, "pdf_sha256": digest}


def load_reading(root: Path, file: Path | None = None, *, snapshot: dict | None = None) -> Reading:
    source = read_json_limited(root / "source.json")
    if file is None:
        current = snapshot or read_json_limited(root / "current.json")
        revision = current["revision"]
        if not isinstance(revision, int) or revision < 1:
            raise ValueError("無效的讀譜版本。")
        file = root / f"reading-{revision:04d}.json"
        if sha256_file(file) != current["sha256"]:
            raise ValueError("已匯入的讀譜版本遭修改，請重新匯入。")
    reading = Reading.model_validate(read_json_limited(file))
    if (not isinstance(source.get("crops"), list)
            or reading.pdf_sha256 != source.get("pdf_sha256")
            or len(reading.measures) != len(source["crops"])):
        raise ValueError("來源 PDF 或小節數不符。")
    for n, row in enumerate(reading.measures, 1):
        name = f"crops/m{n:04d}-source.png"
        if (row.measure != n or row.source_crop != name or row.crop_sha256 != source["crops"][n - 1]
                or sha256_file(root / name) != row.crop_sha256):
            raise ValueError(f"第 {n} 小節來源裁圖或序號不符。")
    if set(reading.playback_order) != set(range(1, len(reading.measures) + 1)):
        raise ValueError("播放順序必須涵蓋所有小節，反覆請重列序號。")
    return reading


def import_reading(root: Path, file: Path) -> dict:
    reading = load_reading(root, file)
    if not reading.author or not reading.source:
        raise ValueError("請填寫獨立讀譜者 author 及來源 source。")
    pointer = root / "current.json"
    lock = root / ".import.lock"
    with lock.open("x"):
        pass
    try:
        previous = read_json_limited(pointer) if pointer.exists() else {}
        revision = previous.get("revision", 0) + 1
        dest = root / f"reading-{revision:04d}.json"
        while dest.exists():
            revision += 1
            dest = root / f"reading-{revision:04d}.json"
        payload = reading.model_dump(mode="json", exclude_none=True)
        write_json_atomic(dest, payload)
        if dest.stat().st_size > 5_000_000:
            raise ValueError("讀譜版本超過 5 MB。")
        digest = sha256_file(dest)
        meta = {"revision": revision, "sha256": digest, "reading_sha256": digest, "path": str(dest),
                "created": utc_now_iso(), "author": reading.author, "source": reading.source,
                "parent": previous.get("sha256")}
        write_json_atomic(pointer, meta)
        return meta
    finally:
        lock.unlink(missing_ok=True)


def midi_pitch(name: str) -> int:
    step, alter, octave = _parse_pitch_token(name)
    natural = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}
    pitch = (octave + 1) * 12 + natural[step] + alter
    if not 0 <= pitch <= 127:
        raise ValueError(f"超出 MIDI 音域：{name}")
    return pitch


def validate_measure(row: Measure) -> None:
    length = row.span()
    if row.key_fifths is None or not row.events:
        raise ValueError("缺調號或事件，整小節休止請明列休止符。")
    if row.review_status == "human_confirmed" and not row.reviewer:
        raise ValueError("人工確認需填 reviewer。")
    voices = defaultdict(list)
    for e in row.events:
        if e.confidence < 0.85 and row.review_status != "human_confirmed":
            raise ValueError("低信心事件待人工確認。")
        if e.rest == bool(e.pitch) or (e.rest and e.tie):
            raise ValueError("請指定音高或休止，休止不可延音。")
        if e.pitch:
            midi_pitch(e.pitch)
        start, duration = Fraction(e.onset), Fraction(e.duration)
        if duration <= 0 or start + duration > length:
            raise ValueError("時值為零或超出小節。")
        voices[e.staff, e.voice].append((start, start + duration, e))
    for voice, events in voices.items():
        cursor = Fraction()
        chord = set()
        last_start = None
        for start, end, event in sorted(events, key=lambda item: item[0]):
            pitch = midi_pitch(event.pitch) if event.pitch else None
            if start == last_start:
                if end != cursor or pitch is None or None in chord or pitch in chord:
                    raise ValueError(f"聲部 {voice} 和弦重複或時值不一致。")
            else:
                if start != cursor:
                    raise ValueError(f"聲部 {voice} 有重疊或空隙，請明列休止。")
                chord.clear()
                last_start, cursor = start, end
            chord.add(pitch)
        if cursor != length:
            raise ValueError(f"聲部 {voice} 未滿小節，請明列休止。")


def audit(reading: Reading, selected: set[int] | None = None) -> dict:
    total = len(reading.measures)
    scope = selected or set(range(1, total + 1))
    if not scope.issubset(reading.playback_order):
        raise ValueError("選取的小節序號不存在。")
    errors = []
    pending = []
    for row in reading.measures:
        if row.measure not in scope:
            continue
        if row.review_status == "pending":
            pending.append(row.measure)
            continue
        try:
            validate_measure(row)
        except ValueError as exc:
            errors.append({"measure": row.measure, "error": str(exc)})
    if not pending and not errors:
        try:
            build_timeline(reading, selected)
        except ValueError as exc:
            errors.append({"error": str(exc)})
    confirmed = sum(row.review_status == "human_confirmed" for row in reading.measures)
    return {"status": "needs_review" if pending or errors else "ready", "errors": errors,
            "pending": pending, "measure_count": total, "selected_count": len(scope),
            "human_confirmed": confirmed, "human_ratio": confirmed / total}


def build_timeline(reading: Reading, selected: set[int] | None = None, *, v2: bool = False) -> dict:
    """Expand explicitly authored playback order, merging ties before emitting attacks."""
    cursor = Fraction()
    notes, windows, spans = [], [], []
    rolls = []
    ties = {}
    order = reading.playback_order
    last = max(i for i, n in enumerate(order) if not selected or n in selected)
    for index, n in enumerate(order[:last + 1]):
        row = reading.measures[n - 1]
        start = cursor
        cursor += row.span()
        if selected and n not in selected:
            ties.clear()
            continue
        spans.append({"measure": n, "start": str(start), "end": str(cursor)})
        first_note = len(notes)
        for event in sorted(row.events, key=lambda e: Fraction(e.onset)):
            if not event.pitch:
                continue
            pitch = midi_pitch(event.pitch)
            onset = start + Fraction(event.onset)
            end = onset + Fraction(event.duration)
            key = event.staff, event.voice, pitch, event.channel
            if event.tie in ("stop", "both"):
                external = selected and index and order[index - 1] not in selected and onset == start
                if not external and ties.pop(key, None) != onset:
                    raise ValueError(f"第 {n} 小節 {event.pitch} 缺連續的延音起點。")
            else:
                if key in ties:
                    raise ValueError(f"第 {n} 小節 {event.pitch} 延音未閉合。")
                notes.append([str(onset), pitch])
            if event.tie in ("start", "both"):
                ties[key] = end
            elif v2:
                early = event.release_early or reading.release_early
                if early is None or Fraction(early) >= Fraction(event.duration):
                    raise ValueError(f"第 {n} 小節需明訂小於末段時值的 release_early。")
                windows.append([str(end - Fraction(early)), str(end), pitch, event.channel])
        if row.arpeggios:
            from score2audio.verify.midi_oracle import validate_arpeggios

            groups = [dict(onset=str(start + Fraction(a.onset)), pitches=a.pitches,
                           direction=a.direction, max_spread=a.max_spread) for a in row.arpeggios]
            validate_arpeggios(groups, notes[first_note:], spans[-1:])
            rolls.extend(groups)
        if any(end < cursor for end in ties.values()):
            raise ValueError(f"第 {n} 小節延音中斷。")
    if ties and last == len(order) - 1:
        raise ValueError("曲末仍有未閉合的延音。")
    if not notes and not selected:
        raise ValueError("全曲沒有起音。")
    result = {"schema": "score2audio-playback-oracle-v2" if v2 else "score2audio-playback-oracle-v1",
              "noteOns": notes, "measureSpans": spans}
    if rolls:
        result["arpeggios"] = rolls
    if selected:
        return result
    if any(not 0 < bpm <= 600 or Fraction(q) >= cursor for q, bpm in reading.requireTempo):
        raise ValueError("速度或位置超出範圍。")
    result.update(requireTempo=reading.requireTempo, velocityGap=reading.velocityGap)
    if v2:
        if reading.pedalTransitions is None:
            raise ValueError("v2 必須明訂 pedalTransitions，無踏板請填 []。")
        pedals = {}
        for position, down, channel in reading.pedalTransitions:
            beat = Fraction(position)
            previous, state = pedals.get(channel, (-1, 0))
            if not previous < beat <= cursor or down == state:
                raise ValueError("踏板轉換須依時間先後交替踩下及放開，且在曲長範圍內。")
            pedals[channel] = beat, down
        result.update(releaseWindows=windows, pedalTransitions=reading.pedalTransitions,
                      velocityStable=reading.velocityStable)
    return result


def compile_reading(root: Path, version: str) -> dict:
    snapshot = read_json_limited(root / "current.json")
    reading = load_reading(root, snapshot=snapshot)
    check = audit(reading)
    if check["status"] != "ready":
        raise ValueError(f"全曲基準尚未就緒：{check}")
    result = build_timeline(reading, v2=version == "v2")
    result["provenance"] = {
        **snapshot, "pdf_sha256": reading.pdf_sha256,
        "measure_count": check["measure_count"], "human_confirmed": check["human_confirmed"],
    }
    return result
