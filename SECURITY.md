# Security Policy

## Supported Versions

| Version | Supported |
| ------- | --------- |
| `2.0.x` (`main`) | Yes |
| `0.3.x` (`v0.3.1-legacy`) | No (archived) |

## Threat Model & Security Boundaries

Score2Audio v2 is a **local-first** CLI and optional MCP toolchain that processes untrusted or semi-trusted inputs:

- User-supplied sheet music PDFs, MusicXML (`.musicxml`/`.xml`), and compressed MXL (`.mxl`) archives.
- AI-generated declarative patches (`score2audio-patch-v1`) and offline review bundles (`issue-bundle.json`).
- Outputs rendered by external local binaries (Audiveris, MuseScore 4, FFmpeg, optional homr/oemer).

### Built-in Defenses

1. **Zero-Network Offline Panel & Strict CSP**: `review-panel.html` uses pure DOM APIs (no `innerHTML` / inline event handlers), escapes embedded JSON for HTML `<script>` contexts, validates PNG magic headers, and enforces a SHA-256 hash-based Content Security Policy (`default-src 'none'; img-src data:; style-src 'sha256-...'; script-src 'sha256-...'; object-src 'none'; base-uri 'none'; form-action 'none'`).
2. **Workspace Path Confinement**: All internal manifest references, version labels, run directories, and bundle crop paths are confined within their workspace/bundle root via `safe_child_path()`, rejecting absolute paths, drive prefixes, `..` traversal, NUL bytes, and escaping symlinks.
3. **XML & MXL Bomb Hardening**: All XML parsing flows through `parse_xml_bytes_safe()` / `parse_xml_file_safe()`, which reject `<!ENTITY`, `<!ELEMENT`, `<!ATTLIST`, `<!NOTATION`, internal DTD subsets, and NUL bytes across the entire payload. MXL archives enforce entry count limits, path traversal checks, streaming decompression size caps, and compression-ratio limits.
4. **Safe Subprocess Execution**: External tools run without shell interpolation (`shell=False`) with process-tree timeout cleanup. On Windows, `.bat`/`.cmd` invocations reject `cmd.exe` metacharacters (`& | < > ^ % ! " \r \n`) to block BatBadBut-style command injection.
5. **Minimal Disclosure**: `ai-review-pack.zip` includes only suspect measure crops and XML snippets — never the full source PDF.
6. **Optional MCP Filesystem Confinement**: When running `score2audio-mcp`, set the `SCORE2AUDIO_MCP_ROOT` environment variable to restrict all MCP tool paths to a designated directory:
   ```bash
   export SCORE2AUDIO_MCP_ROOT="/path/to/your/scores-workspace"
   score2audio-mcp
   ```
7. **Deterministic Guardrails**: AI cannot run arbitrary code or write raw XML; all mutations pass Pydantic schema validation (`extra="forbid"`, bounded payloads, safe ID patterns), cryptographic SHA-256 bindings, optimistic `before` locks, and post-patch invariants.

## Reporting a Vulnerability

If you discover a security vulnerability in Score2Audio, please **do not** open a public issue with exploit details. Instead:

1. Use GitHub's private **Security Advisories** ("Report a vulnerability") under the repository's **Security** tab, or contact the repository maintainer directly.
2. Include a minimal reproduction (sample input or command, expected vs. actual behavior, OS and Python version).
3. We will acknowledge receipt and work on a fix and regression test before public disclosure.
