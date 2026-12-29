"""SMF MIDI parser, independent Playback Oracle v1/v2, and audio-seconds-to-measure mapper."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter
from fractions import Fraction
from pathlib import Path
import struct
from xml.etree import ElementTree as ET

from score2audio.xml_score import extract_measure_events, iter_measure_states, read_score_file, split_ns

MAX_MIDI_BYTES = 16_000_000


def read_midi(path: Path) -> dict:
    p = Path(path)
    if not p.is_file():
        raise ValueError("找不到 MIDI 檔案。")
    size = p.stat().st_size
    if size < 14 or size > MAX_MIDI_BYTES:
        raise ValueError("MIDI 格式或大小不符。")
    b = p.read_bytes()
    if b[:4] != b"MThd" or len(b) < 14:
        raise ValueError("MIDI 格式或大小不符。")
    n = int.from_bytes(b[4:8], "big")
    if n < 6 or 8 + n > len(b):
        raise ValueError("MIDI 檔頭長度異常。")
    fmt, nt, res = struct.unpack(">HHH", b[8:14])
    if fmt not in (0, 1) or not 0 < nt <= 128 or not 0 < res < 32768:
        raise ValueError("只支援四分音符 tick 計時的 MIDI 0/1。")

    off = 8 + n
    notes: list[tuple[int, int, int, int]] = []
    releases: list[tuple[int, int, int]] = []
    tempos: list[tuple[int, float]] = []
    pedals: list[tuple[int, int, int]] = []
    len_off: list[int] = []

    for _ in range(nt):
        if off + 8 > len(b) or b[off : off + 4] != b"MTrk":
            raise ValueError("MIDI 缺少軌道。")
        trk_len = int.from_bytes(b[off + 4 : off + 8], "big")
        t = b[off + 8 : off + 8 + trk_len]
        off += 8 + trk_len
        if len(t) != trk_len:
            raise ValueError("MIDI 軌道截斷。")
        i = 0
        tick = 0
        status: int | None = None

        def read_var(pos: int) -> tuple[int, int]:
            value = 0
            for _ in range(4):
                if pos >= len(t):
                    raise ValueError("MIDI 可變長度欄位截斷。")
                q = t[pos]
                pos += 1
                value = (value << 7) + (q & 127)
                if q < 128:
                    return value, pos
            raise ValueError("MIDI 可變長度欄位錯誤。")

        while i < len(t):
            dt, i = read_var(i)
            tick += dt
            if i >= len(t):
                raise ValueError("MIDI 事件截斷。")
            current = t[i]
            if current >= 128:
                status = current
                i += 1
            if status is None:
                raise ValueError("MIDI 狀態不完整。")
            if status == 255:
                if i >= len(t):
                    raise ValueError("MIDI meta 事件截斷。")
                k = t[i]
                i += 1
                size_meta, i = read_var(i)
                if i + size_meta > len(t):
                    raise ValueError("MIDI meta 事件資料截斷。")
                if k == 81 and size_meta == 3:
                    v = int.from_bytes(t[i : i + size_meta], "big")
                    if not v:
                        raise ValueError("MIDI 速度不能是零。")
                    tempos.append((tick, 60_000_000 / v))
                i += size_meta
                status = None
            elif status in (240, 247):
                size_syx, i = read_var(i)
                if i + size_syx > len(t):
                    raise ValueError("MIDI sysex 事件資料截斷。")
                i += size_syx
                status = None
            elif status >= 240:
                raise ValueError("MIDI 含未支援的事件。")
            else:
                kind = status & 240
                channel = status & 15
                need = 1 if kind in (192, 208) else 2
                if i + need > len(t):
                    raise ValueError("MIDI 通道事件資料截斷。")
                if kind == 144 and t[i + 1] > 0:
                    notes.append((tick, t[i], t[i + 1], channel))
                if kind == 128 or (kind == 144 and t[i + 1] == 0):
                    releases.append((tick, t[i], channel))
                if kind == 176 and t[i] == 64:
                    pedals.append((tick, t[i + 1], channel))
                i += need
        len_off.append(tick)

    if not notes:
        raise ValueError("MIDI 沒有可播放的音符。")
    return {
        "ticksPerQuarter": res,
        "notes": notes,
        "releases": releases,
        "tempos": tempos,
        "pedals": pedals,
        "ticks": max(len_off),
    }


def _onset_shift(gold: Counter, actual: Counter, q: int) -> dict | None:
    """Find the longest run of matching chords displaced by up to two quarters."""
    def chords(notes):
        groups = {}
        for (tick, pitch), count in notes.items():
            groups.setdefault(tick, {})[pitch] = count
        return groups

    expected, observed = chords(gold), chords(actual)
    ticks = sorted(observed)
    runs = {}
    best = None
    for t in sorted(expected):
        current = {}
        first = bisect_left(ticks, t - 2 * q)
        last = bisect_right(ticks, t + 2 * q)
        # Bound work even on densely packed or malformed MIDI.
        if last - first <= 64:
            for i in range(first, last):
                shift = ticks[i] - t
                if not shift or observed[ticks[i]] != expected[t]:
                    continue
                start, length, prev, changed = runs.get(shift, (t, 0, i - 1, 0))
                if prev != i - 1:
                    start, length, changed = t, 0, 0
                length += 1
                changed += observed.get(t) != expected[t]
                current[shift] = start, length, i, changed
                if length >= 6 and changed * 2 >= length and (not best or length > best[0]):
                    best = length, start, shift, t
        runs = current
    if best:
        length, start, shift, end = best
        return {"expected_start": str(Fraction(start, q)), "expected_last": str(Fraction(end, q)),
                "actual_start": str(Fraction(start + shift, q)), "offset_quarters": str(Fraction(shift, q)),
                "matching_onsets": length}
    return None


def validate_arpeggios(groups, attacks, spans):
    """Require an unambiguous authored chord and a window inside its own bar."""
    counts = Counter((Fraction(t), p) for t, p in attacks)
    starts = [Fraction(s["start"]) for s in spans]
    claimed = set()
    for group in groups:
        t = Fraction(group["onset"])
        width = Fraction(group["max_spread"])
        pitches = group["pitches"]
        i = bisect_right(starts, t) - 1
        if (i < 0 or not 0 < width <= 1 or t + width >= Fraction(spans[i]["end"])
                or group["direction"] not in ("up", "down") or not 2 <= len(pitches) <= 32):
            raise ValueError("琶音方向或展開範圍無效，須在同一小節內且最多一拍。")
        for pitch in pitches:
            if type(pitch) is not int or counts[t, pitch] != 1 or (t, pitch) in claimed:
                raise ValueError("琶音須指定唯一且未重複使用的起音。")
            claimed.add((t, pitch))


def _match_arpeggios(expected, notes, q):
    groups = expected["arpeggios"]
    validate_arpeggios(groups, expected["noteOns"], expected.get("measureSpans", []))
    times = {}
    for t, p, _, _ in notes:
        times.setdefault(p, []).append(t)
    for values in times.values():
        values.sort()
    remap, matches, errors = {}, [], []
    for group in groups:
        start = Fraction(group["onset"]) * q
        limit = start + Fraction(group["max_spread"]) * q
        pitches = sorted(group["pitches"], reverse=group["direction"] == "down")
        chord = []
        for p in pitches:
            ticks = times.get(p, [])
            i = bisect_left(ticks, start)
            if i == len(ticks) or ticks[i] > limit or (ticks[i], p) in remap:
                break
            if (not chord and ticks[i] != start) or (chord and ticks[i] <= chord[-1][0]):
                break
            chord.append((ticks[i], p))
        if len(chord) != len(pitches):
            errors.append({**group, "kind": "arpeggio"})
            continue
        remap.update(dict.fromkeys(chord, start))
        matches.append({**group, "actual_spread": str(Fraction(chord[-1][0] - start, q))})
    return [(remap.get((t, p), t), p, v, c) for t, p, v, c in notes], matches, errors


def summarize_midi(result: dict, expected: dict | None = None) -> dict:
    notes = result["notes"]
    q = result["ticksPerQuarter"]

    def to_tick(value) -> Fraction:
        return Fraction(str(value)) * q

    def beat(t: int | Fraction) -> str:
        return str(Fraction(t, q))

    summary: dict = {
        "noteOns": len(notes),
        "tempo": [
            {"quarter": str(Fraction(t, q)), "bpm": round(b, 3)}
            for t, b in sorted(set(result["tempos"]))
        ],
        "velocityRange": [min(x[2] for x in notes), max(x[2] for x in notes)] if notes else [],
        "sustainMessages": len(result["pedals"]),
        "quarters": str(Fraction(result["ticks"], q)),
    }
    if expected is None:
        summary.update(
            verification="playback evidence only; no independent reference oracle",
            failures=[],
        )
        return summary

    schema = expected.get("schema")
    if schema not in ("score2audio-playback-oracle-v1", "score2audio-playback-oracle-v2"):
        raise ValueError("驗收譜的格式不支援。")

    failures: list[dict] = []
    if expected.get("arpeggios"):
        notes, summary["matched_arpeggios"], errors = _match_arpeggios(expected, notes, q)
        failures.extend(errors)
    actual = Counter((t, p) for t, p, _, _ in notes)
    gold = Counter((to_tick(qt), p) for qt, p in expected["noteOns"])
    if gold != actual:
        shift = _onset_shift(gold, actual, q)
        if shift:
            for key in ("expected_start", "actual_start"):
                t = Fraction(shift[key])
                shift[key + "_measure"] = next(
                    (s["measure"] for s in expected.get("measureSpans", [])
                     if Fraction(s["start"]) <= t < Fraction(s["end"])), None)
            summary["onset_shift"] = shift
        failures.append(
            {
                "kind": "pitch/onset",
                "missing": [[beat(t), p, n] for (t, p), n in (gold - actual).items()],
                "extra": [[beat(t), p, n] for (t, p), n in (actual - gold).items()],
            }
        )
    for qt, b in expected.get("requireTempo", []):
        if not any(t == to_tick(qt) and abs(v - b) < 0.02 for t, v in result["tempos"]):
            failures.append({"kind": "tempo", "quarter": qt, "bpm": b})

    by_note: dict[tuple, list[int]] = {}
    for t, p, v, _ in notes:
        by_note.setdefault((t, p), []).append(v)
    for p1, p2, gap in expected.get("velocityGap", []):
        a = by_note.get((to_tick(p1[0]), p1[1]), [])
        b = by_note.get((to_tick(p2[0]), p2[1]), [])
        if len(a) != 1 or len(b) != 1 or b[0] - a[0] < gap:
            failures.append({"kind": "expression.velocity", "quiet": p1, "loud": p2, "minGap": gap})

    if schema.endswith("-v2"):
        if not all(k in expected for k in ("releaseWindows", "pedalTransitions", "velocityStable")):
            raise ValueError("v2 驗收需包含放鍵時間窗、踏板事件及力度比對欄位。")
        observed: dict[tuple[int, int], list[int]] = {}
        for t, p, c in result["releases"]:
            observed.setdefault((c, p), []).append(t)
        windows: dict[tuple[int, int], list[tuple[Fraction, Fraction]]] = {}
        for begin, end, p, c in expected["releaseWindows"]:
            if to_tick(begin) > to_tick(end):
                raise ValueError("放鍵時間窗起訖顛倒。")
            windows.setdefault((c, p), []).append((to_tick(begin), to_tick(end)))
        if sum(map(len, windows.values())) != len(expected["noteOns"]):
            raise ValueError("v2 每個預期起音都要有一個放鍵時間窗。")
        for c, p in sorted(observed.keys() | windows.keys()):
            got = sorted(observed.get((c, p), []))
            slots = sorted(windows.get((c, p), []), key=lambda x: x[1])
            original = got.copy()
            unmatched: list[tuple[Fraction, Fraction]] = []
            for lo, hi in slots:
                k = bisect_left(got, lo)
                if k == len(got) or got[k] > hi:
                    unmatched.append((lo, hi))
                else:
                    got.pop(k)
            if unmatched or got:
                failures.append(
                    {
                        "kind": "duration.release",
                        "channel": c,
                        "pitch": p,
                        "observed": [beat(x) for x in original],
                        "missing": [[beat(lo), beat(hi)] for lo, hi in unmatched],
                        "extra": [beat(x) for x in got],
                    }
                )

        states: dict[int, bool] = {}
        changes: list[tuple[int, int, int]] = []
        for t, v, c in sorted(result["pedals"], key=lambda row: row[0]):
            down = v >= 64
            if states.get(c, False) == down:
                continue
            states[c] = down
            changes.append((t, int(down), c))
        tolerance = to_tick(expected.get("pedalToleranceQuarter", 0))
        if not 0 <= tolerance <= Fraction(q, 8):
            raise ValueError("踏板容差須介於零與八分之一拍。")
        gold_pedal = sorted((to_tick(qt), int(down), c) for qt, down, c in expected["pedalTransitions"])
        actual_pedal = sorted(changes)
        if len(gold_pedal) != len(actual_pedal) or any(
            a[1:] != b[1:] or abs(a[0] - b[0]) > tolerance for a, b in zip(gold_pedal, actual_pedal)
        ):
            failures.append(
                {
                    "kind": "expression.pedal",
                    "expected": [[beat(t), d, c] for t, d, c in gold_pedal],
                    "observed": [[beat(t), d, c] for t, d, c in actual_pedal],
                }
            )
        for p1, p2, maxgap in expected["velocityStable"]:
            a = by_note.get((to_tick(p1[0]), p1[1]), [])
            b = by_note.get((to_tick(p2[0]), p2[1]), [])
            if len(a) != 1 or len(b) != 1 or abs(b[0] - a[0]) > maxgap:
                failures.append(
                    {
                        "kind": "expression.unexpected_velocity_change",
                        "first": p1,
                        "second": p2,
                        "maxGap": maxgap,
                    }
                )
        summary.update(
            verification="independent authored playback oracle (MIDI only; voice attribution and audio waveform not verified)",
            releaseEvents=len(result["releases"]),
            pedalTransitions=[[beat(t), d, c] for t, d, c in changes],
            failures=failures,
        )
        return summary

    summary.update(
        verification="independent authored playback oracle: pitch, onset, requested tempo and velocity relations",
        failures=failures,
    )
    return summary


def source_expression_issues(score_path: Path, expected: dict | None) -> list[dict]:
    """Optional source assertion for a score expected to have no unwritten dynamic overrides."""
    if not expected or not expected.get("forbidUnprintedDynamics"):
        return []
    root, _, _ = read_score_file(score_path)
    for e in root.iter():
        e.tag = e.tag.rsplit("}", 1)[-1]
    failures: list[dict] = []

    def explicit(el: ET.Element) -> bool:
        return el.tag == "dynamics" and el.get("print-object") != "no" and len(el) > 0

    for part in root.findall("part"):
        for ordinal, m in enumerate(part.findall("measure"), 1):
            for e in m:
                if e.tag == "direction" and any("dynamics" in p.attrib for p in e.findall("sound")):
                    if e.get("print-object") == "no" or not any(
                        explicit(x)
                        for y in e.findall("direction-type")
                        for x in y
                        if y.get("print-object") != "no"
                    ):
                        failures.append(
                            {"kind": "expression.unprinted_dynamic", "part": part.get("id"), "bar": ordinal}
                        )
                elif (e.tag == "sound" and "dynamics" in e.attrib) or (
                    e.tag == "note" and "dynamics" in e.attrib
                ):
                    failures.append(
                        {"kind": "expression.unprinted_dynamic", "part": part.get("id"), "bar": ordinal}
                    )
    return failures


class MeasureLocalizationUnavailable(ValueError):
    """A2 comparison is valid, but its candidate timestamps cannot safely locate bars."""


def map_seconds_to_measures(
    score_path: Path,
    midi_data: dict,
    time_ranges: list[tuple[float, float]],
) -> list[int]:
    """Map candidate audio time ranges [start_sec, end_sec] back to 1-based measure ordinals."""
    if not time_ranges:
        return []
    root, ns, _ = read_score_file(score_path)
    # Written measure order is not the playback timeline whenever repeats,
    # alternate endings, or MusicXML jump commands can alter traversal. Until
    # renderer-confirmed unfolded order is available, keep timestamps only.
    if any(e.tag in {ns + "repeat", ns + "ending", ns + "measure-repeat"}
           for e in root.iter()):
        raise MeasureLocalizationUnavailable(
            "樂譜含反覆或房號，尚未取得經播放器確認的展開順序；僅提供音訊時間。"
        )
    jump_attributes = {"dacapo", "dalsegno", "tocoda", "fine", "segno", "coda", "forward-repeat"}
    if any(e.tag in {ns + "segno", ns + "coda"} or
           (e.tag == ns + "sound" and jump_attributes.intersection(e.attrib))
           for e in root.iter()):
        raise MeasureLocalizationUnavailable(
            "樂譜含跳段記號，尚未取得經播放器確認的展開順序；僅提供音訊時間。"
        )
    states = iter_measure_states(root, ns)
    q = midi_data["ticksPerQuarter"]
    tempos = sorted(midi_data.get("tempos") or [(0, 120.0)], key=lambda x: x[0])
    if tempos[0][0] > 0:
        tempos.insert(0, (0, tempos[0][1]))

    def quarter_to_sec(target_q: float) -> float:
        target_tick = target_q * q
        sec = 0.0
        for idx, (t0, bpm) in enumerate(tempos):
            t1 = tempos[idx + 1][0] if idx + 1 < len(tempos) else target_tick
            if target_tick <= t0:
                break
            seg_end = min(target_tick, t1)
            sec += ((seg_end - t0) / q) * (60.0 / bpm)
            if target_tick <= t1:
                break
        return sec

    measure_spans: list[tuple[int, float, float]] = []
    cur_q = Fraction(0)
    for st in states:
        start_s = quarter_to_sec(float(cur_q))
        cur_q += st.expected_quarters
        end_s = quarter_to_sec(float(cur_q))
        measure_spans.append((st.ordinal, start_s, end_s))

    hits: set[int] = set()
    for lo, hi in time_ranges:
        for ord_num, ms_lo, ms_hi in measure_spans:
            if ms_hi >= lo and ms_lo <= hi:
                hits.add(ord_num)
    return sorted(hits)


def diagnose_midi_anomalies(
    root: ET.Element,
    ns: str,
    midi_data: dict,
    *,
    has_repeats_or_endings: bool = False,
) -> dict:
    """Locate per-measure excess NoteOns, rapid trill-like alternations, transient tempo drops, and velocity jumps."""
    if has_repeats_or_endings:
        return {
            "skipped_reason": "score_contains_repeats_or_endings",
            "excess_note_on_measures": [],
            "rapid_alternation_measures": [],
            "transient_tempo_drops": [],
            "velocity_jump_measures": [],
        }

    states = iter_measure_states(root, ns)
    if not states:
        return {
            "excess_note_on_measures": [],
            "rapid_alternation_measures": [],
            "transient_tempo_drops": [],
            "velocity_jump_measures": [],
        }

    q = midi_data["ticksPerQuarter"]
    starts: list[Fraction] = []
    ends: list[Fraction] = []
    expected_per_bar: list[int] = []
    ornaments_per_bar: list[list[str]] = []
    has_fermata_per_bar: list[bool] = []
    has_dynamics_per_bar: list[bool] = []

    cur_q = Fraction(0)
    for st in states:
        events, _ = extract_measure_events(st.element, ns, st.divisions, ordinal=st.ordinal)
        actual_span = max((ev.onset + ev.duration for ev in events if not ev.grace), default=Fraction(0))
        if actual_span <= 0:
            bar_len = st.expected_quarters
        elif st.implicit or st.number == "0" or actual_span < st.expected_quarters:
            bar_len = actual_span
        else:
            bar_len = st.expected_quarters
        starts.append(cur_q)
        cur_q += bar_len
        ends.append(cur_q)

        exp_cnt = 0
        bar_orns: list[str] = []
        bar_ferm = st.element.find(f".//{ns}fermata") is not None
        bar_dyn = st.element.find(f".//{ns}dynamics") is not None
        for n_el in st.element.findall(ns + "note"):
            for nots in n_el.findall(ns + "notations"):
                for orn in nots.findall(ns + "ornaments"):
                    for ch in orn:
                        bar_orns.append(split_ns(ch.tag)[1])
            if n_el.find(ns + "pitch") is None or n_el.find(ns + "grace") is not None:
                continue
            if n_el.attrib.get("print-object") == "no":
                continue
            if any(t.attrib.get("type") == "stop" for t in n_el.findall(ns + "tie")):
                continue
            exp_cnt += 1
        expected_per_bar.append(exp_cnt)
        ornaments_per_bar.append(sorted(set(bar_orns)))
        has_fermata_per_bar.append(bar_ferm)
        has_dynamics_per_bar.append(bar_dyn)

    def _bar_index(q_pos: Fraction) -> int | None:
        idx = bisect_right(starts, q_pos) - 1
        if 0 <= idx < len(starts) and q_pos < ends[idx]:
            return idx
        return None

    tempos = sorted(midi_data.get("tempos") or [(0, 120.0)], key=lambda x: x[0])
    if tempos[0][0] > 0:
        tempos.insert(0, (0, tempos[0][1]))
    tempo_ticks = [t for t, _ in tempos]

    def _bpm_at_tick(tick: int) -> float:
        pos = bisect_right(tempo_ticks, tick) - 1
        return tempos[max(0, pos)][1]

    # Map MIDI NoteOns per bar & per channel
    actual_per_bar = [0] * len(states)
    velocities_per_bar: list[list[int]] = [[] for _ in states]
    notes_by_bar_ch: dict[tuple[int, int], list[tuple[int, int]]] = {}
    for tick, pitch, vel, ch in midi_data.get("notes", []):
        b_idx = _bar_index(Fraction(tick, q))
        if b_idx is None:
            continue
        actual_per_bar[b_idx] += 1
        velocities_per_bar[b_idx].append(vel)
        notes_by_bar_ch.setdefault((b_idx, ch), []).append((tick, pitch))

    # 1. Excess NoteOns per measure (flags ornament over-triggering like fake trills/mordents)
    excess_note_on_measures: list[dict] = []
    for idx, st in enumerate(states):
        delta = actual_per_bar[idx] - expected_per_bar[idx]
        if delta > 0:
            excess_note_on_measures.append(
                {
                    "measure": st.ordinal,
                    "label": st.number,
                    "expected_note_ons": expected_per_bar[idx],
                    "actual_note_ons": actual_per_bar[idx],
                    "excess": delta,
                    "ornaments_in_measure": ornaments_per_bar[idx],
                }
            )

    # 2. Rapid pitch alternations (<= 95 ms step, 1-3 semitone interval, >= 3 consecutive hits)
    rapid_bars: dict[int, dict] = {}
    for (b_idx, ch), evs in notes_by_bar_ch.items():
        evs.sort()
        run_len = 1
        min_ms = 9999.0
        for i in range(1, len(evs)):
            dt_ticks = evs[i][0] - evs[i - 1][0]
            dp = abs(evs[i][1] - evs[i - 1][1])
            bpm = _bpm_at_tick(evs[i - 1][0])
            dt_ms = (dt_ticks / q) * (60_000.0 / bpm) if bpm > 0 else 9999.0
            if 10.0 <= dt_ms <= 95.0 and 1 <= dp <= 3:
                run_len += 1
                min_ms = min(min_ms, dt_ms)
                if run_len >= 3:
                    st = states[b_idx]
                    prev = rapid_bars.get(b_idx)
                    if prev is None or run_len > prev["max_run"]:
                        rapid_bars[b_idx] = {
                            "measure": st.ordinal,
                            "label": st.number,
                            "channel": ch,
                            "max_run": run_len,
                            "min_step_ms": round(min_ms, 1),
                            "ornaments_in_measure": ornaments_per_bar[b_idx],
                        }
            else:
                run_len = 1
                min_ms = 9999.0

    # 3. Transient tempo drops (e.g. 125 BPM -> 62.5 BPM from spurious fermatas)
    transient_tempo_drops: list[dict] = []
    for i in range(1, len(tempos)):
        t_tick, bpm = tempos[i]
        prev_bpm = tempos[i - 1][1]
        if prev_bpm > 0 and bpm <= prev_bpm * 0.65:
            b_idx = _bar_index(Fraction(t_tick, q))
            st = states[b_idx] if b_idx is not None else None
            transient_tempo_drops.append(
                {
                    "measure": st.ordinal if st else None,
                    "label": st.number if st else "-",
                    "quarter": str(Fraction(t_tick, q)),
                    "from_bpm": round(prev_bpm, 2),
                    "to_bpm": round(bpm, 2),
                    "has_fermata": has_fermata_per_bar[b_idx] if b_idx is not None else False,
                }
            )

    # 4. Abrupt inter-measure velocity jumps (>= 30 MIDI velocity units)
    velocity_jump_measures: list[dict] = []
    prev_med: float | None = None
    for idx, vels in enumerate(velocities_per_bar):
        if not vels:
            continue
        s_v = sorted(vels)
        med = float(s_v[len(s_v) // 2])
        if prev_med is not None and abs(med - prev_med) >= 30.0:
            st = states[idx]
            velocity_jump_measures.append(
                {
                    "measure": st.ordinal,
                    "label": st.number,
                    "from_median_velocity": prev_med,
                    "to_median_velocity": med,
                    "has_dynamics_in_measure": has_dynamics_per_bar[idx],
                }
            )
        prev_med = med

    return {
        "excess_note_on_measures": excess_note_on_measures,
        "total_excess_note_ons": sum(item["excess"] for item in excess_note_on_measures),
        "rapid_alternation_measures": [rapid_bars[k] for k in sorted(rapid_bars)],
        "transient_tempo_drops": transient_tempo_drops,
        "velocity_jump_measures": velocity_jump_measures,
    }
