"""The detective agent engine loop.

Provider-agnostic: drives any :class:`~app.providers.base.LLMProvider`, streams
its events to an ``emit`` callback, dispatches the investigation tools
(``get_source`` / ``svn_log`` / ``svn_schema`` / ``svn_xlsx_diff``), pauses on
``ask_user`` clarifications, enforces the evidence-budget, and handles
cancellation.

There is no ``explore`` sub-agent here — unlike a general source-analysis bot, the
Conan flow is a linear five-step investigation, so the model drives every step
itself and every tool call streams live to the user.

``emit`` receives event dicts; the HTTP layer wires ``emit`` to the session's
event queue (via the A2UI adapter).
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Awaitable, Callable

from app.agent.prompts import DEFAULT_SYSTEM_PROMPT, with_case_scene
from app.agent.tools import ASK_USER_SCHEMA, call_tool, tool_schemas
from app.config import Settings
from app.providers.base import ContentDelta, Finish, ToolCall
from app.sessions import Session

Emit = Callable[[dict[str, Any]], Awaitable[None]]

# cpp/path:line citations — the offending source line is the case "物证".
_EVIDENCE_RE = re.compile(r"([A-Za-z0-9_./\\\-]+\.[A-Za-z0-9]+):(\d+(?:-\d+)?)")


def extract_evidence(text: str) -> list[dict[str, str]]:
    """Best-effort extraction of `path:line` citations from the answer text."""
    return [{"file": m.group(1), "line": m.group(2)} for m in _EVIDENCE_RE.finditer(text)]


def estimate_tokens(messages: list[dict[str, Any]]) -> int:
    """Rough token estimate for the progress bar (~chars/4)."""
    n = 0
    for m in messages:
        content = m.get("content")
        if isinstance(content, str):
            n += len(content)
        for tc in m.get("tool_calls") or []:
            n += len((tc.get("function") or {}).get("arguments") or "")
    return n // 4


def _tools() -> list[dict[str, Any]]:
    """Full tool list shown to the model: the four investigation tools + ask_user."""
    return [*tool_schemas(), ASK_USER_SCHEMA]


async def _stream_turn(
    provider: Any,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    model: str,
    *,
    emit: Emit | None = None,
) -> tuple[str, list[ToolCall]]:
    """Drive one model turn to completion, accumulating streamed text + tool calls."""
    content_parts: list[str] = []
    tool_calls: list[ToolCall] = []
    async for ev in provider.stream(messages, tools, model):
        if isinstance(ev, ContentDelta):
            content_parts.append(ev.text)
            if emit is not None:
                await emit({"type": "step", "delta": ev.text})
        elif isinstance(ev, ToolCall):
            tool_calls.append(ev)
            if emit is not None:
                await emit({"type": "tool_call", "call_id": ev.id, "tool": ev.name, "args": ev.args})
        elif isinstance(ev, Finish):
            pass  # turn boundary
    return "".join(content_parts), tool_calls


async def run_turn(
    session: Session,
    provider: Any,
    question: str,
    *,
    emit: Emit,
    settings: Settings,
    max_steps: int = 24,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    context_window: int = 200_000,
) -> None:
    """Run one user report (question) to completion (answer / clarification / cancel).

    Appends the system prompt (with the deployment's case-scene paths injected)
    once and the user message each call, then loops:
    model turn -> tools/ask_user -> model turn, until a final answer or step cap.
    """
    if not session.messages:
        session.messages.append({
            "role": "system",
            "content": with_case_scene(system_prompt, settings),
        })
    session.messages.append({"role": "user", "content": question})
    session.touch()
    await emit({"type": "context", "used": estimate_tokens(session.messages), "window": context_window})

    try:
        for _ in range(max_steps):
            assistant_text, tool_calls = await _stream_turn(
                provider, session.messages, _tools(), session.model, emit=emit
            )

            if not tool_calls:
                # No tool calls => this turn is the final answer.
                session.messages.append({"role": "assistant", "content": assistant_text})
                await emit({"type": "context", "used": estimate_tokens(session.messages), "window": context_window})
                await emit({
                    "type": "answer",
                    "text": assistant_text,
                    "evidence": extract_evidence(assistant_text),
                })
                return

            # Record the assistant's tool-call turn.
            session.messages.append({
                "role": "assistant",
                "content": assistant_text or None,
                "tool_calls": [
                    {"id": tc.id, "function": {"name": tc.name,
                     "arguments": json.dumps(tc.args, ensure_ascii=False)}}
                    for tc in tool_calls
                ],
            })

            for tc in tool_calls:
                if tc.name == "ask_user":
                    await _handle_ask_user(session, tc, emit)
                else:
                    await _handle_tool(session, tc, emit, settings=settings)
                session.touch()
            await emit({"type": "context", "used": estimate_tokens(session.messages), "window": context_window})
        else:
            await emit({"type": "error", "message": "侦查步数已达上限，仍未结案"})

    except asyncio.CancelledError:
        # User hit Stop. Emit a terminal event, then let cancellation propagate.
        try:
            await emit({"type": "cancelled"})
        except Exception:
            pass
        raise
    except Exception as e:  # noqa: BLE001 - surface any failure to the client
        await emit({"type": "error", "message": f"{type(e).__name__}: {e}"})


async def _handle_ask_user(session: Session, tc: ToolCall, emit: Emit) -> None:
    question = str(tc.args.get("question", ""))
    await emit({"type": "clarification", "call_id": tc.id, "question": question})
    future = asyncio.get_running_loop().create_future()
    session.pending[tc.id] = future
    try:
        answer = await future
    finally:
        session.pending.pop(tc.id, None)
    session.messages.append({
        "role": "tool", "tool_call_id": tc.id, "name": "ask_user", "content": str(answer),
    })


async def _handle_tool(session: Session, tc: ToolCall, emit: Emit, *, settings: Settings) -> None:
    # Awaiting the coroutine lets Stop cancel a running svn / diff subprocess.
    result = await call_tool(tc.name, tc.args, settings=settings)
    summary = result.content if result.ok else f"ERROR: {result.error}"
    await emit({
        "type": "tool_result",
        "call_id": tc.id,
        "ok": result.ok,
        "summary": summary,
        "truncated": result.truncated,
    })
    session.messages.append({
        "role": "tool", "tool_call_id": tc.id, "name": tc.name, "content": summary,
    })
