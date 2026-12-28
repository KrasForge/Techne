"""A person takes the browser over, for a captcha or a passkey: a picture of the page that can be clicked and typed into.

It listens on loopback only, behind a random address that is valid for one takeover. Modulo shows the link to its owner.
The submit lock stays as it is: a person who clicks *Submit* here is told to sign the card instead.
"""

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from techne.browser_cell.submit_lock import CellError

#: Long, because it waits for a person who may be away. The captcha is drawn anew when it has expired.
LASTS_S = 7200
KEYS = frozenset({"Enter", "Tab", "Backspace", "Delete", "Escape", "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown"})
HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff"}
PAGE = """<!doctype html><meta charset=utf-8><title>Browser</title><style>body{margin:0;font:16px sans-serif}
button{margin:8px;padding:8px 16px}img{display:block;outline:none}</style>
<button id=done>Done, continue</button> Click and type in the picture. Sending the application stays locked.
<img id=view tabindex=0 width=1280 height=900 alt="The page"><script nonce=%s>
const post=(b)=>fetch('input',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});
const next=()=>{view.src='frame?'+Date.now()};view.onload=()=>setTimeout(next,300);view.onerror=()=>setTimeout(next,1500);next();
view.onclick=(e)=>{view.focus();post({kind:'click',x:e.offsetX,y:e.offsetY})};
view.onwheel=(e)=>{e.preventDefault();post({kind:'wheel',y:e.deltaY})};
view.onkeydown=(e)=>{if(e.ctrlKey||e.metaKey)return;e.preventDefault();post({kind:'key',key:e.key})};
done.onclick=()=>post({kind:'done'}).then(()=>{document.body.textContent='Thank you. You can close this page.'})</script>"""


class _Server(uvicorn.Server):
    def install_signal_handlers(self) -> None:  # the signals belong to the program around it
        return None


class Takeover:
    def __init__(self, page: Any, port: int = 0):
        self.page = page
        self.token = secrets.token_urlsafe(32)
        self.finished = asyncio.Event()
        routes = [Route(f"/{self.token}/", self._view), Route(f"/{self.token}/frame", self._frame),
                  Route(f"/{self.token}/input", self._input, methods=["POST"])]
        self._server = _Server(uvicorn.Config(Starlette(routes=routes), host="127.0.0.1", port=port, log_level="critical",
                                              access_log=False, lifespan="off"))
        self._running: asyncio.Task[None] | None = None

    async def start(self) -> str:
        """The path of the view, with its port: ``127.0.0.1:<port>/<token>/``."""
        self._running = asyncio.create_task(self._server.serve())
        while not self._server.started:
            if self._running.done():
                raise OSError("the view for a takeover did not start")
            await asyncio.sleep(0.02)
        port = self._server.servers[0].sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/{self.token}/"

    async def wait(self, seconds: float = LASTS_S, settled: Callable[[], bool] = lambda: False) -> bool:
        """Until the person is done, or until ``settled`` says that there is nothing left to do."""
        end = asyncio.get_running_loop().time() + seconds
        while not self.finished.is_set() and not settled():
            left = end - asyncio.get_running_loop().time()
            if left <= 0:
                return False
            with suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.finished.wait(), min(left, 0.5))
        return True

    async def aclose(self) -> None:
        self._server.should_exit = True
        if self._running is not None:
            with suppress(Exception):
                await asyncio.wait_for(self._running, 5)

    async def _view(self, request: Request) -> Response:
        nonce = secrets.token_urlsafe(16)
        policy = f"default-src 'none'; img-src 'self'; connect-src 'self'; style-src 'unsafe-inline'; script-src 'nonce-{nonce}'"
        return HTMLResponse(PAGE % nonce, headers={**HEADERS, "Content-Security-Policy": policy + "; frame-ancestors 'none'"})

    async def _frame(self, request: Request) -> Response:
        return Response(await self.page.screenshot(type="jpeg", quality=70), media_type="image/jpeg", headers=HEADERS)

    async def _input(self, request: Request) -> Response:
        if request.headers.get("content-type") != "application/json":  # so another site cannot post here with a form
            return JSONResponse({"error": "invalid_input"}, 415)
        try:
            event = json.loads(await request.body())
            if event["kind"] == "click":
                await self.page.mouse.click(float(event["x"]), float(event["y"]))
            elif event["kind"] == "wheel":
                await self.page.mouse.wheel(0, float(event["y"]))
            elif event["kind"] == "key" and event["key"] in KEYS:
                await self.page.keyboard.press(event["key"])
            elif event["kind"] == "key" and len(event["key"]) == 1:
                await self.page.keyboard.insert_text(event["key"])
            elif event["kind"] == "done":
                self.finished.set()
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"error": "invalid_input"}, 422)
        return JSONResponse({"ok": True}, headers=HEADERS)


def show_to(link_file: Path) -> Callable[[Any, Callable[[], bool]], Awaitable[None]]:
    """Ask the owner through Modulo to take the browser over, or without Modulo with a file that has the link."""

    from techne.browser_cell import modulo  # it needs the store of the cell, which knows no takeover

    async def person(cell: Any, settled: Callable[[], bool]) -> None:
        view = Takeover(cell.page)
        about = {"run_id": cell.job.run_id}
        try:
            link = await view.start()
            if modulo.configured():
                await modulo.tell({"event": "takeover", **about, "link": link})
            else:
                link_file.touch(mode=0o600)
                link_file.write_text(json.dumps({"schema": "aristoteles.career.takeover-v1", **about, "link": link}))
            if not await view.wait(settled=settled):
                raise CellError("captcha_detected", "nobody has solved it")
        finally:
            await view.aclose()
            link_file.unlink(missing_ok=True)
            if modulo.configured():
                with suppress(CellError):  # Modulo sees by itself that the link is dead
                    await modulo.tell({"event": "takeover_done", **about}, tries=2)

    return person
