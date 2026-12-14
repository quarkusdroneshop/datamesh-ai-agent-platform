"""PR の前の、ビルド確認の強制。"""
from pathlib import Path

from tools.coding import build_gate as G
from tools.git import delivery_tools as D


def _repo(tmp_path: Path) -> Path:
    r = tmp_path / "app"
    (r / "src").mkdir(parents=True)
    (r / "pom.xml").write_text("<project/>")
    (r / "src" / "A.java").write_text("class A {}")
    return r


def test_no_pom_or_dir_is_not_checked(tmp_path):
    assert G.check(tmp_path / "none") is None
    (tmp_path / "x").mkdir()
    assert G.check(tmp_path / "x") is None


def test_unverified_code_is_refused_then_allowed_after_passed(tmp_path):
    r = _repo(tmp_path)
    assert "run_maven" in G.check(r)
    G.mark_passed(r)
    assert G.check(r) is None


def test_changing_code_invalidates_the_record(tmp_path):
    r = _repo(tmp_path)
    G.mark_passed(r)
    (r / "src" / "A.java").write_text("class A { int x; }")
    assert G.check(r) is not None
    (r / "target").mkdir()
    (r / "target" / "junk").write_text("x")  # target は指紋に入れない
    G.mark_passed(r)
    (r / "target" / "junk").write_text("y")
    assert G.check(r) is None


def test_can_be_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("CODING_REQUIRE_BUILD", "0")
    assert G.check(_repo(tmp_path)) is None


def test_create_pr_refused_without_build(tmp_path, monkeypatch):
    r = _repo(tmp_path)
    monkeypatch.setenv("GIT_ALLOWED_OWNERS", "quarkusdroneshop")
    monkeypatch.setattr(D, "_workspace_root", lambda: tmp_path)
    r2 = D.github_create_pull_request.invoke({"owner": "quarkusdroneshop", "repo": "app", "head": "feature/x", "title": "t"})
    assert r2["success"] is False and "run_maven" in r2["error"]
