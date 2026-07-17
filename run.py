"""PyInstaller entry point for the Kenan server.

Loads a ``.env`` file placed next to the executable (or next to this script in
dev mode) into ``os.environ`` *before* importing the FastAPI app, because
``app.config.load_settings`` reads its values straight from the environment.
Then serves the app with uvicorn on HOST/PORT.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path


def _bundle_dir() -> Path:
    """Folder that holds the exe (frozen) or the repo root (dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _load_dotenv(path: Path) -> None:
    """Populate os.environ from a simple KEY=VALUE file (no shell quoting tricks).

    Existing environment variables win (setdefault), so real env vars override .env.
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        val = val.strip().strip('"').strip("'")
        os.environ.setdefault(key.strip(), val)


def main() -> None:
    base = _bundle_dir()
    env_path = base / ".env"
    if env_path.exists():
        _load_dotenv(env_path)

    # Load settings ourselves so we can surface the *actual* reason instead of
    # the generic "app is None" the module-level create_app() swallows.
    from app.config import load_settings
    from app.main import create_app

    try:
        settings = load_settings()
    except ValueError as e:
        sys.stderr.write(f"[kenan] 配置无效：{e}\n")
        if not env_path.exists():
            sys.stderr.write(
                f"[kenan] 未在 exe 同目录找到配置文件 ({env_path})。\n"
                "请在该目录放置 .env 并设置 MODEL / PROVIDER / BASE_URL / "
                "SOURCE_ROOT / WC_CONFIG_TABLE 等。\n"
            )
        sys.exit(1)

    import uvicorn
    app = create_app(settings)

    print(f"[kenan] 探案事务所已开张：http://{settings.host}:{settings.port}")
    if settings.tls_enabled:
        uvicorn.run(app, host=settings.host, port=settings.port,
                    ssl_certfile=settings.tls_cert, ssl_keyfile=settings.tls_key, log_level="info")
    else:
        uvicorn.run(app, host=settings.host, port=settings.port, log_level="info")


if __name__ == "__main__":
    main()
