"""Serve an ASGI app with uvicorn on an ephemeral loopback port inside the running event loop."""

import asyncio
import contextlib

import uvicorn


@contextlib.asynccontextmanager
async def serving(app, uds=None):
    config = uvicorn.Config(app, host="127.0.0.1", port=0, uds=uds, lifespan="off", log_level="warning")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    url = None if uds else f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    try:
        yield url
    finally:
        server.should_exit = True
        await task
