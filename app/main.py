"""FastAPI application: HTTP/SSE routes for the Conan case-investigation agent.

The deployment owns all shared config — C++ source root, svn.exe, the configured
SVN working-copy "case scenes", the diff exe, provider, base_url, model, context
window — and they are the same for every session. The only per-user value is an
API key, sent in the request body. There is no access password: access control
is expected to come from the LAN / reverse-proxy boundary. The browser uses
fetch-based SSE so it can stream the agent turn.
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Callable

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware

from app import metrics
from app.agent.a2ui import A2UIAdapter
from app.agent.loop import run_turn
from app.config import Settings, load_settings
from app.providers import get_provider
from app.sessions import Session, SessionLimitError, SessionStore
from app.sse import sse_event

# When frozen by PyInstaller, bundled data lives under sys._MEIPASS.
if getattr(sys, "frozen", False):
    STATIC_DIR = Path(sys._MEIPASS) / "static"
else:
    STATIC_DIR = Path(__file__).parent.parent / "static"
TERMINAL_EVENTS = {"answer", "cancelled", "error"}


# ---------- request bodies ----------

class SessionCreate(BaseModel):
    apikey: str


class MessageBody(BaseModel):
    question: str


class AnswerBody(BaseModel):
    call_id: str
    text: str


def default_provider_factory(session: Session):
    return get_provider(session.provider, base_url=session.base_url, apikey=session.apikey)


async def _reap_loop(store: "SessionStore", interval: int) -> None:
    """Periodically drop idle sessions (which clears their in-memory apikey)."""
    while True:
        await asyncio.sleep(interval)
        try:
            await store.reap_idle()
        except Exception:  # noqa: BLE001
            pass


def create_app(
    settings: Settings,
    *,
    store: SessionStore | None = None,
    provider_factory: Callable[[Session], Any] | None = None,
) -> FastAPI:
    store = store or SessionStore(
        max_sessions=settings.max_concurrent_sessions,
        idle_timeout=settings.session_idle_timeout,
    )
    reap_interval = max(30, min(settings.session_idle_timeout, 300))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        _validate_case_scenes(settings)
        reaper = asyncio.create_task(_reap_loop(store, reap_interval))
        metrics.start()
        try:
            yield
        finally:
            reaper.cancel()
            await metrics.stop()

    app = FastAPI(title="Kenan", lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    app.state.settings = settings
    app.state.store = store
    app.state.provider_factory = provider_factory

    def _session(request: Request, session_id: str) -> Session:
        s = request.app.state.store.get(session_id)
        if s is None:
            raise HTTPException(status_code=404, detail="session not found")
        return s

    @app.get("/api/config")
    async def config(request: Request):
        cfg = request.app.state.settings
        return {
            "source_root": str(cfg.source_root) if cfg.source_root else None,
            "wc_roots": [str(r) for r in cfg.wc_roots],
            "provider": cfg.provider,
            "base_url": cfg.base_url,
            "model": cfg.model,
            "context_window": cfg.context_window,
        }

    @app.get("/api/metrics")
    async def server_metrics(request: Request):
        cfg = request.app.state.settings
        if not getattr(cfg, "expose_metrics", True):
            return {"disabled": True}
        return metrics.latest()

    @app.post("/api/sessions")
    async def create_session(request: Request, body: SessionCreate):
        cfg = request.app.state.settings
        try:
            session = await request.app.state.store.create(
                provider=cfg.provider, base_url=cfg.base_url, apikey=body.apikey, model=cfg.model,
            )
        except SessionLimitError:
            # 结构化错误：前端凭 code 识别「案件积压」并弹主题告示。
            raise HTTPException(
                status_code=503,
                detail={"code": "session_limit", "message": "案卷积压过多，请稍后再来报案"},
            )
        return {"session_id": session.id}

    @app.post("/api/sessions/{session_id}/message")
    async def post_message(request: Request, session_id: str, body: MessageBody):
        session = _session(request, session_id)
        if session.task is not None and not session.task.done():
            raise HTTPException(status_code=409, detail="a turn is already running for this session")
        cfg = request.app.state.settings
        factory = request.app.state.provider_factory or default_provider_factory
        provider = factory(session)
        session.queue = asyncio.Queue()
        session.task = asyncio.create_task(
            _runner(session, provider, body.question, cfg)
        )
        session.touch()
        return {"stream_url": f"/api/sessions/{session_id}/stream"}

    @app.get("/api/sessions/{session_id}/stream")
    async def stream(request: Request, session_id: str):
        session = _session(request, session_id)
        if session.queue is None:
            raise HTTPException(status_code=409, detail="no active turn; POST a message first")

        async def gen():
            q = session.queue
            while True:
                ev = await q.get()
                yield sse_event(ev)
                if ev.get("type") in TERMINAL_EVENTS:
                    break

        return StreamingResponse(
            gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/sessions/{session_id}/answer")
    async def post_answer(request: Request, session_id: str, body: AnswerBody):
        session = _session(request, session_id)
        fut = session.pending.get(body.call_id)
        if fut is None or fut.done():
            raise HTTPException(status_code=404, detail="no pending clarification for that call_id")
        fut.set_result(body.text)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/cancel")
    async def cancel(request: Request, session_id: str):
        session = _session(request, session_id)
        if session.task is not None and not session.task.done():
            session.task.cancel()
        return {"ok": True}

    @app.get("/")
    async def index():
        idx = STATIC_DIR / "index.html"
        if idx.exists():
            return FileResponse(idx)
        return JSONResponse({"status": "ok", "note": "UI not built yet"})

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app


def _validate_case_scenes(settings: Settings) -> None:
    """At startup, svn-info each configured working copy and log the result.

    Unreachable roots only warn — the server still starts, and the agent's
    tools will surface the failure if it actually tries to use one.
    """
    if not settings.wc_roots:
        print("[kenan] 未配置任何 SVN 工作副本（WC_*），SVN 历史与比对工具将无处可查。")
        return
    async def _check():
        for r in settings.wc_roots:
            try:
                proc = await asyncio.create_subprocess_exec(
                    settings.svn_path, "info", "--non-interactive", str(r),
                    stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                )
                try:
                    await asyncio.wait_for(proc.communicate(), timeout=15)
                except asyncio.TimeoutError:
                    try:
                        proc.kill()
                    except ProcessLookupError:
                        pass
                    print(f"[kenan] svn info 超时：{r}")
                    continue
                if proc.returncode == 0:
                    print(f"[kenan] 案发现场已就绪：{r}")
                else:
                    print(f"[kenan] 案发现场校验失败（svn info 非 0）：{r}")
            except FileNotFoundError:
                print(f"[kenan] 找不到 svn 可执行文件：{settings.svn_path}（WC 校验跳过）")
                return
            except Exception as e:  # noqa: BLE001
                print(f"[kenan] 校验 {r} 出错：{e}")
    try:
        asyncio.get_running_loop().create_task(_check())
    except RuntimeError:
        pass


async def _runner(session: Session, provider: Any, question: str, settings: Settings) -> None:
    """Run one agent turn, pushing events into the session queue via A2UI."""
    queue = session.queue

    async def emit(ev: dict[str, Any]) -> None:
        await queue.put(ev)

    adapter = A2UIAdapter(emit)
    try:
        await run_turn(
            session, provider, question, emit=adapter,
            settings=settings, context_window=settings.context_window,
        )
    except asyncio.CancelledError:
        raise
    finally:
        session.task = None


# Module-level `app` for `uvicorn app.main:app`. Requires MODEL in env;
# if unset, `app` is None and uvicorn will refuse to start (by design).
try:
    app = create_app(load_settings())
except ValueError:
    app = None  # type: ignore[assignment]
