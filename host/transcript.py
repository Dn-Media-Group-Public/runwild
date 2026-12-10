"""The model's view of the session: IPython-style rendering, output truncation and compaction.

Raw history (``Transcript.entries``) is append-only. What the model sees is a pure function of
the entries plus each entry's ``cap`` (max output chars). Caps only change at compaction events
(``compact``), and only shrink, so between events the rendering is append-only and the
provider's prefix cache stays valid.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

MODEL_STREAMS = ("stdout", "stderr", "result")   # what the model sees; tell/ask/answer are UI-only
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")


@dataclass
class Entry:
    id: int
    epoch: int
    kind: str                      # "python" | "pdb" | "banner"
    author: str                    # "model" | "human" (Python mode, D) | "host" (preamble, synthetic cells)
    code: str = ""                 # input (banner: its text)
    prompt: str = ""               # prompt shown before the input: "In [3]: " / "ipdb> "
    n: int | None = None           # execution count
    chunks: list = field(default_factory=list)   # [(stream, text)]
    cap: int | None = None         # max output chars the model sees; None = all
    pinned: bool = False           # preamble: never compacted, kept as prefix across clear()

    def add(self, stream: str, text: str):
        text = ANSI.sub("", text) if stream in MODEL_STREAMS else text
        if self.chunks and self.chunks[-1][0] == stream:
            self.chunks[-1] = (stream, self.chunks[-1][1] + text)
        else:
            self.chunks.append((stream, text))

    def lines(self):
        """Model-visible output as [(stream, line)], lines keep their newline."""
        out = []
        for stream, text in self.chunks:
            if stream in MODEL_STREAMS:
                out += [(stream, l) for l in text.splitlines(keepends=True)]
        return out

    def raw_len(self):
        return sum(len(l) for _, l in self.lines())


# ---------------------------------------------------------------------------
# truncation
# ---------------------------------------------------------------------------
def _pick(idx, lines, budget, head_frac):
    """Of the line indexes ``idx``, keep ~head_frac of the budget from the start and the
    rest from the end. Returns the kept set."""
    total = sum(len(lines[i][1]) for i in idx)
    if total <= budget:
        return set(idx)
    kept, used = set(), 0
    head = budget * head_frac
    for i in idx:
        if used + len(lines[i][1]) > head:
            break
        kept.add(i); used += len(lines[i][1])
    used_tail = 0
    for i in reversed(idx):
        if i in kept or used_tail + len(lines[i][1]) > budget - used:
            break
        kept.add(i); used_tail += len(lines[i][1])
    return kept


MARKER_RESERVE = 100


def truncate(lines, cap, head_frac=0.3):
    """Middle-cut ``lines`` to ~cap chars. ``Out[n]`` result lines get budget first, then stderr,
    then stdout. Returns (kept flags per line, text with '[... N lines, M chars truncated ...]'
    markers in each gap)."""
    total = sum(len(l) for _, l in lines)
    if cap is None or total <= cap:
        return [True] * len(lines), "".join(l for _, l in lines)
    budget = max(cap - MARKER_RESERVE, 0)
    keep = set()
    for stream in ("result", "stderr", "stdout"):
        idx = [i for i, (s, _) in enumerate(lines) if s == stream]
        keep |= _pick(idx, lines, budget, head_frac)
        budget -= sum(len(lines[i][1]) for i in keep if lines[i][0] == stream)
        budget = max(budget, 0)
    flags = [i in keep for i in range(len(lines))]
    out, gap_n, gap_c = [], 0, 0
    for i, (_, l) in enumerate(lines):
        if flags[i]:
            if gap_n:
                out.append("[... %d lines, %d chars truncated ...]\n" % (gap_n, gap_c)); gap_n = gap_c = 0
            out.append(l)
        else:
            gap_n += 1; gap_c += len(l)
    if gap_n:
        out.append("[... %d lines, %d chars truncated ...]\n" % (gap_n, gap_c))
    return flags, "".join(out)


def continuation(code: str) -> str:
    """Multi-line input as IPython shows it."""
    first, *rest = code.split("\n")
    return "\n".join([first] + ["   ...: " + l for l in rest])


# ---------------------------------------------------------------------------
# allocator
# ---------------------------------------------------------------------------
def allocate(raw_lens, ages, budget, h=10.0, floor=200, ceiling=None):
    """cap_i = min(ceiling, max(floor, k*f(age_i))), f(age)=1/(1+age/h); k found by bisection so that
    sum(min(len_i, cap_i)) reaches budget (k is a scale and may exceed the ceiling). Returns
    (caps, fits); fits=False if even all floors exceed the budget. Everything fits -> every cap is
    the ceiling (None without one)."""
    c = float("inf") if ceiling is None else max(ceiling, floor)
    def total(k):
        return sum(min(n, min(c, max(floor, k / (1 + a / h)))) for n, a in zip(raw_lens, ages))
    if total(0) > budget:
        return [floor] * len(raw_lens), False
    lo, hi = 0.0, float(max(raw_lens, default=0) * (1 + max(ages, default=0) / h) + 1)
    if total(hi) <= budget:
        return [None if ceiling is None else int(c)] * len(raw_lens), True
    for _ in range(60):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if total(mid) <= budget else (lo, mid)
    return [int(min(c, max(floor, lo / (1 + a / h)))) for a in ages], True


class Transcript:
    def __init__(self, head_frac=0.3, ceiling=None):
        self.entries: list[Entry] = []
        self.window_start = 0          # first entry visible after the last clear()
        self.head_frac = head_frac
        self.ceiling = ceiling         # hard per-output cap, set on every new non-pinned entry
        self.next_prompt = "In [1]: "
        self.compactions = 0

    # ------------------------------------------------------------------ building
    def new_entry(self, **kw) -> Entry:
        e = Entry(id=len(self.entries), **kw)
        if not e.pinned and e.kind != "banner" and e.cap is None:
            e.cap = self.ceiling
        self.entries.append(e)
        return e

    def clear(self, from_entry: Entry):
        """The cell ``from_entry`` called clear(): the model sees the preamble, then this cell on."""
        self.window_start = from_entry.id

    def visible(self):
        pre = [e for e in self.entries if e.pinned]
        return pre + [e for e in self.entries[self.window_start:] if not e.pinned]

    # ------------------------------------------------------------------ rendering
    def output_text(self, e: Entry) -> str:
        cap = None if e.pinned else e.cap
        _, text = truncate(e.lines(), cap, self.head_frac)
        return text

    def display_lines(self, e: Entry):
        """What the UI shows for ``e`` under the hard cap: [(stream, line)], marker lines as stdout."""
        lines = e.lines()
        flags, _ = truncate(lines, self.ceiling, self.head_frac)
        out, gap_n, gap_c = [], 0, 0
        for (s, l), k in zip(lines, flags):
            if k:
                if gap_n:
                    out.append(("stdout", "[... %d lines, %d chars truncated ...]\n" % (gap_n, gap_c))); gap_n = gap_c = 0
                out.append((s, l))
            else:
                gap_n += 1; gap_c += len(l)
        if gap_n:
            out.append(("stdout", "[... %d lines, %d chars truncated ...]\n" % (gap_n, gap_c)))
        return out

    def _output_block(self, e):
        t = self.output_text(e)
        if t and not t.endswith("\n"):
            t += "\n"
        return t + "\n"

    def render(self):
        """-> [{"role", "content"}] alternating user/assistant; concatenated they read as an
        IPython session (a user message that follows model code starts with that code's newline)."""
        msgs, buf = [], ""
        for e in self.visible():
            if e.kind == "banner":
                buf += e.code + "\n\n"
            elif e.author == "model":
                msgs.append({"role": "user", "content": buf + e.prompt})
                msgs.append({"role": "assistant", "content": continuation(e.code) if e.kind == "python" else e.code})
                buf = "\n" + self._output_block(e)      # the Enter after the model's code, then output
            else:   # human / host cell, shown as part of the user message
                code = continuation(e.code) if e.kind == "python" else e.code
                buf += e.prompt + code + "\n" + self._output_block(e)
        msgs.append({"role": "user", "content": buf + self.next_prompt})
        return msgs

    def rendered_chars(self):
        return sum(len(m["content"]) for m in self.render())

    # ------------------------------------------------------------------ compaction
    def compact(self, target_chars, h=10.0, floor=200):
        """A compaction event: lower the caps so the rendering fits ``target_chars``.
        Returns (fits, changed entries)."""
        ents = [e for e in self.visible() if not e.pinned]
        # size of everything that is not compactable output (code, prompts, preamble, newlines)
        stash = [(e, e.chunks) for e in ents]
        for e in ents:
            e.chunks = []
        fixed = self.rendered_chars()
        for e, c in stash:
            e.chunks = c
        ages = [len(ents) - 1 - i for i in range(len(ents))]
        lens = [e.raw_len() for e in ents]
        caps, fits = allocate(lens, ages, target_chars - fixed, h, floor, self.ceiling)
        changed = []
        for e, new, n in zip(ents, caps, lens):
            if new is None or n <= new:
                continue
            if e.cap is None or new < e.cap:
                e.cap = new
                changed.append(e)
        if changed:
            self.compactions += 1
        return fits, changed
