"""Cross-platform configuration and external tool discovery (Windows, macOS, Linux)."""
from __future__ import annotations

import importlib.metadata
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tomllib

from score2audio import __version__
from score2audio.errors import ExitCode, Score2AudioError
from score2audio.models import DoctorReport, OptionalPackageStatus, ToolStatus


def default_config_path(os_name: str | None = None) -> Path:
    system = (os_name or platform.system()).lower()
    if system == "windows":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "score2audio" / "config.toml"
    if system == "darwin":
        return Path.home() / "Library" / "Application Support" / "score2audio" / "config.toml"
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base_dir = Path(xdg) if xdg else Path.home() / ".config"
    return base_dir / "score2audio" / "config.toml"


def load_user_config(config_path: Path | None = None) -> dict:
    path = config_path or default_config_path()
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}


def os_default_candidates(tool: str, os_name: str | None = None) -> list[Path]:
    """Return platform-specific standard installation paths for Windows, macOS, and Linux."""
    system = (os_name or platform.system()).lower()
    home = Path.home()
    if system == "darwin":
        if tool == "musescore":
            return [
                Path("/Applications/MuseScore 4.app/Contents/MacOS/mscore"),
                home / "Applications/MuseScore 4.app/Contents/MacOS/mscore",
                Path("/Applications/MuseScore 4.app/Contents/MacOS/MuseScore"),
                Path("/opt/homebrew/bin/mscore"),
                Path("/usr/local/bin/mscore"),
            ]
        if tool == "audiveris":
            return [
                Path("/Applications/Audiveris.app/Contents/MacOS/Audiveris"),
                home / "Applications/Audiveris.app/Contents/MacOS/Audiveris",
                Path("/opt/homebrew/bin/audiveris"),
            ]
        if tool == "ffmpeg":
            return [
                Path("/opt/homebrew/bin/ffmpeg"),
                Path("/usr/local/bin/ffmpeg"),
            ]
        return []

    if system == "windows":
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        local_app = Path(os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local")))
        if tool == "musescore":
            return [
                pf / "MuseScore 4" / "bin" / "MuseScore4.exe",
                local_app / "Programs" / "MuseScore 4" / "bin" / "MuseScore4.exe",
                pf86 / "MuseScore 4" / "bin" / "MuseScore4.exe",
            ]
        if tool == "audiveris":
            return [
                pf / "Audiveris" / "Audiveris.exe",
                local_app / "Programs" / "Audiveris" / "Audiveris.exe",
            ]
        if tool == "ffmpeg":
            return [
                pf / "FFmpeg" / "bin" / "ffmpeg.exe",
                Path(r"C:\FFmpeg\bin\ffmpeg.exe"),
                home / "scoop" / "shims" / "ffmpeg.exe",
                Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            ]
        return []

    # Linux
    if tool == "musescore":
        return [
            home / ".local/bin/mscore4",
            home / ".local/bin/mscore",
            Path("/usr/local/bin/mscore4"),
            Path("/usr/bin/mscore4"),
            Path("/usr/bin/mscore"),
            Path("/usr/bin/musescore"),
        ]
    if tool == "audiveris":
        return [
            home / ".local/bin/audiveris",
            Path("/opt/audiveris/bin/Audiveris"),
            Path("/usr/bin/audiveris"),
        ]
    if tool == "ffmpeg":
        return [Path("/usr/bin/ffmpeg"), Path("/usr/local/bin/ffmpeg")]
    return []


_TOOL_META: dict[str, dict[str, object]] = {
    "musescore": {
        "env": "SCORE2AUDIO_MUSESCORE",
        "path_names": ("MuseScore4", "mscore4", "mscore", "musescore4", "musescore", "MuseScore"),
        "hints": {
            "darwin": "brew install --cask musescore",
            "windows": "winget install Musescore.Musescore",
            "linux": "Install MuseScore Studio 4 AppImage or set SCORE2AUDIO_MUSESCORE",
        },
    },
    "audiveris": {
        "env": "SCORE2AUDIO_AUDIVERIS",
        "path_names": ("Audiveris", "audiveris"),
        "hints": {
            "darwin": "Download Audiveris macOS .dmg from https://github.com/Audiveris/audiveris/releases",
            "windows": "Download Audiveris Windows .msi from https://github.com/Audiveris/audiveris/releases",
            "linux": "Install Audiveris .deb from https://github.com/Audiveris/audiveris/releases or set SCORE2AUDIO_AUDIVERIS",
        },
    },
    "ffmpeg": {
        "env": "SCORE2AUDIO_FFMPEG",
        "path_names": ("ffmpeg",),
        "hints": {
            "darwin": "brew install ffmpeg",
            "windows": "winget install Gyan.FFmpeg",
            "linux": "sudo apt-get install -y ffmpeg",
        },
    },
    "homr": {
        "env": "SCORE2AUDIO_HOMR",
        "path_names": ("homr",),
        "hints": {
            "darwin": "uv pip install 'score2audio[alt-omr-homr]'",
            "windows": "uv pip install \"score2audio[alt-omr-homr]\"",
            "linux": "uv pip install 'score2audio[alt-omr-homr]'",
        },
    },
    "oemer": {
        "env": "SCORE2AUDIO_OEMER",
        "path_names": ("oemer",),
        "hints": {
            "darwin": "uv pip install 'score2audio[alt-omr-oemer]'",
            "windows": "uv pip install \"score2audio[alt-omr-oemer]\"",
            "linux": "uv pip install 'score2audio[alt-omr-oemer]'",
        },
    },
}


def install_hint(tool: str, os_name: str | None = None) -> str:
    system = (os_name or platform.system()).lower()
    key = "darwin" if system == "darwin" else ("windows" if system == "windows" else "linux")
    hints = _TOOL_META.get(tool, {}).get("hints", {})
    if isinstance(hints, dict):
        return str(hints.get(key, f"Install {tool} and add it to PATH"))
    return f"Install {tool} and add it to PATH"


def locate_tool(
    tool: str,
    supplied: str | Path | None = None,
    *,
    required: bool = True,
    os_name: str | None = None,
    config: dict | None = None,
) -> tuple[Path | None, str | None]:
    """Resolve an external executable in priority order: CLI -> env -> config.toml -> OS defaults -> PATH."""
    meta = _TOOL_META.get(tool)
    if meta is None:
        raise Score2AudioError(ExitCode.INPUT_ERROR, f"Unknown external tool: {tool}")

    # 1. Explicit CLI flag
    if supplied:
        p = Path(supplied).expanduser().resolve()
        if p.is_file():
            return p, "cli"
        raise Score2AudioError(
            ExitCode.MISSING_DEPENDENCY,
            f"找不到指定的 {tool} 可執行檔：{supplied}",
        )

    # 2. Environment variable
    env_var = str(meta["env"])
    env_val = os.environ.get(env_var)
    if env_val and env_val.strip():
        p = Path(env_val.strip()).expanduser().resolve()
        if p.is_file():
            return p, f"env:{env_var}"
        raise Score2AudioError(
            ExitCode.MISSING_DEPENDENCY,
            f"環境變數 {env_var} 指向無效路徑：{env_val}",
        )

    # 3. User config.toml ([tools] table)
    cfg = config if config is not None else load_user_config()
    cfg_val = cfg.get("tools", {}).get(tool) if isinstance(cfg.get("tools"), dict) else None
    if cfg_val:
        p = Path(str(cfg_val)).expanduser().resolve()
        if p.is_file():
            return p, "config"

    # 4. OS default paths
    for cand in os_default_candidates(tool, os_name=os_name):
        if cand.is_file():
            return cand.resolve(), "os_default"

    # 5. PATH lookup
    for name in meta["path_names"]:  # type: ignore[index]
        found = shutil.which(str(name))
        if found:
            return Path(found).resolve(), "path"

    if required:
        raise Score2AudioError(
            ExitCode.MISSING_DEPENDENCY,
            f"未找到 {tool}。請安裝並設定 {env_var} 或透過選項指定路徑。建議：{install_hint(tool, os_name)}",
        )
    return None, None


_VERSION_ERROR_RE = re.compile(
    r"(?i)(error in command line|not a valid option|unrecognized option|unknown option|invalid option|usage:|traceback|exception)"
)
_AUDIVERIS_VER_RE = re.compile(r"(?i)\b(?:audiveris\s+)?v?(\d+\.\d+(?:\.\d+)*(?:-[A-Za-z0-9._-]+)?)\b")


def _extract_clean_version(tool: str, text: str, returncode: int) -> str | None:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    if tool == "audiveris":
        # Audiveris logs start with INFO/WARN/ERROR; scan for an explicit version banner
        for ln in lines:
            if _VERSION_ERROR_RE.search(ln):
                continue
            if re.search(r"(?i)\baudiveris\b", ln):
                m = _AUDIVERIS_VER_RE.search(ln)
                if m:
                    return f"Audiveris {m.group(1)}"
        if returncode == 0:
            for ln in lines:
                if _VERSION_ERROR_RE.search(ln) or ln.startswith(("WARN", "ERROR")):
                    continue
                m = _AUDIVERIS_VER_RE.search(ln)
                if m:
                    return f"Audiveris {m.group(1)}"
        return None

    if returncode != 0:
        return None
    for ln in lines:
        if _VERSION_ERROR_RE.search(ln):
            continue
        return ln[:120]
    return None


def _probe_version(tool: str, path: Path) -> str | None:
    if tool == "ffmpeg":
        candidates = (["-version"],)
    elif tool == "audiveris":
        # Audiveris 5.x rejects GNU "--version"; try single-dash "-version" then "-help".
        candidates = (["-version"], ["-help"])
    else:
        candidates = (["--version"],)

    env = dict(os.environ)
    if platform.system().lower() == "linux" and tool == "musescore":
        env.setdefault("QT_QPA_PLATFORM", "offscreen")

    for flags in candidates:
        try:
            proc = subprocess.run(
                [str(path), *flags],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        combined = "\n".join(part for part in (proc.stdout, proc.stderr) if part)
        ver = _extract_clean_version(tool, combined, proc.returncode)
        if ver:
            return ver
    return None


def _check_optional_packages() -> list[OptionalPackageStatus]:
    specs = [
        ("pdfplumber", "pdf-vision"),
        ("pypdfium2", "pdf-vision"),
        ("numpy", "audio-review"),
        ("scipy", "audio-review"),
        ("homr", "alt-omr-homr"),
        ("oemer", "alt-omr-oemer"),
        ("mcp", "mcp"),
    ]
    results: list[OptionalPackageStatus] = []
    for pkg, extra in specs:
        try:
            ver = importlib.metadata.version(pkg)
            results.append(OptionalPackageStatus(name=pkg, installed=True, version=ver, extra=extra))
        except importlib.metadata.PackageNotFoundError:
            results.append(OptionalPackageStatus(name=pkg, installed=False, version=None, extra=extra))
    return results


def run_doctor(*, probe_versions: bool = True) -> DoctorReport:
    sys_name = platform.system()
    cfg_path = default_config_path(sys_name)
    cfg = load_user_config(cfg_path)
    tools: dict[str, ToolStatus] = {}
    for name in ("audiveris", "musescore", "ffmpeg", "homr", "oemer"):
        path, source = locate_tool(name, required=False, os_name=sys_name, config=cfg)
        ver = _probe_version(name, path) if (path and probe_versions) else None
        tools[name] = ToolStatus(
            name=name,
            found=path is not None,
            path=str(path) if path else None,
            version=ver,
            source=source,
            install_hint=None if path else install_hint(name, sys_name),
        )
    pkgs = _check_optional_packages()
    return DoctorReport(
        app_version=__version__,
        os_name=sys_name,
        arch=platform.machine(),
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        config_path=str(cfg_path),
        tools=tools,
        optional_packages=pkgs,
        ready_for_offline_audit=True,
        ready_for_render=tools["musescore"].found,
        ready_for_pdf_omr=tools["audiveris"].found or tools["homr"].found or tools["oemer"].found,
    )
