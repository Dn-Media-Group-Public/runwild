"""Config: packaged ``config.yaml`` (all defaults) < ``~/.runwild/config.yaml`` < ``./.runwild/config.yaml``.
One typed definition -> validation and JSON Schema for the settings editors. Secrets are ``writeOnly`` (shown masked, replaced only by typing a new value)."""
from __future__ import annotations

import os
from importlib import resources
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, PrivateAttr

HOME = Path(os.environ.get("RUNWILD_HOME", "~/.runwild")).expanduser()
CONFIG_PATH = HOME / "config.yaml"
TOKENS_PATH = HOME / "tokens.json"

def secret(**kw):
    return Field(json_schema_extra={"writeOnly": True}, **kw)


class Auth(BaseModel):
    mode: Literal["api_key", "client_credentials", "dcr"] = Field(description="api_key: static key. client_credentials: OAuth2 client id+secret, no human. "
                               "dcr: OAuth2 dynamic client registration + browser login.")
    api_key: str = secret(description="Static API key (mode api_key).")
    issuer: str = Field(description="OAuth2 issuer URL; endpoints are discovered from it (client_credentials, dcr).")
    token_url: str = Field(description="Token endpoint; overrides discovery (client_credentials).")
    client_id: str = Field(description="client_credentials: client id.")
    client_secret: str = secret(description="client_credentials: client secret.")
    scope: str = Field(description="OAuth2 scope, space separated.")


class LLM(BaseModel):
    base_url: str = Field(description="OpenAI-compatible API base URL.")
    model: str = Field("", description="Model name (empty = not configured yet; the UI opens Settings at start).")
    auth: Auth


class Compaction(BaseModel):
    high_tokens: int = Field(description="H: compact when the transcript passes this many tokens.")
    low_tokens: int = Field(description="L: compact down to this many tokens.")
    idle_high_tokens: int = Field(description="H_idle: compact when the provider cache is cold and over this.")
    idle_seconds: float = Field(description="Gap since the last LLM call after which the cache counts as cold.")
    h: float = Field(description="Half-life, in cells, of the age function 1/(1+age/h).")
    max_output_fraction: float = Field(description="No single output may exceed this fraction of L (hard cap, applied when the output is produced).")
    floor: int = Field(description="Minimum chars kept of any output.")
    head_fraction: float = Field(description="Share of a truncated output kept from its start (rest from its end).")
    chars_per_token: float = Field(description="Token estimate: chars / this.")


class Summarizer(BaseModel):
    hard_limit_tokens: int = Field(description="If the transcript cannot be compacted below this, force a clear() with a summary.")
    chunk_tokens: int = Field(description="Summarization is chunked, oldest first, in pieces of this size.")
    prompt: str = Field(description="Instruction for the summarizing LLM call.")


class Retry(BaseModel):
    max_attempts: int = Field(description="429 / 5xx / network errors: retries before asking the human.")
    base_delay: float
    max_delay: float


class Defaults(BaseModel):
    """Fixed per session: only defaults here; CLI flags set the real value at start."""
    network: Literal["restricted", "unrestricted", "none"]
    gvisor: Literal["auto", "on", "off"]
    nfs: Literal["auto", "on", "off"]
    sandbox_uid: int      # tier 1 (NFS) only; the host uid/gid is read at runtime
    sandbox_gid: int
    base_image: str
    bw_rate: str
    bw_burst: str
    bw_latency: str
    allowed_ports: str
    blocked_ports: str
    subnet_pool: str = "10.231.0.0/16"   # per-session /28s are carved from this
    memory: str
    cpus: float
    pids: int


class Config(BaseModel):
    llm: LLM
    softtimeout: float = Field(description="Seconds a cell runs before the debugger opens (0 = off). Model can change it with softtimeout().")
    system_prompt: str = Field(description="System message for every model call that produces the next cell ('' = none).")
    preamble: list[str] = Field(description="Python cells run before the first LLM round (the 'system prompt'). Applies at next kernel restart or new().")
    compaction: Compaction
    summarizer: Summarizer
    retry: Retry
    defaults: Defaults
    _path: Path | None = PrivateAttr(default=None)
    _global: dict | None = PrivateAttr(default=None)   # packaged+global, set when saving to a local file
    _source: Path | None = PrivateAttr(default=None)   # the path given to load(), for reload()

    @staticmethod
    def packaged() -> dict:
        return yaml.safe_load(resources.files("host").joinpath("config.yaml").read_text())

    @classmethod
    def build(cls, *layers: dict) -> "Config":
        """Validate packaged defaults deep-merged with the given layers (lowest first)."""
        d = cls.packaged()
        for l in layers:
            d = deep_merge(d, l)
        return cls.model_validate(d)

    @classmethod
    def load(cls, path: Path = CONFIG_PATH) -> "Config":
        # a missing/empty file is fine: defaults load, the UI opens Settings (no model) and saving creates the file
        base = deep_merge(cls.packaged(), (yaml.safe_load(path.read_text()) if path.exists() else None) or {})
        local = Path.cwd() / ".runwild" / "config.yaml"          # resolved now, not at import
        if local.exists() and local.resolve() != path.resolve():
            cfg = cls.model_validate(deep_merge(base, yaml.safe_load(local.read_text())))
            cfg._path, cfg._global = local, cls.model_validate(base).model_dump()
        else:
            cfg = cls.model_validate(base)
            cfg._path = path
        cfg._source = path
        return cfg

    def reload(self) -> None:
        """Re-read system_prompt and preamble from the config files (new session). Raises, changing nothing, if invalid."""
        if self._source is None:
            return
        try:
            fresh = Config.load(self._source)
        except SystemExit as e:
            raise ValueError(str(e))
        self.system_prompt, self.preamble = fresh.system_prompt, fresh.preamble

    def save(self, path: Path | None = None):
        path = path or self._path or CONFIG_PATH
        data = self.model_dump()
        if self._global is not None and path == self._path:      # project file: only what differs from global
            data = _diff(self._global, data)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(data, f, sort_keys=False, allow_unicode=True)
        os.replace(tmp, path)

    def update(self, new: dict) -> None:
        """Apply a settings edit (full or partial JSON) immediately, in place."""
        merged = deep_merge(self.model_dump(), new, skip_empty_secrets=True)
        fresh = Config.model_validate(merged)       # raises ValidationError, nothing applied
        for name in Config.model_fields:
            setattr(self, name, getattr(fresh, name))
        if self._path:
            self.save()          # the editors edit the local file if there is one, else the global one

    def public_json(self) -> dict:
        """For the editors: secrets are blanked (writeOnly)."""
        d = self.model_dump()
        for k in ("api_key", "client_secret"):
            d["llm"]["auth"][k] = ""
        return d

    @staticmethod
    def schema() -> dict:
        return Config.model_json_schema()


def deep_merge(a, b, skip_empty_secrets=False):
    """Dicts merge recursively; lists and scalars in b replace. An empty secret in an editor edit means "unchanged"."""
    if isinstance(a, dict) and isinstance(b, dict):
        out = dict(a)
        for k, v in b.items():
            if skip_empty_secrets and k in ("api_key", "client_secret") and v == "":
                continue
            out[k] = deep_merge(a.get(k), v, skip_empty_secrets)
        return out
    return b


def _diff(base, new):
    """Leaf keys of ``new`` that differ from ``base``, as a nested dict."""
    out = {}
    for k, v in new.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            if d := _diff(base[k], v):
                out[k] = d
        elif base.get(k) != v:
            out[k] = v
    return out
