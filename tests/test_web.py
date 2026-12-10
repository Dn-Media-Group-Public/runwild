import pytest
from starlette.testclient import TestClient
from host.chat import Chat
from host.config import Config
from host.ui_web import make_app

TOKEN = "t0k"


class Rec:
    def __init__(self): self.sent = []
    def respond(self, id, result): self.sent.append((id, result))


class FakeAgent:
    phase, in_pdb = "idle", False
    def __init__(self): self.client = Rec(); self.interrupts = []
    def on_interrupt(self, kind, msg): self.interrupts.append((kind, msg))
    def debug_input(self, line): self.debug_lines = getattr(self, "debug_lines", []) + [line]
    def end_debug(self, send_continue=False): self.ended = True


def setup():
    cfg = Config.model_validate({"llm": {"model": "m", "auth": {"api_key": "sekret"}}})
    chat = Chat(cfg)
    chat.agent = FakeAgent()
    return chat, TestClient(make_app(chat, TOKEN, 1234), base_url="http://127.0.0.1:1234")


def test_token_required_everywhere():
    chat, c = setup()
    assert c.get("/api/models").status_code == 403
    assert c.get("/api/settings?token=wrong").status_code == 403
    with pytest.raises(Exception):
        with c.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:1234"}):
            pass
    assert c.get("/api/settings?token=" + TOKEN).status_code == 200      # sets the cookie
    assert c.get("/api/settings").status_code == 200


def test_websocket_snapshot_events_and_commands():
    chat, c = setup()
    chat.cell_open(chat.agent.__class__ and type("E", (), dict(id=0, kind="python", author="model", prompt="In [1]: ", code="1", n=1))())
    c.get("/api/settings?token=" + TOKEN)
    with c.websocket_connect("/ws", headers={"origin": "http://127.0.0.1:1234", "cookie": "runwild_token=" + TOKEN}) as ws:
        snap = ws.receive_json()
        assert snap["ev"] == "snapshot" and snap["items"][0]["code"] == "1"
        chat.ask_added(5, "which one?")
        evs = [ws.receive_json(), ws.receive_json()]
        assert [e["ev"] for e in evs] == ["item", "status"] and evs[1]["asks"] == [{"id": 5, "prompt": "which one?"}]
        ws.send_json({"cmd": "answer", "id": 5, "text": "this one"})
        ws.receive_json(); ws.receive_json()
        assert chat.agent.client.sent == [(5, "this one")]
        ws.send_json({"cmd": "pause"})
        assert ws.receive_json()["pause_open"] is True and not chat.go.is_set()
        ws.send_json({"cmd": "debug_input", "line": "p x"})
        ws.send_json({"cmd": "end_debug"})
        ws.send_json({"cmd": "interrupt", "kind": "deferred", "message": "hey"})
        assert chat.agent.interrupts == [("deferred", "hey")]
        assert chat.agent.debug_lines == ["p x"] and chat.agent.ended
    with pytest.raises(Exception):      # foreign origin (another web page on this machine)
        with c.websocket_connect("/ws", headers={"origin": "http://evil.example", "cookie": "runwild_token=" + TOKEN}):
            pass


def test_settings_endpoint_hides_secrets_and_fixed_per_session():
    chat, c = setup()
    b = c.get("/api/settings?token=" + TOKEN).json()
    assert "defaults" not in b["schema"]["properties"] and "defaults" not in b["formData"]
    assert b["formData"]["llm"]["auth"]["api_key"] == ""                       # secret never leaves the host
    assert b["uiSchema"]["llm"]["auth"]["api_key"] == {"ui:widget": "password"}
    r = c.post("/api/settings", json={**b["formData"], "softtimeout": 33})
    assert r.status_code == 200 and chat.cfg.softtimeout == 33
    assert chat.cfg.llm.auth.api_key == "sekret"                               # empty secret = unchanged
    assert c.post("/api/settings", json={"softtimeout": "abc"}).status_code == 422
    assert c.post("/api/check_complete", json={"code": "def f():\n"}).json()["status"] == "incomplete"


def test_history_endpoints(tmp_path):
    from host.prompt_history import PromptHistory
    PromptHistory._instances = {k: PromptHistory(k, tmp_path) for k in ("ask", "python")}
    chat, c = setup()
    c.get("/api/settings?token=" + TOKEN)
    assert c.post("/api/history/ask", json={"text": "hi\nthere"}).json() == {}
    c.post("/api/history/python", json={"text": "1+1"})
    assert c.get("/api/history/ask").json() == {"entries": ["hi\nthere"]}
    assert c.get("/api/history/python").json() == {"entries": ["1+1"]}
    assert c.get("/api/history/nope").status_code == 404 and c.post("/api/history/nope", json={"text": "x"}).status_code == 404
