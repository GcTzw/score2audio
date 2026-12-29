"""Pydantic v2 data contracts for Score2Audio v2.0."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class ToolStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    found: bool
    path: str | None = None
    version: str | None = None
    source: str | None = None
    install_hint: str | None = None


class OptionalPackageStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    installed: bool
    version: str | None = None
    extra: str


class DoctorReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-doctor-v1"] = "score2audio-doctor-v1"
    app_version: str
    os_name: str
    arch: str
    python_version: str
    config_path: str
    tools: dict[str, ToolStatus]
    optional_packages: list[OptionalPackageStatus]
    ready_for_offline_audit: bool
    ready_for_render: bool
    ready_for_pdf_omr: bool


class Issue(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_id: str = ""
    code: str
    severity: Literal["blocker", "warning", "advisory"] = "blocker"
    measure: str = "-"
    measure_ordinal: int | None = None
    page: int = 0
    staff: str | None = None
    voice: str | None = None
    detail: str


class AuditReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-audit-v2"] = "score2audio-audit-v2"
    score_path: str
    score_sha256: str
    pdf_sha256: str | None = None
    reference_sha256: str | None = None
    measure_count: int
    reference_compared: bool = False
    alt_engine_compared: bool = False
    needs_rhythm_preflight: bool = False
    quality_issues: list[Issue] = Field(default_factory=list)
    rhythm_advisories: list[Issue] = Field(default_factory=list)
    acknowledged_issues: list[dict[str, Any]] = Field(default_factory=list)
    quality_issue_count: int = 0
    blocker_count: int = 0
    warning_count: int = 0
    acknowledged_count: int = 0


class ReviewAckEntry(BaseModel):
    model_config = ConfigDict(extra="forbid")

    measure_ordinal: int = Field(..., ge=1, le=5000)
    code: str = Field(..., min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    staff: str | None = Field(default=None, max_length=16)
    measure_xml_sha256: str = Field(..., min_length=1, max_length=128)
    note: str = Field(..., min_length=2, max_length=500)
    reviewed_by: str = Field(default="human", max_length=64)
    created_at_utc: str


class ReviewAckFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-ack-v1"] = "score2audio-ack-v1"
    entries: list[ReviewAckEntry] = Field(default_factory=list, max_length=512)


# --- Controlled Declarative Patch Schema (score2audio-patch-v1) ---

AllowedPatchOp = Literal[
    "set_tempo",
    "set_note_pitch",
    "set_note_duration",
    "add_note_or_rest",
    "remove_note_or_rest",
    "replace_measure_voice",
    "set_tuplet_group",
    "set_key_signature",
    "set_time_signature",
    "set_clef",
    "replace_octave_boundaries",
    "restore_printed_notation",
    "set_octave_shift",
    "set_dynamic",
    "set_pedal",
    "set_articulation",
    "set_repeat_or_ending",
    "remove_spurious_marks",
]


_SAFE_ID_PATTERN = r"^[A-Za-z0-9._-]+$"
_MAX_PATCH_DICT_KEYS = 32
_MAX_PATCH_DICT_DEPTH = 4
_MAX_PATCH_DICT_BYTES = 8192


def _check_nested_depth(obj: Any, *, depth: int = 0) -> None:
    if depth > _MAX_PATCH_DICT_DEPTH:
        raise ValueError(f"Patch payload exceeds max nesting depth ({_MAX_PATCH_DICT_DEPTH}).")
    if isinstance(obj, dict):
        if len(obj) > _MAX_PATCH_DICT_KEYS:
            raise ValueError(f"Patch payload dict exceeds max keys ({_MAX_PATCH_DICT_KEYS}).")
        for v in obj.values():
            _check_nested_depth(v, depth=depth + 1)
    elif isinstance(obj, list):
        if len(obj) > _MAX_PATCH_DICT_KEYS:
            raise ValueError(f"Patch payload list exceeds max items ({_MAX_PATCH_DICT_KEYS}).")
        for item in obj:
            _check_nested_depth(item, depth=depth + 1)


def _validate_patch_payload_dict(v: dict[str, Any] | None) -> dict[str, Any] | None:
    if v is None:
        return None
    import json

    _check_nested_depth(v, depth=0)
    try:
        encoded = json.dumps(v, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Patch payload must be valid finite JSON: {exc}") from exc
    if len(encoded) > _MAX_PATCH_DICT_BYTES:
        raise ValueError(f"Patch payload exceeds max size ({_MAX_PATCH_DICT_BYTES} bytes).")
    return v


class PatchAuthor(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["ai", "human", "hybrid"] = "ai"
    model: str | None = Field(default=None, max_length=128)
    pass_name: str | None = Field(default=None, max_length=128)


class PatchBindings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pdf_sha256: str | None = Field(default=None, max_length=128)
    base_musicxml_sha256: str = Field(..., min_length=1, max_length=128)
    audit_report_sha256: str | None = Field(default=None, max_length=128)
    reference_sha256: str | None = Field(default=None, max_length=128)


class PatchTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")

    measure: int = Field(..., ge=1, le=5000, description="1-based measure ordinal")
    staff: str | None = Field(default="1", max_length=16)
    voice: str | None = Field(default="1", max_length=16)
    onset_quarter: str | None = Field(
        default=None,
        max_length=32,
        description="Exact rational quarter-note offset from measure start, e.g. '0', '1/2', '3/2'",
    )
    note_index: int | None = Field(
        default=None,
        ge=0,
        le=512,
        description="0-based index among notes sharing the same measure/staff/voice/onset_quarter",
    )


class PatchOperation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(..., min_length=1, max_length=64, pattern=_SAFE_ID_PATTERN)
    issue_id: str | None = Field(default=None, max_length=64, pattern=_SAFE_ID_PATTERN)
    op: AllowedPatchOp
    target: PatchTarget
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    confidence: float = Field(..., ge=0.0, le=1.0)
    evidence: str = Field(..., min_length=3, max_length=1000)

    @field_validator("before", "after")
    @classmethod
    def validate_before_after_bounds(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        return _validate_patch_payload_dict(v)


class HumanQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_id: str | None = Field(default=None, max_length=64, pattern=_SAFE_ID_PATTERN)
    measure: int = Field(..., ge=1, le=5000)
    question: str = Field(..., min_length=3, max_length=1000)
    options: list[str] = Field(default_factory=list, max_length=10)


class ScorePatchV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-patch-v1"] = "score2audio-patch-v1"
    job_id: str | None = Field(default=None, max_length=128, pattern=_SAFE_ID_PATTERN)
    author: PatchAuthor = Field(default_factory=PatchAuthor)
    bindings: PatchBindings
    operations: list[PatchOperation] = Field(default_factory=list, max_length=128)
    questions_for_human: list[HumanQuestion] = Field(default_factory=list, max_length=64)

    @field_validator("operations")
    @classmethod
    def unique_operation_ids(cls, v: list[PatchOperation]) -> list[PatchOperation]:
        ids = [op.id for op in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Patch operation IDs must be unique.")
        return v


class PatchApplyReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-patch-apply-v1"] = "score2audio-patch-apply-v1"
    status: Literal["applied", "deferred_to_human", "rejected"]
    patch_sha256: str
    base_musicxml_sha256: str
    output_musicxml: str | None = None
    output_musicxml_sha256: str | None = None
    applied_operation_ids: list[str] = Field(default_factory=list)
    deferred_operation_ids: list[str] = Field(default_factory=list)
    questions_for_human: list[HumanQuestion] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)
    diff_report: str | None = None
    changed_measures: list[int] = Field(default_factory=list)
    diff_summary: dict[str, Any] | None = None


# --- Issue Bundle for AI Visual Inspection (score2audio-bundle-v1) ---


class IssueBundleItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    issue_id: str
    code: str
    severity: Literal["blocker", "warning", "advisory"]
    page: int
    measure_ordinal: int | None = None
    measure_label: str = "-"
    detail: str
    source_crop_path: str | None = None
    previous_rendered_crop_path: str | None = None
    rendered_crop_path: str | None = None
    crop_status: Literal["ok", "partial", "unavailable"] = "unavailable"
    crop_note: str | None = None
    measure_xml: str | None = None
    context_summary: dict[str, Any] = Field(default_factory=dict)
    alt_engine_events: list[dict[str, Any]] = Field(default_factory=list)
    allowed_ops: list[AllowedPatchOp] = Field(default_factory=list)


class IssueBundleV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-bundle-v1"] = "score2audio-bundle-v1"
    job_id: str
    created_at_utc: str
    bindings: PatchBindings
    measure_count: int
    total_issues: int
    items: list[IssueBundleItem] = Field(default_factory=list)


class SemanticsSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-semantics-v1"] = "score2audio-semantics-v1"
    score_sha256: str
    measure_count: int
    tempo_marks: list[dict[str, Any]] = Field(default_factory=list)
    repeats_and_endings: list[dict[str, Any]] = Field(default_factory=list)
    dynamics: list[dict[str, Any]] = Field(default_factory=list)
    pedals: list[dict[str, Any]] = Field(default_factory=list)
    wedges: list[dict[str, Any]] = Field(default_factory=list)
    wedge_issues: list[dict[str, Any]] = Field(default_factory=list)
    octave_shifts: list[dict[str, Any]] = Field(default_factory=list)
    ornaments: list[dict[str, Any]] = Field(default_factory=list)
    fermatas: list[dict[str, Any]] = Field(default_factory=list)
    source_review: dict[str, Any] = Field(default_factory=dict)
    note_review: list[dict[str, Any]] = Field(default_factory=list)
    dynamic_like_lyrics: list[dict[str, Any]] = Field(default_factory=list)
    unprinted_dynamic_overrides: list[dict[str, Any]] = Field(default_factory=list)
    key_and_time_changes: list[dict[str, Any]] = Field(default_factory=list)


class JobManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-job-v2"] = "score2audio-job-v2"
    job_id: str
    created_at_utc: str
    state: Literal[
        "INGESTED",
        "AUDITED",
        "BUNDLED",
        "PATCH_PROPOSED",
        "PATCH_VALIDATED",
        "SEMANTIC_REVIEWED",
        "RENDERED",
        "VERIFIED",
        "NEEDS_HUMAN_REVIEW",
        "BLOCKED",
    ] = "INGESTED"
    source_input: str
    source_kind: Literal["pdf", "musicxml", "mxl"]
    source_sha256: str
    pdf_path: str | None = None
    pdf_sha256: str | None = None
    reference_path: str | None = None
    reference_sha256: str | None = None
    recognized_musicxml: str | None = None
    recognized_sha256: str | None = None
    alt_musicxml: str | None = None
    alt_sha256: str | None = None
    active_musicxml: str | None = None
    active_sha256: str | None = None
    version: int = 0
    ai_patch_rounds: int = 0
    latest_audit_report: str | None = None
    latest_audit_sha256: str | None = None
    latest_bundle: str | None = None
    latest_verification: str | None = None
    history: list[dict[str, Any]] = Field(default_factory=list)


class VerificationReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["score2audio-verification-v2"] = "score2audio-verification-v2"
    evidence_level: Literal[
        "preview_ready", "structure_verified", "cross_checked", "verified_oracle", "human_verified"
    ] | None = None
    oracle_provenance: dict[str, Any] | None = None
    status: Literal[
        "verified_oracle",
        "preview_ready",
        "needs_review",
        "playback_mismatch",
        "blocked",
        "render_failed",
    ]
    exit_code: int
    score_sha256: str
    rhythm_preflight: Literal["passed", "blocked", "not_run", "not_needed"] = "not_run"
    audio_path: str | None = None
    midi_path: str | None = None
    audio_check: dict[str, Any] | None = None
    midi_check: dict[str, Any] | None = None
    # Explicit explanation when an attempted MIDI export or parse was unavailable.
    midi_error: str | None = None
    expression_source_issues: list[dict[str, Any]] = Field(default_factory=list)
    audio_comparison: dict[str, Any] | None = None
    suspect_measures_from_audio: list[int] = Field(default_factory=list)
    review_note: str = "核對音高、節奏、全部頁面、反覆及跳段；無獨立播放標準時僅為試聽版。"
    error: str | None = None
