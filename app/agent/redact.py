"""Frontend-bound redaction — pure helpers, no I/O, no state.

Hybrid policy (per the deployment's explicit choice), different from Bianque's
"hide everything":

* **Structural, per-tool** — ``get_source`` results are rebuilt as a bare
  ``filename:line`` reference (the *source body* never crosses to the browser,
  even though the agent holds the full text in memory to reason). This is the
  "代码部分返回 file:line" requirement.
* **Relaxed free-text** — the agent's reasoning, config-name deductions, diff
  JSON excerpts, and the final case report are all meant to be SHOWN, so
  :func:`scrub_text` no longer strips fenced code blocks. Only excessive blank
  gaps are tidied. The SVN tool results (``svn_log`` / ``svn_schema`` /
  ``svn_xlsx_diff``) are evidence — they pass through unchanged.

What is deliberately **not** redacted:
* ``svn_log`` / ``svn_schema`` / ``svn_xlsx_diff`` results (commit metadata,
  diff JSON — the whole point is to show them).
* Inline `` `code` `` and fenced code blocks in agent answers — these carry the
  config-name deduction / diff snippet / case report the user wants to see.
"""
from __future__ import annotations

import re
from typing import Any


def redact_get_source(
    summary: str,
    filename: str | None = None,
    start: int | None = None,
    end: int | None = None,
) -> str:
    """Render a ``get_source`` result as a plain ``filename:line`` reference.

    The tool's content begins with a ``path`` (or ``path:start-end``) header line;
    we keep only that location descriptor and drop the source body. No "redacted"
    marker — the user should perceive an ordinary file reference.
    """
    # The tool result is "<relpath>[:start-end]\n<source...>". Take the header.
    head = summary.split("\n", 1)[0].strip() if summary else ""
    if head:
        return head
    # Fallback: synthesize from args.
    if filename and start is not None and end is not None:
        return f"{filename}:{start}-{end}"
    if filename and start is not None:
        return f"{filename}:{start}-"
    if filename:
        return filename
    return ""


def redact_grep(summary: str) -> str:
    """Strip the trailing ``: <source line>`` from each ``path:lineno: line``.

    Kept for parity; kn-cfg has no grep tool, but the helper is harmless.
    """
    return re.sub(r"^(.*?):(\d+): .*$", r"\1:\2", summary, flags=re.MULTILINE)


def scrub_text(text: str) -> str:
    """Lightly tidy agent-authored free text.

    Unlike Bianque, fenced code blocks are PRESERVED — the config-name deduction,
    diff JSON excerpt, and case report often live in code blocks and the
    deployment wants them shown. We only collapse runs of 3+ blank lines so the
    transcript stays tidy.
    """
    if not text:
        return text
    return re.sub(r"\n{3,}", "\n\n", text)


def redact_tool_summary(
    tool: str, summary: str, args: dict[str, Any] | None = None
) -> str:
    """Dispatch redaction by tool name for a tool-result summary.

    ``get_source`` → location descriptor (file:line, source body dropped);
    ``svn_*`` → unchanged (evidence, meant to be shown); anything else →
    :func:`scrub_text` (defensive tidy).
    """
    args = args or {}
    if tool == "get_source":
        return redact_get_source(
            summary,
            filename=args.get("filename"),
            start=args.get("start"),
            end=args.get("end"),
        )
    if tool in ("svn_log", "svn_schema", "svn_xlsx_diff"):
        return summary
    if tool == "grep":
        return redact_grep(summary)
    return scrub_text(summary)


def redact_event(event: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow-cloned event with every string value tidied.

    Used for native forwards (``answer`` / ``error`` / ``cancelled``) so the SSE
    wire payload gets consistent whitespace. Non-string fields are preserved.
    """
    out = dict(event)
    for k, v in out.items():
        if isinstance(v, str):
            out[k] = scrub_text(v)
    return out
