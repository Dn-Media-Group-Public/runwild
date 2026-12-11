"""Chat.items -> styled text for the history pane (terminal UI). Raw, full, append-only history in
IPython layout; ask/answer/tell in their own colours; text the model no longer sees is grey."""
from .transcript import ANSI, MODEL_STREAMS, continuation

GREY = "fg:#808080"
STYLE = {"tell": "fg:ansicyan", "ask": "fg:ansiyellow", "answer": "fg:ansigreen", "notice": "fg:ansimagenta italic",
         "stderr": "fg:ansired"}


def clean(text):
    """Display-only: drop ANSI, resolve \\r like a terminal (last non-empty segment), expand tabs."""
    lines = (ANSI.sub("", text)).split("\n")
    return "\n".join(next((p for p in reversed(l.split("\r")) if p), "").expandtabs(8) for l in lines)


def _frag(style, text, grey):
    return (GREY if grey else style, clean(text))


def render_items(items):
    """Fragments for the history; blocks are separated by a blank line, the text does not end in a newline
    (the live prompt, if any, continues right after it, like a terminal)."""
    out = []
    answers = [it["answer"] for it in items if it["type"] == "ask" and it.get("answer")]
    last_bar = max((i for i, it in enumerate(items) if it["type"] == "bar"), default=-1)
    for idx, it in enumerate(items):
        start = len(out)
        grey = idx < last_bar            # everything above the latest clear() bar
        t = it["type"]
        if t == "cell":
            code = continuation(it["code"]) if it["kind"] == "python" else it["code"]
            out.append(_frag("", it["prompt"] + code + "\n", grey))
            if it.get("lines") is not None:      # compacted: per-line shading
                for l in it["lines"]:
                    out.append(_frag(STYLE.get(l["stream"], "") if l["stream"] == "stderr" else "", l["text"], grey or not l["kept"]))
            else:
                for stream, text in it["chunks"]:
                    if stream in MODEL_STREAMS:
                        out.append(_frag(STYLE["answer"] if stream == "result" and any(a in text for a in answers) else STYLE.get(stream, ""), text, grey))
            if it["chunks"] and not it["chunks"][-1][1].endswith("\n"):
                out.append(("", "\n"))
            out.append(("", "\n"))
        elif t == "tell":
            out.append(_frag(STYLE["tell"], "human.tell: " + it["text"] + "\n\n", grey))
        elif t == "notice":
            out.append(_frag(STYLE["notice"], it["text"] + "\n\n", grey))
        elif t == "bar":
            out.append(("", "─" * 40 + "\n\n"))
            for p in it["preamble"]:
                out.append(("", clean(p["prompt"] + continuation(p["code"])) + "\n"))
                text = "".join(c[1] for c in p["chunks"] if c[0] in MODEL_STREAMS)
                out.append(("", clean(text) + ("" if text.endswith("\n") or not text else "\n") + "\n"))
        while len(out) > start and not out[-1][1].rstrip("\n"):
            out.pop()
        if len(out) > start:
            out[-1] = (out[-1][0], out[-1][1].rstrip("\n"))
            if start:
                out.insert(start, ("", "\n\n"))
    return out
