"""Unified cross-platform CLI entrypoint for Score2Audio v2.0."""
from __future__ import annotations

import json
from pathlib import Path
import sys

import click

from score2audio import __version__
from score2audio.config import run_doctor
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import (
    AuditReport,
    IssueBundleV1,
    ScorePatchV1,
    VerificationReport,
)
from score2audio.pipeline import (
    ack_warning_in_job,
    apply_patch_to_job,
    apply_patches_to_job,
    audit_job,
    clear_review_acks_in_job,
    diff_job,
    ingest_job,
    load_review_acks,
    pack_job,
    panel_job,
    render_and_verify_job,
    semantics_job,
    watch_job,
)
from score2audio.selftest import run_selftest
from score2audio.verify import oracle_builder
from score2audio.verify.oracle_compare import compare, compare_panel
from score2audio.workspace import JobWorkspace, new_job_id, read_json_limited, write_json_atomic


def _emit(payload: dict, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for k, v in payload.items():
            click.echo(f"{k}: {v}")


@click.group(context_settings={"help_option_names": ["-h", "--help"]})
@click.version_option(__version__, prog_name="score2audio")
def cli() -> None:
    """Score2Audio v2: local-first sheet music PDF -> MusicXML -> verified audio CLI."""


class OracleGroup(click.Group):
    def invoke(self, ctx: click.Context):
        try:
            return super().invoke(ctx)
        except (ValueError, KeyError, OSError) as exc:
            raise click.UsageError(str(exc)) from exc


@cli.group(cls=OracleGroup)
def oracle() -> None:
    """Prepare and verify independent PDF readings."""


@oracle.command("prepare")
@click.argument("pdf", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--out", required=True, type=click.Path(path_type=Path))
@click.option("--json", "as_json", is_flag=True)
def oracle_prepare(pdf: Path, out: Path, as_json: bool) -> None:
    """Create source-only crops and a blank reading.json."""
    _emit(oracle_builder.prepare(pdf, out), as_json)


@oracle.command("import")
@click.argument("root", type=click.Path(path_type=Path))
@click.argument("reading", type=click.Path(path_type=Path))
@click.option("--json", "as_json", is_flag=True)
def oracle_import(root: Path, reading: Path, as_json: bool) -> None:
    """Snapshot an independently authored reading (including partial drafts)."""
    _emit(oracle_builder.import_reading(root, reading), as_json)


@oracle.command("audit")
@click.argument("root", type=click.Path(path_type=Path))
@click.option("--measure", multiple=True, type=click.IntRange(min=1))
@click.option("--json", "as_json", is_flag=True)
def oracle_audit(root: Path, measure: tuple[int, ...], as_json: bool) -> None:
    """Check coverage, confidence, rhythm and ties."""
    pointer = root / "current.json"
    snapshot = read_json_limited(pointer) if pointer.is_file() else None
    report = oracle_builder.audit(oracle_builder.load_reading(root, snapshot=snapshot), set(measure))
    if isinstance(snapshot, dict):
        if snapshot.get("sha256"):
            report["reading_sha256"] = snapshot["sha256"]
        if snapshot.get("revision") is not None:
            report["revision"] = snapshot["revision"]
    _emit(report, as_json)
    if report["status"] != "ready":
        sys.exit(ExitCode.AUDIT_OR_OMR_BLOCKED)


@oracle.command("compile")
@click.argument("root", type=click.Path(path_type=Path))
@click.option("--format", "version", type=click.Choice(["v1", "v2"]), default="v1")
@click.option("--json", "as_json", is_flag=True)
def oracle_compile(root: Path, version: str, as_json: bool) -> None:
    """Compile a complete reviewed reading into oracle.json for render --oracle."""
    result = oracle_builder.compile_reading(root, version)
    path = write_json_atomic(root / "oracle.json", result)
    _emit({"oracle": str(path), "noteOns": len(result["noteOns"]), **result["provenance"]}, as_json)


@oracle.command("compare")
@click.argument("root", type=click.Path(path_type=Path))
@click.argument("midi", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--measure", multiple=True, type=click.IntRange(min=1), help="1-based ordinal, repeatable.")
@click.option("--format", "version", type=click.Choice(["v1", "v2"]), default="v1")
@click.option("--job", type=click.Path(path_type=Path), help="Add recognized and patched crops to panel.")
@click.option("--panel", is_flag=True, help="Create a local HTML comparison.")
@click.option("--json", "as_json", is_flag=True)
def oracle_compare(root: Path, midi: Path, measure: tuple[int, ...], version: str,
                   job: Path | None, panel: bool, as_json: bool) -> None:
    """Compare MIDI against the imported reading. Scoped checks verify attacks only."""
    snapshot = read_json_limited(root / "current.json")
    reading = oracle_builder.load_reading(root, snapshot=snapshot)
    report = compare(reading, midi, set(measure), version)
    report["provenance"] = {**snapshot, "pdf_sha256": reading.pdf_sha256}
    if panel or job:
        html = compare_panel(root, reading, report, job)
        path = root / "comparison.html"
        path.write_text(html, encoding="utf-8")
        report["panel"] = str(path)
    report["report"] = str(root / "comparison.json")
    write_json_atomic(root / "comparison.json", report)
    _emit(report, as_json)
    if report["status"] == "playback_mismatch":
        sys.exit(ExitCode.AUDIT_OR_OMR_BLOCKED)


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
@click.option("--no-probe", is_flag=True, help="Skip probing tool --version strings.")
def doctor(as_json: bool, no_probe: bool) -> None:
    """Inspect OS, Python packages, and external music engines (Windows/macOS/Linux)."""
    rep = run_doctor(probe_versions=not no_probe)
    if as_json:
        click.echo(rep.model_dump_json(indent=2))
        return
    click.echo(f"Score2Audio {rep.app_version} | {rep.os_name} ({rep.arch}) | Python {rep.python_version}")
    click.echo(f"Config: {rep.config_path}")
    for name, st in rep.tools.items():
        mark = "OK" if st.found else "MISSING"
        extra = st.path if st.found else (st.install_hint or "")
        click.echo(f"  [{mark:7s}] {name:10s} {extra}")
    missing_pkgs = [p for p in rep.optional_packages if not p.installed]
    if missing_pkgs:
        click.echo("Optional Python extras not installed: " + ", ".join(f"{p.name}[{p.extra}]" for p in missing_pkgs))


@cli.command()
@click.option("--fixtures", "fixtures_dir", type=click.Path(path_type=Path), default=None, help="Path to tests/fixtures directory.")
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--ffmpeg", type=click.Path(path_type=Path), default=None)
@click.option("--audiveris", type=click.Path(path_type=Path), default=None)
@click.option("--include-omr", is_flag=True, help="Also test real Audiveris PDF OMR transcription.")
@click.option("--out", "out_report", type=click.Path(path_type=Path), default=None, help="Save JSON report to path.")
@click.option("--json", "as_json", is_flag=True, help="Output structured JSON.")
def selftest(
    fixtures_dir: Path | None,
    musescore: Path | None,
    ffmpeg: Path | None,
    audiveris: Path | None,
    include_omr: bool,
    out_report: Path | None,
    as_json: bool,
) -> None:
    """Run real-engine cross-platform verification (MuseScore 4, FFmpeg, crops, optional Audiveris)."""
    rep = run_selftest(
        fixtures_dir=fixtures_dir,
        musescore_exe=musescore,
        ffmpeg_exe=ffmpeg,
        audiveris_exe=audiveris,
        include_omr=include_omr,
        out_report=out_report,
    )
    if as_json:
        click.echo(rep.model_dump_json(indent=2))
    else:
        click.echo(f"Score2Audio SelfTest ({rep.doctor.os_name}/{rep.doctor.arch}) -> {rep.overall.upper()}")
        for chk in rep.checks:
            click.echo(f"  [{chk.status.upper():7s}] {chk.name:28s} ({chk.elapsed_sec:.2f}s) {chk.detail}")
        if out_report:
            click.echo(f"Report saved: {out_report}")
    if rep.overall == "failed":
        sys.exit(ExitCode.AUDIT_OR_OMR_BLOCKED)


@cli.command()
@click.argument("input_file", type=click.Path(path_type=Path))
@click.option("--job", "job_dir", type=click.Path(path_type=Path), required=True, help="New job workspace directory.")
@click.option("--source-pdf", type=click.Path(path_type=Path), default=None)
@click.option("--reference", type=click.Path(path_type=Path), default=None)
@click.option("--compare-score", type=click.Path(path_type=Path), default=None)
@click.option("--omr", "omr_engine", default="audiveris", show_default=True)
@click.option("--audiveris", "omr_exe", type=click.Path(path_type=Path), default=None)
@click.option("--alt-omr", "alt_omr_engine", default=None, help="Optional second OMR engine (homr or oemer).")
@click.option("--alt-omr-exe", type=click.Path(path_type=Path), default=None)
@click.option("--pdf-dpi", type=click.Choice(["300", "350", "400"]), default="300")
@click.option("--timeout", type=int, default=600)
@click.option("--no-auto-vector-ref", is_flag=True, help="Skip automatic vector reference extraction.")
@click.option("--json", "as_json", is_flag=True)
def ingest(
    input_file: Path,
    job_dir: Path,
    source_pdf: Path | None,
    reference: Path | None,
    compare_score: Path | None,
    omr_engine: str,
    omr_exe: Path | None,
    alt_omr_engine: str | None,
    alt_omr_exe: Path | None,
    pdf_dpi: str,
    timeout: int,
    no_auto_vector_ref: bool,
    as_json: bool,
) -> None:
    """Stage 1: Ingest a PDF, MusicXML, or MXL into an immutable job workspace."""
    _, manifest = ingest_job(
        input_file,
        job_dir,
        source_pdf=source_pdf,
        reference_path=reference,
        compare_score=compare_score,
        omr_engine=omr_engine,
        omr_exe=omr_exe,
        alt_omr_engine=alt_omr_engine,
        alt_omr_exe=alt_omr_exe,
        pdf_dpi=int(pdf_dpi),
        timeout=timeout,
        auto_vector_ref=not no_auto_vector_ref,
    )
    _emit(manifest.model_dump(mode="json"), as_json)


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--compare-score", type=click.Path(path_type=Path), default=None)
@click.option("--strict", is_flag=True, help="Exit 4 if blocking quality issues remain.")
@click.option(
    "--fail-on",
    type=click.Choice(["blocker", "warning"]),
    default="blocker",
    show_default=True,
    help="Severity threshold for --strict gating.",
)
@click.option("--json", "as_json", is_flag=True)
def audit(
    job_dir: Path,
    compare_score: Path | None,
    strict: bool,
    fail_on: str,
    as_json: bool,
) -> None:
    """Stage 2: Run deterministic notation, rhythm, reference, and dual-engine audits."""
    ws = JobWorkspace(job_dir)
    report, report_path = audit_job(ws, compare_score=compare_score)
    out = report.model_dump(mode="json")
    out["report_path"] = str(report_path)
    _emit(out, as_json)
    blocking = report.blocker_count if fail_on == "blocker" else (report.blocker_count + report.warning_count)
    if strict and blocking > 0:
        sys.exit(ExitCode.AUDIT_OR_OMR_BLOCKED)


@cli.command("ack")
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--measure", "measure_ordinal", type=int, default=None, help="1-based measure ordinal to acknowledge.")
@click.option("--code", type=str, default=None, help="Audit warning/advisory code (blockers cannot be acknowledged).")
@click.option("--staff", type=str, default=None, help="Optional staff number filter.")
@click.option("--note", type=str, default=None, help="Human/AI review note explaining why the warning matches the source score.")
@click.option("--reviewed-by", default="human", show_default=True)
@click.option("--list", "list_only", is_flag=True, help="List current review acknowledgements.")
@click.option("--clear", "clear_acks", is_flag=True, help="Clear matching (or all) review acknowledgements.")
@click.option("--json", "as_json", is_flag=True)
def ack_cmd(
    job_dir: Path,
    measure_ordinal: int | None,
    code: str | None,
    staff: str | None,
    note: str | None,
    reviewed_by: str,
    list_only: bool,
    clear_acks: bool,
    as_json: bool,
) -> None:
    """Record, list, or clear hash-bound acknowledgements for verified warnings/advisories (never blockers)."""
    ws = JobWorkspace(job_dir)
    if list_only:
        ws.load_manifest()
        ack_file = load_review_acks(ws)
        _emit(ack_file.model_dump(mode="json"), as_json)
        return
    if clear_acks:
        ack_file, ack_path = clear_review_acks_in_job(ws, measure_ordinal=measure_ordinal, code=code)
        audit_rep, _ = audit_job(ws)
        out = ack_file.model_dump(mode="json")
        out["ack_path"] = str(ack_path)
        out["remaining_warnings"] = audit_rep.warning_count
        _emit(out, as_json)
        return
    if measure_ordinal is None or not code or not note:
        raise Score2AudioError(
            ExitCode.INPUT_ERROR,
            "新增複核註記需同時提供 --measure、--code 與 --note（或改用 --list / --clear）。",
        )
    ack_file, ack_path = ack_warning_in_job(
        ws,
        measure_ordinal=measure_ordinal,
        code=code,
        note=note,
        staff=staff,
        reviewed_by=reviewed_by,
    )
    audit_rep, _ = audit_job(ws)
    out = ack_file.model_dump(mode="json")
    out["ack_path"] = str(ack_path)
    out["remaining_warnings"] = audit_rep.warning_count
    out["acknowledged_count"] = audit_rep.acknowledged_count
    _emit(out, as_json)


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--extra-measure", "extra_measures", type=int, multiple=True)
@click.option(
    "--extra-source",
    "extra_source",
    type=click.Choice(["manual", "audio_a2"]),
    default="manual",
    show_default=True,
    help="Label source for --extra-measure items (manual vs audio_a2).",
)
@click.option("--zip", "create_zip", is_flag=True, help="Also create ai-review-pack.zip (no full PDF).")
@click.option("--json", "as_json", is_flag=True)
def pack(
    job_dir: Path,
    musescore: Path | None,
    extra_measures: tuple[int, ...],
    extra_source: str,
    create_zip: bool,
    as_json: bool,
) -> None:
    """Stage 3: Extract suspect measure crops and XML snippets into an issue bundle."""
    ws = JobWorkspace(job_dir)
    bundle, bundle_path, zip_path = pack_job(
        ws,
        musescore_exe=musescore,
        extra_suspect_measures=list(extra_measures) if extra_measures else None,
        extra_measure_source=extra_source,  # type: ignore[arg-type]
        create_zip=create_zip,
    )
    payload = {
        "bundle_path": str(bundle_path),
        "zip_path": str(zip_path) if zip_path else None,
        "total_issues": bundle.total_issues,
        "bindings": bundle.bindings.model_dump(mode="json"),
    }
    _emit(payload, as_json)


@cli.command("apply")
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option(
    "--patch",
    "patch_paths",
    type=click.Path(path_type=Path),
    multiple=True,
    required=True,
    help="Patch JSON path(s); repeat --patch to validate and apply multiple batches atomically.",
)
@click.option(
    "--reference",
    "reference_path",
    type=click.Path(path_type=Path),
    default=None,
    help="Optional independent reading/oracle/reference JSON whose SHA-256 must match bindings.reference_sha256.",
)
@click.option("--min-confidence", type=float, default=0.85, show_default=True)
@click.option("--require-human", is_flag=True, help="Defer all operations to human review.")
@click.option("--no-duration-check", is_flag=True, help="Skip strict measure duration conservation check.")
@click.option("--json", "as_json", is_flag=True)
def apply_cmd(
    job_dir: Path,
    patch_paths: tuple[Path, ...],
    reference_path: Path | None,
    min_confidence: float,
    require_human: bool,
    no_duration_check: bool,
    as_json: bool,
) -> None:
    """Stage 4: Validate and atomically apply one or more score-patch-v1 files (or legacy tempo patch)."""
    ws = JobWorkspace(job_dir)
    rep, rep_path = apply_patches_to_job(
        ws,
        list(patch_paths),
        reference_path=reference_path,
        min_confidence=min_confidence,
        require_human=require_human,
        enforce_duration=not no_duration_check,
    )
    out = rep.model_dump(mode="json")
    out["report_path"] = str(rep_path)
    _emit(out, as_json)
    if rep.status == "rejected":
        sys.exit(ExitCode.INPUT_ERROR)


@cli.command("diff")
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--from", "from_score", default=None, help="Before version (e.g. v001 or file path); defaults to previous version.")
@click.option("--to", "to_score", default=None, help="After version (e.g. v002 or file path); defaults to active version.")
@click.option("--before-midi", type=click.Path(path_type=Path), default=None, help="Optional before-patch MIDI for NoteOn pitch diff.")
@click.option("--after-midi", type=click.Path(path_type=Path), default=None, help="Optional after-patch MIDI for NoteOn pitch diff.")
@click.option("--panel", "build_panel", is_flag=True, help="Generate 3-way (source / before / after) HTML verification panel.")
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--json", "as_json", is_flag=True)
def diff_cmd(
    job_dir: Path,
    from_score: str | None,
    to_score: str | None,
    before_midi: Path | None,
    after_midi: Path | None,
    build_panel: bool,
    musescore: Path | None,
    as_json: bool,
) -> None:
    """Compare two score versions (pitch/onset/duration diff + optional MIDI diff & 3-way HTML panel)."""
    ws = JobWorkspace(job_dir)
    diff_data, report_path, panel_path = diff_job(
        ws,
        from_score=from_score,
        to_score=to_score,
        before_midi=before_midi,
        after_midi=after_midi,
        build_panel=build_panel,
        musescore_exe=musescore,
    )
    out = dict(diff_data)
    out["report_path"] = str(report_path)
    if panel_path is not None:
        out["panel_path"] = str(panel_path)
    _emit(out, as_json)


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--json", "as_json", is_flag=True)
def semantics(job_dir: Path, as_json: bool) -> None:
    """Stage 5 helper: Export performance semantics summary for AI Pass 2 review."""
    ws = JobWorkspace(job_dir)
    summary, out_path = semantics_job(ws)
    out = summary.model_dump(mode="json")
    out["summary_path"] = str(out_path)
    _emit(out, as_json)


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--format", "fmt", type=click.Choice(["mp3", "wav"]), default="mp3", show_default=True)
@click.option("--tempo", type=int, default=88, show_default=True)
@click.option("--strict/--no-strict", default=True, show_default=True)
@click.option(
    "--fail-on",
    type=click.Choice(["blocker", "warning"]),
    default="blocker",
    show_default=True,
    help="Severity threshold for --strict gating.",
)
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--ffmpeg", type=click.Path(path_type=Path), default=None)
@click.option("--oracle", type=click.Path(path_type=Path), default=None)
@click.option("--reference-audio", type=click.Path(path_type=Path), default=None)
@click.option("--timeout", type=int, default=300)
@click.option("--json", "as_json", is_flag=True)
def render(
    job_dir: Path,
    fmt: str,
    tempo: int,
    strict: bool,
    fail_on: str,
    musescore: Path | None,
    ffmpeg: Path | None,
    oracle: Path | None,
    reference_audio: Path | None,
    timeout: int,
    as_json: bool,
) -> None:
    """Stage 6: Run audit gate, MIDI preflight, MuseScore audio export, and verification."""
    ws = JobWorkspace(job_dir)
    vrep, rep_path = render_and_verify_job(
        ws,
        fmt=fmt,
        fallback_tempo=tempo,
        strict=strict,
        fail_on=fail_on,
        musescore_exe=musescore,
        ffmpeg_exe=ffmpeg,
        oracle_path=oracle,
        reference_audio=reference_audio,
        timeout=timeout,
    )
    out = vrep.model_dump(mode="json")
    out["report_path"] = str(rep_path)
    _emit(out, as_json)
    if vrep.exit_code != ExitCode.OK:
        sys.exit(vrep.exit_code)


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--out", "out_html", type=click.Path(path_type=Path), default=None)
@click.option("--patch", "patch_path", type=click.Path(path_type=Path), default=None)
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
def panel(job_dir: Path, out_html: Path | None, patch_path: Path | None, musescore: Path | None) -> None:
    """Build standalone zero-network HTML panel for side-by-side & AI patch review."""
    ws = JobWorkspace(job_dir)
    dest = panel_job(ws, out_html=out_html, patch_path=patch_path, musescore_exe=musescore)
    click.echo(str(dest))


@cli.command()
@click.argument("job_dir", type=click.Path(path_type=Path))
@click.option("--format", "fmt", type=click.Choice(["mp3", "wav"]), default="mp3")
@click.option("--tempo", type=int, default=88)
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--ffmpeg", type=click.Path(path_type=Path), default=None)
@click.option("--oracle", type=click.Path(path_type=Path), default=None)
@click.option("--reference-audio", type=click.Path(path_type=Path), default=None)
@click.option("--min-confidence", type=float, default=0.85)
@click.option("--wait-seconds", type=int, default=1800)
def watch(
    job_dir: Path,
    fmt: str,
    tempo: int,
    musescore: Path | None,
    ffmpeg: Path | None,
    oracle: Path | None,
    reference_audio: Path | None,
    min_confidence: float,
    wait_seconds: int,
) -> None:
    """Watch job inbox/ for score-patch.json or confirmed.musicxml and auto-resume."""
    ws = JobWorkspace(job_dir)
    rc, result = watch_job(
        ws,
        fmt=fmt,
        fallback_tempo=tempo,
        musescore_exe=musescore,
        ffmpeg_exe=ffmpeg,
        oracle_path=oracle,
        reference_audio=reference_audio,
        min_confidence=min_confidence,
        wait_seconds=wait_seconds,
    )
    click.echo(json.dumps(result, ensure_ascii=False, indent=2))
    sys.exit(rc)


@cli.command("run")
@click.argument("input_file", type=click.Path(path_type=Path))
@click.option("--out", "out_root", type=click.Path(path_type=Path), default=Path("score2audio-output"))
@click.option("--format", "fmt", type=click.Choice(["mp3", "wav"]), default="mp3")
@click.option("--tempo", type=int, default=88)
@click.option("--audiveris", type=click.Path(path_type=Path), default=None)
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--ffmpeg", type=click.Path(path_type=Path), default=None)
@click.option("--pdf-dpi", type=click.Choice(["300", "350", "400"]), default="300")
@click.option("--reference-counts", "reference", type=click.Path(path_type=Path), default=None)
@click.option("--source-pdf", type=click.Path(path_type=Path), default=None)
@click.option("--compare-score", type=click.Path(path_type=Path), default=None)
@click.option("--review-only", is_flag=True)
@click.option("--strict", is_flag=True)
@click.option("--timeout", type=int, default=600)
@click.option("--json", "as_json", is_flag=True)
def run_oneshot(
    input_file: Path,
    out_root: Path,
    fmt: str,
    tempo: int,
    audiveris: Path | None,
    musescore: Path | None,
    ffmpeg: Path | None,
    pdf_dpi: str,
    reference: Path | None,
    source_pdf: Path | None,
    compare_score: Path | None,
    review_only: bool,
    strict: bool,
    timeout: int,
    as_json: bool,
) -> None:
    """One-shot deterministic pipeline (ingest -> audit -> optional render/verify)."""
    job_dir = out_root / new_job_id()
    ws, _ = ingest_job(
        input_file,
        job_dir,
        source_pdf=source_pdf,
        reference_path=reference,
        compare_score=compare_score,
        omr_exe=audiveris,
        pdf_dpi=int(pdf_dpi),
        timeout=timeout,
        auto_vector_ref=False,
    )
    if review_only:
        rep, rep_path = audit_job(ws)
        if as_json:
            payload = rep.model_dump(mode="json")
            payload["report_path"] = str(rep_path)
            click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            click.echo(str(rep_path))
        if strict and rep.quality_issue_count > 0:
            sys.exit(ExitCode.AUDIT_OR_OMR_BLOCKED)
        return

    vrep, rep_path = render_and_verify_job(
        ws,
        fmt=fmt,
        fallback_tempo=tempo,
        strict=strict,
        musescore_exe=musescore,
        ffmpeg_exe=ffmpeg,
        timeout=timeout,
    )
    if as_json:
        payload = vrep.model_dump(mode="json")
        payload["report_path"] = str(rep_path)
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    elif vrep.audio_path:
        audio_abs = ws.resolve_internal(vrep.audio_path)
        click.echo(str(audio_abs))
    else:
        click.echo(vrep.error or vrep.status, err=True)
    if vrep.exit_code != ExitCode.OK:
        sys.exit(vrep.exit_code)


@cli.command()
@click.option("--port", type=int, default=8765, show_default=True, help="Localhost port (0 for random free port).")
@click.option(
    "--workspace",
    "workspace_root",
    type=click.Path(path_type=Path),
    default=None,
    help="Directory to store GUI job workspaces (defaults to ./score2audio-gui-jobs).",
)
@click.option("--no-open", is_flag=True, help="Start local server without automatically opening a browser tab.")
@click.option("--musescore", type=click.Path(path_type=Path), default=None)
@click.option("--audiveris", type=click.Path(path_type=Path), default=None)
@click.option("--ffmpeg", type=click.Path(path_type=Path), default=None)
def gui(
    port: int,
    workspace_root: Path | None,
    no_open: bool,
    musescore: Path | None,
    audiveris: Path | None,
    ffmpeg: Path | None,
) -> None:
    """Launch the local-first Score2Audio v2 Studio GUI in your default browser (127.0.0.1 only)."""
    from score2audio.ui.gui_server import serve_gui

    serve_gui(
        workspace_root=workspace_root,
        port=port,
        open_browser=not no_open,
        musescore_exe=musescore,
        audiveris_exe=audiveris,
        ffmpeg_exe=ffmpeg,
    )


@cli.command()
@click.argument("kind", type=click.Choice(["patch", "bundle", "audit", "verification", "reading"]))
def schema(kind: str) -> None:
    """Print JSON Schema for Score2Audio v2 data contracts."""
    mapping = {
        "patch": ScorePatchV1,
        "bundle": IssueBundleV1,
        "audit": AuditReport,
        "verification": VerificationReport,
        "reading": oracle_builder.Reading,
    }
    click.echo(json.dumps(mapping[kind].model_json_schema(), ensure_ascii=False, indent=2))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    try:
        cli.main(args=argv, standalone_mode=False)
        return ExitCode.OK
    except Score2AudioError as exc:
        click.echo(exc.message, err=True)
        return exc.code
    except click.exceptions.Exit as exc:
        return int(exc.exit_code)
    except click.ClickException as exc:
        exc.show()
        return ExitCode.INPUT_ERROR
    except KeyboardInterrupt:
        return ExitCode.CANCELLED


if __name__ == "__main__":
    sys.exit(main())
