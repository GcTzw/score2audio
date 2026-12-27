"""Optional local MCP Server exposing Score2Audio v2 tools to MCP-compatible AI clients.

Install optional dependency: `uv pip install 'score2audio[mcp]'`
Run via stdio: `score2audio-mcp`
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import uuid

from score2audio.config import run_doctor
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.pipeline import (
    apply_patch_to_job,
    audit_job,
    ingest_job,
    pack_job,
    panel_job,
    render_and_verify_job,
    semantics_job,
)
from score2audio.workspace import JobWorkspace, _reject_json_constant, write_json_atomic

MAX_MCP_PATCH_BYTES = 2_000_000


def resolve_mcp_path(raw: str, allowed_root: Path | None) -> Path:
    """Resolve an MCP-supplied path, confining it to `allowed_root` when configured."""
    if not raw or "\x00" in raw:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "MCP 路徑為空或包含不合法字元。")
    resolved = Path(raw).expanduser().resolve()
    if allowed_root is not None:
        root_resolved = Path(allowed_root).expanduser().resolve()
        if not resolved.is_relative_to(root_resolved):
            raise Score2AudioError(
                ExitCode.INPUT_ERROR,
                f"MCP 路徑超出允許根目錄（SCORE2AUDIO_MCP_ROOT={root_resolved}）：{raw}",
            )
    return resolved


def parse_mcp_patch_json(patch_json: str) -> dict:
    """Validate MCP-supplied JSON patch payload size and structure before writing to disk."""
    encoded = patch_json.encode("utf-8")
    if len(encoded) == 0 or len(encoded) > MAX_MCP_PATCH_BYTES:
        raise Score2AudioError(ExitCode.INPUT_ERROR, "MCP 補丁 JSON 為空或超過 2 MB 上限。")
    try:
        parsed = json.loads(patch_json, parse_constant=_reject_json_constant)
    except (ValueError, json.JSONDecodeError) as exc:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"無法解析 MCP 補丁 JSON：{exc}") from exc
    if not isinstance(parsed, dict):
        raise Score2AudioError(ExitCode.INPUT_ERROR, "MCP 補丁必須為 JSON 物件。")
    return parsed


def create_server(*, allowed_root: Path | None = None):
    try:
        from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "MCP server requires optional extra `mcp`. Install with: uv pip install 'score2audio[mcp]'"
        ) from exc

    env_root = os.environ.get("SCORE2AUDIO_MCP_ROOT", "").strip()
    effective_root = allowed_root or (Path(env_root).expanduser().resolve() if env_root else None)

    mcp = FastMCP("score2audio")

    def _p(raw: str) -> Path:
        return resolve_mcp_path(raw, effective_root)

    def _opt_p(raw: str | None) -> Path | None:
        return _p(raw) if raw else None

    @mcp.tool()
    def score2audio_doctor() -> dict:
        """Check local OS, Python extras, and MuseScore/Audiveris/FFmpeg availability."""
        return run_doctor(probe_versions=True).model_dump(mode="json")

    @mcp.tool()
    def score2audio_ingest(
        input_path: str,
        job_dir: str,
        source_pdf: str | None = None,
        reference_path: str | None = None,
        alt_omr_engine: str | None = None,
    ) -> dict:
        """Stage 1: Ingest PDF/MusicXML/MXL into an immutable job workspace."""
        _, manifest = ingest_job(
            _p(input_path),
            _p(job_dir),
            source_pdf=_opt_p(source_pdf),
            reference_path=_opt_p(reference_path),
            alt_omr_engine=alt_omr_engine,
        )
        return manifest.model_dump(mode="json")

    @mcp.tool()
    def score2audio_audit(job_dir: str) -> dict:
        """Stage 2: Run deterministic notation, rhythm, reference, and dual-engine checks."""
        report, report_path = audit_job(JobWorkspace(_p(job_dir)))
        out = report.model_dump(mode="json")
        out["report_path"] = str(report_path)
        return out

    @mcp.tool()
    def score2audio_pack(
        job_dir: str,
        extra_suspect_measures: list[int] | None = None,
        extra_measure_source: str = "manual",
    ) -> dict:
        """Stage 3: Create minimal-disclosure suspect measure crops and XML snippets."""
        src = extra_measure_source if extra_measure_source in ("manual", "audio_a2") else "manual"
        bundle, bundle_path, _ = pack_job(
            JobWorkspace(_p(job_dir)),
            extra_suspect_measures=extra_suspect_measures,
            extra_measure_source=src,  # type: ignore[arg-type]
        )
        out = bundle.model_dump(mode="json")
        out["bundle_path"] = str(bundle_path)
        return out

    @mcp.tool()
    def score2audio_diff(
        job_dir: str,
        from_version: str | None = None,
        to_version: str | None = None,
        build_panel: bool = False,
    ) -> dict:
        """Compare two score versions (pitch/onset/duration deltas + optional 3-way HTML panel)."""
        from score2audio.pipeline import diff_job

        diff_data, report_path, panel_path = diff_job(
            JobWorkspace(_p(job_dir)),
            from_score=from_version,
            to_score=to_version,
            build_panel=build_panel,
        )
        out = dict(diff_data)
        out["report_path"] = str(report_path)
        if panel_path is not None:
            out["panel_path"] = str(panel_path)
        return out

    @mcp.tool()
    def score2audio_ack(
        job_dir: str,
        measure_ordinal: int,
        code: str,
        note: str,
        staff: str | None = None,
        reviewed_by: str = "human",
    ) -> dict:
        """Record a measure-XML-hash-bound acknowledgement for a verified warning/advisory (forbids blockers)."""
        from score2audio.pipeline import ack_warning_in_job

        ws = JobWorkspace(_p(job_dir))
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
        return out

    @mcp.tool()
    def score2audio_apply_patch(
        job_dir: str,
        patch_json: str,
        min_confidence: float = 0.85,
        require_human: bool = False,
    ) -> dict:
        """Stage 4: Validate and atomically apply a score2audio-patch-v1 JSON payload."""
        ws = JobWorkspace(_p(job_dir))
        ws.load_manifest()
        parsed_patch = parse_mcp_patch_json(patch_json)
        tmp_patch = ws.patches_dir / f"mcp-incoming-{uuid.uuid4().hex[:8]}.json"
        write_json_atomic(tmp_patch, parsed_patch)
        try:
            rep, rep_path = apply_patch_to_job(
                ws,
                tmp_patch,
                min_confidence=min_confidence,
                require_human=require_human,
            )
        finally:
            tmp_patch.unlink(missing_ok=True)
        out = rep.model_dump(mode="json")
        out["report_path"] = str(rep_path)
        return out

    @mcp.tool()
    def score2audio_semantics(job_dir: str) -> dict:
        """Stage 5: Return structured tempo, repeat, dynamic, pedal, and lyric-collision summary."""
        summary, out_path = semantics_job(JobWorkspace(_p(job_dir)))
        out = summary.model_dump(mode="json")
        out["summary_path"] = str(out_path)
        return out

    @mcp.tool()
    def score2audio_render_verify(
        job_dir: str,
        fmt: str = "mp3",
        fallback_tempo: int = 88,
        strict: bool = True,
        oracle_path: str | None = None,
        reference_audio: str | None = None,
    ) -> dict:
        """Stage 6: Run MIDI preflight, MuseScore audio render, FFmpeg check, and MIDI/A2 verification."""
        vrep, rep_path = render_and_verify_job(
            JobWorkspace(_p(job_dir)),
            fmt=fmt,
            fallback_tempo=fallback_tempo,
            strict=strict,
            oracle_path=_opt_p(oracle_path),
            reference_audio=_opt_p(reference_audio),
        )
        out = vrep.model_dump(mode="json")
        out["report_path"] = str(rep_path)
        return out

    @mcp.tool()
    def score2audio_panel(job_dir: str, patch_path: str | None = None) -> dict:
        """Generate standalone offline HTML panel for human side-by-side review."""
        html_path = panel_job(
            JobWorkspace(_p(job_dir)),
            patch_path=_opt_p(patch_path),
        )
        return {"panel_html": str(html_path)}

    return mcp


def main() -> int:
    try:
        server = create_server()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 3
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
