"""Security regression tests for XSS/CSP, path traversal, XML/MXL bombs, BatBadBut, MCP confinement, and input bounds."""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from pydantic import ValidationError

from score2audio.adapters.base import build_popen_args, run_external_tool
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.mcp_server import parse_mcp_patch_json, resolve_mcp_path
from score2audio.models import (
    IssueBundleItem,
    IssueBundleV1,
    PatchBindings,
    PatchOperation,
    PatchTarget,
    ScorePatchV1,
)
from score2audio.patch.engine import apply_patch_bytes
from score2audio.pipeline import audit_job, ingest_job
from score2audio.ui.panel_builder import build_offline_panel
from score2audio.verify.midi_oracle import read_midi, source_expression_issues
from score2audio.workspace import JobWorkspace, read_json_limited, safe_child_path, sha256_bytes
from score2audio.xml_score import (
    extract_measure_events,
    parse_fraction,
    parse_xml_bytes_safe,
    read_score_bytes,
    voice_durations_in_measure,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"

MINIMAL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<score-partwise version="4.0">
  <part-list><score-part id="P1"><part-name>Piano</part-name></score-part></part-list>
  <part id="P1">
    <measure number="1">
      <attributes>
        <divisions>4</divisions>
        <time><beats>4</beats><beat-type>4</beat-type></time>
      </attributes>
      <note><pitch><step>C</step><octave>4</octave></pitch><duration>16</duration><voice>1</voice><staff>1</staff></note>
    </measure>
  </part>
</score-partwise>
"""


class TestPanelSecurity(unittest.TestCase):
    def test_offline_panel_blocks_xss_and_uses_hash_csp(self) -> None:
        xss_detail = '<img src=x onerror="alert(1)">'
        xss_evidence = '</script><script>alert("pwn")</script><!-- evil -->'
        xss_note = '"><svg onload=alert(2)>'

        bundle = IssueBundleV1(
            job_id="job-sec-01",
            created_at_utc="2026-01-01T00:00:00Z",
            bindings=PatchBindings(base_musicxml_sha256="a" * 64),
            measure_count=1,
            total_issues=1,
            items=[
                IssueBundleItem(
                    issue_id="ISS-001",
                    code="NOTE_HEAD_COUNT",
                    severity="blocker",
                    page=1,
                    measure_ordinal=1,
                    measure_label="1",
                    detail=xss_detail,
                    crop_note=xss_note,
                )
            ],
        )
        proposed = ScorePatchV1(
            job_id="job-sec-01",
            bindings=PatchBindings(base_musicxml_sha256="a" * 64),
            operations=[
                PatchOperation(
                    id="op-safe-1",
                    issue_id="ISS-001",
                    op="set_tempo",
                    target=PatchTarget(measure=1, onset_quarter="0"),
                    after={"beat_unit": "quarter", "bpm": 90},
                    confidence=0.95,
                    evidence=xss_evidence,
                )
            ],
        )

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            out_html = build_offline_panel(
                bundle=bundle,
                bundle_dir=d,
                out_html=d / "panel.html",
                proposed_patch=proposed,
            )
            html_text = out_html.read_text(encoding="utf-8")

        # Strict CSP: no unsafe-inline anywhere, strict hash-based script-src and style-src
        self.assertNotIn("unsafe-inline", html_text)
        self.assertIn("object-src 'none'", html_text)
        self.assertIn("base-uri 'none'", html_text)
        self.assertIn("form-action 'none'", html_text)

        # No innerHTML or inline onclick handlers in panel template
        self.assertNotIn(".innerHTML", html_text)
        self.assertNotIn("onclick=", html_text)

        # Script-breaking sequences in embedded JSON must be escaped
        self.assertNotIn("</script><script>", html_text)
        self.assertIn("<\\/script>", html_text)
        self.assertIn("<\\!-- evil -->", html_text)

        # Verify CSP SHA-256 hashes exactly match <style> and <script> blocks
        style_match = re.search(r"<style>(.*?)</style>", html_text, re.DOTALL)
        script_match = re.search(r"<script>(.*?)</script>", html_text, re.DOTALL)
        assert style_match is not None and script_match is not None
        expected_style_hash = base64.b64encode(
            hashlib.sha256(style_match.group(1).encode("utf-8")).digest()
        ).decode("ascii")
        expected_script_hash = base64.b64encode(
            hashlib.sha256(script_match.group(1).encode("utf-8")).digest()
        ).decode("ascii")
        self.assertIn(f"style-src 'sha256-{expected_style_hash}'", html_text)
        self.assertIn(f"script-src 'sha256-{expected_script_hash}'", html_text)

    def test_panel_rejects_crop_path_traversal_and_non_png_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            secret = root / "secret.png"
            secret.write_bytes(b"\x89PNG\r\n\x1a\n" + b"SECRET_DATA")
            bundle_dir = root / "bundle"
            bundle_dir.mkdir()

            for bad_path in ("../secret.png", str(secret), "crops/../../secret.png", "crops/note.txt"):
                bundle = IssueBundleV1(
                    job_id="job-trav",
                    created_at_utc="2026-01-01T00:00:00Z",
                    bindings=PatchBindings(base_musicxml_sha256="a" * 64),
                    measure_count=1,
                    total_issues=1,
                    items=[
                        IssueBundleItem(
                            issue_id="ISS-001",
                            code="NOTE_HEAD_COUNT",
                            severity="blocker",
                            page=1,
                            measure_ordinal=1,
                            detail="test",
                            source_crop_path=bad_path,
                        )
                    ],
                )
                with self.assertRaises(Score2AudioError) as ctx:
                    build_offline_panel(bundle=bundle, bundle_dir=bundle_dir, out_html=root / "out.html")
                self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR, bad_path)

            # A file inside bundle_dir with .png suffix but invalid magic header must NOT be embedded
            fake_png = bundle_dir / "fake.png"
            fake_png.write_text("TOP SECRET PLAINTEXT", encoding="utf-8")
            bundle_fake = IssueBundleV1(
                job_id="job-fake-png",
                created_at_utc="2026-01-01T00:00:00Z",
                bindings=PatchBindings(base_musicxml_sha256="a" * 64),
                measure_count=1,
                total_issues=1,
                items=[
                    IssueBundleItem(
                        issue_id="ISS-001",
                        code="NOTE_HEAD_COUNT",
                        severity="blocker",
                        page=1,
                        measure_ordinal=1,
                        detail="test",
                        source_crop_path="fake.png",
                    )
                ],
            )
            out_html = build_offline_panel(bundle=bundle_fake, bundle_dir=bundle_dir, out_html=root / "out2.html")
            html_out_text = out_html.read_text(encoding="utf-8")
            self.assertIn('"sourceImage": null', html_out_text)
            self.assertNotIn(base64.b64encode(b"TOP SECRET PLAINTEXT").decode("ascii"), html_out_text)
            self.assertNotIn("data:image/png;base64,iVBOR", html_out_text)


class TestWorkspaceAndManifestSecurity(unittest.TestCase):
    def test_safe_child_path_blocks_traversal_abs_and_nul(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ok = safe_child_path(root, "versions/v001.musicxml")
            self.assertEqual(ok, (root / "versions" / "v001.musicxml").resolve())

            for bad in ("../outside", "a/../../outside", "/etc/passwd", "C:\\Windows\\win.ini", "a\x00b", "."):
                with self.assertRaises(Score2AudioError) as ctx:
                    safe_child_path(root, bad)
                self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR, bad)

            # Symlink escaping root must be rejected
            outside_file = root.parent / f"s2a-outside-{os.getpid()}.txt"
            outside_file.write_text("secret", encoding="utf-8")
            link = root / "escape-link.txt"
            try:
                link.symlink_to(outside_file)
            except OSError:
                pass
            else:
                with self.assertRaises(Score2AudioError):
                    safe_child_path(root, "escape-link.txt")
            finally:
                outside_file.unlink(missing_ok=True)

    def test_tampered_manifest_path_traversal_rejected_by_audit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "score.musicxml"
            score.write_text(MINIMAL_XML, encoding="utf-8")
            ws, _ = ingest_job(score, d / "job", auto_vector_ref=False)

            # Tamper active_musicxml to escape workspace
            m_data = json.loads(ws.manifest_path.read_text(encoding="utf-8"))
            m_data["active_musicxml"] = "../score.musicxml"
            ws.manifest_path.write_text(json.dumps(m_data), encoding="utf-8")

            with self.assertRaises(Score2AudioError) as ctx:
                audit_job(ws)
            self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR)

    def test_read_json_limited_rejects_nan_and_infinity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "nan.json"
            for bad_json in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
                p.write_text(bad_json, encoding="utf-8")
                with self.assertRaises(Score2AudioError) as ctx:
                    read_json_limited(p)
                self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR, bad_json)

    def test_workspace_rejects_unsafe_job_id_and_version_label(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            score = d / "score.musicxml"
            score.write_text(MINIMAL_XML, encoding="utf-8")
            ws = JobWorkspace(d / "job-bad-id")
            with self.assertRaises(Score2AudioError):
                ws.create(source_input=score, source_kind="musicxml", job_id="../evil")

            ws_ok, manifest = ingest_job(score, d / "job-ok", auto_vector_ref=False)
            with self.assertRaises(Score2AudioError):
                ws_ok.save_version(manifest, MINIMAL_XML.encode("utf-8"), label="../../escape")


class TestXmlAndMxlSecurity(unittest.TestCase):
    def test_rejects_entity_beyond_64kb_and_internal_dtd_subset(self) -> None:
        padding = b"<!-- " + (b"A" * 70_000) + b" -->\n"
        late_entity = (
            b'<?xml version="1.0"?>\n'
            + padding
            + b'<!DOCTYPE foo [<!ENTITY xxe "boom">]><score-partwise>&xxe;</score-partwise>'
        )
        with self.assertRaises(Score2AudioError) as ctx:
            parse_xml_bytes_safe(late_entity)
        self.assertEqual(ctx.exception.code, ExitCode.AUDIT_OR_OMR_BLOCKED)

        internal_subset = b'<?xml version="1.0"?><!DOCTYPE score-partwise [<!ELEMENT a ANY>]><score-partwise/>'
        with self.assertRaises(Score2AudioError):
            parse_xml_bytes_safe(internal_subset)

        with self.assertRaises(Score2AudioError):
            parse_xml_bytes_safe(b"<score-partwise>\x00</score-partwise>")

        # Standard external-reference-only MusicXML DOCTYPE remains accepted
        standard_doctype = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<!DOCTYPE score-partwise PUBLIC "-//Recordare//DTD MusicXML 4.0 Partwise//EN" '
            b'"http://www.musicxml.org/dtds/partwise.dtd">\n'
            + MINIMAL_XML.split("\n", 1)[1].encode("utf-8")
        )
        _, _, count = read_score_bytes(standard_doctype)
        self.assertEqual(count, 1)

    def test_mxl_blocks_zip_bomb_entry_flood_and_path_traversal(self) -> None:
        # 1. Path traversal in container.xml
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="../evil.xml"/></rootfiles></container>',
            )
            zf.writestr("../evil.xml", MINIMAL_XML)
        with self.assertRaises(Score2AudioError):
            read_score_bytes(buf.getvalue(), is_mxl=True)

        # 2. Entry flood (> 256 entries)
        buf_flood = io.BytesIO()
        with zipfile.ZipFile(buf_flood, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="score.xml"/></rootfiles></container>',
            )
            zf.writestr("score.xml", MINIMAL_XML)
            for idx in range(260):
                zf.writestr(f"junk/{idx}.txt", "x")
        with self.assertRaises(Score2AudioError):
            read_score_bytes(buf_flood.getvalue(), is_mxl=True)

        # 3. High-compression-ratio zip bomb (> 1 MiB expanded at > 100x ratio)
        buf_bomb = io.BytesIO()
        bomb_xml = MINIMAL_XML + ("<!-- " + (" " * 1_500_000) + " -->")
        with zipfile.ZipFile(buf_bomb, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr(
                "META-INF/container.xml",
                '<container><rootfiles><rootfile full-path="score.xml"/></rootfiles></container>',
            )
            zf.writestr("score.xml", bomb_xml)
        with self.assertRaises(Score2AudioError) as ctx:
            read_score_bytes(buf_bomb.getvalue(), is_mxl=True)
        self.assertEqual(ctx.exception.code, ExitCode.AUDIT_OR_OMR_BLOCKED)

    def test_source_expression_issues_blocks_xxe_entity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "xxe.musicxml"
            p.write_text(
                '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "1">]><score-partwise/>',
                encoding="utf-8",
            )
            with self.assertRaises(Score2AudioError):
                source_expression_issues(p, {"forbidUnprintedDynamics": True})

    def test_malformed_durations_and_fractions_handled_safely(self) -> None:
        bad_dur_xml = MINIMAL_XML.replace("<duration>16</duration>", "<duration>NaN</duration>")
        root, ns, _ = read_score_bytes(bad_dur_xml.encode("utf-8"))
        m1 = root.find(ns + "part/" + ns + "measure")
        assert m1 is not None
        events, _ = extract_measure_events(m1, ns, 4)
        self.assertEqual(events[0].duration, 0)
        totals = voice_durations_in_measure(m1, ns, 4)
        self.assertEqual(totals["1"], 0)

        with self.assertRaises(Score2AudioError):
            parse_fraction("1/99999999")
        with self.assertRaises(Score2AudioError):
            parse_fraction("1" * 40)


class TestSubprocessAndMidiSecurity(unittest.TestCase):
    def test_windows_bat_cmd_blocks_batbadbut_metacharacters(self) -> None:
        with patch("score2audio.adapters.base.platform.system", return_value="Windows"):
            # Safe .bat invocation works
            safe = build_popen_args([r"C:\Tools\audiveris.bat", r"C:\Scores\My Score (v1).pdf"])
            self.assertIsInstance(safe, str)
            self.assertIn("cmd.exe", str(safe))

            # Metacharacters in args must be blocked for .bat / .cmd
            for evil in (
                r"C:\Scores\a&calc.pdf",
                r"C:\Scores\a|calc.pdf",
                r"C:\Scores\a>out.txt",
                r"C:\Scores\%COMSPEC%.pdf",
                r"C:\Scores\a^b.pdf",
                'C:\\Scores\\a"b.pdf',
                "C:\\Scores\\a\ncalc.pdf",
            ):
                with self.assertRaises(Score2AudioError) as ctx:
                    build_popen_args([r"C:\Tools\tool.cmd", evil])
                self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR, evil)

            # .exe and .py do not go through cmd.exe and handle paths safely as argv lists
            exe_args = build_popen_args([r"C:\Program Files\MuseScore 4\bin\MuseScore4.exe", r"C:\Scores\a&b.musicxml"])
            self.assertIsInstance(exe_args, list)

    def test_subprocess_blocks_nul_bytes_and_bad_log_label(self) -> None:
        with self.assertRaises(Score2AudioError):
            build_popen_args(["tool", "bad\x00arg"])

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            with self.assertRaises(Score2AudioError):
                run_external_tool(
                    ["true"],
                    cwd=d,
                    log_dir=d,
                    label="../escape",
                    timeout=5,
                    error_code=ExitCode.IO_ERROR,
                )

    def test_truncated_midi_raises_value_error_not_index_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Valid header claiming 1 track of 4 bytes, truncated mid-event
            bad_midi = Path(td) / "trunc.mid"
            bad_midi.write_bytes(b"MThd\x00\x00\x00\x06\x00\x00\x00\x01\x01\xe0MTrk\x00\x00\x00\x03\x00\x90\x3c")
            with self.assertRaises(ValueError):
                read_midi(bad_midi)


class TestModelsPatchAndMcpSecurity(unittest.TestCase):
    def test_patch_model_rejects_unsafe_ids_and_oversized_payloads(self) -> None:
        # Unsafe operation ID (XSS / traversal chars)
        with self.assertRaises(ValidationError):
            PatchOperation(
                id="op');alert(1);//",
                op="set_tempo",
                target=PatchTarget(measure=1),
                confidence=0.9,
                evidence="Attempting injection in op id.",
            )

        # Too many keys in after dict (> 32)
        with self.assertRaises(ValidationError):
            PatchOperation(
                id="op-keys",
                op="set_tempo",
                target=PatchTarget(measure=1),
                after={f"k{i}": i for i in range(40)},
                confidence=0.9,
                evidence="Oversized dict key count.",
            )

        # Deeply nested dict (> depth 4)
        nested: dict = {"a": 1}
        for _ in range(6):
            nested = {"wrap": nested}
        with self.assertRaises(ValidationError):
            PatchOperation(
                id="op-depth",
                op="set_tempo",
                target=PatchTarget(measure=1),
                after=nested,
                confidence=0.9,
                evidence="Deeply nested payload.",
            )

    def test_patch_engine_validates_beat_unit_octave_and_ending(self) -> None:
        score_bytes = MINIMAL_XML.encode("utf-8")
        base_sha = sha256_bytes(score_bytes)

        bad_ops = [
            {
                "id": "bad-beat-unit",
                "op": "set_tempo",
                "target": {"measure": 1, "onset_quarter": "0"},
                "after": {"beat_unit": "evil-unit", "bpm": 90},
                "confidence": 0.99,
                "evidence": "Invalid beat unit.",
            },
            {
                "id": "bad-octave",
                "op": "add_note_or_rest",
                "target": {"measure": 1, "staff": "1", "voice": "1"},
                "after": {"step": "C", "octave": 99, "duration_quarter": "1"},
                "confidence": 0.99,
                "evidence": "Out of range octave.",
            },
            {
                "id": "bad-ending",
                "op": "set_repeat_or_ending",
                "target": {"measure": 1},
                "after": {"ending_number": "1<script>"},
                "confidence": 0.99,
                "evidence": "Malformed ending number.",
            },
        ]
        for op in bad_ops:
            out, rep = apply_patch_bytes(
                score_bytes,
                {
                    "schema_version": "score2audio-patch-v1",
                    "bindings": {"base_musicxml_sha256": base_sha},
                    "operations": [op],
                },
                enforce_duration_conservation=False,
            )
            self.assertIsNone(out)
            self.assertEqual(rep.status, "rejected", op["id"])

    def test_mcp_root_confinement_and_patch_json_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "allowed"
            root.mkdir()
            inside = root / "job-1"
            self.assertEqual(resolve_mcp_path(str(inside), root), inside.resolve())

            with self.assertRaises(Score2AudioError):
                resolve_mcp_path(str(Path(td) / "outside"), root)
            with self.assertRaises(Score2AudioError):
                resolve_mcp_path(str(root / ".." / "outside"), root)
            with self.assertRaises(Score2AudioError):
                resolve_mcp_path("bad\x00path", root)

            with self.assertRaises(Score2AudioError):
                parse_mcp_patch_json("[]")
            with self.assertRaises(Score2AudioError):
                parse_mcp_patch_json('{"a": NaN}')
            with self.assertRaises(Score2AudioError):
                parse_mcp_patch_json("{" + (" " * 2_000_005) + "}")


class TestDosAndSupplyChainSecurity(unittest.TestCase):
    def test_packer_open_image_safe_blocks_pixel_bomb(self) -> None:
        from PIL import Image
        from score2audio.bundle.packer import _open_image_safe

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "tiny.png"
            Image.new("RGB", (10, 10), "white").save(p, format="PNG")
            with _open_image_safe(p) as im:
                self.assertEqual(im.size, (10, 10))

            with patch("score2audio.bundle.packer.MAX_IMAGE_PIXELS", 50):
                with self.assertRaises((ValueError, Image.DecompressionBombError)):
                    _open_image_safe(p)

    def test_vector_ref_rejects_pdf_exceeding_max_pages(self) -> None:
        from score2audio.audit.vector_ref import extract_vector_reference

        class _FakePdf:
            pages = [object()] * 105
            metadata: dict = {}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        class _FakePdfPlumber:
            @staticmethod
            def open(_path):
                return _FakePdf()

        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "huge.pdf"
            pdf.write_bytes(b"%PDF-1.4\n%%EOF\n")
            with patch("score2audio.audit.vector_ref._require_pdfplumber", return_value=_FakePdfPlumber):
                with self.assertRaises(Score2AudioError) as ctx:
                    extract_vector_reference(pdf)
                self.assertEqual(ctx.exception.code, ExitCode.INPUT_ERROR)

    def test_github_workflows_pin_actions_to_full_commit_sha(self) -> None:
        workflows_dir = Path(__file__).resolve().parents[1] / ".github" / "workflows"
        self.assertTrue(workflows_dir.is_dir())
        uses_re = re.compile(r"^\s*-?\s*uses:\s*([^\s#]+)")
        sha_re = re.compile(r"^[^@]+@[0-9a-f]{40}$")
        found = 0
        for wf in sorted(workflows_dir.glob("*.yml")):
            for line in wf.read_text(encoding="utf-8").splitlines():
                m = uses_re.match(line)
                if m:
                    found += 1
                    self.assertRegex(
                        m.group(1),
                        sha_re,
                        f"Unpinned GitHub Action in {wf.name}: {m.group(1)}",
                    )
        self.assertGreaterEqual(found, 4)


if __name__ == "__main__":
    unittest.main()
