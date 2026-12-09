"""Raw history log: JSON lines on the host, outside the workspace. For audit and for clear();
not for resume. Each line carries the kernel epoch; chunks are tagged with their stream."""
import json
import os
import time

from .config import HOME


class HistoryLog:
    def __init__(self, directory=None):
        directory = directory or HOME / "sessions" / (time.strftime("%Y%m%d-%H%M%S-") + str(os.getpid()))
        os.makedirs(directory, exist_ok=True, mode=0o700)
        self.path = os.path.join(directory, "history.jsonl")
        self.f = open(self.path, "a", buffering=1)

    def write(self, **rec):
        rec["t"] = time.time()
        self.f.write(json.dumps(rec) + "\n")

    def entry(self, e):
        self.write(type="entry", id=e.id, epoch=e.epoch, kind=e.kind, author=e.author, n=e.n,
                   prompt=e.prompt, code=e.code, chunks=e.chunks, pinned=e.pinned)
