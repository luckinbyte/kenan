"""A2UI v0.9 adapter: translates the detective loop's event stream into a stream
of A2UI envelopes (``createSurface`` / ``updateComponents`` / ``updateDataModel``)
plus a few native passthroughs (the context meter, the ask_user clarification,
and terminal signals).

Same envelope mechanics as Bianque, with a detective-themed component catalog:
reasoning streams as a "线索推理" block, each tool call renders a取证/查阅/比对
card, and the final turn becomes a "结案报告" card whose ``path:line`` citations
surface as "物证" chips. There is no explore/sub-agent here — the investigation
is linear, so every tool call streams live.

Implemented as an ``emit`` wrapper; the loop calls an :class:`A2UIAdapter`
instance exactly as it would call the raw queue emit. One instance = one turn.
"""
from __future__ import annotations

import json
import secrets
from typing import Any, Awaitable, Callable

from app.agent.redact import redact_event, redact_tool_summary, scrub_text

CATALOG_ID = "https://kenan.local/a2ui/v1"
VERSION = "v0.9"

Emit = Callable[[dict[str, Any]], Awaitable[None]]

# App chrome forwarded untouched. ``clarification`` is scrubbed (its question is
# agent-authored) but needs no surface.
_PASSTHROUGH = {"context"}

# Tool → (icon, display title) for the case-file cards.
_TOOL_META = {
    "get_source": ("🔬", "取证·源码"),
    "svn_log": ("📋", "查阅·卷宗"),
    "svn_schema": ("🏷", "取证·表头"),
    "svn_xlsx_diff": ("🔍", "现场·比对"),
}


def _args_label(args: dict[str, Any]) -> str:
    if not args:
        return ""
    parts: list[str] = []
    for k, v in args.items():
        sv = v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)
        if len(sv) > 60:
            sv = sv[:57] + "…"
        parts.append(f"{k}: {sv}")
    return "  ".join(parts)


class A2UIAdapter:
    """An ``emit`` wrapper that turns agent events into an A2UI envelope stream."""

    def __init__(
        self,
        emit: Emit,
        *,
        surface_id: str | None = None,
        catalog_id: str = CATALOG_ID,
    ) -> None:
        self._emit = emit
        self._surface_id = surface_id or f"turn-{secrets.token_urlsafe(8)}"
        self._catalog_id = catalog_id
        self._created = False
        self._n = 0
        self._children: list[str] = []
        self._open_reasoning: str | None = None
        self._reasoning_text: dict[str, str] = {}
        self._call_to_block: dict[str, str] = {}
        self._call_to_tool: dict[str, tuple[str, dict]] = {}

    # ----- low-level envelope emitters -----

    async def _send(self, key: str, payload: dict[str, Any]) -> None:
        await self._emit({"version": VERSION, key: payload})

    async def _components(self, components: list[dict[str, Any]]) -> None:
        await self._send("updateComponents", {"surfaceId": self._surface_id, "components": components})

    async def _data(self, path: str, value: Any) -> None:
        await self._send("updateDataModel", {"surfaceId": self._surface_id, "path": path, "value": value})

    async def _ensure_surface(self) -> None:
        if self._created:
            return
        self._created = True
        await self._send("createSurface", {"surfaceId": self._surface_id, "catalogId": self._catalog_id})
        await self._components([{"id": "root", "component": "Column", "children": []}])

    def _new_id(self, prefix: str) -> str:
        self._n += 1
        return f"{prefix}{self._n}"

    async def _append_block(self, block_id: str, subtree: list[dict[str, Any]]) -> None:
        self._children.append(block_id)
        root = {"id": "root", "component": "Column", "children": list(self._children)}
        await self._components([*subtree, root])

    async def _close_reasoning(self) -> None:
        self._open_reasoning = None

    # ----- the emit interface the agent loop calls -----

    async def __call__(self, event: dict[str, Any]) -> None:
        t = event.get("type")
        if t in _PASSTHROUGH:
            await self._emit(event)
            return
        if t == "clarification":
            await self._emit(redact_event(event))
            return
        await self._ensure_surface()
        if t == "step":
            await self._on_step(event)
        elif t == "tool_call":
            await self._on_tool_call(event)
        elif t == "tool_result":
            await self._on_tool_result(event)
        elif t == "answer":
            await self._on_answer(event)
        elif t == "error":
            await self._on_terminal_block(event, "⚠ 侦查受阻：" + scrub_text(str(event.get("message", ""))), "error")
        elif t == "cancelled":
            await self._on_terminal_block(event, "已中止侦查", "muted")
        else:
            await self._emit(redact_event(event))

    # ----- block handlers -----

    async def _on_step(self, event: dict[str, Any]) -> None:
        rid = self._open_reasoning
        if rid is None:
            rid = self._new_id("r")
            self._open_reasoning = rid
            self._reasoning_text[rid] = ""
            subtree = [{
                "id": rid, "component": "Text",
                "text": {"path": f"/blocks/{rid}/text"},
                "variant": "reasoning", "tone": "muted",
            }]
            await self._append_block(rid, subtree)
        self._reasoning_text[rid] += str(event.get("delta", ""))
        await self._data(f"/blocks/{rid}/text", scrub_text(self._reasoning_text[rid]))

    async def _on_tool_call(self, event: dict[str, Any]) -> None:
        await self._close_reasoning()
        call_id = str(event.get("call_id"))
        name = str(event.get("tool", "?"))
        args = event.get("args") or {}
        self._call_to_tool[call_id] = (name, args)
        icon, title = _TOOL_META.get(name, ("🔧", name))
        bid = self._new_id("t")
        body = f"{bid}_body"
        self._call_to_block[call_id] = bid
        subtree = [
            {
                "id": bid, "component": "Card", "icon": icon, "title": title,
                "subtitle": _args_label(args),
                "status": {"path": f"/blocks/{bid}/status"},
                "tone": "tool", "collapsible": True, "child": body,
            },
            {
                "id": body, "component": "Text",
                "text": {"path": f"/blocks/{bid}/result"},
                "variant": "result", "tone": "muted",
            },
        ]
        await self._append_block(bid, subtree)
        await self._data(f"/blocks/{bid}", {"status": "running", "result": ""})

    async def _on_tool_result(self, event: dict[str, Any]) -> None:
        call_id = str(event.get("call_id"))
        bid = self._call_to_block.get(call_id)
        if bid is None:
            return
        raw = str(event.get("summary", ""))
        tool, args = self._call_to_tool.get(call_id, ("", {}))
        # get_source → file:line descriptor; svn_* → unchanged (evidence).
        summary = redact_tool_summary(tool, raw, args)
        await self._data(f"/blocks/{bid}/result", summary)
        await self._data(f"/blocks/{bid}/status", "done" if event.get("ok") else "failed")

    async def _on_answer(self, event: dict[str, Any]) -> None:
        # The open reasoning block was fed by the model's final turn, whose text
        # IS the answer — drop the duplicate before appending the answer card.
        dup_rid = self._open_reasoning
        dup_text = self._reasoning_text.get(dup_rid, "") if dup_rid else ""
        ans_text = str(event.get("text", ""))
        await self._close_reasoning()
        if dup_rid is not None and dup_rid in self._children \
                and dup_text.rstrip() == ans_text.rstrip():
            self._children.remove(dup_rid)
        bid = self._new_id("a")
        text_id = f"{bid}_text"
        chips_id = f"{bid}_chips"
        evidence = event.get("evidence") or []
        chips = [f"{e.get('file')}:{e.get('line')}" for e in evidence if e.get("file")]
        subtree = [
            {"id": bid, "component": "Card", "icon": "🔍", "title": "结案报告",
             "status": "真相", "tone": "answer", "collapsible": False, "child": f"{bid}_col"},
            {"id": f"{bid}_col", "component": "Column", "children": [text_id, chips_id]},
            {"id": text_id, "component": "Text",
             "text": {"path": f"/blocks/{bid}/answer"}, "variant": "body", "tone": "answer"},
            {"id": chips_id, "component": "Chips", "items": chips,
             "label": "物证" if chips else ""},
        ]
        await self._append_block(bid, subtree)
        await self._data(f"/blocks/{bid}/answer", scrub_text(str(event.get("text", ""))))
        await self._emit(redact_event(event))  # native terminal signal (closes the SSE stream)

    async def _on_terminal_block(self, event: dict[str, Any], text: str, tone: str) -> None:
        await self._close_reasoning()
        bid = self._new_id("x")
        subtree = [{
            "id": bid, "component": "Text", "text": text, "variant": "body", "tone": tone,
        }]
        await self._append_block(bid, subtree)
        await self._emit(redact_event(event))
