"""API keys: one mechanism for every provider and caller.

At call time a key is read from the environment only, from the provider's `key_env` in the model registry
(ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY). `load_key_file()` fills those variables from a
`KEY=VALUE` file outside any repo (default `~/.config/llmcall/keys.env`, override `$LLMCALL_KEYS_FILE`),
the same dotenv convention AudioScribe uses for its gitignored `.env`. A variable already set in the
environment wins. Values are never printed, logged or returned to callers; only names are reported.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from typing import Optional

DEFAULT_KEYS_FILE = Path("~/.config/llmcall/keys.env")
ENV_KEYS_FILE = "LLMCALL_KEYS_FILE"


def keys_file_path() -> Path:
    return Path(os.environ.get(ENV_KEYS_FILE) or DEFAULT_KEYS_FILE).expanduser()


def load_key_file(path: Optional[Path] = None) -> list[str]:
    """Set each `NAME=value` from the key file into os.environ when NAME is not already set.
    Returns the names loaded (never values). A missing file is not an error. Warns on stderr (once per call)
    when the file is readable by group/other."""
    p = Path(path) if path else keys_file_path()
    if not p.is_file():
        return []
    if os.name == "posix" and p.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        print(f"llmcall: warning: {p} is readable by group/other; run: chmod 600 {p}", file=sys.stderr)
    loaded = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.removeprefix("export ").split("=", 1)
        name, value = name.strip(), value.strip()
        if value[:1] in ("'", '"') and value[0] in value[1:]:
            value = value[1:value.index(value[0], 1)]       # quoted: up to the closing quote
        else:
            value = value.split(" #", 1)[0].strip()          # unquoted: drop an inline comment
        if name and value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    return loaded


def api_key(key_env: str) -> Optional[str]:
    """The key from the environment (call time), or None."""
    return os.environ.get(key_env, "").strip() or None
