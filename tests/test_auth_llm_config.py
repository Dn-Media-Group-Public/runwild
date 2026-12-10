import asyncio, json, yaml, threading, urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
import httpx, pytest
from host import auth as auth_mod
from host.auth import TokenSource
from host.config import Config
from host.llm import LLM, ContextLengthError, RetryableError, AuthError, UnknownLLMError


class Fake(BaseHTTPRequestHandler):
    """One server playing OAuth authorization server + OpenAI-compatible API."""
    state = {"tokens": 0, "chat": [], "registered": 0, "refreshes": 0}

    def log_message(self, *a): pass

    def _json(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        base = "http://127.0.0.1:%d" % self.server.server_port
        if self.path.startswith("/.well-known/oauth-authorization-server"):
            self._json(200, {"token_endpoint": base + "/token", "registration_endpoint": base + "/register", "authorization_endpoint": base + "/authorize"})
        elif self.path.startswith("/authorize"):
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            assert q["code_challenge_method"] == "S256" and q["client_id"] == "dyn-client"
            self.send_response(302)
            self.send_header("Location", "%s?code=thecode&state=%s" % (q["redirect_uri"], q["state"])); self.send_header("Content-Length", "0"); self.end_headers()
        elif self.path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": "b", "object": "model"}, {"id": "a", "object": "model"}]})
        else:
            self._json(404, {})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); body = self.rfile.read(n).decode()
        if self.path == "/register":
            self.state["registered"] += 1
            self._json(201, {"client_id": "dyn-client"})
        elif self.path == "/token":
            form = dict(urllib.parse.parse_qsl(body)); self.state["tokens"] += 1
            if form["grant_type"] == "client_credentials":
                assert self.headers["Authorization"].startswith("Basic ")
                self._json(200, {"access_token": "cc-token-%d" % self.state["tokens"], "expires_in": 3600})
            elif form["grant_type"] == "authorization_code":
                assert form["code"] == "thecode" and form["code_verifier"]
                self._json(200, {"access_token": "dcr-token", "refresh_token": "r1", "expires_in": 1})
            else:
                self.state["refreshes"] += 1
                self._json(200, {"access_token": "dcr-token-2", "refresh_token": "r2", "expires_in": 3600})
        elif self.path == "/v1/chat/completions":
            req = json.loads(body)
            self.state["chat"].append((self.headers.get("Authorization"), req))
            mode = req["model"]
            if mode == "rate": self._json(429, {"error": {"message": "slow down"}})
            elif mode == "ctx": self._json(400, {"error": {"message": "maximum context length exceeded", "code": "context_length_exceeded"}})
            elif mode == "bad": self._json(400, {"error": {"message": "nope"}})
            elif mode == "401": self._json(401, {"error": {"message": "bad key"}})
            else: self._json(200, {"id": "x", "object": "chat.completion", "created": 0, "model": mode, "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "print(1)"}}],
                                   "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "prompt_tokens_details": {"cached_tokens": 7}}})


@pytest.fixture
def server():
    Fake.state.update(tokens=0, chat=[], registered=0, refreshes=0)
    s = ThreadingHTTPServer(("127.0.0.1", 0), Fake)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    yield "http://127.0.0.1:%d" % s.server_port
    s.shutdown()


def cfg(server, model="m", **auth):
    return Config.build({"llm": {"base_url": server + "/v1", "model": model, "auth": auth}})


def test_llm_success_usage_and_errors(server):
    async def go():
        c = cfg(server, mode="api_key", api_key="k1")
        text, usage = await LLM(c, TokenSource(c)).complete([{"role": "user", "content": "In [1]: "}])
        assert text == "print(1)" and usage == {"input": 10, "cached": 7, "output": 2}
        assert Fake.state["chat"][0][0] == "Bearer k1"
        for model, exc in (("rate", RetryableError), ("ctx", ContextLengthError), ("bad", UnknownLLMError), ("401", AuthError)):
            c2 = cfg(server, model, mode="api_key", api_key="k")
            with pytest.raises(exc):
                await LLM(c2, TokenSource(c2)).complete([{"role": "user", "content": "x"}])
        assert await LLM(c, TokenSource(c)).list_models() == ["a", "b"]
    asyncio.run(go())


def test_client_credentials_cached_in_tokens_json_0600(server, tmp_path):
    async def go():
        c = cfg(server, mode="client_credentials", issuer=server, client_id="id", client_secret="s")
        path = tmp_path / "tokens.json"
        a = await TokenSource(c, path).get()
        b = await TokenSource(c, path).get()                    # a second instance shares the file: no new request
        assert a == b == "cc-token-1" and Fake.state["tokens"] == 1
        assert oct(path.stat().st_mode)[-3:] == "600"
        assert await TokenSource(c, path).refresh({"access_token": a}) == "cc-token-2"    # 401 -> new token
        assert (await TokenSource(c, path).refresh({"access_token": a})) == "cc-token-2"  # someone else already refreshed
        assert Fake.state["tokens"] == 2
    asyncio.run(go())


def test_dcr_login_then_refresh_and_concurrent_instances(server, tmp_path, monkeypatch):
    monkeypatch.setattr(auth_mod, "EXPIRY_MARGIN", 0)
    async def go():
        c = cfg(server, mode="dcr", issuer=server)
        path = tmp_path / "tokens.json"
        urls = []

        def on_url(url):                                          # stands in for the human's browser
            urls.append(url)
            async def browse():
                async with httpx.AsyncClient(follow_redirects=True) as h:
                    await h.get(url)
            asyncio.ensure_future(browse())
        t1, t2 = TokenSource(c, path, on_login_url=on_url), TokenSource(c, path, on_login_url=on_url)
        r = await asyncio.gather(t1.get(), t2.get())              # two instances at once: one login, one registration
        assert r == ["dcr-token", "dcr-token"] and len(urls) == 1 and Fake.state["registered"] == 1
        await asyncio.sleep(1.2)                                  # expires_in=1 -> expired
        assert await t1.get() == "dcr-token-2" and Fake.state["refreshes"] == 1      # refresh token, no browser
        assert len(urls) == 1
    asyncio.run(go())


def test_config_update_saves_and_keeps_secrets(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text(json.dumps({"llm": {"model": "m", "auth": {"api_key": "sekret"}}}))
    c = Config.load(p)
    c.update({"llm": {"model": "m2", "auth": {"api_key": ""}}, "preamble": ["x = 1", "y = 2"]})
    d = yaml.safe_load(p.read_text())
    assert d["llm"]["model"] == "m2" and d["llm"]["auth"]["api_key"] == "sekret" and d["preamble"] == ["x = 1", "y = 2"]
    assert oct(p.stat().st_mode)[-3:] == "600"
    with pytest.raises(Exception):
        c.update({"softtimeout": "nope"})
    assert c.softtimeout == 120
    assert "model" in Config.schema()["$defs"]["LLM"]["required"]
    with pytest.raises(Exception):
        Config.build({"llm": {}})                        # model: required, no default in code


def test_config_layering(tmp_path, monkeypatch):
    g = tmp_path / "g.json"
    g.write_text(json.dumps({"llm": {"model": "m", "auth": {"api_key": "sekret"}}, "softtimeout": 7}))
    monkeypatch.chdir(tmp_path)
    c = Config.load(g)
    assert c._path == g and c.compaction.high_tokens == 150_000 and "CLAUDE.md" in c.preamble[1]
    c.update({"softtimeout": 8}); assert yaml.safe_load(g.read_text())["llm"]["auth"]["api_key"] == "sekret"
    loc = tmp_path / ".runwild" / "config.yaml"; loc.parent.mkdir(); loc.write_text(json.dumps({"llm": {"model": "x"}}))
    c = Config.load(g)
    assert c._path == loc and c.llm.model == "x" and c.llm.auth.api_key == "sekret" and c.softtimeout == 8
    c.update({"softtimeout": 9, "llm": {"auth": {"api_key": ""}}})
    assert yaml.safe_load(loc.read_text()) == {"llm": {"model": "x"}, "softtimeout": 9}     # diff only, no secret
    assert yaml.safe_load(g.read_text())["softtimeout"] == 8
