"""Advisory SMuFL and line evidence. Never use inferred marks as patch instructions."""
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

from score2audio.models import SemanticsSummary

DYNAMICS = {"\ue520": "p", "\ue522": "f", "\ue52a": "ppp", "\ue52b": "pp",
            "\ue52c": "mp", "\ue52d": "mf", "\ue52f": "ff", "\ue530": "fff"}


def system_marks(page, xs, top, bottom, first):
    """Use music glyphs, not lyric text. Only infer pedal hooks below the lower staff."""
    def mark(x, y, kind, **data):
        return dict(measure=first + min(len(xs) - 2, bisect_right(xs, x) - 1),
                    page=page.page_number, x=round(x, 2), y=round(y, 2), kind=kind, **data)

    for c in page.chars:
        x, y = c["x0"], c["top"]
        if xs[0] <= x < xs[-1] and top - 10 <= y <= bottom + 25:
            if c["text"] in DYNAMICS:
                yield mark(x, y, "dynamic", value=DYNAMICS[c["text"]], font=c.get("fontname"))
            elif c["text"] in ("\ue044", "\ue043"):
                yield mark(x, y, "repeat_dot")
            elif c["text"] in ("\ue566", "\ue59d", "\ue59e", "\ue56c", "\ue56d", "\ue56e", "\ue56f"):
                yield mark(x, y, "ornament")
            elif "\ue4c0" <= c["text"] <= "\ue4c5":
                yield mark(x, y, "fermata")

    hooks = defaultdict(set)
    for curve in page.curves:
        points = curve.get("pts", [])
        if not (3 <= len(points) <= 4 and 2 <= curve["height"] <= 12
                and curve["width"] >= 20 and bottom < curve["top"] <= bottom + 48
                and xs[0] <= curve["x0"] < curve["x1"] <= xs[-1] + 1):
            continue
        for end, inner, side in [(points[0], points[1], "start"), (points[-1], points[-2], "stop")]:
            dx = inner[0] - end[0] if side == "start" else end[0] - inner[0]
            if 0 <= dx <= 8 and inner[1] - end[1] >= 2:
                hooks[round(end[0], 1), round(end[1], 1)].add(side)
    for (x, y), sides in sorted(hooks.items()):
        yield mark(x, y, "pedal_candidate", value="change" if len(sides) == 2 else next(iter(sides)))


def review_source(pdf: Path, summary: SemanticsSummary) -> dict:
    from score2audio.bundle.packer import _extract_source_boxes

    marks = []
    boxes = _extract_source_boxes(pdf, evidence=marks)
    if not boxes or len(boxes) != summary.measure_count:
        return {"status": "geometry_unavailable"}
    observed = defaultdict(list)
    printed = defaultdict(list)
    for row in summary.dynamics:
        observed[row["measure"]].extend(row["marks"])
    for row in marks:
        if row["kind"] == "dynamic":
            printed[row["measure"]].append(row["value"])
    differences = [
        dict(measure=n, xml=observed[n], pdf=printed[n])
        for n in sorted(printed.keys() | observed.keys())
        if sorted(observed[n]) != sorted(printed[n])
    ] if printed else []
    candidates = {}
    for kind, rows in (("ornament", summary.ornaments), ("fermata", summary.fermatas)):
        visible = {m["measure"] for m in marks if m["kind"] == kind}
        candidates[kind] = sorted({r["measure"] for r in rows} - visible)
    return {
        "missing_supported_glyphs": candidates,
        "status": "review_only", "marks": marks, "dynamic_differences": differences,
        "pedal_missing_in_xml": not summary.pedals and any(m["kind"] == "pedal_candidate" for m in marks),
        "ending_without_repeat_dots": sorted({r["measure"] for r in summary.repeats_and_endings
                                              if r.get("ending_type")}) if not any(
                                                  m["kind"] == "repeat_dot" for m in marks) else [],
    }
