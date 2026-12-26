"""Optional local MCP Server exposing Score2Audio v2 tools to MCP-compatible AI clients.

Install optional dependency: `uv pip install 'score2audio[mcp]'`
Run via stdio: `score2audio-mcp`
"""
from __future__ import annotations

import json
from pathlib import Path
import sys

from score2audio.config import run_doctor
from score2audio.pipeline import (
    apply_patch_to_job,
    audit_job,
    ingest_job,
    pack_job,
    panel_job,
    render_and_verify_job,
    semantics_job,
)
from score2audio.workspace import JobWorkspace, write_json_atomic


def create_server():
    try:
        from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "MCP server requires optional extra `mcp`. Install with: uv pip install 'score2audio[mcp]'"
        ) from exc

    mcp = FastMCP("score2audio")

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
            Path(input_path),
            Path(job_dir),
            source_pdf=Path(source_pdf) if source_pdf else None,
            reference_path=Path(reference_path) if reference_path else None,
            alt_omr_engine=alt_omr_engine,
        )
        return manifest.model_dump(mode="json")

    @mcp.tool()
    def score2audio_audit(job_dir: str) -> dict:
        """Stage 2: Run deterministic notation, rhythm, reference, and dual-engine checks."""
        report, report_path = audit_job(JobWorkspace(Path(job_dir)))
        out = report.model_dump(mode="json")
        out["report_path"] = str(report_path)
        return out

    @mcp.tool()
    def score2audio_pack(job_dir: str, extra_suspect_measures: list[int] | None = None) -> dict:
        """Stage 3: Create minimal-disclosure suspect measure crops and XML snippets."""
        bundle, bundle_path, _ = pack_job(
            JobWorkspace(Path(job_dir)),
            extra_suspect_measures=extra_suspect_measures,
        )
        out = bundle.model_dump(mode="json")
        out["bundle_path"] = str(bundle_path)
        return out

    @mcp.tool()
    def score2audio_apply_patch(
        job_dir: str,
        patch_json: str,
        min_confidence: float = 0.85,
        require_human: bool = False,
    ) -> dict:
        """Stage 4: Validate and atomically apply a score2audio-patch-v1 JSON payload."""
        ws = JobWorkspace(Path(job_dir))
        tmp_patch = ws.patches_dir / "mcp-incoming-patch.json"
        write_json_atomic(tmp_patch, json.loads(patch_json))
        rep, rep_path = apply_patch_to_job(
            ws,
            tmp_patch,
            min_confidence=min_confidence,
            require_human=require_human,
        )
        out = rep.model_dump(mode="json")
        out["report_path"] = str(rep_path)
        return out

    @mcp.tool()
    def score2audio_semantics(job_dir: str) -> dict:
        """Stage 5: Return structured tempo, repeat, dynamic, pedal, and lyric-collision summary."""
        summary, out_path = semantics_job(JobWorkspace(Path(job_dir)))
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
            JobWorkspace(Path(job_dir)),
            fmt=fmt,
            fallback_tempo=fallback_tempo,
            strict=strict,
            oracle_path=Path(oracle_path) if oracle_path else None,
            reference_audio=Path(reference_audio) if reference_audio else None,
        )
        out = vrep.model_dump(mode="json")
        out["report_path"] = str(rep_path)
        return out

    @mcp.tool()
    def score2audio_panel(job_dir: str, patch_path: str | None = None) -> dict:
        """Generate standalone offline HTML panel for human side-by-side review."""
        html_path = panel_job(
            JobWorkspace(Path(job_dir)),
            patch_path=Path(patch_path) if patch_path else None,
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
