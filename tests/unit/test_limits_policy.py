"""レート・コスト制限 (limits)、ツール認可 (policy)、メトリクス (telemetry) の単体テスト。"""
import pytest

from agent.orchestrator import limits, policy, telemetry


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    limits.reset()
    for k in ("LIMIT_MODE", "LIMIT_REQ_PER_MIN", "LIMIT_CONCURRENT", "LIMIT_TOKENS_PER_DAY", "LIMIT_ADMIN_EXEMPT",
              "POLICY_MODE", "POLICY_FILE"):
        monkeypatch.delenv(k, raising=False)
    yield
    limits.reset()


def test_rate_limit_per_minute(monkeypatch):
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "3")
    monkeypatch.setenv("LIMIT_CONCURRENT", "0")
    for i in range(3):
        assert limits.acquire("u", ["viewer"], now=100.0 + i).allowed
        limits.release("u")
    v = limits.acquire("u", ["viewer"], now=103.0)
    assert not v.allowed and v.code == "rate" and v.retry_after >= 1
    assert limits.acquire("u", ["viewer"], now=161.0).allowed      # 1 分たてば、また通る


def test_concurrent_limit_and_release(monkeypatch):
    monkeypatch.setenv("LIMIT_CONCURRENT", "2")
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "0")
    assert limits.acquire("u", [], now=1.0).allowed and limits.acquire("u", [], now=2.0).allowed
    assert limits.acquire("u", [], now=3.0).code == "concurrent"
    limits.release("u")
    assert limits.acquire("u", [], now=4.0).allowed


def test_stale_active_expires(monkeypatch):
    monkeypatch.setenv("LIMIT_CONCURRENT", "1")
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "0")
    assert limits.acquire("u", [], now=0.0).allowed          # release されない (接続断)
    assert not limits.acquire("u", [], now=10.0).allowed
    assert limits.acquire("u", [], now=700.0).allowed        # 10 分たてば、数えない


def test_daily_token_budget(monkeypatch):
    monkeypatch.setenv("LIMIT_TOKENS_PER_DAY", "1000")
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "0")
    assert limits.acquire("u", []).allowed
    limits.release("u")
    limits.add_tokens("u", 1200)
    v = limits.acquire("u", [])
    assert not v.allowed and v.code == "tokens"
    assert limits.acquire("other", []).allowed                # 他のユーザーには、影響しない


def test_admin_exempt_and_off(monkeypatch):
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "1")
    assert limits.acquire("a", ["admin"], now=1.0).allowed and limits.acquire("a", ["admin"], now=2.0).allowed
    monkeypatch.setenv("LIMIT_ADMIN_EXEMPT", "false")
    assert limits.acquire("b", ["admin"], now=1.0).allowed and not limits.acquire("b", ["admin"], now=2.0).allowed
    monkeypatch.setenv("LIMIT_MODE", "off")
    assert limits.acquire("c", [], now=1.0).allowed and limits.acquire("c", [], now=2.0).allowed


def test_monitor_mode_lets_through_but_reports(monkeypatch):
    monkeypatch.setenv("LIMIT_MODE", "monitor")
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "1")
    assert limits.acquire("u", [], now=1.0).code == ""
    v = limits.acquire("u", [], now=2.0)
    assert v.allowed and v.code == "rate"
    assert limits.snapshot("u")["active"] == 2


def test_policy_admin_only_default():
    assert not policy.authorize("delete_kafka_topic", ["viewer"]).allowed
    assert policy.authorize("delete_kafka_topic", ["admin"]).allowed
    assert policy.authorize("get_pods", ["viewer"]).allowed
    assert policy.authorize("create_kafka_topic", []).allowed      # 既定は、ワークショップの操作を止めない


def test_policy_unknown_actor_fails_closed():
    token = policy.actor_var.set(None)
    try:
        assert not policy.authorize("apply_manifest").allowed
        assert policy.authorize("get_pods").allowed
    finally:
        policy.actor_var.reset(token)


def test_policy_uses_actor_roles():
    policy.set_actor("alice", ["admin"])
    assert policy.authorize("write_file").allowed
    policy.set_actor("bob", ["viewer"])
    d = policy.authorize("write_file")
    assert not d.allowed and d.rule == "allow_roles"      # write_file は code-writer (または admin) だけ


def test_code_writer_role_scope():
    """ウィザード用の code-writer は、コードの書き込みと配達だけ。admin の操作はできない。"""
    cw = ["code-writer"]
    for t in ("write_file", "git_commit", "git_clone_repo", "git_push_branch", "github_create_pull_request",
              "github_merge_initial_pull_request"):
        assert policy.authorize(t, cw).allowed, t
        assert policy.authorize(t, ["admin"]).allowed, t
        assert not policy.authorize(t, ["viewer"]).allowed, t
    for t in ("delete_kafka_topic", "apply_manifest", "restart_deployment", "scale_deployment"):
        assert not policy.authorize(t, cw).allowed, t
        assert policy.authorize(t, ["admin"]).allowed, t


def test_policy_file_overrides(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text('{"admin_only": [], "deny": ["scale_*"], "allow_roles": {"restart_deployment": ["operator"]}}')
    monkeypatch.setenv("POLICY_FILE", str(f))
    assert policy.authorize("scale_deployment", ["admin"]).rule == "deny"
    assert policy.authorize("restart_deployment", ["operator"]).allowed
    assert not policy.authorize("restart_deployment", ["viewer"]).allowed
    assert policy.authorize("restart_deployment", ["admin"]).allowed
    assert policy.authorize("write_file", ["viewer"]).allowed       # ファイルで空にした admin_only は、効かない


def test_policy_bad_file_falls_back(tmp_path, monkeypatch):
    f = tmp_path / "p.json"
    f.write_text("{not json")
    monkeypatch.setenv("POLICY_FILE", str(f))
    assert not policy.authorize("apply_manifest", ["viewer"]).allowed


def test_telemetry_never_raises():
    telemetry.count("x", "ok")                                       # init 前でも落ちない
    telemetry.init()
    telemetry.count("tool_call", "ok")
    txt = telemetry.prometheus_text()
    assert txt is None or "agent_audit_events" in txt


# ---- 設定画面からのポリシー変更 ----
@pytest.fixture
def _no_override():
    policy.set_override(None)
    yield
    policy.set_override(None)


def test_from_tools_builds_policy_and_rule_of_roundtrips(_no_override):
    p = policy.from_tools({
        "get_pods": {"rule": "all"}, "delete_kafka_topic": {"rule": "admin"},
        "scale_deployment": {"rule": "deny"}, "restart_deployment": {"rule": "roles", "roles": ["operator"]},
    }, "monitor")
    assert p["admin_only"] == ["delete_kafka_topic"] and p["deny"] == ["scale_deployment"]
    assert p["allow_roles"] == {"restart_deployment": ["operator"]} and p["mode"] == "monitor"
    policy.set_override(p)
    assert policy.mode() == "monitor"
    assert policy.rule_of("get_pods") == ("all", [])
    assert policy.rule_of("delete_kafka_topic") == ("admin", [])
    assert policy.rule_of("scale_deployment") == ("deny", [])
    assert policy.rule_of("restart_deployment") == ("roles", ["operator"])
    assert policy.authorize("restart_deployment", ["operator"]).allowed
    assert not policy.authorize("restart_deployment", ["viewer"]).allowed


def test_override_beats_env_and_file_and_reset(_no_override, monkeypatch):
    monkeypatch.setenv("POLICY_MODE", "off")
    assert policy.mode() == "off"
    policy.set_override(policy.from_tools({"write_file": {"rule": "all"}}, "enforce"))
    assert policy.mode() == "enforce" and policy.authorize("write_file", ["viewer"]).allowed   # 既定の admin_only を外せる
    policy.set_override(None)
    assert not policy.authorize("write_file", ["viewer"]).allowed


@pytest.mark.parametrize("bad", [
    {"admin_only": "delete_kafka_topic"}, {"admin_only": ["a b"]}, {"deny": [1]},
    {"allow_roles": {"x": []}}, {"allow_roles": {"x": ["bad role!"]}}, {"allow_roles": []},
    {"mode": "yolo"}, {"admin_only": ["x" * 65]}, "text",
])
def test_validate_rejects_bad_input(bad):
    with pytest.raises(ValueError):
        policy.validate(bad)


def test_from_tools_rejects_unknown_rule():
    with pytest.raises(ValueError):
        policy.from_tools({"x": {"rule": "sudo"}})


# ---- 設定画面からの制限値の変更 ----
@pytest.fixture
def _no_lim_override():
    limits.set_override(None)
    yield
    limits.set_override(None)


def test_limits_override_beats_env(_no_lim_override, monkeypatch):
    monkeypatch.setenv("LIMIT_REQ_PER_MIN", "1")
    limits.set_override(limits.validate({"req_per_min": 2, "concurrent": 0, "mode": "enforce", "admin_exempt": False}))
    assert limits.current()["req_per_min"] == 2 and limits.current()["admin_exempt"] is False
    assert limits.acquire("u", [], now=1.0).allowed and limits.acquire("u", [], now=2.0).allowed
    assert limits.acquire("u", [], now=3.0).code == "rate"
    assert not limits.acquire("a", ["admin"], now=1.0).code      # 1 回目は通る
    limits.set_override(None)
    assert limits.current()["req_per_min"] == 1 and limits.current()["saved"] is False


def test_limits_zero_means_unlimited(_no_lim_override):
    limits.set_override(limits.validate({"req_per_min": 0, "concurrent": 0, "tokens_per_day": 0}))
    for i in range(50):
        assert limits.acquire("u", [], now=float(i)).allowed


@pytest.mark.parametrize("bad", [
    {"req_per_min": -1}, {"req_per_min": 10001}, {"concurrent": 101}, {"tokens_per_day": "100"},
    {"req_per_min": True}, {"admin_exempt": "yes"}, {"mode": "yolo"}, [],
])
def test_limits_validate_rejects(bad):
    with pytest.raises(ValueError):
        limits.validate(bad)
