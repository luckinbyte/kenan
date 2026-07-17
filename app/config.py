"""Runtime settings loaded from environment variables.

Everything the deployment owns — the C++ source root (``SOURCE_ROOT``), the SVN
executable, the configured working-copy "case scenes", the diff executable, the
LLM provider/base_url/model, and the context-window cap — is configured here and
shared by every session. The browser only supplies each user's own API key, so
no provider config, source path, or SVN path is ever entered client-side.

This is the key control surface the web-app has over the old skill: the case
scene (where source lives, which SVN roots may be inspected, where svn.exe and
the diff exe are) is fixed server-side, so the agent can only ever operate
inside the deployment's blessed boundaries.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Settings:
    # Detective tools — deployment-global, all required (no defaults) so they
    # sort before the defaulted fields below.
    source_root: Path | None              # C++ source tree for get_source
    svn_path: str                         # svn executable
    diff_exe: Path | None                 # svn-xlsx-diff.exe

    # LLM provider.
    provider: str
    base_url: str
    model: str

    # --- fields with defaults (must follow the required ones) ---
    wc_roots: list[Path] = field(default_factory=list)  # configured SVN working copies
    context_window: int = 200_000

    # Server.
    host: str = "0.0.0.0"
    port: int = 8000
    max_concurrent_sessions: int = 8
    session_idle_timeout: int = 1800
    tls_cert: str | None = None
    tls_key: str | None = None
    expose_metrics: bool = True

    # Tool execution guards.
    tool_timeout: float = 120.0            # per svn/diff invocation (s)
    max_source_chars: int = 40_000         # get_source output cap
    max_tool_chars: int = 50_000           # svn_log / diff output cap

    @property
    def tls_enabled(self) -> bool:
        return bool(self.tls_cert and self.tls_key)


def _get(env: dict[str, str], key: str, default: str = "") -> str:
    return env.get(key, default).strip()


def _get_int(env: dict[str, str], key: str, default: int) -> int:
    raw = _get(env, key, str(default))
    try:
        return int(raw)
    except ValueError:
        return default


def _get_float(env: dict[str, str], key: str, default: float) -> float:
    raw = _get(env, key, str(default))
    try:
        return float(raw)
    except ValueError:
        return default


def _to_path(raw: str) -> Path | None:
    raw = raw.strip().strip('"').strip("'")
    if not raw:
        return None
    return Path(raw).expanduser()


def _load_wc_roots(env: dict[str, str]) -> list[Path]:
    """Collect the configured SVN working-copy roots (deduped, resolved).

    WC_CONFIG_TABLE / WC_CONFIG_BACKEND / WC_MAP are all optional; whichever are
    set and exist become the agent's allowed case-scene roots. Missing/unreadable
    ones log a warning and are skipped (the server still starts).
    """
    seen: set[str] = set()
    roots: list[Path] = []
    for key in ("WC_CONFIG_TABLE", "WC_CONFIG_BACKEND", "WC_MAP", "WC_ROOTS"):
        raw = _get(env, key)
        if not raw:
            continue
        # WC_ROOTS may carry several paths separated by ';'.
        for token in raw.split(";"):
            token = token.strip().strip('"').strip("'")
            if not token:
                continue
            p = Path(token).expanduser().resolve(strict=False)
            k = str(p)
            if k in seen:
                continue
            seen.add(k)
            if not p.exists():
                log.warning("%s=%s does not exist; skipping (agent won't see it).", key, p)
                continue
            roots.append(p)
    return roots


def load_settings(env: dict[str, str] | None = None) -> Settings:
    e = env if env is not None else os.environ

    model = _get(e, "MODEL")
    if not model:
        raise ValueError("MODEL must be set (the LLM model id used for every session).")

    provider = _get(e, "PROVIDER", "openai_compat")
    base_url = _get(e, "BASE_URL")
    if provider == "openai_compat" and not base_url:
        raise ValueError("openai_compat provider requires BASE_URL")

    source_root = _to_path(_get(e, "SOURCE_ROOT"))
    if source_root is not None and not source_root.exists():
        log.warning("SOURCE_ROOT=%s does not exist; get_source will find nothing.", source_root)

    diff_exe = _to_path(_get(e, "DIFF_EXE"))
    if diff_exe is None:
        # Default: scripts/svn-xlsx-diff.exe next to the repo (dev), or the
        # PyInstaller bundle root when frozen (sys._MEIPASS).
        import sys
        if getattr(sys, "frozen", False):
            guess = Path(sys._MEIPASS) / "svn-xlsx-diff.exe"  # type: ignore[name-defined]
        else:
            guess = Path(__file__).resolve().parent.parent / "scripts" / "svn-xlsx-diff.exe"
        diff_exe = guess if guess.exists() else None
    elif not diff_exe.exists():
        log.warning("DIFF_EXE=%s does not exist; the diff tool will fail when called.", diff_exe)

    wc_roots = _load_wc_roots(e)
    if not wc_roots:
        log.warning(
            "No WC_* working-copy roots configured. The SVN history / diff tools "
            "will have nowhere to look. Set WC_CONFIG_TABLE / WC_CONFIG_BACKEND / "
            "WC_MAP in .env."
        )

    return Settings(
        source_root=source_root,
        svn_path=_get(e, "SVN_PATH", "svn") or "svn",
        wc_roots=wc_roots,
        diff_exe=diff_exe,
        provider=provider,
        base_url=base_url,
        model=model,
        context_window=_get_int(e, "CONTEXT_WINDOW", 200_000),
        host=_get(e, "HOST", "0.0.0.0"),
        port=_get_int(e, "PORT", 8000),
        max_concurrent_sessions=_get_int(e, "MAX_CONCURRENT_SESSIONS", 8),
        session_idle_timeout=_get_int(e, "SESSION_IDLE_TIMEOUT", 1800),
        tls_cert=_get(e, "TLS_CERT") or None,
        tls_key=_get(e, "TLS_KEY") or None,
        expose_metrics=_get(e, "EXPOSE_METRICS", "1").lower() not in ("0", "false", "no", "off", ""),
        tool_timeout=_get_float(e, "TOOL_TIMEOUT", 120.0),
        max_source_chars=_get_int(e, "MAX_SOURCE_CHARS", 40_000),
        max_tool_chars=_get_int(e, "MAX_TOOL_CHARS", 50_000),
    )
