"""Entrypoint for the agy-crontabs scheduler daemon and Web UI sidecar."""

from __future__ import annotations

import asyncio
import logging
import signal
import sys

from .scheduler import Scheduler
from .server import SidecarHttpServer


async def _main_async() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        stream=sys.stderr,
    )
    scheduler = Scheduler()
    server = SidecarHttpServer(scheduler)
    await server.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    sched_task = asyncio.create_task(scheduler.run_forever())
    await stop_event.wait()

    logging.getLogger("agy_crontabs").info("Shutting down agy-crontabs daemon...")
    await scheduler.shutdown()
    sched_task.cancel()
    await asyncio.gather(sched_task, return_exceptions=True)
    await server.close()


def main() -> None:
    try:
        asyncio.run(_main_async())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
