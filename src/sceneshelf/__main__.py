"""Entry point: ``python -m sceneshelf``."""

from __future__ import annotations

import logging
import os

import uvicorn

from . import __version__
from .core import SceneShelf
from .scheduler import Scheduler
from .settings import Env
from .sources.http import redact
from .web.app import create_app


class RedactingFormatter(logging.Formatter):
    """Log lines without the keys some addresses carry (an error names the URL it failed on)."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


def main() -> None:
    logging.basicConfig(level=os.environ.get("SCENESHELF_LOG_LEVEL", "INFO").upper())
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
    env = Env()
    core = SceneShelf(env)
    core.reset_forgotten_password()
    core.jobs.start()
    core.clean_genres()
    core.retry_nfo_genres()
    core.add_ngp_source()
    core.fix_dump_times()
    core.clear_false_times()
    core.file_audiobooks()
    core.merge_pre_twins()
    core.sync_main_genres()
    core.apply_genre_policy()
    core.resume_jobs()
    core.ensure_search_index()
    core.ensure_genres_repaired()
    scheduler = Scheduler(core)
    scheduler.start()
    app = create_app(core, scheduler)
    logging.getLogger(__name__).info("SceneShelf %s on http://%s:%s (config: %s)", __version__, env.host, env.port,
                                     env.config_dir)
    uvicorn.run(app, **server_options(env))


def server_options(env: Env) -> dict:
    """How uvicorn runs SceneShelf (also used by the tests).

    Forwarded headers only from the proxies named in SCENESHELF_TRUSTED_PROXIES: anyone else could
    claim to be 127.0.0.1 and pass "No login from the local network".
    log_config=None: uvicorn's loggers write through the redacting root handler.
    """
    return {"host": env.host, "port": env.port, "root_path": env.base_url, "log_level": "warning", "log_config": None,
            "proxy_headers": bool(env.trusted_proxies), "forwarded_allow_ips": env.trusted_proxies or None}


if __name__ == "__main__":
    main()
