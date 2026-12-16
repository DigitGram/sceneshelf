"""Entry point: ``python -m sceneshelf``."""

from __future__ import annotations

import logging
import os

import uvicorn

from . import __version__
from .core import SceneShelf
from .scheduler import Scheduler
from .settings import Env
from .web.app import create_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("SCENESHELF_LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    env = Env()
    core = SceneShelf(env)
    core.jobs.start()
    core.clean_genres()
    core.retry_nfo_genres()
    core.add_ngp_source()
    core.fix_dump_times()
    core.merge_pre_twins()
    core.sync_main_genres()
    core.apply_genre_policy()
    core.resume_jobs()
    core.ensure_search_index()
    scheduler = Scheduler(core)
    scheduler.start()
    app = create_app(core, scheduler)
    logging.getLogger(__name__).info("SceneShelf %s on http://%s:%s (config: %s)", __version__, env.host, env.port,
                                     env.config_dir)
    # Forwarded headers only from the proxies named in SCENESHELF_TRUSTED_PROXIES: anyone else could
    # claim to be 127.0.0.1 and pass "No login from the local network".
    uvicorn.run(app, host=env.host, port=env.port, root_path=env.base_url, log_level="warning",
                proxy_headers=bool(env.trusted_proxies), forwarded_allow_ips=env.trusted_proxies or None)


if __name__ == "__main__":
    main()
