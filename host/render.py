"""Chat.items -> styled text for the history pane (terminal UI). Raw, full, append-only history in
IPython layout; ask/answer/tell in their own colours; text the model no longer sees is grey."""
from .transcript import MODEL_STREAMS, continuation

GREY = "fg:#808080"
STYLE = {"tell": "fg:ansicyan", "ask": "fg:ansiyellow", "answer": "fg:ansigreen", "notice": "fg:ansimagenta italic",
         "stderr": "fg:ansired"}


def _frag(style, text, grey):
    return (GREY if grey else style, text)


def render_items(items):
    out = []
    last_bar = max((i for i, it in enumerate(items) if it["type"] == "bar"), default=-1)
    for idx, it in enumerate(items):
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
                        out.append(_frag(STYLE.get(stream, ""), text, grey))
            if it["chunks"] and not it["chunks"][-1][1].endswith("\n"):
                out.append(("", "\n"))
            out.append(("", "\n"))
        elif t == "tell":
            out.append(_frag(STYLE["tell"], "human.tell: " + it["text"] + "\n\n", grey))
        elif t == "ask":
            if it.get("answer") is None and not it.get("cancelled"):
                continue        # pending: shown on the card / prompt, logged when it closes
            tail = "(cancelled)" if it.get("cancelled") else it["answer"]
            out.append(_frag(STYLE["ask"], it["prompt"] + "> ", grey))
            out.append(_frag(STYLE["answer"], tail + "\n", grey))
            out.append(("", "\n"))
        elif t == "notice":
            out.append(_frag(STYLE["notice"], it["text"] + "\n\n", grey))
        elif t == "bar":
            out.append(("", "─" * 40 + "\n\n"))
            for p in it["preamble"]:
                out.append(("", p["prompt"] + continuation(p["code"]) + "\n"))
                text = "".join(c[1] for c in p["chunks"] if c[0] in MODEL_STREAMS)
                out.append(("", text + ("" if text.endswith("\n") or not text else "\n") + "\n"))
    return out
