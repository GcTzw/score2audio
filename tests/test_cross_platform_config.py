"""Cross-platform configuration and tool discovery tests (Windows, macOS, Linux)."""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

from score2audio.config import default_config_path, install_hint, locate_tool, os_default_candidates, run_doctor
from score2audio.errors import ExitCode, Score2AudioError


class TestCrossPlatformConfig(unittest.TestCase):
    def test_macos_candidates_include_app_bundles_and_homebrew(self) -> None:
        ms = [p.as_posix() for p in os_default_candidates("musescore", os_name="Darwin")]
        self.assertTrue(any("MuseScore 4.app/Contents/MacOS/mscore" in p for p in ms))
        aud = [p.as_posix() for p in os_default_candidates("audiveris", os_name="Darwin")]
        self.assertTrue(any("Audiveris.app/Contents/MacOS/Audiveris" in p for p in aud))
        ff = [p.as_posix() for p in os_default_candidates("ffmpeg", os_name="Darwin")]
        self.assertIn("/opt/homebrew/bin/ffmpeg", ff)
        self.assertIn("brew install", install_hint("ffmpeg", os_name="Darwin"))
        self.assertIn("Application Support", default_config_path("Darwin").as_posix())

    def test_windows_candidates_include_exe_paths_and_winget_hints(self) -> None:
        ms = [str(p) for p in os_default_candidates("musescore", os_name="Windows")]
        self.assertTrue(any("MuseScore4.exe" in p for p in ms))
        aud = [str(p) for p in os_default_candidates("audiveris", os_name="Windows")]
        self.assertTrue(any("Audiveris.exe" in p for p in aud))
        ff = [str(p) for p in os_default_candidates("ffmpeg", os_name="Windows")]
        self.assertTrue(any("ffmpeg.exe" in p for p in ff))
        self.assertIn("winget install", install_hint("musescore", os_name="Windows"))

    def test_locate_priority_cli_env_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cli_bin = d / "cli-tool"
            env_bin = d / "env-tool"
            cfg_bin = d / "cfg-tool"
            for f in (cli_bin, env_bin, cfg_bin):
                f.write_text("#!/bin/sh\n", encoding="utf-8")

            # CLI wins over env and config
            old_env = os.environ.get("SCORE2AUDIO_MUSESCORE")
            os.environ["SCORE2AUDIO_MUSESCORE"] = str(env_bin)
            try:
                path, src = locate_tool("musescore", supplied=cli_bin, config={"tools": {"musescore": str(cfg_bin)}})
                self.assertEqual(path, cli_bin.resolve())
                self.assertEqual(src, "cli")

                # Env wins over config
                path, src = locate_tool("musescore", config={"tools": {"musescore": str(cfg_bin)}})
                self.assertEqual(path, env_bin.resolve())
                self.assertEqual(src, "env:SCORE2AUDIO_MUSESCORE")

                # Config wins when env unset
                del os.environ["SCORE2AUDIO_MUSESCORE"]
                path, src = locate_tool("musescore", config={"tools": {"musescore": str(cfg_bin)}})
                self.assertEqual(path, cfg_bin.resolve())
                self.assertEqual(src, "config")
            finally:
                if old_env is None:
                    os.environ.pop("SCORE2AUDIO_MUSESCORE", None)
                else:
                    os.environ["SCORE2AUDIO_MUSESCORE"] = old_env

    def test_missing_required_tool_raises_exit_3(self) -> None:
        with self.assertRaises(Score2AudioError) as ctx:
            locate_tool("musescore", supplied="/nonexistent/path/mscore")
        self.assertEqual(ctx.exception.code, ExitCode.MISSING_DEPENDENCY)

    def test_doctor_returns_valid_schema(self) -> None:
        rep = run_doctor(probe_versions=False)
        self.assertEqual(rep.schema_version, "score2audio-doctor-v1")
        self.assertTrue(rep.ready_for_offline_audit)
        self.assertIn("musescore", rep.tools)
        self.assertIn("homr", rep.tools)
        self.assertIn("oemer", rep.tools)


if __name__ == "__main__":
    unittest.main()
