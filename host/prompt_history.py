"""Shared recall store for the human's text prompts (``ask`` = ask answers + messages to the model,
``python`` = Python-mode cells). Global across sessions and both UIs: ``~/.runwild/history/<kind>.jsonl``,
one ``{"t", "text"}`` per line. Fire-and-forget: disk errors never reach a UI handler."""
from __future__ import annotations

import json
import time
from pathlib import Path

from .config import HOME

CAP = 2000
KINDS = ("ask", "python")


class PromptHistory:
    _instances: dict = {}

    def __init__(self, kind, dir=None, cap=CAP):
        self.path = Path(dir or HOME / "history") / (kind + ".jsonl")
        self.cap, self.entries = cap, []
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return
        for l in lines:
            try:
                self.entries.append(json.loads(l)["text"])
            except (ValueError, KeyError, TypeError):
                pass
        self.entries = self.entries[-cap:]
        if len(lines) > 2 * cap:        # keep the file from growing forever
            try:
                self.path.write_text("".join(json.dumps({"t": 0, "text": t}) + "\n" for t in self.entries))
            except OSError:
                pass

    @classmethod
    def get(cls, kind):
        if kind not in cls._instances:
            cls._instances[kind] = cls(kind)
        return cls._instances[kind]

    def list(self):
        return list(self.entries)

    def append(self, text):
        if not text.strip() or (self.entries and self.entries[-1] == text):
            return
        self.entries = (self.entries + [text])[-self.cap:]
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps({"t": time.time(), "text": text}) + "\n")
        except OSError:
            pass
