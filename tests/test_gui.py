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


if __name__ == "__main__":
    unittest.main()
