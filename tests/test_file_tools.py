import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "runner"))
import pytest
import runwild as w


def read(p, **kw):
    w.Read(str(p), **kw)


def test_edit_guard_and_uniqueness(tmp_path, capsys):
    f = tmp_path / "a.txt"
    f.write_text("a\nb\na\n")
    with pytest.raises(ValueError, match="has not been read yet"):
        w.Edit(str(f), "b", "c")
    read(f)
    assert "     1\ta" in capsys.readouterr().out
    with pytest.raises(ValueError, match="Found 2 matches"):
        w.Edit(str(f), "a", "x")
    w.Edit(str(f), "a", "x", replace_all=True)
    assert f.read_text() == "x\nb\nx\n"
    w.Edit(str(f), "b", "y")          # state updated by previous edit
    with pytest.raises(ValueError, match="not found"):
        w.Edit(str(f), "zzz", "y")
    with pytest.raises(ValueError, match="exactly the same"):
        w.Edit(str(f), "y", "y")
    f.write_text("changed!\n")
    with pytest.raises(ValueError, match="modified since read"):
        w.Edit(str(f), "changed", "z")


def test_quotes_crlf_write_relative(tmp_path, monkeypatch):
    f = tmp_path / "b.txt"
    f.write_bytes("say “hi”\r\nx\r\n".encode())
    monkeypatch.chdir(tmp_path)
    w.Read("b.txt", offset=2, limit=1)   # partial read satisfies guard
    w.Edit(str(f), 'say "hi"', "ok")
    assert f.read_bytes() == b"ok\r\nx\r\n"
    w.Write(str(tmp_path / "d" / "n.txt"), "new")   # new file: no read needed
    w._read_state.clear()
    with pytest.raises(ValueError, match="not been read"):
        w.Write(str(tmp_path / "d" / "n.txt"), "again")


def test_read_windows_binary_missing(tmp_path, capsys):
    f = tmp_path / "l.txt"
    f.write_text("".join(f"{i}\n" for i in range(1, 11)))
    read(f, offset=3, limit=2)
    out = capsys.readouterr().out
    assert "[showing lines 3-4 of 10" in out and "     3\t3" in out
    (tmp_path / "bin").write_bytes(b"\0\1")
    with pytest.raises(ValueError, match="binary"):
        read(tmp_path / "bin")
    with pytest.raises(FileNotFoundError, match="does not exist"):
        read(tmp_path / "nope")


def test_glob_newest_first(tmp_path):
    a, b = tmp_path / "a.py", tmp_path / "b.py"
    a.write_text("")
    b.write_text("")
    os.utime(a, (1, 1))
    assert w.Glob("*.py", str(tmp_path)) == [str(b), str(a)]
