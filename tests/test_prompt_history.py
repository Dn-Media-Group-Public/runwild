from host.prompt_history import PromptHistory


def test_append_dedupe_cap_persist_and_kinds(tmp_path):
    h = PromptHistory("ask", tmp_path, cap=3)
    for t in ["a", "a", " ", "b", "c", "d", "multi\nline"]:
        h.append(t)
    assert h.list() == ["c", "d", "multi\nline"]
    assert PromptHistory("ask", tmp_path, cap=3).list() == ["c", "d", "multi\nline"]    # "restart"
    assert PromptHistory("python", tmp_path).list() == []
    (tmp_path / "python.jsonl").write_text('{"text": "x"}\nnot json\n' * 7)              # > 2*cap lines: rewritten
    p = PromptHistory("python", tmp_path, cap=3)
    assert p.list() == ["x"] * 3 and len((tmp_path / "python.jsonl").read_text().splitlines()) == 3
