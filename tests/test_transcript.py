import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from host.transcript import Transcript, truncate, allocate, continuation


def fill(t, n_cells, out_len=1000):
    for i in range(n_cells):
        e = t.new_entry(epoch=1, kind="python", author="model", code="print(%d)" % i, prompt=t.next_prompt, n=i + 1)
        e.add("stdout", ("x" * 49 + "\n") * (out_len // 50))
        t.next_prompt = "In [%d]: " % (i + 2)


def test_render_reads_like_ipython():
    t = Transcript()
    p = t.new_entry(epoch=1, kind="python", author="host", code="a = 1\nb = 2", prompt="In [1]: ", n=1, pinned=True)
    p.add("result", "Out[1]: 2\n")
    t.next_prompt = "In [2]: "
    e = t.new_entry(epoch=1, kind="python", author="model", code="print('hi')", prompt="In [2]: ", n=2)
    e.add("stdout", "hi\n")
    t.next_prompt = "In [3]: "
    m = t.render()
    assert [x["role"] for x in m] == ["user", "assistant", "user"]
    assert m[0]["content"] == "In [1]: a = 1\n   ...: b = 2\nOut[1]: 2\n\nIn [2]: "
    assert m[1]["content"] == "print('hi')"
    assert m[2]["content"] == "\nhi\n\nIn [3]: "
    # joined, it is an IPython session
    assert "".join(x["content"] for x in m) == "In [1]: a = 1\n   ...: b = 2\nOut[1]: 2\n\nIn [2]: print('hi')\nhi\n\nIn [3]: "


def test_truncate_middle_30_70_and_priorities():
    lines = [("stdout", "o%03d\n" % i) for i in range(100)] + [("stderr", "ERR\n")] + [("result", "Out[1]: 5\n")]
    flags, text = truncate(lines, 300)
    assert "Out[1]: 5" in text and "ERR" in text          # result and stderr win
    assert text.startswith("o000") and "o099" in text    # head and tail survive
    assert "lines," in text and "chars truncated" in text
    assert text.index("o000") < text.index("truncated") < text.index("o099")
    kept_head = sum(1 for i in range(100) if flags[i] and i < 50)
    kept_tail = sum(1 for i in range(100) if flags[i] and i >= 50)
    assert kept_tail > kept_head                           # 30% head / 70% tail
    _, same = truncate(lines, 10**6)
    assert "truncated" not in same


def test_allocate_budget_and_age():
    caps, fits = allocate([10000] * 10, list(range(9, -1, -1)), 20000, h=5, floor=200)
    assert fits and caps[-1] > caps[0] >= 200             # newer gets more
    assert sum(min(10000, c) for c in caps) <= 20000
    caps, fits = allocate([10000] * 10, [0] * 10, 100, floor=200)
    assert not fits and caps == [200] * 10


def test_compact_is_monotone_and_prefix_stable():
    t = Transcript()
    fill(t, 40, 2000)
    before = t.render()
    fits, changed = t.compact(30000)
    assert fits and changed and t.rendered_chars() <= 30000 + 2000
    mid = t.render()
    caps_mid = [e.cap for e in t.entries]
    # appending after an event leaves the earlier messages byte-identical
    fill(t, 1, 100)
    after = t.render()
    assert after[:len(mid) - 1] == mid[:-1]
    # a later event never raises a cap
    t.compact(20000)
    assert all((b is None) or (a is not None and a <= b) for a, b in zip([e.cap for e in t.entries], caps_mid + [None]))
    assert len(before) <= len(mid)


def test_clear_window_keeps_preamble():
    t = Transcript()
    p = t.new_entry(epoch=1, kind="python", author="host", code="import x", prompt="In [1]: ", n=1, pinned=True)
    t.next_prompt = "In [2]: "
    for i in range(3):
        e = t.new_entry(epoch=1, kind="python", author="model", code="x", prompt=t.next_prompt, n=i + 2)
        t.next_prompt = "In [%d]: " % (i + 3)
    c = t.new_entry(epoch=1, kind="python", author="model", code="clear()", prompt=t.next_prompt, n=5)
    t.clear(c); t.next_prompt = "In [6]: "
    m = t.render()
    assert m[0]["content"].startswith("In [1]: import x") and m[0]["content"].endswith("In [5]: ")
    assert len(m) == 3


def test_continuation_and_banner():
    assert continuation("a\nb\nc") == "a\n   ...: b\n   ...: c"


def test_allocate_ceiling():
    caps, fits = allocate([10000] * 10, list(range(9, -1, -1)), 30000, h=5, floor=200, ceiling=1500)
    assert fits and max(caps) <= 1500 and caps[-1] >= caps[0] >= 200
    caps, fits = allocate([10000] * 3, [2, 1, 0], 10**9, ceiling=1500)
    assert fits and caps == [1500] * 3


def test_hard_cap_at_creation():
    t = Transcript(ceiling=3000)
    e = t.new_entry(epoch=1, kind="python", author="model", code="x", prompt="In [1]: ", n=1)
    e.add("stdout", ("y" * 99 + "\n") * 10000)       # 1M chars
    assert e.cap == 3000
    assert len(t.output_text(e)) <= 3100 and "truncated" in t.output_text(e)
    ui = "".join(l for _, l in t.display_lines(e))
    assert ui == t.output_text(e)
