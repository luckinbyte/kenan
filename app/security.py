"""Security primitives: path sandboxing for the detective tools.

All filesystem / SVN access from agent tools is constrained:

* ``get_source`` only ever searches within the configured ``SOURCE_ROOT``.
* ``svn_log`` / ``svn_xlsx_diff`` / ``svn_schema`` may only operate on a working
  copy that lies within one of the server-configured ``WC_*`` roots.

So a crafted ``wc_path`` or filename from the model can never reach outside the
roots the deployment explicitly granted.
"""
from __future__ import annotations

from pathlib import Path


class PathEscapeError(PermissionError):
    """Raised when a requested path falls outside the allowed roots."""


def _is_within(p: Path, roots: list[Path]) -> bool:
    for r in roots:
        if p == r or r in p.parents:
            return True
    return False


def resolve_allowed(raw: str, roots: list[Path], base: Path | None = None) -> Path:
    """Resolve ``raw`` to a canonical path that MUST stay within ``roots``.

    * Absolute paths are used as-is (then checked).
    * Relative paths require ``base``; without it they are ambiguous → rejected.
    * Symlinks are followed (via :meth:`Path.resolve`), so a link pointing
      outside the roots is rejected.
    """
    p = Path(raw).expanduser()
    if not p.is_absolute():
        if base is None:
            raise PathEscapeError("relative path requires a base directory")
        p = base / p
    p = p.resolve(strict=False)
    if roots and not _is_within(p, roots):
        raise PathEscapeError(f"path outside allowed roots: {p}")
    return p


def within_roots(raw: str, roots: list[Path]) -> Path:
    """Resolve a working-copy path and assert it is within ``roots``.

    Used by the SVN tools: the model supplies a ``wc_path`` (one of the
    configured case-scene roots, or a subdir of one), and we refuse anything
    that escapes.
    """
    return resolve_allowed(raw, roots)
