"""Web UI adapter: FastAPI + the React app in web/ (built to web/dist). A thin layer from
HTTP/WebSocket to the same ``Chat`` calls the terminal UI uses. Bound to 127.0.0.1 only; every
request (HTTP and WebSocket) needs the token generated at start."""
from __future__ import annotations

import asyncio
import json
import secrets
import socket
import webbrowser
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from pydantic import ValidationError

from .config import Config
from .prompt_history import KINDS, PromptHistory

DIST = Path(__file__).resolve().parent.parent / "web" / "dist"
COOKIE = "runwild_token"


def schema_bundle(chat):
    """JSON Schema + uiSchema + data for the settings form. ``defaults`` (fixed per session) is left out."""
    schema = Config.schema()
    schema["properties"].pop("defaults", None)
    ui = {}

    def walk(s, node):
        s = _deref(s, schema)
        for name, sub in s.get("properties", {}).items():
            sub = _deref(sub, schema)
            if sub.get("writeOnly"):
                node[name] = {"ui:widget": "password"}
            elif name == "model":
                node[name] = {"ui:widget": "ModelWidget"}
            elif name == "prompt" or sub.get("type") == "array":
                node[name] = {"items": {"ui:widget": "textarea"}} if sub.get("type") == "array" else {"ui:widget": "textarea"}
            elif sub.get("type") == "object" or "properties" in sub:
                node[name] = {}
                walk(sub, node[name])
    walk(schema, ui)
    data = chat.cfg.public_json()
    data.pop("defaults", None)
    return {"schema": schema, "uiSchema": ui, "formData": data}


def _deref(s, root):
    while "$ref" in s:
        s = root["$defs"][s["$ref"].split("/")[-1]]
    return s


def make_app(chat, token, port):
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    allowed_origins = {"http://127.0.0.1:%d" % port, "http://localhost:%d" % port}

    def check(token_q, cookie):
        return secrets.compare_digest(token_q or cookie or "", token)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        if not check(request.query_params.get("token"), request.cookies.get(COOKIE)):
            return JSONResponse({"error": "forbidden"}, status_code=403)
        resp = await call_next(request)
        if request.query_params.get("token"):
            resp.set_cookie(COOKIE, token, httponly=True, samesite="strict")
        return resp

    @app.get("/")
    async def index():
        f = DIST / "index.html"
        if not f.exists():
            raise HTTPException(500, "web UI not built: run `npm --prefix web install && npm --prefix web run build`")
        return FileResponse(f)

    @app.get("/assets/{name:path}")
    async def asset(name: str):
        f = (DIST / "assets" / name).resolve()
        if DIST.resolve() not in f.parents or not f.is_file():
            raise HTTPException(404)
        return FileResponse(f)

    @app.get("/api/settings")
    async def get_settings():
        return schema_bundle(chat)

    @app.post("/api/settings")
    async def post_settings(request: Request):
        try:
            chat.update_settings(await request.json())
        except (ValidationError, ValueError) as e:
            return JSONResponse({"error": str(e)}, status_code=422)
        return schema_bundle(chat)

    @app.get("/api/models")
    async def models():
        return await chat.models()

    @app.post("/api/check_complete")
    async def check_complete(request: Request):
        from IPython.core.inputtransformer2 import TransformerManager
        code = (await request.json())["code"]
        status, indent = TransformerManager().check_complete(code)
        return {"status": status, "indent": indent or 0}

    @app.get("/api/history/{kind}")
    async def get_history(kind: str):
        if kind not in KINDS:
            raise HTTPException(404)
        return {"entries": PromptHistory.get(kind).list()}

    @app.post("/api/history/{kind}")
    async def post_history(kind: str, request: Request):
        if kind not in KINDS:
            raise HTTPException(404)
        PromptHistory.get(kind).append(str((await request.json()).get("text", "")))
        return {}

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        if not check(ws.query_params.get("token"), ws.cookies.get(COOKIE)) or ws.headers.get("origin") not in allowed_origins | {None}:
            await ws.close(code=1008)
            return
        await ws.accept()
        q: asyncio.Queue = asyncio.Queue()
        unlisten = chat.listen(q.put_nowait)      # same sync step as the snapshot: nothing missed or repeated
        await ws.send_text(json.dumps({"ev": "snapshot", **chat.snapshot()}))

        async def sender():
            while True:
                await ws.send_text(json.dumps(await q.get()))
        send_task = asyncio.ensure_future(sender())
        try:
            while True:
                msg = json.loads(await ws.receive_text())
                try:
                    command(chat, msg)
                except Exception as e:
                    await ws.send_text(json.dumps({"ev": "error", "message": str(e)}))
        except WebSocketDisconnect:
            pass
        finally:
            unlisten()
            send_task.cancel()
    return app


def command(chat, m):
    """The browser's commands are plain calls on Chat."""
    c = m["cmd"]
    if c == "answer":
        chat.answer(m["id"], m["text"])
    elif c == "pause":
        chat.pause()
    elif c == "resume":
        chat.resume()
    elif c == "interrupt":
        chat.interrupt(m["kind"], m["message"])
    elif c == "begin_python":
        asyncio.ensure_future(chat.begin_python(m["immediate"]))
    elif c == "run_python":
        asyncio.ensure_future(chat.run_python(m["code"]))
    elif c == "end_python":
        chat.end_python()
    elif c == "debug":
        chat.debug()
    elif c == "debug_input":
        chat.debug_input(m["line"])
    elif c == "end_debug":
        chat.end_debug()
    elif c == "choose":
        chat.choose(m["choice"])
    elif c == "interrupt_cell":     # Python mode: stop the human's own running cell
        chat.agent.on_interrupt("immediate", "Interrupted by the human")
    elif c == "new_session":
        chat.new_session()
    elif c == "exit":
        chat.exit()


async def run_web(chat, port=0):
    if not port:
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    token = secrets.token_urlsafe(24)
    server = uvicorn.Server(uvicorn.Config(make_app(chat, token, port), host="127.0.0.1", port=port, log_level="warning"))
    task = asyncio.ensure_future(server.serve())
    url = "http://127.0.0.1:%d/?token=%s" % (port, token)
    try:
        opened = webbrowser.open(url)
    except Exception:
        opened = False
    if not opened:
        print("runwild web UI:", url, flush=True)
    try:
        await task
    finally:
        server.should_exit = True
