"""High-level Score2Audio v2 pipeline orchestrator shared by CLI and MCP server."""
from __future__ import annotations

from collections import Counter
import copy
from fractions import Fraction
import json
from pathlib import Path
import shutil
import time
from typing import Literal
from xml.etree import ElementTree as ET

from score2audio.adapters.ffmpeg import FFmpegAdapter
from score2audio.adapters.musescore import MuseScoreAdapter, validate_audio_file, validate_midi_file
from score2audio.adapters.omr import build_omr_adapter
from score2audio.audit.compare import compare_scores
from score2audio.audit.rules import (
    assign_issue_ids,
    inspect_measure_underfills,
    inspect_measure_duration_overflows,
    inspect_measure_timeline_corruption,
    inspect_quality,
    inspect_register_and_texture,
    inspect_repeats_and_endings,
    inspect_rhythm,
)
from score2audio.audit.semantics import summarize_semantics
from score2audio.audit.vector_ref import extract_vector_reference
from score2audio.bundle.packer import build_issue_bundle
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import (
    AuditReport,
    Issue,
    IssueBundleV1,
    JobManifest,
    PatchApplyReport,
    ReviewAckEntry,
    ReviewAckFile,
    ScorePatchV1,
    SemanticsSummary,
    VerificationReport,
)
from score2audio.patch.engine import apply_patch_bytes
from score2audio.ui.panel_builder import build_offline_panel
from score2audio.verify.audio_compare import compare_audio_files, extract_suspect_candidate_ranges
from score2audio.verify.midi_oracle import (
    MeasureLocalizationUnavailable,
    diagnose_midi_anomalies,
    map_seconds_to_measures,
    read_midi,
    source_expression_issues,
    summarize_midi,
)
from score2audio.verify.score_diff import diff_scores
from score2audio.workspace import (
    JobWorkspace,
    read_json_limited,
    sha256_bytes,
    sha256_file,
    utc_now_iso,
    write_json_atomic,
)
from score2audio.xml_score import (
    apply_fallback_tempo,
    expected_playback_quarters,
    expected_sounding_note_ons,
    iter_measure_states,
    read_score_file,
    serialize_score,
    validate_pdf_input,
)


def ingest_job(
    input_path: Path,
    job_dir: Path,
    *,
    source_pdf: Path | None = None,
    reference_path: Path | None = None,
    compare_score: Path | None = None,
    omr_engine: str = "audiveris",
    omr_exe: str | Path | None = None,
    alt_omr_engine: str | None = None,
    alt_omr_exe: str | Path | None = None,
    pdf_dpi: int = 300,
    timeout: int = 600,
    auto_vector_ref: bool = True,
) -> tuple[JobWorkspace, JobManifest]:
    """Stage 1: Ingest PDF/MusicXML/MXL into an immutable job workspace."""
    src = Path(input_path)
    if not src.is_file() or src.stat().st_size == 0:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"輸入檔不存在或為空：{src}")
    ext = src.suffix.lower()
    if ext not in (".pdf", ".musicxml", ".xml", ".mxl"):
        raise Score2AudioError(ExitCode.INPUT_ERROR, "輸入檔須為 .pdf、.musicxml、.xml 或 .mxl。")

    is_pdf = ext == ".pdf"
    if is_pdf:
        validate_pdf_input(src)
        if source_pdf is not None:
            raise Score2AudioError(ExitCode.INPUT_ERROR, "--source-pdf 只用於 MusicXML 輸入。")
        effective_pdf = src.resolve()
    else:
        effective_pdf = source_pdf.resolve() if source_pdf else None
        if effective_pdf is not None:
            validate_pdf_input(effective_pdf)

    if reference_path is not None and not Path(reference_path).is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到對照檔：{reference_path}")

    ws = JobWorkspace(job_dir)
    source_kind = "pdf" if is_pdf else ("mxl" if ext == ".mxl" else "musicxml")
    manifest = ws.create(
        source_input=src,
        source_kind=source_kind,
        pdf_path=effective_pdf,
        reference_path=Path(reference_path) if reference_path else None,
    )

    # Auto-extract vector reference if PDF and no reference supplied
    if effective_pdf is not None and manifest.reference_path is None and auto_vector_ref:
        try:
            ref_data = extract_vector_reference(effective_pdf)
            ref_out = write_json_atomic(ws.root / "reference.vector.json", ref_data)
            manifest.reference_path = str(ref_out.relative_to(ws.root))
            manifest.reference_sha256 = sha256_file(ref_out)
        except (Score2AudioError, ValueError, OSError):
            # Scanned or unsupported vector layout; degrade cleanly without failing ingest.
            pass

    # Primary OMR if PDF
    score_source = src
    if is_pdf:
        adapter = build_omr_adapter(omr_engine, omr_exe)
        omr_dir = ws.root / f"omr-{adapter.name}"
        score_source = adapter.transcribe(effective_pdf, omr_dir, dpi=pdf_dpi, timeout=timeout)

    root, ns, _ = read_score_file(score_source)
    recognized_bytes = serialize_score(root, ns)
    ver_path, ver_sha = ws.save_version(manifest, recognized_bytes, label="recognized")
    manifest.recognized_musicxml = str(ver_path.relative_to(ws.root))
    manifest.recognized_sha256 = ver_sha

    # Optional secondary OMR or user-supplied comparison score
    alt_source: Path | None = None
    if compare_score is not None:
        alt_source = Path(compare_score)
    elif is_pdf and alt_omr_engine:
        alt_adapter = build_omr_adapter(alt_omr_engine, alt_omr_exe)
        alt_dir = ws.root / f"omr-alt-{alt_adapter.name}"
        alt_source = alt_adapter.transcribe(effective_pdf, alt_dir, dpi=pdf_dpi, timeout=timeout)

    if alt_source is not None:
        alt_root, alt_ns, _ = read_score_file(alt_source)
        alt_bytes = serialize_score(alt_root, alt_ns)
        alt_target = ws.versions_dir / "alt-engine.musicxml"
        with alt_target.open("xb") as f:
            f.write(alt_bytes)
        manifest.alt_musicxml = str(alt_target.relative_to(ws.root))
        manifest.alt_sha256 = sha256_file(alt_target)

    ws.save_manifest(manifest)
    return ws, manifest


def _measure_xml_sha256(measure_el: ET.Element) -> str:
    return sha256_bytes(ET.tostring(measure_el, encoding="utf-8"))


def load_review_acks(ws: JobWorkspace) -> ReviewAckFile:
    """Load persisted review acknowledgements for a job workspace, if present."""
    if not ws.review_ack_path.is_file():
        return ReviewAckFile()
    raw = read_json_limited(ws.review_ack_path, max_bytes=1_000_000)
    return ReviewAckFile.model_validate(raw)


def _collect_raw_audit_issues(
    ws: JobWorkspace,
    manifest: JobManifest,
    root: ET.Element,
    ns: str,
    *,
    compare_score: Path | None = None,
) -> tuple[list[Issue], bool, bool, Path | None, Path | None]:
    pdf_path = ws.resolve_rel(manifest.pdf_path, allow_external=True)
    ref_path = ws.resolve_rel(manifest.reference_path, allow_external=True)

    q_res = inspect_quality(root, ns, reference_path=ref_path, source_pdf=pdf_path)
    issues = list(q_res.issues)
    issues.extend(inspect_repeats_and_endings(root, ns))
    issues.extend(inspect_measure_underfills(root, ns))
    issues.extend(inspect_measure_duration_overflows(root, ns))
    issues.extend(inspect_measure_timeline_corruption(root, ns))
    issues.extend(inspect_register_and_texture(root, ns))

    alt_path = Path(compare_score) if compare_score else ws.resolve_internal(manifest.alt_musicxml)
    alt_compared = False
    if alt_path is not None and alt_path.is_file():
        alt_root, alt_ns, _ = read_score_file(alt_path)
        issues.extend(compare_scores(root, ns, alt_root, alt_ns))
        alt_compared = True

    return issues, q_res.reference_compared, alt_compared, pdf_path, ref_path


def ack_warning_in_job(
    ws: JobWorkspace,
    *,
    measure_ordinal: int,
    code: str,
    note: str,
    staff: str | None = None,
    reviewed_by: str = "human",
) -> tuple[ReviewAckFile, Path]:
    """Record a hash-bound acknowledgement for a verified warning/advisory (strictly forbids silencing blockers)."""
    clean_note = note.strip()
    if len(clean_note) < 2:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "複核註記說明（--note）至少需 2 個字元。")
    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    if score_path is None or not score_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有有效的 active MusicXML。")

    root, ns, measure_count = read_score_file(score_path)
    if not 1 <= measure_ordinal <= measure_count:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"小節序號超出範圍：{measure_ordinal}（全曲共 {measure_count} 小節）。")

    raw_issues, _, _, _, _ = _collect_raw_audit_issues(ws, manifest, root, ns)
    matches = [
        i
        for i in raw_issues
        if i.measure_ordinal == measure_ordinal
        and i.code == code
        and (staff is None or i.staff == staff)
    ]
    if not matches:
        raise Score2AudioError(
            ExitCode.INPUT_ERROR,
            f"第 {measure_ordinal} 小節目前沒有可註記的 {code} 警告或建議項目。",
        )
    if any(i.severity == "blocker" for i in matches):
        raise Score2AudioError(
            ExitCode.INPUT_ERROR,
            f"嚴格禁止註記靜音 blocker 級別問題（第 {measure_ordinal} 小節 {code}）；請透過補丁或人工校譜修正。",
        )

    states = iter_measure_states(root, ns)
    m_sha = _measure_xml_sha256(states[measure_ordinal - 1].element)
    eff_staff = staff if staff is not None else matches[0].staff

    ack_file = load_review_acks(ws)
    new_entry = ReviewAckEntry(
        measure_ordinal=measure_ordinal,
        code=code,
        staff=eff_staff,
        measure_xml_sha256=m_sha,
        note=clean_note,
        reviewed_by=reviewed_by.strip() or "human",
        created_at_utc=utc_now_iso(),
    )
    kept = [
        e
        for e in ack_file.entries
        if not (e.measure_ordinal == measure_ordinal and e.code == code and e.staff == eff_staff)
    ]
    kept.append(new_entry)
    ack_file = ReviewAckFile(entries=kept)
    out_path = write_json_atomic(ws.review_ack_path, ack_file)
    return ack_file, out_path


def clear_review_acks_in_job(
    ws: JobWorkspace,
    *,
    measure_ordinal: int | None = None,
    code: str | None = None,
) -> tuple[ReviewAckFile, Path]:
    """Remove matching review acknowledgements (or all if no filters specified)."""
    ws.load_manifest()
    ack_file = load_review_acks(ws)
    if measure_ordinal is None and code is None:
        kept: list[ReviewAckEntry] = []
    else:
        kept = [
            e
            for e in ack_file.entries
            if not (
                (measure_ordinal is None or e.measure_ordinal == measure_ordinal)
                and (code is None or e.code == code)
            )
        ]
    ack_file = ReviewAckFile(entries=kept)
    out_path = write_json_atomic(ws.review_ack_path, ack_file)
    return ack_file, out_path


def audit_job(
    ws: JobWorkspace,
    *,
    compare_score: Path | None = None,
) -> tuple[AuditReport, Path]:
    """Stage 2: Run deterministic quality, rhythm, vector-reference, and dual-engine audits."""
    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    if score_path is None or not score_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有有效的 active MusicXML。")

    root, ns, measure_count = read_score_file(score_path)
    raw_issues, ref_compared, alt_compared, pdf_path, ref_path = _collect_raw_audit_issues(
        ws, manifest, root, ns, compare_score=compare_score
    )

    acks = load_review_acks(ws)
    active_issues: list[Issue] = []
    acknowledged: list[dict] = []
    if acks.entries:
        measure_hashes = {
            st.ordinal: _measure_xml_sha256(st.element)
            for st in iter_measure_states(root, ns)
        }
        for issue in raw_issues:
            matched_ack: ReviewAckEntry | None = None
            # Security invariant: blockers can NEVER be acknowledged/silenced.
            if issue.severity != "blocker" and issue.measure_ordinal is not None:
                cur_sha = measure_hashes.get(issue.measure_ordinal)
                for entry in acks.entries:
                    if (
                        entry.measure_ordinal == issue.measure_ordinal
                        and entry.code == issue.code
                        and (entry.staff is None or entry.staff == issue.staff)
                        and entry.measure_xml_sha256 == cur_sha
                    ):
                        matched_ack = entry
                        break
            if matched_ack is not None:
                rec = issue.model_dump(mode="json")
                rec["ack_note"] = matched_ack.note
                rec["reviewed_by"] = matched_ack.reviewed_by
                rec["acknowledged_at_utc"] = matched_ack.created_at_utc
                rec["measure_xml_sha256"] = matched_ack.measure_xml_sha256
                acknowledged.append(rec)
            else:
                active_issues.append(issue)
    else:
        active_issues = raw_issues

    needs_preflight, advisories = inspect_rhythm(root, ns)
    assign_issue_ids(active_issues, prefix="ISS")
    assign_issue_ids(advisories, prefix="ADV")

    blocker_count = sum(1 for i in active_issues if i.severity == "blocker")
    warning_count = sum(1 for i in active_issues if i.severity == "warning")
    report = AuditReport(
        score_path=str(score_path),
        score_sha256=sha256_file(score_path),
        pdf_sha256=sha256_file(pdf_path) if (pdf_path and pdf_path.is_file()) else None,
        reference_sha256=sha256_file(ref_path) if (ref_path and ref_path.is_file()) else None,
        measure_count=measure_count,
        reference_compared=ref_compared,
        alt_engine_compared=alt_compared,
        needs_rhythm_preflight=needs_preflight,
        quality_issues=active_issues,
        rhythm_advisories=advisories,
        acknowledged_issues=acknowledged,
        quality_issue_count=len(active_issues),
        blocker_count=blocker_count,
        warning_count=warning_count,
        acknowledged_count=len(acknowledged),
    )
    out_path = write_json_atomic(ws.audits_dir / f"audit-v{manifest.version:03d}.json", report)
    manifest.latest_audit_report = str(out_path.relative_to(ws.root))
    manifest.latest_audit_sha256 = sha256_file(out_path)
    manifest.state = "AUDITED"
    ws.save_manifest(manifest)
    return report, out_path


def _find_omr_archive(ws: JobWorkspace) -> Path | None:
    omr_dir = ws.root / "omr-audiveris"
    if not omr_dir.is_dir():
        return None
    for cand in sorted(omr_dir.glob("*.omr")):
        if cand.is_file() and not cand.is_symlink():
            return cand
    return None


def pack_job(
    ws: JobWorkspace,
    *,
    musescore_exe: str | Path | None = None,
    extra_suspect_measures: list[int] | None = None,
    extra_measure_source: Literal["manual", "audio_a2"] = "manual",
    previous_score_path: Path | None = None,
    create_zip: bool = False,
) -> tuple[IssueBundleV1, Path, Path | None]:
    """Stage 3: Build minimal-disclosure issue bundle (measure crops + XML snippets)."""
    manifest = ws.load_manifest()
    if not manifest.latest_audit_report:
        audit_report, audit_path = audit_job(ws)
        manifest = ws.load_manifest()
    else:
        audit_path = ws.resolve_internal(manifest.latest_audit_report)
        assert audit_path is not None
        audit_report = AuditReport.model_validate(read_json_limited(audit_path))

    score_path = ws.resolve_internal(manifest.active_musicxml)
    assert score_path is not None
    bundle_dir = ws.bundles_dir / f"bundle-v{manifest.version:03d}"
    if bundle_dir.exists():
        bundle_dir = ws.bundles_dir / f"bundle-v{manifest.version:03d}-{int(time.time())}"

    bundle, bundle_path, zip_path = build_issue_bundle(
        job_id=manifest.job_id,
        score_path=score_path,
        audit_report=audit_report,
        audit_report_sha256=sha256_file(audit_path),
        out_dir=bundle_dir,
        pdf_path=ws.resolve_rel(manifest.pdf_path, allow_external=True),
        alt_score_path=ws.resolve_internal(manifest.alt_musicxml),
        omr_archive_path=_find_omr_archive(ws),
        previous_score_path=previous_score_path,
        musescore_exe=musescore_exe,
        extra_suspect_measures=extra_suspect_measures,
        extra_measure_source=extra_measure_source,
        create_zip=create_zip,
    )
    manifest.latest_bundle = str(bundle_path.relative_to(ws.root))
    manifest.state = "BUNDLED"
    ws.save_manifest(manifest)
    return bundle, bundle_path, zip_path


def apply_patch_to_job(
    ws: JobWorkspace,
    patch_path: Path,
    *,
    reference_path: Path | None = None,
    min_confidence: float = 0.85,
    require_human: bool = False,
    enforce_duration: bool = True,
) -> tuple[PatchApplyReport, Path]:
    """Stage 4: Validate and atomically apply a declarative patch to produce a new score version."""
    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    if score_path is None or not score_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有 active MusicXML。")

    effective_ref = reference_path.resolve() if reference_path is not None else ws.resolve_rel(
        manifest.reference_path, allow_external=True
    )
    if reference_path is not None and not effective_ref.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到指定的對照／盲讀檔：{reference_path}")

    raw_patch = read_json_limited(patch_path, max_bytes=4_000_000)
    new_bytes, apply_report = apply_patch_bytes(
        score_path.read_bytes(),
        raw_patch,
        pdf_path=ws.resolve_rel(manifest.pdf_path, allow_external=True),
        reference_path=effective_ref,
        require_reference_binding=reference_path is not None,
        audit_report_sha256=manifest.latest_audit_sha256,
        min_confidence=min_confidence,
        require_human=require_human,
        enforce_duration_conservation=enforce_duration,
    )

    round_num = manifest.ai_patch_rounds + 1
    saved_patch = ws.patches_dir / f"patch-r{round_num:03d}.json"
    write_json_atomic(saved_patch, raw_patch)

    if new_bytes is not None and apply_report.status == "applied":
        out_path, out_sha = ws.save_version(manifest, new_bytes, label=f"patched-r{round_num:03d}")
        apply_report.output_musicxml = str(out_path.relative_to(ws.root))
        apply_report.output_musicxml_sha256 = out_sha
        diff_data = diff_scores(score_path, out_path)
        diff_out = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-diff.json", diff_data)
        apply_report.diff_report = str(diff_out.relative_to(ws.root))
        apply_report.changed_measures = list(diff_data["changed_measures"])
        apply_report.diff_summary = dict(diff_data["summary"])
        manifest.ai_patch_rounds = round_num
        manifest.state = (
            "NEEDS_HUMAN_REVIEW"
            if (apply_report.deferred_operation_ids or apply_report.questions_for_human)
            else "PATCH_VALIDATED"
        )
    elif apply_report.status == "deferred_to_human":
        manifest.state = "NEEDS_HUMAN_REVIEW"

    report_path = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-report.json", apply_report)
    ws.save_manifest(manifest)
    return apply_report, report_path


def apply_patches_to_job(
    ws: JobWorkspace,
    patch_paths: list[Path],
    *,
    reference_path: Path | None = None,
    min_confidence: float = 0.85,
    require_human: bool = False,
    enforce_duration: bool = True,
) -> tuple[PatchApplyReport, Path]:
    """Validate and atomically apply one or more patch files sequentially against the active score."""
    if not patch_paths:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "至少須提供一份補丁檔案。")
    if len(patch_paths) == 1:
        return apply_patch_to_job(
            ws,
            patch_paths[0],
            reference_path=reference_path,
            min_confidence=min_confidence,
            require_human=require_human,
            enforce_duration=enforce_duration,
        )

    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    if score_path is None or not score_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有 active MusicXML。")

    effective_ref = reference_path.resolve() if reference_path is not None else ws.resolve_rel(
        manifest.reference_path, allow_external=True
    )
    if reference_path is not None and not effective_ref.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到指定的對照／盲讀檔：{reference_path}")

    initial_bytes = score_path.read_bytes()
    initial_sha = sha256_bytes(initial_bytes)
    cur_bytes = initial_bytes
    pdf_resolved = ws.resolve_rel(manifest.pdf_path, allow_external=True)

    raw_patches: list[dict] = []
    applied_ids: list[str] = []
    deferred_ids: list[str] = []
    questions = []
    all_errors: list[str] = []
    seen_voice_replaces: dict[tuple[int, str], str] = {}
    any_applied = False

    for batch_idx, p_path in enumerate(patch_paths, 1):
        raw_patch = read_json_limited(p_path, max_bytes=4_000_000)
        raw_patches.append(raw_patch)

        # Cross-batch duplicate (measure, voice) replace_measure_voice guard
        for raw_op in raw_patch.get("operations", []) if isinstance(raw_patch, dict) else []:
            if not isinstance(raw_op, dict) or raw_op.get("op") != "replace_measure_voice":
                continue
            conf = raw_op.get("confidence", 0.0)
            if require_human or (isinstance(conf, (int, float)) and conf < min_confidence):
                continue
            tgt = raw_op.get("target") or {}
            if isinstance(tgt, dict) and tgt.get("measure") is not None:
                v_key = (int(tgt["measure"]), str(tgt.get("voice") or "1").strip())
                op_id = str(raw_op.get("id") or f"batch{batch_idx}")
                if v_key in seen_voice_replaces:
                    all_errors.append(
                        f"[batch {batch_idx}:{op_id}] 跨批次重複以 replace_measure_voice 覆寫第 {v_key[0]} 小節聲線 {v_key[1]}"
                        f"（前次操作：{seen_voice_replaces[v_key]}）；請合併為單一操作避免後者覆寫前者。"
                    )
                else:
                    seen_voice_replaces[v_key] = f"batch {batch_idx}:{op_id}"

        if all_errors:
            break

        next_bytes, rep = apply_patch_bytes(
            cur_bytes,
            raw_patch,
            pdf_path=pdf_resolved,
            reference_path=effective_ref,
            require_reference_binding=reference_path is not None,
            audit_report_sha256=manifest.latest_audit_sha256,
            accepted_base_sha256s={initial_sha},
            min_confidence=min_confidence,
            require_human=require_human,
            enforce_duration_conservation=enforce_duration,
        )
        questions.extend(rep.questions_for_human)
        deferred_ids.extend(rep.deferred_operation_ids)
        if rep.status == "rejected":
            all_errors.extend(f"[batch {batch_idx}:{p_path.name}] {err}" for err in rep.errors)
            break
        if next_bytes is not None and rep.status == "applied":
            cur_bytes = next_bytes
            applied_ids.extend(rep.applied_operation_ids)
            any_applied = True

    batch_sha = sha256_bytes(
        json.dumps(raw_patches, sort_keys=True, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
    round_num = manifest.ai_patch_rounds + 1
    for b_idx, raw_p in enumerate(raw_patches, 1):
        write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-b{b_idx:02d}.json", raw_p)

    if all_errors:
        combined = PatchApplyReport(
            status="rejected",
            patch_sha256=batch_sha,
            base_musicxml_sha256=initial_sha,
            errors=all_errors,
            questions_for_human=questions,
        )
        report_path = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-report.json", combined)
        ws.save_manifest(manifest)
        return combined, report_path

    if not any_applied:
        combined = PatchApplyReport(
            status="deferred_to_human",
            patch_sha256=batch_sha,
            base_musicxml_sha256=initial_sha,
            deferred_operation_ids=deferred_ids,
            questions_for_human=questions,
        )
        manifest.state = "NEEDS_HUMAN_REVIEW"
        report_path = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-report.json", combined)
        ws.save_manifest(manifest)
        return combined, report_path

    out_path, out_sha = ws.save_version(manifest, cur_bytes, label=f"patched-r{round_num:03d}")
    diff_data = diff_scores(score_path, out_path)
    diff_out = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-diff.json", diff_data)
    combined = PatchApplyReport(
        status="applied",
        patch_sha256=batch_sha,
        base_musicxml_sha256=initial_sha,
        output_musicxml=str(out_path.relative_to(ws.root)),
        output_musicxml_sha256=out_sha,
        applied_operation_ids=applied_ids,
        deferred_operation_ids=deferred_ids,
        questions_for_human=questions,
        diff_report=str(diff_out.relative_to(ws.root)),
        changed_measures=list(diff_data["changed_measures"]),
        diff_summary=dict(diff_data["summary"]),
    )
    manifest.ai_patch_rounds = round_num
    manifest.state = "NEEDS_HUMAN_REVIEW" if (deferred_ids or questions) else "PATCH_VALIDATED"
    report_path = write_json_atomic(ws.patches_dir / f"patch-r{round_num:03d}-report.json", combined)
    ws.save_manifest(manifest)
    return combined, report_path


def _resolve_version_spec(ws: JobWorkspace, spec: str | Path | None) -> Path | None:
    if spec is None:
        return None
    raw = str(spec).strip()
    if not raw:
        return None
    # Allow shorthand version specifiers like "1", "v1", "v001"
    stripped = raw.lower().lstrip("v")
    if stripped.isdigit():
        ver_num = int(stripped)
        matches = sorted(ws.versions_dir.glob(f"v{ver_num:03d}-*.musicxml"))
        if matches:
            return matches[0]
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到版本 v{ver_num:03d} 的樂譜檔案。")
    p = Path(raw)
    if p.is_file():
        return p.resolve()
    internal = ws.resolve_internal(raw)
    if internal is not None and internal.is_file():
        return internal
    raise Score2AudioError(ExitCode.INPUT_ERROR, f"找不到指定的比對樂譜：{spec}")


def diff_job(
    ws: JobWorkspace,
    *,
    from_score: str | Path | None = None,
    to_score: str | Path | None = None,
    before_midi: Path | None = None,
    after_midi: Path | None = None,
    build_panel: bool = False,
    musescore_exe: str | Path | None = None,
) -> tuple[dict, Path, Path | None]:
    """Compare two score versions (default: previous version -> active) with optional MIDI diff & 3-way HTML panel."""
    manifest = ws.load_manifest()
    to_path = _resolve_version_spec(ws, to_score) if to_score is not None else ws.resolve_internal(manifest.active_musicxml)
    if to_path is None or not to_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有有效的目標 MusicXML。")

    if from_score is not None:
        from_path = _resolve_version_spec(ws, from_score)
    else:
        versions = sorted(ws.versions_dir.glob("v[0-9][0-9][0-9]-*.musicxml"))
        prev_candidates = [v for v in versions if v.resolve() != to_path.resolve()]
        if prev_candidates:
            from_path = prev_candidates[-1]
        else:
            from_path = ws.resolve_internal(manifest.recognized_musicxml)
    if from_path is None or not from_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "找不到可供比對的前一版本 MusicXML。")

    diff_data = diff_scores(
        from_path,
        to_path,
        before_midi=before_midi,
        after_midi=after_midi,
    )
    out_path = write_json_atomic(ws.audits_dir / f"diff-v{manifest.version:03d}.json", diff_data)

    panel_path: Path | None = None
    if build_panel and diff_data["changed_measures"]:
        pdf_path = ws.resolve_rel(manifest.pdf_path, allow_external=True)
        empty_audit = AuditReport(
            score_path=str(to_path),
            score_sha256=sha256_file(to_path),
            pdf_sha256=sha256_file(pdf_path) if (pdf_path and pdf_path.is_file()) else None,
            reference_sha256=manifest.reference_sha256,
            measure_count=diff_data["after_measure_count"],
        )
        bundle_dir = ws.bundles_dir / f"diff-v{manifest.version:03d}-{int(time.time())}"
        bundle, bundle_path, _ = build_issue_bundle(
            job_id=manifest.job_id,
            score_path=to_path,
            audit_report=empty_audit,
            audit_report_sha256=sha256_file(out_path),
            out_dir=bundle_dir,
            pdf_path=pdf_path,
            alt_score_path=ws.resolve_internal(manifest.alt_musicxml),
            omr_archive_path=_find_omr_archive(ws),
            previous_score_path=from_path,
            musescore_exe=musescore_exe,
            extra_suspect_measures=diff_data["changed_measures"],
            extra_measure_source="manual",
            create_zip=False,
        )
        panel_path = build_offline_panel(
            bundle=bundle,
            bundle_dir=bundle_path.parent,
            out_html=ws.root / f"diff-review-v{manifest.version:03d}.html",
            diff_report=diff_data,
        )

    return diff_data, out_path, panel_path


def semantics_job(ws: JobWorkspace) -> tuple[SemanticsSummary, Path]:
    """Stage 5 helper: Produce structured performance semantics summary for AI Pass 2."""
    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    if score_path is None or not score_path.is_file():
        raise Score2AudioError(ExitCode.INPUT_ERROR, "工作目錄沒有 active MusicXML。")
    root, ns, _ = read_score_file(score_path)
    summary = summarize_semantics(root, ns, score_sha256=sha256_file(score_path))
    pdf = ws.resolve_rel(manifest.pdf_path, allow_external=True)
    if pdf and pdf.is_file() and manifest.pdf_sha256:
        from score2audio.audit.source_marks import review_source
        if sha256_file(pdf) == manifest.pdf_sha256:
            summary.source_review = review_source(pdf, summary)
        else:
            summary.source_review = {"status": "pdf_hash_mismatch"}
    out_path = write_json_atomic(ws.audits_dir / f"semantics-v{manifest.version:03d}.json", summary)
    manifest.state = "SEMANTIC_REVIEWED"
    ws.save_manifest(manifest)
    return summary, out_path


def render_and_verify_job(
    ws: JobWorkspace,
    *,
    fmt: str = "mp3",
    fallback_tempo: int = 88,
    strict: bool = True,
    fail_on: str = "blocker",
    musescore_exe: str | Path | None = None,
    ffmpeg_exe: str | Path | None = None,
    oracle_path: Path | None = None,
    reference_audio: Path | None = None,
    timeout: int = 300,
) -> tuple[VerificationReport, Path]:
    """Stage 6: Run audit gate, MIDI preflight, render audio, and verify MIDI/FFmpeg/A2."""
    if fmt not in ("mp3", "wav"):
        raise Score2AudioError(ExitCode.INPUT_ERROR, "格式須為 mp3 或 wav。")
    if not 20 <= fallback_tempo <= 300:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "--tempo 須為 20–300 的整數。")
    if fail_on not in ("blocker", "warning"):
        raise Score2AudioError(ExitCode.INPUT_ERROR, "--fail-on 須為 blocker 或 warning。")

    audit_report, _ = audit_job(ws)
    manifest = ws.load_manifest()
    score_path = ws.resolve_internal(manifest.active_musicxml)
    assert score_path is not None
    score_sha = sha256_file(score_path)
    oracle = read_json_limited(oracle_path) if oracle_path else None
    provenance = None
    if oracle is not None and "provenance" in oracle:
        provenance = oracle["provenance"]
        if (not isinstance(provenance, dict) or not manifest.pdf_sha256
                or provenance.get("pdf_sha256") != manifest.pdf_sha256
                or provenance.get("measure_count") != audit_report.measure_count):
            raise Score2AudioError(ExitCode.INPUT_ERROR, "Oracle 的 PDF 或小節數與工作不符。")
    run_dir = ws.new_run_dir("render")

    blocking_issues = [
        i
        for i in audit_report.quality_issues
        if i.severity == "blocker" or (fail_on == "warning" and i.severity == "warning")
    ]
    if strict and blocking_issues:
        counts = Counter(i.code for i in blocking_issues)
        summary_str = "、".join(f"{code}×{cnt}" for code, cnt in sorted(counts.items()))
        vrep = VerificationReport(
            status="needs_review",
            exit_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
            score_sha256=score_sha,
            rhythm_preflight="not_run" if audit_report.needs_rhythm_preflight else "not_needed",
            error=(
                f"嚴格模式（門檻：{fail_on}）：仍有 {len(blocking_issues)} 項阻擋疑點（{summary_str}），"
                "保留 MusicXML 並停止音訊輸出；若要先產出試聽請使用 --no-strict。"
            ),
        )
        out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
        manifest.latest_verification = str(out_path.relative_to(ws.root))
        manifest.state = "NEEDS_HUMAN_REVIEW"
        ws.save_manifest(manifest)
        return vrep, out_path

    # Prepare playback.musicxml with fallback tempo if none present
    root, ns, _ = read_score_file(score_path)
    pb_root = copy.deepcopy(root)
    apply_fallback_tempo(pb_root, ns, fallback_tempo)
    playback_path = run_dir / "playback.musicxml"
    playback_path.write_bytes(serialize_score(pb_root, ns))

    ms = MuseScoreAdapter(musescore_exe)
    rhythm_preflight = "not_needed"
    midi_path: Path | None = None

    if audit_report.needs_rhythm_preflight:
        partial_mid = run_dir / "rhythm-check.partial.mid"
        final_mid = run_dir / "rhythm-check.mid"
        try:
            ms.export(
                playback_path,
                partial_mid,
                log_dir=run_dir,
                label="rhythm-preflight",
                timeout=timeout,
                error_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
            )
            validate_midi_file(partial_mid)
            partial_mid.replace(final_mid)
            rhythm_preflight = "passed"
            midi_path = final_mid
        except Score2AudioError as exc:
            partial_mid.unlink(missing_ok=True)
            vrep = VerificationReport(
                status="blocked",
                exit_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
                score_sha256=score_sha,
                rhythm_preflight="blocked",
                error=f"音訊尚未開始匯出：連音群 MIDI 前置檢查失敗（{exc.message}）。",
            )
            out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
            manifest.latest_verification = str(out_path.relative_to(ws.root))
            manifest.state = "BLOCKED"
            ws.save_manifest(manifest)
            return vrep, out_path

    # Export audio
    partial_audio = run_dir / f"performance.partial.{fmt}"
    final_audio = run_dir / f"performance.{fmt}"
    try:
        ms.export(
            playback_path,
            partial_audio,
            log_dir=run_dir,
            label="musescore",
            timeout=timeout,
            error_code=ExitCode.RENDER_FAILED,
        )
        validate_audio_file(partial_audio, fmt)
        partial_audio.replace(final_audio)
    except Score2AudioError as exc:
        partial_audio.unlink(missing_ok=True)
        vrep = VerificationReport(
            status="render_failed",
            exit_code=ExitCode.RENDER_FAILED,
            score_sha256=score_sha,
            rhythm_preflight=rhythm_preflight,  # type: ignore[arg-type]
            error=exc.message,
        )
        out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
        manifest.latest_verification = str(out_path.relative_to(ws.root))
        manifest.state = "BLOCKED"
        ws.save_manifest(manifest)
        return vrep, out_path

    # Optional FFmpeg volumedetect
    audio_check: dict | None = None
    ffmpeg_resolved: str | None = None
    try:
        ff = FFmpegAdapter(ffmpeg_exe)
        ffmpeg_resolved = str(ff.exe)
        audio_check = ff.check_audible(final_audio)
    except Score2AudioError as exc:
        if exc.code == ExitCode.RENDER_FAILED:
            vrep = VerificationReport(
                status="render_failed",
                exit_code=ExitCode.RENDER_FAILED,
                score_sha256=score_sha,
                rhythm_preflight=rhythm_preflight,  # type: ignore[arg-type]
                error=exc.message,
            )
            out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
            manifest.latest_verification = str(out_path.relative_to(ws.root))
            ws.save_manifest(manifest)
            return vrep, out_path

    # Export MIDI for playback evidence / coverage / oracle if not already exported
    midi_check: dict | None = None
    midi_data: dict | None = None
    expr_issues: list[dict] = []
    midi_error: str | None = None
    if midi_path is None and (oracle is not None or reference_audio is not None or strict):
        cand_mid = run_dir / "performance.mid"
        try:
            ms.export(
                playback_path,
                cand_mid,
                log_dir=run_dir,
                label="midi-export",
                timeout=timeout,
                error_code=ExitCode.RENDER_FAILED,
            )
            validate_midi_file(cand_mid)
            midi_path = cand_mid
        except Score2AudioError as exc:
            midi_error = exc.message
            midi_path = None

    if midi_path is not None and midi_path.is_file():
        try:
            midi_data = read_midi(midi_path)
        except (ValueError, OSError) as exc:
            midi_error = str(exc)
            midi_path = None
        else:
            midi_check = summarize_midi(midi_data, oracle)
            straight_q, sounding_q, has_rep = expected_playback_quarters(root, ns)
            actual_q = Fraction(midi_data["ticks"], midi_data["ticksPerQuarter"])
            ratio = round(float(actual_q / sounding_q), 4) if sounding_q > 0 else None
            expected_notes = expected_sounding_note_ons(root, ns)
            actual_notes = len(midi_data["notes"])
            note_ratio = round(actual_notes / expected_notes, 4) if expected_notes > 0 else None
            midi_check["coverage"] = {
                "expected_straight_quarters": str(straight_q),
                "expected_sounding_quarters": str(sounding_q),
                "actual_midi_quarters": str(actual_q),
                "sounding_coverage_ratio": ratio,
                "expected_note_ons": expected_notes,
                "actual_note_ons": actual_notes,
                "note_on_coverage_ratio": note_ratio,
                "has_repeats_or_endings": has_rep,
            }
            midi_check["diagnostics"] = diagnose_midi_anomalies(
                root,
                ns,
                midi_data,
                has_repeats_or_endings=has_rep,
            )
            if (
                sounding_q >= 4
                and actual_q < sounding_q * Fraction(4, 5)
                and (sounding_q - actual_q) >= 2
            ):
                midi_check.setdefault("failures", []).append(
                    {
                        "kind": "midi.playback_coverage",
                        "detail": (
                            f"MIDI 實際播放長度僅 {float(actual_q):.1f} 拍（四分音符），"
                            f"遠低於樂譜預期發聲長度 {float(sounding_q):.1f} 拍"
                            f"（覆蓋率 {(ratio or 0.0) * 100:.1f}%）；"
                            "疑似反覆、房號或跳段異常導致 MuseScore 跳過大段小節。"
                        ),
                    }
                )
            if (
                not has_rep
                and straight_q >= 4
                and actual_q > straight_q * Fraction(21, 20)
                and (actual_q - straight_q) >= 2
            ):
                midi_check.setdefault("failures", []).append(
                    {
                        "kind": "midi.playback_overlength",
                        "detail": (
                            f"無反覆記號但 MIDI 實際播放長度達 {float(actual_q):.1f} 拍，"
                            f"超過樂譜直行長度 {float(straight_q):.1f} 拍"
                            f"（多出 {float(actual_q - straight_q):.1f} 拍）；"
                            "疑似多聲部小節超拍或未預期展開。"
                        ),
                    }
                )
            if (
                not has_rep
                and expected_notes >= 12
                and actual_notes < int(expected_notes * 0.70)
            ):
                midi_check.setdefault("failures", []).append(
                    {
                        "kind": "midi.note_coverage",
                        "detail": (
                            f"MIDI 實際起音數僅 {actual_notes} 個，遠低於樂譜預期發聲起音數 {expected_notes} 個"
                            f"（覆蓋率 {(note_ratio or 0.0) * 100:.1f}%）；疑似局部靜音、漏播或聲部錯位。"
                        ),
                    }
                )

    if oracle is not None:
        # A successful audio export is not evidence that the independent MIDI
        # oracle was evaluated. Missing or invalid MIDI must fail closed.
        if midi_check is None:
            midi_check = {
                "verification": "independent oracle not evaluated",
                "failures": [{
                    "kind": "midi.unavailable",
                    "detail": midi_error or "MIDI 證據缺失，無法執行獨立驗收。",
                }],
            }
        expr_issues = source_expression_issues(score_path, oracle)
        if (midi_check and midi_check.get("failures")) or expr_issues:
            vrep = VerificationReport(
                status="playback_mismatch",
                exit_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
                score_sha256=score_sha,
                rhythm_preflight=rhythm_preflight,  # type: ignore[arg-type]
                audio_path=str(final_audio.relative_to(ws.root)),
                midi_path=str(midi_path.relative_to(ws.root)) if midi_path else None,
                audio_check=audio_check,
                midi_check=midi_check,
                midi_error=midi_error,
                expression_source_issues=expr_issues,
                error="MIDI 播放事件或來源表情規則未通過獨立標準（oracle）。",
            )
            out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
            manifest.latest_verification = str(out_path.relative_to(ws.root))
            manifest.state = "NEEDS_HUMAN_REVIEW"
            ws.save_manifest(manifest)
            return vrep, out_path
    elif strict and midi_check is not None and midi_check.get("failures"):
        kinds = "、".join(sorted({str(f.get("kind", "midi")) for f in midi_check["failures"]}))
        vrep = VerificationReport(
            status="playback_mismatch",
            exit_code=ExitCode.AUDIT_OR_OMR_BLOCKED,
            score_sha256=score_sha,
            rhythm_preflight=rhythm_preflight,  # type: ignore[arg-type]
            audio_path=str(final_audio.relative_to(ws.root)),
            midi_path=str(midi_path.relative_to(ws.root)) if midi_path else None,
            audio_check=audio_check,
            midi_check=midi_check,
            expression_source_issues=expr_issues,
            error=f"嚴格模式：MIDI 播放覆蓋率驗證未通過（{kinds}），請檢視 midi_check.failures 並修正樂譜。",
        )
        out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
        manifest.latest_verification = str(out_path.relative_to(ws.root))
        manifest.state = "NEEDS_HUMAN_REVIEW"
        ws.save_manifest(manifest)
        return vrep, out_path

    # Optional A2 reference audio comparison + suspect measure reverse lookup
    audio_comp: dict | None = None
    suspect_measures: list[int] = []
    if reference_audio is not None:
        try:
            audio_comp = compare_audio_files(reference_audio, final_audio, ffmpeg=ffmpeg_resolved or "ffmpeg")
            ranges = extract_suspect_candidate_ranges(audio_comp)
            localization = {
                "status": "no_suspect_ranges",
                "candidate_ranges_sec": [list(r) for r in ranges],
            }
            if ranges:
                if midi_data is None:
                    localization.update(status="unavailable", reason="MIDI 證據缺失；僅提供音訊時間。")
                else:
                    try:
                        suspect_measures = map_seconds_to_measures(score_path, midi_data, ranges)
                        if suspect_measures:
                            localization["status"] = "approximate_written_order"
                        else:
                            localization.update(status="unavailable", reason="可疑時間未落在已知小節範圍；僅提供音訊時間。")
                    except MeasureLocalizationUnavailable as exc:
                        localization.update(status="unavailable", reason=str(exc))
            audio_comp["candidate_measure_localization"] = localization
            write_json_atomic(run_dir / "audio-compare-a2.json", audio_comp)
        except (Score2AudioError, ValueError, OSError) as exc:
            audio_comp = {"status": "not_compared", "reason": str(exc)}

    status = "verified_oracle" if oracle is not None else "preview_ready"
    level = status
    if oracle is not None:
        if provenance and provenance.get("human_confirmed") == audit_report.measure_count:
            level = "human_verified"
    elif strict and not audit_report.quality_issues and not audit_report.rhythm_advisories and midi_check:
        level = "cross_checked" if audit_report.alt_engine_compared else "structure_verified"
    vrep = VerificationReport(
        status=status,  # type: ignore[arg-type]
        evidence_level=level,  # type: ignore[arg-type]
        oracle_provenance=provenance,
        exit_code=ExitCode.OK,
        score_sha256=score_sha,
        rhythm_preflight=rhythm_preflight,  # type: ignore[arg-type]
        audio_path=str(final_audio.relative_to(ws.root)),
        midi_path=str(midi_path.relative_to(ws.root)) if midi_path else None,
        audio_check=audio_check,
        midi_check=midi_check,
        midi_error=midi_error,
        expression_source_issues=expr_issues,
        audio_comparison=audio_comp,
        suspect_measures_from_audio=suspect_measures,
    )
    out_path = write_json_atomic(run_dir / "verification-report.json", vrep)
    manifest.latest_verification = str(out_path.relative_to(ws.root))
    manifest.state = "VERIFIED" if status == "verified_oracle" else "RENDERED"
    ws.save_manifest(manifest)
    return vrep, out_path


def panel_job(
    ws: JobWorkspace,
    *,
    out_html: Path | None = None,
    patch_path: Path | None = None,
    musescore_exe: str | Path | None = None,
) -> Path:
    manifest = ws.load_manifest()
    if not manifest.latest_bundle:
        bundle, bundle_path, _ = pack_job(ws, musescore_exe=musescore_exe)
    else:
        bundle_path = ws.resolve_internal(manifest.latest_bundle)
        assert bundle_path is not None
        bundle = IssueBundleV1.model_validate(read_json_limited(bundle_path))

    proposed: ScorePatchV1 | None = None
    if patch_path is not None and patch_path.is_file():
        proposed = ScorePatchV1.model_validate(read_json_limited(patch_path, max_bytes=2_000_000))

    dest = out_html or (ws.root / "review-panel.html")
    return build_offline_panel(
        bundle=bundle,
        bundle_dir=bundle_path.parent,
        out_html=dest,
        proposed_patch=proposed,
    )


def watch_job(
    ws: JobWorkspace,
    *,
    fmt: str = "mp3",
    fallback_tempo: int = 88,
    musescore_exe: str | Path | None = None,
    ffmpeg_exe: str | Path | None = None,
    oracle_path: Path | None = None,
    reference_audio: Path | None = None,
    min_confidence: float = 0.85,
    wait_seconds: int = 1800,
    poll_interval: float = 0.3,
    settle_seconds: float = 0.5,
) -> tuple[int, dict]:
    """Watch job inbox/ for `score-patch.json`, `approved-patch.json`, or `confirmed.musicxml` and auto-resume."""
    lock_path = ws.root / "watch.lock"
    try:
        with lock_path.open("x", encoding="utf-8") as f:
            f.write(f"Score2Audio v2 watcher active ({utc_now_iso()})\n")
    except FileExistsError as exc:
        raise Score2AudioError(
            ExitCode.IO_ERROR,
            "這個工作資料夾已有監視程序執行中（若先前異常中止，確認無進程後可移除 watch.lock）。",
        ) from exc

    seen_patches: set[str] = set()
    seen_scores: set[str] = set()
    probes: dict[Path, tuple[int, int, float]] = {}
    deadline = time.monotonic() + wait_seconds
    last_result: dict = {"status": "timeout"}

    try:
        while time.monotonic() < deadline:
            now = time.monotonic()
            # 1. Check incoming patches
            for name in ("approved-patch.json", "score-patch.json", "score-tempo-patch.json"):
                for folder in (ws.inbox_dir, ws.root):
                    cand = folder / name
                    if not cand.is_file() or cand.is_symlink():
                        continue
                    st = cand.stat()
                    prev = probes.get(cand)
                    if prev is None or (prev[0], prev[1]) != (st.st_size, st.st_mtime_ns):
                        probes[cand] = (st.st_size, st.st_mtime_ns, now)
                        continue
                    if now - prev[2] < settle_seconds:
                        continue
                    sig = sha256_file(cand)
                    if sig in seen_patches:
                        continue
                    seen_patches.add(sig)
                    try:
                        rep, _ = apply_patch_to_job(ws, cand, min_confidence=min_confidence)
                    except Score2AudioError as exc:
                        last_result = {"status": "rejected", "errors": [exc.message]}
                        write_json_atomic(ws.root / "latest.json", last_result)
                        continue
                    if rep.status == "applied":
                        vrep, _ = render_and_verify_job(
                            ws,
                            fmt=fmt,
                            fallback_tempo=fallback_tempo,
                            strict=True,
                            musescore_exe=musescore_exe,
                            ffmpeg_exe=ffmpeg_exe,
                            oracle_path=oracle_path,
                            reference_audio=reference_audio,
                        )
                        last_result = vrep.model_dump(mode="json")
                        write_json_atomic(ws.root / "latest.json", last_result)
                        if vrep.exit_code == ExitCode.OK:
                            return ExitCode.OK, last_result
                    else:
                        last_result = rep.model_dump(mode="json")
                        write_json_atomic(ws.root / "latest.json", last_result)

            # 2. Check incoming confirmed.musicxml
            for folder in (ws.inbox_dir, ws.root):
                cand = folder / "confirmed.musicxml"
                if not cand.is_file() or cand.is_symlink():
                    continue
                st = cand.stat()
                prev = probes.get(cand)
                if prev is None or (prev[0], prev[1]) != (st.st_size, st.st_mtime_ns):
                    probes[cand] = (st.st_size, st.st_mtime_ns, now)
                    continue
                if now - prev[2] < settle_seconds:
                    continue
                sig = sha256_file(cand)
                if sig in seen_scores:
                    continue
                seen_scores.add(sig)
                try:
                    root, ns, _ = read_score_file(cand)
                except Score2AudioError:
                    continue
                manifest = ws.load_manifest()
                ws.save_version(manifest, serialize_score(root, ns), label="confirmed")
                vrep, _ = render_and_verify_job(
                    ws,
                    fmt=fmt,
                    fallback_tempo=fallback_tempo,
                    strict=True,
                    musescore_exe=musescore_exe,
                    ffmpeg_exe=ffmpeg_exe,
                    oracle_path=oracle_path,
                    reference_audio=reference_audio,
                )
                last_result = vrep.model_dump(mode="json")
                write_json_atomic(ws.root / "latest.json", last_result)
                if vrep.exit_code == ExitCode.OK:
                    return ExitCode.OK, last_result

            time.sleep(poll_interval)
        return (ExitCode.AUDIT_OR_OMR_BLOCKED if (seen_patches or seen_scores) else ExitCode.MISSING_DEPENDENCY), last_result
    finally:
        lock_path.unlink(missing_ok=True)
