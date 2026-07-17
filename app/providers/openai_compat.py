"""OpenAI-compatible provider (OpenAI, DeepSeek, Moonshot, GLM, Ollama, vLLM, ...).

POSTs to ``{base_url}/chat/completions`` with ``stream=true`` and normalizes the
SSE chunk stream into :class:`~app.providers.base.LLMEvent`. Fragmented tool-call
argument deltas are reassembled per ``index`` and emitted as a single
:class:`ToolCall` once complete.
"""
from __future__ import annotations

import asyncio
import json
import os
import random
from typing import Any, AsyncIterator

import httpx

from app.providers.base import ContentDelta, Finish, LLMEvent, ToolCall


def build_payload(messages: list[dict], tools: list[dict], model: str) -> dict[str, Any]:
    return {
        "model": model,
        "messages": messages,
        "tools": tools,
        "stream": True,
    }


# HTTP statuses that are usually transient and safe to retry by re-sending the
# same request: gateway timeouts / overload (502/503/504) and rate-limiting
# (429). A 500 is often transient too but can amplify load on a genuinely
# broken upstream, so it's left out.
_RETRY_STATUS = {429, 502, 503, 504}


async def _backoff(attempt: int) -> None:
    """Exponential backoff with jitter: ~0.8s, 1.6s, 3.2s … capped at 8s."""
    delay = min(8.0, 0.8 * (2 ** (attempt - 1))) + random.uniform(0, 0.4)
    await asyncio.sleep(delay)


class OpenAICompatProvider:
    name = "openai_compat"

    def __init__(self, *, base_url: str, apikey: str, client: httpx.AsyncClient | None = None):
        self.base_url = base_url.rstrip("/")
        self.apikey = apikey
        self._client = client

    async def stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        model: str,
    ) -> AsyncIterator[LLMEvent]:
        payload = build_payload(messages, tools, model)
        headers = {"Authorization": f"Bearer {self.apikey}"}
        owns_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0))
        # Upstream gateways occasionally return 504 when their backend is slow to
        # emit the first token; such errors are almost always transient, so
        # re-send a few times before giving up. Retries only happen *before* any
        # event has been yielded, so output is never duplicated.
        max_retries = max(0, int(os.environ.get("UPSTREAM_MAX_RETRIES", "2")))
        attempt = 0
        try:
            while True:
                attempt += 1
                yielded = False
                need_retry = False
                try:
                    async with client.stream(
                        "POST",
                        f"{self.base_url}/chat/completions",
                        json=payload,
                        headers=headers,
                    ) as resp:
                        ctype = resp.headers.get("content-type", "")
                        if resp.status_code in _RETRY_STATUS and attempt <= max_retries:
                            await resp.aread()
                            need_retry = True
                        elif resp.status_code >= 400:
                            body = (await resp.aread()).decode("utf-8", "replace").strip()
                            raise RuntimeError(f"upstream HTTP {resp.status_code}: {body[:500]}")
                        elif ctype and "event-stream" not in ctype:
                            body = (await resp.aread()).decode("utf-8", "replace").strip()
                            raise RuntimeError(
                                f"upstream did not return an SSE stream "
                                f"(content-type={ctype!r}, status={resp.status_code}): "
                                f"{body[:300]}"
                            )
                        else:
                            async for ev in _parse_stream(resp):
                                yielded = True
                                yield ev
                            return
                except (httpx.TimeoutException, httpx.NetworkError) as e:
                    if not yielded and attempt <= max_retries:
                        need_retry = True
                    else:
                        raise RuntimeError(f"upstream network error: {e}") from e
                if need_retry:
                    await _backoff(attempt)
                    continue
                return
        finally:
            if owns_client:
                await client.aclose()


async def _parse_stream(resp: httpx.Response) -> AsyncIterator[LLMEvent]:
    # Per-index accumulator for fragmented tool calls.
    tool_order: list[int] = []
    tools: dict[int, dict[str, Any]] = {}
    finish_reason: str | None = None

    async for line in resp.aiter_lines():
        line = line.strip()
        if not line or not line.startswith("data:"):
            continue
        data = line[len("data:"):].strip()
        if data == "[DONE]":
            break
        try:
            obj = json.loads(data)
        except json.JSONDecodeError:
            continue
        for choice in obj.get("choices", []):
            delta = choice.get("delta") or {}
            content = delta.get("content")
            if content:
                yield ContentDelta(content)
            for tc in delta.get("tool_calls", []):
                idx = tc.get("index", 0)
                slot = tools.setdefault(idx, {"id": None, "name": None, "args": ""})
                if idx not in tool_order:
                    tool_order.append(idx)
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if "arguments" in fn and fn["arguments"] is not None:
                    slot["args"] += fn["arguments"]
            fr = choice.get("finish_reason")
            if fr:
                finish_reason = fr

    for idx in tool_order:
        slot = tools[idx]
        raw_args = slot["args"] or "{}"
        try:
            args = json.loads(raw_args) if raw_args.strip() else {}
        except json.JSONDecodeError:
            args = {}
        yield ToolCall(id=slot["id"] or f"call_{idx}", name=slot["name"] or "", args=args)

    yield Finish(reason=finish_reason or "stop")
