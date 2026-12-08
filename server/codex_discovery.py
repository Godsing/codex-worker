"""Discover the local OpenAI Codex CLI binary reliably across GUI and shell environments."""

from __future__ import annotations

import glob
import os
import shutil
import subprocess
from pathlib import Path
from typing import List, Optional, Tuple


_VERSION_TOKEN_SPLIT = "."


def _parse_semver_tuple(path_str: str) -> Tuple[int, ...]:
    """Extract numeric version segments from a path for sorting newest-first."""
    for part in Path(path_str).parts:
        cleaned = part.lstrip("v")
        if cleaned and all(seg.isdigit() for seg in cleaned.split(_VERSION_TOKEN_SPLIT)):
            return tuple(int(seg) for seg in cleaned.split(_VERSION_TOKEN_SPLIT))
    return (0,)


def _is_executable_file(path: str) -> bool:
    p = Path(path)
    return p.is_file() and os.access(str(p), os.X_OK)


def _probe_login_shell(shell_name: str, timeout: float = 2.0) -> Optional[str]:
    shell_path = shutil.which(shell_name)
    if not shell_path:
        return None
    try:
        res = subprocess.run(
            [shell_path, "-lc", "command -v codex"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    for line in res.stdout.splitlines():
        candidate = line.strip()
        if candidate and _is_executable_file(candidate):
            return candidate
    return None


def find_codex_binary() -> str:
    """Locate the local `codex` executable or raise FileNotFoundError."""
    env_bin = os.environ.get("CODEX_BIN", "").strip()
    if env_bin:
        expanded = str(Path(env_bin).expanduser())
        if _is_executable_file(expanded):
            return expanded
        raise FileNotFoundError(
            f"CODEX_BIN is set to '{env_bin}', but it is not an executable file."
        )

    which_bin = shutil.which("codex")
    if which_bin and _is_executable_file(which_bin):
        return which_bin

    home = Path.home()
    static_candidates: List[str] = [
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
        str(home / ".local" / "bin" / "codex"),
        str(home / ".npm-global" / "bin" / "codex"),
    ]
    for candidate in static_candidates:
        if _is_executable_file(candidate):
            return candidate

    glob_patterns = [
        str(home / ".local" / "share" / "fnm" / "node-versions" / "*" / "installation" / "bin" / "codex"),
        str(home / ".nvm" / "versions" / "node" / "*" / "bin" / "codex"),
    ]
    versioned_matches: List[str] = []
    for pattern in glob_patterns:
        versioned_matches.extend(glob.glob(pattern))
    versioned_matches.sort(key=_parse_semver_tuple, reverse=True)
    for candidate in versioned_matches:
        if _is_executable_file(candidate):
            return candidate

    for shell_name in ("zsh", "bash"):
        found = _probe_login_shell(shell_name)
        if found:
            return found

    desktop_bundle = (
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/"
        "CodexCLI.app/Contents/MacOS/codex"
    )
    if _is_executable_file(desktop_bundle):
        return desktop_bundle

    raise FileNotFoundError(
        "Could not locate the `codex` CLI binary. Install `@openai/codex` "
        "(e.g. `npm install -g @openai/codex`) or set CODEX_BIN to its path."
    )
