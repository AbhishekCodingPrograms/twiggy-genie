import asyncio
import hashlib
import inspect
import json
import os
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field, create_model

import commerce as c
from genie import respond

mcp = FastMCP("Twiggy", stateless_http=True, json_response=True, log_level="WARNING")
if host := os.getenv("TWIGGY_HOST"):
    mcp.settings.transport_security.allowed_hosts.append(host)
    mcp.settings.transport_security.allowed_origins.append("https://" + host)
for operation in c.TOOLS:
    mcp.tool()(operation)
transport = mcp.streamable_http_app()


@asynccontextmanager
async def lifespan(app):
    c.init()
    async with mcp.session_manager.run():
        yield


app = FastAPI(lifespan=lifespan)


@app.middleware("http")
async def identity(request: Request, call_next):
    path = request.url.path
    if (path.startswith("/mcp") or path.startswith("/api/")) and path not in {
            "/api/signup", "/api/login", "/api/eval/token"}:
        kind, _, token = request.headers.get("authorization", "").partition(" ")
        uid = c.authenticate(token) if kind.lower() == "bearer" else None
        if not uid:
            return JSONResponse({"error": "Bearer token required"}, 401,
                                headers={"WWW-Authenticate": "Bearer"})
        c.USER.set(uid)
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(ValueError)
async def invalid(request, exc):
    return JSONResponse({"detail": str(exc)}, 400)


class Credentials(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+$", max_length=254)
    password: str = Field(min_length=10, max_length=256)


class Registration(Credentials):
    profile: c.Profile


def password_hash(password, salt):
    return salt + hashlib.scrypt(password.encode(), salt=salt, n=16384, r=8, p=1)


def issue(db, uid):
    token = secrets.token_urlsafe(32)
    db.execute("INSERT INTO sessions VALUES(?,?,?)", (c.digest(token), uid, time.time()+86400))
    return {"token": token}


@app.post("/api/eval/token")
def fresh(profile: c.Profile):
    with c.transaction() as db:
        uid = db.execute("INSERT INTO users(profile) VALUES(?)", (profile.model_dump_json(),)).lastrowid
        return issue(db, uid)


@app.post("/api/signup")
def signup(data: Registration):
    hashed = password_hash(data.password, secrets.token_bytes(16))
    with c.transaction() as db:
        try:
            uid = db.execute("INSERT INTO users(email,password,profile) VALUES(?,?,?)",
                             (data.email.lower(), hashed, data.profile.model_dump_json())).lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(409, "Email already registered")
        return issue(db, uid)


@app.post("/api/login")
def login(data: Credentials):
    with c.transaction() as db:
        row = db.execute("SELECT id,password FROM users WHERE email=?", (data.email.lower(),)).fetchone()
    hashed = password_hash(data.password, row[1][:16] if row else bytes(16))
    if not row or not secrets.compare_digest(hashed, row[1]):
        raise HTTPException(401, "Invalid login")
    with c.transaction() as db:
        return issue(db, row[0])


@app.post("/api/logout")
def logout(request: Request):
    with c.transaction() as db:
        db.execute("DELETE FROM sessions WHERE digest=?",
                   (c.digest(request.headers["authorization"].partition(" ")[2]),))
    return {"ok": True}


@app.get("/api/profile")
def profile():
    with c.transaction() as db:
        return c.state(db)[0]


@app.put("/api/profile")
def update(data: c.Profile):
    with c.transaction() as db:
        db.execute("UPDATE users SET profile=?,cart='{}',preview=NULL,pending=NULL WHERE id=?",
                   (data.model_dump_json(), c.USER.get()))
    return data


def expose(fn):
    sig = inspect.signature(fn)
    inputs = create_model(fn.__name__ + "_input", __config__={"extra": "forbid"}, **{
        k: (v.annotation, ... if v.default is inspect.Parameter.empty else v.default)
        for k, v in sig.parameters.items()})

    def endpoint(data: inputs):
        return fn(**data.model_dump())

    app.post("/api/" + fn.__name__, name=fn.__name__, response_model=sig.return_annotation)(endpoint)


for operation in c.TOOLS:
    expose(operation)


@app.get("/")
def home():
    return FileResponse(Path(__file__).with_name("index.html"))


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=500)


@app.post("/api/chat")
async def chat(message: Message, request: Request):
    headers = {"Authorization": request.headers["authorization"]}
    queue = asyncio.Queue()

    async def run():
        try:
            async with (httpx.AsyncClient(transport=httpx.ASGITransport(app=app), headers=headers,
                                          trust_env=False) as client,
                        streamable_http_client("http://localhost:8000/mcp", http_client=client) as streams,
                        ClientSession(*streams[:2]) as session):
                await session.initialize()

                async def call(name, **args):
                    await queue.put(dict(tool=name, args={k: v for k, v in args.items()
                                                          if k != "confirmation_id"}))
                    result = await session.call_tool(name, args)
                    if result.isError:
                        raise ValueError(result.content[0].text)
                    return result.structuredContent

                try:
                    reply = await respond(message.text, call)
                except ValueError as exc:
                    reply = dict(kind="blocked", text=str(exc))
                # Text deltas for the browser, complete final event for other clients.
                for part in reply["text"].splitlines(keepends=True):
                    for start in range(0, len(part), 28):
                        await queue.put({"delta": part[start:start+28]})
                        await asyncio.sleep(0)
                await queue.put(reply)
        except Exception:
            await queue.put(dict(kind="error", text="Tool connection failed. Check your cart."))
        finally:
            await queue.put(None)

    async def events():
        task = asyncio.create_task(run())
        try:
            while (event := await queue.get()) is not None:
                yield json.dumps(event) + "\n"
        finally:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    return StreamingResponse(events(), media_type="application/x-ndjson")


@app.get("/api/orders/{order_id}/events")
async def updates(order_id: str, request: Request):
    initial = c.track_order(order_id)
    bearer = request.headers["authorization"].partition(" ")[2]

    async def stream():
        previous = None
        order = initial
        while True:
            if order.status != previous:
                previous = order.status
                yield f"data: {previous}\n\n"
            if previous in ("DELIVERED", "CANCELLED"):
                return
            await asyncio.sleep(1)
            if await asyncio.to_thread(c.authenticate, bearer) != c.USER.get():
                return
            order = await asyncio.to_thread(c.track_order, order_id)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"X-Accel-Buffering": "no"})


app.mount("/", transport)
