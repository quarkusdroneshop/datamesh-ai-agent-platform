"""米国で GPU が取れないときの、APAC の単体 EC2 への切り替え (設計書 7 章)。AWS にも Kubernetes にも接続しない。"""
import base64
import importlib
import time

import pytest

R = importlib.import_module("agent.common.gpu_remote")
L = importlib.import_module("agent.common.llm")
G = importlib.import_module("agent.orchestrator.coding_gpu")
W = importlib.import_module("agent.watcher.watcher")
T = importlib.import_module("tools.gpu.gpu_tools")


class Err(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"Error": {"Code": code}}


class FakeEC2:
    """boto3 の EC2 クライアントの代役。fail に、(リージョン, タイプ) ごとのエラーコードを入れる。"""
    def __init__(self, region, world):
        self.region, self.w = region, world

    def describe_vpcs(self, **k):
        return {"Vpcs": [] if self.region in self.w.get("no_vpc", ()) else [{"VpcId": "vpc-1"}]}

    def describe_instance_type_offerings(self, **k):
        t = k["Filters"][0]["Values"][0]
        return {"InstanceTypeOfferings": [{"Location": f"{self.region}a"}, {"Location": f"{self.region}c"}] if t in self.w.get("offered", ("g6e.12xlarge", "g6e.24xlarge", "p4d.24xlarge")) else []}

    def describe_subnets(self, **k):
        return {"Subnets": [{"SubnetId": "subnet-1"}]}

    def create_security_group(self, **k):
        self.w["sg_created"].append(self.region)
        return {"GroupId": "sg-1"}

    def authorize_security_group_ingress(self, **k):
        self.w["ingress"].append(k)

    def delete_security_group(self, **k):
        self.w["sg_deleted"].append((self.region, k["GroupId"]))

    def run_instances(self, **k):
        self.w["runs"].append((self.region, k["InstanceType"], k))
        code = self.w["fail"].get((self.region, k["InstanceType"])) or self.w["fail"].get("*")
        if code:
            raise Err(code)
        return {"Instances": [{"InstanceId": "i-0abc"}]}

    def describe_instances(self, **k):
        return {"Reservations": [{"Instances": [{"PublicIpAddress": self.w.get("ip", "203.0.113.9")}]}]}

    def terminate_instances(self, **k):
        if self.w.get("terminate_fail"):
            raise Err("UnauthorizedOperation")
        self.w["terminated"].append((self.region, k["InstanceIds"]))

    def get_waiter(self, name):
        class Wt:
            def wait(self, **kk):
                pass
        return Wt()


class FakeSSM:
    def get_parameter(self, **k):
        return {"Parameter": {"Value": "ami-1"}}


def world(**kw):
    w = {"runs": [], "fail": {}, "sg_created": [], "sg_deleted": [], "ingress": [], "terminated": []}
    w.update(kw)
    return w


def client_for(w):
    return lambda service, region: FakeSSM() if service == "ssm" else FakeEC2(region, w)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("ENSURE_APAC", raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAFAKE")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "FAKE-SECRET-VALUE")
    monkeypatch.setenv("GPU_REMOTE_REGIONS", "ap-northeast-1 ap-northeast-2 ap-south-1")
    R._cache.update(at=0.0, val=None)


# ─── 確保 ───────────────────────────────────────────────

def test_enabled_needs_aws_credentials_unless_forced(monkeypatch):
    assert R.enabled()
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    assert not R.enabled()
    monkeypatch.setenv("ENSURE_APAC", "1")
    assert R.enabled()
    monkeypatch.setenv("ENSURE_APAC", "0")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "x")
    assert not R.enabled()


def test_acquire_skips_capacity_errors_and_stops_at_first_success():
    w = world(fail={("ap-northeast-1", "g6e.12xlarge"): "InsufficientInstanceCapacity",
                    ("ap-northeast-1", "g6e.24xlarge"): "InsufficientInstanceCapacity",
                    ("ap-northeast-1", "p4d.24xlarge"): "InsufficientInstanceCapacity"})
    logs = []
    info = R.acquire(4, logs.append, client=client_for(w), sleep=lambda s: None, now=lambda: 1000.0)
    assert info and info["region"] == "ap-northeast-2" and info["instance_type"] == "g6e.12xlarge"
    assert info["base_url"] == "https://203.0.113.9.sslip.io/v1" and info["model"] == "qwen4-35b-a3b"
    assert info["instance_id"] == "i-0abc" and info["owner"] == "coding-ensure" and len(info["api_key"]) >= 32
    assert info["expires_at"] == time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(1000.0 + 4 * 3600))
    assert ("ap-northeast-1", "g6e.12xlarge") in [(r, t) for r, t, _ in w["runs"]]
    assert ("ap-northeast-1", "p4d.24xlarge") in [(r, t) for r, t, _ in w["runs"]]      # 東京は、全タイプを試してから、次のリージョン
    assert ("ap-northeast-1", "sg-1") in w["sg_deleted"]                              # 取れなかったリージョンの SG は消す
    assert w["runs"][-1][0] == "ap-northeast-2"                                       # 成功したら止まる (ムンバイは試さない)


def test_acquire_launch_settings_are_safe():
    w = world()
    R.acquire(4, lambda m: None, client=client_for(w), sleep=lambda s: None)
    k = w["runs"][0][2]
    assert k["InstanceInitiatedShutdownBehavior"] == "terminate" and k["MetadataOptions"] == {"HttpTokens": "required"}
    assert {"Key": "Project", "Value": "droneshop-gpu-llm"} in k["TagSpecifications"][0]["Tags"]
    assert "shutdown -h +240" in k["UserData"] and "--tool-call-parser=qwen4" in k["UserData"] and "--tensor-parallel-size=4" in k["UserData"]
    assert "--api-key=" in k["UserData"] and "Qwen/Qwen4-35B-A3B-FP8" in k["UserData"]
    assert k["NetworkInterfaces"][0]["AssociatePublicIpAddress"] is True


def test_acquire_p4d_uses_eight_way_tensor_parallel():
    w = world(offered=("p4d.24xlarge",))
    R.acquire(2, lambda m: None, client=client_for(w), sleep=lambda s: None)
    assert "--tensor-parallel-size=8" in w["runs"][0][2]["UserData"] and w["runs"][0][1] == "p4d.24xlarge"


def test_acquire_returns_none_when_everything_is_full_and_cleans_up():
    w = world(fail={"*": "InsufficientInstanceCapacity"})
    info = R.acquire(4, lambda m: None, client=client_for(w), sleep=lambda s: None)
    assert info is None
    assert len(w["sg_deleted"]) == 3                       # 3 リージョンとも、作った SG を消した
    assert not w["terminated"]


def test_acquire_skips_a_region_without_default_vpc():
    w = world(no_vpc=("ap-northeast-1", "ap-northeast-2"))
    info = R.acquire(4, lambda m: None, client=client_for(w), sleep=lambda s: None)
    assert info["region"] == "ap-south-1"


# ─── 終了・期限切れ ───────────────────────────────────

def test_terminate_and_reap_with_credentials(monkeypatch):
    w = world()
    secret = {"data": {k: base64.b64encode(v.encode()).decode() for k, v in
                       {"base_url": "https://x/v1", "model": "m", "region": "ap-south-1", "instance_id": "i-1", "security_group": "sg-9",
                        "expires_at": "2000-01-01T00:00:00Z"}.items()}}
    calls = []
    monkeypatch.setattr(R, "_k8s", lambda m, p, b=None: (calls.append((m, p)) or (True, secret if m == "GET" else {})))
    logs = []
    assert R.reap_expired(logs.append, client=client_for(w)) is True
    assert w["terminated"] == [("ap-south-1", ["i-1"])]
    assert ("DELETE", "/api/v1/namespaces/ai-agent-platform/secrets/gpu-llm-remote") in calls


def test_reap_without_credentials_only_deletes_the_record(monkeypatch):
    monkeypatch.delenv("AWS_ACCESS_KEY_ID")
    monkeypatch.delenv("AWS_SECRET_ACCESS_KEY")
    secret = {"data": {k: base64.b64encode(v.encode()).decode() for k, v in
                       {"base_url": "https://x/v1", "model": "m", "region": "r", "instance_id": "i-1", "expires_at": "2000-01-01T00:00:00Z"}.items()}}
    calls = []
    monkeypatch.setattr(R, "_k8s", lambda m, p, b=None: (calls.append(m) or (True, secret if m == "GET" else {})))
    monkeypatch.setattr(R, "terminate", lambda *a, **k: pytest.fail("認証情報が無いときは、終了しない"))
    assert R.reap_expired(lambda m: None) is True and "DELETE" in calls


def test_reap_leaves_unexpired_record_alone(monkeypatch):
    future = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 3600))
    secret = {"data": {k: base64.b64encode(v.encode()).decode() for k, v in {"base_url": "https://x/v1", "model": "m", "expires_at": future}.items()}}
    calls = []
    monkeypatch.setattr(R, "_k8s", lambda m, p, b=None: (calls.append(m) or (True, secret)))
    assert R.reap_expired(lambda m: None) is False and calls == ["GET"]


def test_force_down_keeps_the_record_when_termination_fails(monkeypatch):
    w = world(terminate_fail=True)
    info = {"base_url": "https://x/v1", "model": "m", "region": "ap-south-1", "instance_id": "i-1"}
    deleted = []
    monkeypatch.setattr(R, "delete_remote", lambda: deleted.append(1))
    assert R.force_down(lambda m: None, client=client_for(w), info=info) is False and not deleted


def test_read_remote_ignores_expired_and_never_returns_it_by_default(monkeypatch):
    secret = {"data": {k: base64.b64encode(v.encode()).decode() for k, v in {"base_url": "https://x/v1", "model": "m", "expires_at": "2000-01-01T00:00:00Z"}.items()}}
    monkeypatch.setattr(R, "_k8s", lambda m, p, b=None: (True, secret))
    assert R.read_remote() is None
    assert R.read_remote(include_expired=True)["model"] == "m"


def test_summary_never_contains_the_api_key():
    s = R.summary({"base_url": "u", "model": "m", "api_key": "SECRET", "region": "r"})
    assert "SECRET" not in str(s) and "api_key" not in s


# ─── Coding Agent の接続先の切り替え ───────────────────────

def _remote_info():
    return {"base_url": "https://203.0.113.9.sslip.io/v1", "model": "qwen4-35b-a3b", "api_key": "k-remote", "region": "ap-south-1",
            "instance_id": "i-1", "instance_type": "g6e.12xlarge", "expires_at": "2099-01-01T00:00:00Z"}


def test_endpoint_prefers_us_then_apac_then_qwen3(monkeypatch):
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://us/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    monkeypatch.setenv("LLM_CODING_API_KEY", "k-us")
    monkeypatch.setenv("LLM_CHAT_ALT_BASE_URL", "http://alt/v1")
    monkeypatch.setenv("LLM_CHAT_ALT_MODEL", "qwen3")
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    alive = {"http://us/v1": True, "https://203.0.113.9.sslip.io/v1": True, "http://alt/v1": True}
    monkeypatch.setattr(L, "_alive", lambda base, key: alive.get(base, False))
    assert L._endpoint("coding") == ("http://us/v1", "qwen4-35b-a3b", "k-us")
    alive["http://us/v1"] = False
    assert L._endpoint("coding") == ("https://203.0.113.9.sslip.io/v1", "qwen4-35b-a3b", "k-remote")
    assert L.coding_using_fallback() is False
    alive["https://203.0.113.9.sslip.io/v1"] = False
    assert L._endpoint("coding")[1] == "qwen3" and L.coding_using_fallback() is True


def test_endpoint_ignores_remote_when_disabled(monkeypatch):
    monkeypatch.setenv("LLM_CODING_BASE_URL", "http://us/v1")
    monkeypatch.setenv("LLM_CODING_MODEL", "qwen4-35b-a3b")
    monkeypatch.setenv("LLM_CODING_REMOTE", "0")
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: pytest.fail("読まない"))
    monkeypatch.setattr(L, "_alive", lambda base, key: False)
    monkeypatch.delenv("LLM_CHAT_ALT_BASE_URL", raising=False)
    assert L._endpoint("coding")[0] == "http://us/v1"


def test_status_reports_apac_ready_and_starting(monkeypatch):
    monkeypatch.setenv("GPU_TARGETS", "ms-a:dep-a")
    monkeypatch.setattr(G, "_ready_deployment", lambda: None)
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    monkeypatch.setattr(L, "coding_remote", lambda: ("u", "m", "k"))
    st = G.status()
    assert st["state"] == "ready" and st["location"] == "apac" and "api_key" not in str(st) and "k-remote" not in str(st)
    monkeypatch.setattr(L, "coding_remote", lambda: None)
    assert G.status()["state"] == "starting"


# ─── watcher の ensure ─────────────────────────────────

def test_ensure_goes_to_apac_after_us_fails(monkeypatch):
    monkeypatch.setenv("ENSURE_MAX_ATTEMPTS", "3")
    monkeypatch.setattr(W, "node_up", lambda: None)
    apac = []
    monkeypatch.setattr(W, "_apac_up", lambda hours: apac.append(hours) or True)
    monkeypatch.setattr(W.time, "sleep", lambda s: pytest.fail("APAC で取れたら、待たない"))
    assert W.ensure_main() == 0 and len(apac) == 1


def test_ensure_does_not_try_apac_when_us_succeeds(monkeypatch):
    monkeypatch.setattr(W, "node_up", lambda: "ms-a")
    monkeypatch.setattr(W, "gpu_up", lambda: True)
    monkeypatch.setattr(W, "_expiry_target", lambda o: "")
    monkeypatch.setattr(W, "_apac_up", lambda hours: pytest.fail("米国で取れたら、APAC は試さない"))
    assert W.ensure_main() == 0


def test_apac_up_writes_the_record_before_waiting_and_terminates_on_timeout(monkeypatch):
    info = _remote_info() | {"security_group": "sg-1"}
    order = []
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: None)
    monkeypatch.setattr(R, "acquire", lambda hours, log=print, **k: info)
    monkeypatch.setattr(R, "write_remote", lambda i: order.append("write") or True)
    monkeypatch.setattr(R, "terminate", lambda i, **k: order.append("terminate") or (True, "ok"))
    monkeypatch.setattr(R, "delete_remote", lambda: order.append("delete"))
    monkeypatch.setattr(W, "_remote_alive", lambda i: False)
    monkeypatch.setattr(W.time, "sleep", lambda s: None)
    monkeypatch.setenv("GPU_REMOTE_READY_TIMEOUT", "0")
    assert W._apac_up(4) is False and order == ["write", "terminate", "delete"]


def test_apac_up_succeeds_when_the_endpoint_answers(monkeypatch):
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: None)
    monkeypatch.setattr(R, "acquire", lambda hours, log=print, **k: _remote_info())
    monkeypatch.setattr(R, "write_remote", lambda i: True)
    monkeypatch.setattr(W, "_remote_alive", lambda i: True)
    assert W._apac_up(4) is True


def test_apac_up_terminates_when_the_record_cannot_be_written(monkeypatch):
    done = []
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: None)
    monkeypatch.setattr(R, "acquire", lambda hours, log=print, **k: _remote_info())
    monkeypatch.setattr(R, "write_remote", lambda i: False)
    monkeypatch.setattr(R, "terminate", lambda i, **k: done.append(1) or (True, "ok"))
    assert W._apac_up(4) is False and done == [1]


def test_apac_up_is_skipped_without_credentials_or_with_an_existing_record(monkeypatch):
    monkeypatch.setattr(R, "acquire", lambda *a, **k: pytest.fail("確保しない"))
    monkeypatch.setenv("ENSURE_APAC", "0")
    assert W._apac_up(4) is False
    monkeypatch.setenv("ENSURE_APAC", "auto")
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    assert W._apac_up(4) is False


# ─── Job と gpu_down ──────────────────────────────────

CRON = {"spec": {"jobTemplate": {"spec": {"template": {"spec": {"containers": [{"name": "w", "env": [{"name": "A", "value": "1"}]}]}}}}}}


class Fake:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, method, path, body=None, *a, **k):
        self.calls.append((method, path, body))
        for (m, prefix), resp in self.routes.items():
            if m == method and path.startswith(prefix):
                return resp
        return False, "404"


def test_only_ensure_and_remote_down_jobs_get_the_aws_secret(monkeypatch):
    fake = Fake({("GET", "/apis/batch/v1/namespaces/"): (True, CRON), ("POST", ""): (True, {})})
    monkeypatch.setattr(G, "_k8s", fake)
    monkeypatch.setattr(G, "status", lambda: {"state": "stopped"})
    G.request_up(2)
    G.request_remote_down()
    posts = [b for m, p, b in fake.calls if m == "POST"]
    assert len(posts) == 2
    for job in posts:
        env = job["spec"]["template"]["spec"]["containers"][0]["env"]
        refs = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in env if "valueFrom" in e}
        assert refs["AWS_ACCESS_KEY_ID"]["name"] == "aws-gpu-agent" and refs["AWS_ACCESS_KEY_ID"]["optional"] is True
        assert refs["AWS_SECRET_ACCESS_KEY"]["key"] == "AWS_SECRET_ACCESS_KEY"
    modes = [next(e["value"] for e in j["spec"]["template"]["spec"]["containers"][0]["env"] if e["name"] == "WATCHER_MODE") for j in posts]
    assert modes == ["ensure", "remote-down"]
    assert "AWS_ACCESS_KEY_ID" not in str(CRON)          # 元の CronJob (定期実行) には、AWS の認証情報を足さない


def test_gpu_down_requests_remote_termination(monkeypatch):
    monkeypatch.setattr(T, "_machinesets", lambda: [])
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    monkeypatch.setattr(G, "request_remote_down", lambda: {"state": "stopping", "message": "APAC の EC2 の終了を要求しました"})
    res = T.gpu_down.invoke({})
    assert res["success"] is True and "APAC" in res["remote"]


def test_gpu_down_reports_failure_to_request_termination(monkeypatch):
    monkeypatch.setattr(T, "_machinesets", lambda: [])
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    monkeypatch.setattr(G, "request_remote_down", lambda: {"state": "failed", "message": "x"})
    res = T.gpu_down.invoke({})
    assert res["success"] is False and "課金が続きます" in res["error"]


def test_gpu_status_shows_apac_without_the_key(monkeypatch):
    monkeypatch.setattr(T, "_machinesets", lambda: [])
    monkeypatch.setattr(R, "read_remote", lambda include_expired=False: _remote_info())
    monkeypatch.setattr(G, "status", lambda: {"state": "ready", "location": "apac"})
    res = T.gpu_status.invoke({})
    assert "APAC" in res["message"] and "k-remote" not in str(res) and res["remote"]["region"] == "ap-south-1"


def test_remote_down_main_requires_credentials(monkeypatch):
    monkeypatch.setenv("ENSURE_APAC", "0")
    assert W.remote_down_main() == 1
