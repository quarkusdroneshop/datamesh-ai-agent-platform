"""定期チェック: OpenMetadata のテーブル / API エンドポイントの追加・削除の検知。"""
import pytest

from agent.orchestrator import scheduled_tasks as st


class _Store:
    def __init__(self):
        self.d = {}

    def get(self, k, default=None):
        return self.d.get(k, default)

    def set(self, k, v):
        self.d[k] = v


class _Client:
    def __init__(self, fqns):
        self.fqns = fqns

    def search_assets(self, query, asset_type="all", limit=10):
        if isinstance(self.fqns, Exception):
            raise self.fqns
        return [{"fullyQualifiedName": f} for f in self.fqns]


@pytest.fixture
def env(monkeypatch):
    store = _Store()
    holder = {"client": _Client([])}
    monkeypatch.setattr(st, "get_settings_store", lambda: store)
    monkeypatch.setattr(st, "get_openmetadata_client", lambda: holder["client"])
    return store, holder


def _bridge():
    return st.ScheduledTaskBridge([], 600)


def _msgs(b):
    return [(r["task_name"], r["status"], r["message"]) for r in b.recent()]


def test_first_run_records_baseline_then_detects_added_and_removed(env):
    store, holder = env
    holder["client"] = _Client(["db.s.orders", "db.s.items"])
    b = _bridge()
    b._check_asset_changes("table", "テーブル")
    assert _msgs(b)[-1][1:] == ("ok", "テーブル 2 件を確認しました (今後、増減を知らせます)")

    holder["client"] = _Client(["db.s.orders", "db.s.customers"])
    b._check_asset_changes("table", "テーブル")
    got = _msgs(b)[1:]
    assert ("openmetadata_table_registry_check", "changed", "テーブルの追加を検知: db.s.customers") in got
    assert ("openmetadata_table_registry_check", "changed", "テーブルの削除を検知: db.s.items") in got


def test_baseline_survives_restart_so_no_first_run_message(env):
    store, holder = env
    holder["client"] = _Client(["svc.api.getOrders"])
    _bridge()._check_asset_changes("api_endpoint", "API エンドポイント")
    # 再起動 (新しい Bridge): 保存した一覧を読むので、「確認しました」ではなく差分だけを出す
    holder["client"] = _Client(["svc.api.getOrders", "svc.api.postOrders"])
    b2 = _bridge()
    b2._check_asset_changes("api_endpoint", "API エンドポイント")
    assert _msgs(b2) == [
        ("openmetadata_api_endpoint_registry_check", "changed", "API エンドポイントの追加を検知: svc.api.postOrders")
    ]


def test_no_change_emits_nothing(env):
    store, holder = env
    holder["client"] = _Client(["a.b.c"])
    b = _bridge()
    b._check_asset_changes("table", "テーブル")
    n = len(b.recent())
    b._check_asset_changes("table", "テーブル")
    assert len(b.recent()) == n


def test_many_changes_are_summarized_in_one_record(env):
    store, holder = env
    holder["client"] = _Client([])
    b = _bridge()
    b._check_asset_changes("table", "テーブル")
    holder["client"] = _Client([f"db.s.t{i}" for i in range(30)])
    b._check_asset_changes("table", "テーブル")
    last = _msgs(b)[-1]
    assert last[1] == "changed" and "追加 30 件" in last[2]
    assert len(b.recent()) == 2


def test_fetch_failure_is_reported_as_error_and_keeps_baseline(env):
    store, holder = env
    holder["client"] = _Client(["a.b.c"])
    b = _bridge()
    b._check_asset_changes("table", "テーブル")
    holder["client"] = _Client(RuntimeError("down"))
    b._check_asset_changes("table", "テーブル")
    assert _msgs(b)[-1][1] == "error"
    holder["client"] = _Client(["a.b.c"])
    n = len(b.recent())
    b._check_asset_changes("table", "テーブル")
    assert len(b.recent()) == n          # 取得失敗のあと、同じ一覧なら、何も出さない
