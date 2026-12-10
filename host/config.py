"""``~/.runwild/config.json``: one typed definition -> defaults, validation, JSON Schema for the
settings editors. Secrets are ``writeOnly`` (shown masked, replaced only by typing a new value)."""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, PrivateAttr

HOME = Path(os.environ.get("RUNWILD_HOME", "~/.runwild")).expanduser()
CONFIG_PATH = HOME / "config.json"
TOKENS_PATH = HOME / "tokens.json"

DEFAULT_PREAMBLE = ['from runwild import human, softtimeout, clear, Read, Edit, Write, Glob; await human.ask("What would you like help with?")']

SYSTEM_PROMPT = (
    "You are the operator of a Python REPL (IPython). The user message is the session transcript so far, "
    "ending with the next input prompt. Reply with only the Python code for that next cell: no prose, "
    "no markdown fences, and no `In [n]:` or `...:` prompts. Top-level `await` works. "
    "Talk to the human with the functions in the transcript, not in plain text.")

SUMMARY_PROMPT = (
    "You are summarizing the work done so far in a Python REPL session so that work can continue "
    "after the history is cleared. The history is an IPython transcript. Write what the human wanted, "
    "what has been done, files and variables that matter, what failed, and what remains. "
    "Be concrete (names, paths, numbers). Reply with the summary text only.")


def secret(**kw):
    return Field(json_schema_extra={"writeOnly": True}, **kw)


class Auth(BaseModel):
    mode: Literal["api_key", "client_credentials", "dcr"] = Field(
        "api_key", description="api_key: static key. client_credentials: OAuth2 client id+secret, no human. "
                               "dcr: OAuth2 dynamic client registration + browser login.")
    api_key: str = secret(default="", description="Static API key (mode api_key).")
    issuer: str = Field("", description="OAuth2 issuer URL; endpoints are discovered from it (client_credentials, dcr).")
    token_url: str = Field("", description="Token endpoint; overrides discovery (client_credentials).")
    client_id: str = Field("", description="client_credentials: client id.")
    client_secret: str = secret(default="", description="client_credentials: client secret.")
    scope: str = Field("", description="OAuth2 scope, space separated.")


class LLM(BaseModel):
    base_url: str = Field("https://api.openai.com/v1", description="OpenAI-compatible API base URL.")
    model: str = Field(description="Model name (required, no default).")
    auth: Auth = Auth()


class Compaction(BaseModel):
    high_tokens: int = Field(150_000, description="H: compact when the transcript passes this many tokens.")
    low_tokens: int = Field(60_000, description="L: compact down to this many tokens.")
    idle_high_tokens: int = Field(80_000, description="H_idle: compact when the provider cache is cold and over this.")
    idle_seconds: float = Field(300, description="Gap since the last LLM call after which the cache counts as cold.")
    h: float = Field(10, description="Half-life, in cells, of the age function 1/(1+age/h).")
    max_output_fraction: float = Field(0.125, description="No single output may exceed this fraction of L (hard cap, applied when the output is produced).")
    floor: int = Field(200, description="Minimum chars kept of any output.")
    head_fraction: float = Field(0.3, description="Share of a truncated output kept from its start (rest from its end).")
    chars_per_token: float = Field(4, description="Token estimate: chars / this.")


class Summarizer(BaseModel):
    hard_limit_tokens: int = Field(200_000, description="If the transcript cannot be compacted below this, force a clear() with a summary.")
    chunk_tokens: int = Field(100_000, description="Summarization is chunked, oldest first, in pieces of this size.")
    prompt: str = Field(SUMMARY_PROMPT, description="Instruction for the summarizing LLM call.")


class Retry(BaseModel):
    max_attempts: int = Field(6, description="429 / 5xx / network errors: retries before asking the human.")
    base_delay: float = 2.0
    max_delay: float = 60.0


class Defaults(BaseModel):
    """Fixed per session: only defaults here; CLI flags set the real value at start."""
    network: Literal["restricted", "unrestricted", "none"] = "restricted"
    gvisor: Literal["auto", "on", "off"] = "auto"
    nfs: Literal["auto", "on", "off"] = "auto"
    base_image: str = "ubuntu:latest"
    bw_rate: str = "10mbit"
    bw_burst: str = "1mbit"
    bw_latency: str = "100ms"
    allowed_ports: str = "80,443"
    blocked_ports: str = ""
    memory: str = "2g"
    cpus: float = 2
    pids: int = 512


class Config(BaseModel):
    llm: LLM
    softtimeout: float = Field(120, description="Seconds a cell runs before the debugger opens (0 = off). Model can change it with softtimeout().")
    system_prompt: str = Field(SYSTEM_PROMPT, description="System message for every model call that produces the next cell ('' = none).")
    preamble: list[str] = Field(DEFAULT_PREAMBLE, description="Python cells run before the first LLM round (the 'system prompt'). Applies at next kernel restart.")
    compaction: Compaction = Compaction()
    summarizer: Summarizer = Summarizer()
    retry: Retry = Retry()
    defaults: Defaults = Defaults()
    _path: Path | None = PrivateAttr(default=None)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        if not path.exists():
            raise SystemExit('%s not found. Create it, e.g.:\n{"llm": {"model": "gpt-4.1", "auth": {"api_key": "sk-..."}}}' % path)
        cfg = cls.model_validate_json(path.read_text())
        cfg._path = path
        return cfg

    def save(self, path: Path | None = None):
        path = path or self._path or CONFIG_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(self.model_dump_json(indent=2))
        os.replace(tmp, path)

    def update(self, new: dict) -> None:
        """Apply a settings edit (full or partial JSON) immediately, in place."""
        merged = _merge(self.model_dump(), new)
        fresh = Config.model_validate(merged)       # raises ValidationError, nothing applied
        for name in Config.model_fields:
            setattr(self, name, getattr(fresh, name))
        if self._path:
            self.save()          # config.json is what the editors edit

    def public_json(self) -> dict:
        """For the editors: secrets are blanked (writeOnly)."""
        d = self.model_dump()
        for k in ("api_key", "client_secret"):
            d["llm"]["auth"][k] = ""
        return d

    @staticmethod
    def schema() -> dict:
        return Config.model_json_schema()


def _merge(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            # an empty secret means "unchanged"
            if k in ("api_key", "client_secret") and v == "":
                continue
            out[k] = _merge(a.get(k), v)
        return out
    return b
