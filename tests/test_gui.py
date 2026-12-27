"""Functional and security tests for the Score2Audio v2 local Studio GUI server."""
from __future__ import annotations

import http.client
import json
from pathlib import Path
import re
import tempfile
import threading
import time
import unittest
from urllib.parse import quote

from score2audio.ui.gui_server import create_gui_server
from tests.helpers import make_fake_engines, make_fake_ffmpeg

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class TestGuiServer(unittest.TestCase):
    def _request(
        self,
        port: int,
        method: str,
        path: str,
        *,
        body: bytes | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
        try:
            req_headers = {"Host": f"127.0.0.1:{port}"}
            if headers:
                req_headers.update(headers)
            conn.request(method, path, body=body, headers=req_headers)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, resp_headers, data
        finally:
            conn.close()

    def _poll_task(self, port: int, task_id: str, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            status, _, raw = self._request(port, "GET", f"/api/tasks/{task_id}")
            self.assertEqual(status, 200)
            payload = json.loads(raw.decode("utf-8"))
            if payload["status"] in ("done", "error"):
                return payload
            time.sleep(0.1)
        self.fail(f"Background task {task_id} timed out")

    def test_gui_security_controls_and_full_pipeline_flow(self) -> None:
        fixture = FIXTURES / "engine-samples" / "Practice-Demo.musicxml"
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            omr, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            srv = create_gui_server(
                workspace_root=d / "gui-jobs",
                port=0,
                musescore_exe=synth,
                audiveris_exe=omr,
                ffmpeg_exe=ff,
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Index page serves strict CSP and session token
                status, hdrs, body = self._request(port, "GET", "/")
                self.assertEqual(status, 200)
                self.assertIn("default-src 'self'", hdrs.get("content-security-policy", ""))
                self.assertNotIn("unsafe-inline", hdrs.get("content-security-policy", ""))
                self.assertEqual(hdrs.get("x-frame-options"), "DENY")
                self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
                m_tok = re.search(rb'<meta name="s2a-token" content="([^"]+)"', body)
                assert m_tok is not None
                token = m_tok.group(1).decode("ascii")

                # Static assets load cleanly and JS avoids innerHTML
                st_css, _, _ = self._request(port, "GET", "/assets/styles.css")
                st_js, _, js_bytes = self._request(port, "GET", "/assets/app.js")
                self.assertEqual(st_css, 200)
                self.assertEqual(st_js, 200)
                self.assertNotIn(b".innerHTML", js_bytes)

                # 2. DNS-rebinding Host check rejects non-localhost Host
                st_host, _, _ = self._request(port, "GET", "/api/jobs", headers={"Host": f"evil.example:{port}"})
                self.assertEqual(st_host, 403)

                # 3. CSRF token and Origin checks block unauthorized POSTs
                st_no_tok, _, _ = self._request(port, "POST", "/api/jobs/ingest", body=b"{}")
                self.assertEqual(st_no_tok, 403)
                st_bad_origin, _, _ = self._request(
                    port,
                    "POST",
                    "/api/jobs/ingest",
                    body=b"{}",
                    headers={"X-Score2Audio-Token": token, "Origin": "https://evil.example"},
                )
                self.assertEqual(st_bad_origin, 403)

                # 4. Disallowed upload extension rejected
                st_bad_ext, _, _ = self._request(
                    port,
                    "POST",
                    "/api/upload",
                    body=b"MZevil",
                    headers={"X-Score2Audio-Token": token, "X-Filename": "evil.exe"},
                )
                self.assertEqual(st_bad_ext, 400)

                # 5. Upload Unicode MusicXML and run ingest -> pack -> semantics -> render
                st_up, _, up_raw = self._request(
                    port,
                    "POST",
                    "/api/upload",
                    body=fixture.read_bytes(),
                    headers={
                        "X-Score2Audio-Token": token,
                        "X-Filename": quote("測試 鋼琴.musicxml"),
                    },
                )
                self.assertEqual(st_up, 200, up_raw)
                upload_id = json.loads(up_raw.decode("utf-8"))["upload_id"]

                st_ing, _, ing_raw = self._request(
                    port,
                    "POST",
                    "/api/jobs/ingest",
                    body=json.dumps({"upload_id": upload_id, "auto_vector_ref": False}).encode("utf-8"),
                    headers={"X-Score2Audio-Token": token, "Content-Type": "application/json"},
                )
                self.assertEqual(st_ing, 202, ing_raw)
                ing_task = json.loads(ing_raw.decode("utf-8"))
                job_id = ing_task["job_id"]
                ing_done = self._poll_task(port, ing_task["task_id"])
                self.assertEqual(ing_done["status"], "done", ing_done)

                # Path traversal download blocked
                st_trav, _, _ = self._request(
                    port,
                    "GET",
                    f"/api/jobs/{job_id}/file?path=../../etc/passwd",
                )
                self.assertEqual(st_trav, 400)

                # Pack + offline review panel
                st_pack, _, pack_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/pack",
                    body=b"{}",
                    headers={"X-Score2Audio-Token": token, "Content-Type": "application/json"},
                )
                self.assertEqual(st_pack, 202, pack_raw)
                pack_done = self._poll_task(port, json.loads(pack_raw.decode("utf-8"))["task_id"])
                self.assertEqual(pack_done["status"], "done", pack_done)
                self.assertEqual(pack_done["result"]["panel_path"], "review-panel.html")

                # review-panel.html served with its own SHA-256 hash CSP header
                st_panel, panel_hdrs, _ = self._request(
                    port,
                    "GET",
                    f"/api/jobs/{job_id}/file?path=review-panel.html",
                )
                self.assertEqual(st_panel, 200)
                self.assertIn("sha256-", panel_hdrs.get("content-security-policy", ""))
                self.assertIn("frame-ancestors 'none'", panel_hdrs.get("content-security-policy", ""))

                # Semantics
                st_sem, _, sem_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/semantics",
                    body=b"{}",
                    headers={"X-Score2Audio-Token": token, "Content-Type": "application/json"},
                )
                self.assertEqual(st_sem, 200, sem_raw)

                # Render MP3 + verify Range audio playback support
                st_ren, _, ren_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/render",
                    body=json.dumps({"format": "mp3", "tempo": 92, "strict": True}).encode("utf-8"),
                    headers={"X-Score2Audio-Token": token, "Content-Type": "application/json"},
                )
                self.assertEqual(st_ren, 202, ren_raw)
                ren_done = self._poll_task(port, json.loads(ren_raw.decode("utf-8"))["task_id"])
                self.assertEqual(ren_done["status"], "done", ren_done)
                vrep = ren_done["result"]["verification"]
                self.assertEqual(vrep["exit_code"], 0, vrep)
                audio_rel = vrep["audio_path"]

                st_range, range_hdrs, range_bytes = self._request(
                    port,
                    "GET",
                    f"/api/jobs/{job_id}/file?path={quote(audio_rel)}",
                    headers={"Range": "bytes=0-31"},
                )
                self.assertEqual(st_range, 206)
                self.assertEqual(len(range_bytes), 32)
                self.assertTrue(range_hdrs.get("content-range", "").startswith("bytes 0-31/"))
            finally:
                srv.shutdown()
                srv.state.shutdown()
                srv.server_close()

    def test_gui_ai_assistant_watch_and_a2_reference_audio(self) -> None:
        from score2audio.models import ScorePatchV1

        fixture = FIXTURES / "engine-samples" / "Practice-Demo.musicxml"
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            omr, synth = make_fake_engines(d)
            ff = make_fake_ffmpeg(d)
            srv = create_gui_server(
                workspace_root=d / "gui-jobs",
                port=0,
                musescore_exe=synth,
                audiveris_exe=omr,
                ffmpeg_exe=ff,
            )
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                _, _, body = self._request(port, "GET", "/")
                m_tok = re.search(rb'<meta name="s2a-token" content="([^"]+)"', body)
                assert m_tok is not None
                token = m_tok.group(1).decode("ascii")
                post_hdrs = {"X-Score2Audio-Token": token, "Content-Type": "application/json"}

                # Ingest fixture
                st_up, _, up_raw = self._request(
                    port,
                    "POST",
                    "/api/upload",
                    body=fixture.read_bytes(),
                    headers={"X-Score2Audio-Token": token, "X-Filename": "demo.musicxml"},
                )
                self.assertEqual(st_up, 200, up_raw)
                upload_id = json.loads(up_raw.decode("utf-8"))["upload_id"]

                st_ing, _, ing_raw = self._request(
                    port,
                    "POST",
                    "/api/jobs/ingest",
                    body=json.dumps({"upload_id": upload_id, "auto_vector_ref": False}).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_ing, 202, ing_raw)
                ing_task = json.loads(ing_raw.decode("utf-8"))
                job_id = ing_task["job_id"]
                ing_done = self._poll_task(port, ing_task["task_id"])
                self.assertEqual(ing_done["status"], "done", ing_done)
                active_sha = ing_done["result"]["manifest"]["active_sha256"]

                # 1. AI Assistant endpoint returns bound prompt + valid ScorePatchV1 template
                st_ai, _, ai_raw = self._request(port, "GET", f"/api/jobs/{job_id}/ai-assistant")
                self.assertEqual(st_ai, 200, ai_raw)
                ai_data = json.loads(ai_raw.decode("utf-8"))
                self.assertEqual(ai_data["bindings"]["base_musicxml_sha256"], active_sha)
                self.assertIn(active_sha, ai_data["prompt_text"])
                validated_tpl = ScorePatchV1.model_validate(ai_data["patch_template"])
                self.assertEqual(validated_tpl.bindings.base_musicxml_sha256, active_sha)

                # 2. Live watch mode (without launching GUI MuseScore) detects confirmed.musicxml save & auto-renders
                st_ws, _, ws_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/watch/start",
                    body=json.dumps(
                        {
                            "launch_musescore": False,
                            "auto_render": True,
                            "format": "mp3",
                            "tempo": 90,
                            "poll_interval": 0.1,
                            "settle_seconds": 0.08,
                        }
                    ).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_ws, 200, ws_raw)
                ws_payload = json.loads(ws_raw.decode("utf-8"))
                self.assertTrue(ws_payload["watch"]["active"])
                edit_file = Path(ws_payload["watch"]["edit_file"])
                self.assertTrue(edit_file.is_file())

                # Simulate human saving an edited score in MuseScore (valid XML edit changing SHA)
                xml_text = edit_file.read_text(encoding="utf-8")
                self.assertIn("</score-partwise>", xml_text)
                edit_file.write_text(
                    xml_text.replace("</score-partwise>", "<!-- human-edit -->\n</score-partwise>"),
                    encoding="utf-8",
                )

                deadline = time.monotonic() + 15.0
                latest_detail = None
                while time.monotonic() < deadline:
                    st_j, _, j_raw = self._request(port, "GET", f"/api/jobs/{job_id}")
                    self.assertEqual(st_j, 200)
                    latest_detail = json.loads(j_raw.decode("utf-8"))
                    if (
                        latest_detail["manifest"]["version"] >= 2
                        and latest_detail["watch"]["events_count"] >= 1
                        and latest_detail["verification"] is not None
                    ):
                        break
                    time.sleep(0.15)
                assert latest_detail is not None
                self.assertGreaterEqual(latest_detail["manifest"]["version"], 2, latest_detail["watch"])
                self.assertGreaterEqual(latest_detail["watch"]["events_count"], 1, latest_detail["watch"])
                self.assertIsNotNone(latest_detail["verification"])

                st_stop, _, stop_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/watch/stop",
                    body=b"{}",
                    headers=post_hdrs,
                )
                self.assertEqual(st_stop, 200, stop_raw)
                self.assertFalse(json.loads(stop_raw.decode("utf-8"))["watch"]["active"])

                # 3. Extra suspect measure packing validates input and packs requested measure
                st_bad_pack, _, _ = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/pack",
                    body=json.dumps({"extra_suspect_measures": [99999]}).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_bad_pack, 400)

                st_pack, _, pack_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/pack",
                    body=json.dumps({"extra_suspect_measures": [1]}).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_pack, 202, pack_raw)
                pack_done = self._poll_task(port, json.loads(pack_raw.decode("utf-8"))["task_id"])
                self.assertEqual(pack_done["status"], "done", pack_done)
                bundle_measures = [it["measure_ordinal"] for it in pack_done["result"]["bundle"]["items"]]
                self.assertIn(1, bundle_measures)

                # 4. Reference audio upload (A2) rejects non-audio uploads for reference_audio_upload_id
                st_bad_ref, _, _ = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/render",
                    body=json.dumps({"format": "mp3", "reference_audio_upload_id": upload_id}).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_bad_ref, 400)

                # Upload a fake reference MP3 and run A2-attached render cleanly
                st_au, _, au_raw = self._request(
                    port,
                    "POST",
                    "/api/upload",
                    body=b"ID3" + b"\x00" * 512,
                    headers={"X-Score2Audio-Token": token, "X-Filename": "ref_recording.mp3"},
                )
                self.assertEqual(st_au, 200, au_raw)
                ref_audio_id = json.loads(au_raw.decode("utf-8"))["upload_id"]

                st_ren, _, ren_raw = self._request(
                    port,
                    "POST",
                    f"/api/jobs/{job_id}/render",
                    body=json.dumps(
                        {
                            "format": "mp3",
                            "tempo": 88,
                            "strict": True,
                            "reference_audio_upload_id": ref_audio_id,
                        }
                    ).encode("utf-8"),
                    headers=post_hdrs,
                )
                self.assertEqual(st_ren, 202, ren_raw)
                ren_done = self._poll_task(port, json.loads(ren_raw.decode("utf-8"))["task_id"])
                self.assertEqual(ren_done["status"], "done", ren_done)
                self.assertIsNotNone(ren_done["result"]["verification"]["audio_comparison"])
            finally:
                srv.shutdown()
                srv.state.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
