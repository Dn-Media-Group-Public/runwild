"""LLM credentials, host only: a static API key, OAuth2 client credentials, or OAuth2 dynamic
client registration (DCR) + authorization code flow with a browser login on loopback :1337.

``~/.runwild/tokens.json`` (0600) is shared between sessions and instances; refresh and login
run under an exclusive ``flock`` and re-read the file after taking it, so two instances do not
refresh a rotated token twice or fight over port 1337."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import time
import urllib.parse
import webbrowser

import httpx

from .config import TOKENS_PATH, Config

LOGIN_PORT = 1337
REDIRECT_URI = "http://127.0.0.1:%d/callback" % LOGIN_PORT
EXPIRY_MARGIN = 30


class LoginRequired(Exception):
    """OAuth login needed but no way to show the URL / it failed."""


class TokenSource:
    def __init__(self, cfg: Config, tokens_path=TOKENS_PATH, on_login_url=None):
        self.cfg = cfg
        self.path = tokens_path
        self.on_login_url = on_login_url      # fn(url): UI shows a link; default prints + opens browser

    # ------------------------------------------------------------- tokens.json with lock
    @contextlib.asynccontextmanager
    async def _locked(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(str(self.path) + ".lock", "w")
        await asyncio.to_thread(fcntl.flock, f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
            f.close()

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text())
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict):
        tmp = str(self.path) + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, self.path)

    def _key(self):
        a = self.cfg.llm.auth
        return "%s|%s|%s" % (a.mode, a.issuer or a.token_url, a.client_id)

    @staticmethod
    def _fresh(tok):
        return bool(tok) and tok.get("expires_at", 0) - EXPIRY_MARGIN > time.time()

    # ------------------------------------------------------------- public
    async def get(self) -> str:
        a = self.cfg.llm.auth
        if a.mode == "api_key":
            return a.api_key
        tok = self._read().get(self._key())
        if self._fresh(tok):
            return tok["access_token"]
        return await self.refresh(tok)

    async def refresh(self, stale=None) -> str:
        """Get a valid access token (after expiry or a 401)."""
        a = self.cfg.llm.auth
        if a.mode == "api_key":
            return a.api_key
        stale_token = (stale or {}).get("access_token")
        async with self._locked():
            data = self._read()
            tok = data.get(self._key())
            if self._fresh(tok) and tok["access_token"] != stale_token:    # another instance did it
                return tok["access_token"]
            if a.mode == "client_credentials":
                tok = await self._client_credentials()
            else:
                tok = await self._dcr(data, tok)
            data = self._read()
            data[self._key()] = tok
            self._write(data)
            return tok["access_token"]

    # ------------------------------------------------------------- flows
    async def _discover(self) -> dict:
        a = self.cfg.llm.auth
        if a.token_url and a.mode == "client_credentials":
            return {"token_endpoint": a.token_url}
        async with httpx.AsyncClient(timeout=20) as c:
            for suffix in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
                r = await c.get(a.issuer.rstrip("/") + suffix)
                if r.status_code == 200:
                    return r.json()
        raise LoginRequired("cannot discover OAuth endpoints from issuer %r" % a.issuer)

    @staticmethod
    def _wrap(j: dict, old=None) -> dict:
        tok = {"access_token": j["access_token"], "expires_at": time.time() + float(j.get("expires_in", 3600))}
        rt = j.get("refresh_token") or (old or {}).get("refresh_token")
        if rt:
            tok["refresh_token"] = rt
        return tok

    async def _client_credentials(self):
        a, meta = self.cfg.llm.auth, await self._discover()
        form = {"grant_type": "client_credentials"}
        if a.scope:
            form["scope"] = a.scope
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(meta["token_endpoint"], data=form, auth=(a.client_id, a.client_secret))
        r.raise_for_status()
        return self._wrap(r.json())

    async def _dcr(self, data, old):
        a, meta = self.cfg.llm.auth, await self._discover()
        reg_key = "registration|" + a.issuer
        async with httpx.AsyncClient(timeout=30) as c:
            if old and old.get("refresh_token") and data.get(reg_key):
                reg = data[reg_key]
                r = await c.post(meta["token_endpoint"], data={
                    "grant_type": "refresh_token", "refresh_token": old["refresh_token"],
                    "client_id": reg["client_id"], **({"client_secret": reg["client_secret"]} if reg.get("client_secret") else {})})
                if r.status_code == 200:
                    return self._wrap(r.json(), old)
            reg = data.get(reg_key)
            if not reg:
                r = await c.post(meta["registration_endpoint"], json={
                    "client_name": "runwild", "redirect_uris": [REDIRECT_URI], "grant_types": ["authorization_code", "refresh_token"],
                    "response_types": ["code"], "token_endpoint_auth_method": "none"})
                r.raise_for_status()
                reg = r.json()
                d = self._read(); d[reg_key] = reg; self._write(d)
            code, verifier = await self._browser_login(meta, reg)
            r = await c.post(meta["token_endpoint"], data={
                "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT_URI,
                "client_id": reg["client_id"], "code_verifier": verifier,
                **({"client_secret": reg["client_secret"]} if reg.get("client_secret") else {})})
        r.raise_for_status()
        return self._wrap(r.json())

    async def _browser_login(self, meta, reg):
        a = self.cfg.llm.auth
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        q = {"response_type": "code", "client_id": reg["client_id"], "redirect_uri": REDIRECT_URI, "state": state,
             "code_challenge": challenge, "code_challenge_method": "S256"}
        if a.scope:
            q["scope"] = a.scope
        url = meta["authorization_endpoint"] + ("&" if "?" in meta["authorization_endpoint"] else "?") + urllib.parse.urlencode(q)
        got: asyncio.Future = asyncio.get_running_loop().create_future()

        async def handle(reader, writer):        # tiny HTTP server, up only during the login
            line = (await reader.readline()).decode()
            while (await reader.readline()) not in (b"\r\n", b"\n", b""):
                pass
            params = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(line.split(" ")[1]).query))
            ok = params.get("state") == state and "code" in params
            body = b"Logged in. You can close this tab." if ok else b"Login failed."
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
            await writer.drain(); writer.close()
            if not got.done():
                got.set_result(params["code"]) if ok else got.set_exception(LoginRequired("login failed: %s" % params.get("error", "bad state")))

        server = await asyncio.start_server(handle, "127.0.0.1", LOGIN_PORT)
        try:
            if self.on_login_url:
                self.on_login_url(url)
            else:
                print("Log in at:", url, flush=True)
                with contextlib.suppress(Exception):
                    webbrowser.open(url)
            return await asyncio.wait_for(got, 600), verifier
        except asyncio.TimeoutError:
            raise LoginRequired("login timed out")
        finally:
            server.close()
            await server.wait_closed()
