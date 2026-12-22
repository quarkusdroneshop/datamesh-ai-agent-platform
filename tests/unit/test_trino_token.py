import base64
import importlib
import json
import time

import pytest

T = importlib.import_module("agent.watcher.trino_token")


def jwt(aud, life=86400, sub="svc-sub-1"):
    b = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")
    return ".".join([b({"alg": "none"}), b({"aud": aud, "sub": sub, "exp": int(time.time()) + life, "iat": int(time.time())}), "sig"])


class R:
    def __init__(self, body=None, code=200):
        self._b, self.status_code = body, code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("http %s" % self.status_code)

    def json(self):
        return self._b


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("OPENMETADATA_HOST", "http://om:8585")
    monkeypatch.setenv("OPENMETADATA_JWT_TOKEN", "omtok")
    for p in ("ASITE", "BSITE", "CSITE"):
        for k in ("ISSUER", "HOSTPORT", "CLIENT_SECRET"):
            monkeypatch.delenv(f"{p}_{k}", raising=False)


def site_env(monkeypatch, p="ASITE"):
    monkeypatch.setenv(f"{p}_ISSUER", "https://kc/realms/sso")
    monkeypatch.setenv(f"{p}_HOSTPORT", "trino.example:443")
    monkeypatch.setenv(f"{p}_CLIENT_SECRET", "s3cret")


def test_mint_requests_openid_scope(monkeypatch):
    seen = {}
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: seen.update(k["data"]) or R({"access_token": jwt("trino-coordinator")}))
    T.mint("https://kc/realms/sso", "x")
    assert seen["scope"] == "openid" and seen["grant_type"] == "client_credentials"


def test_mint_requires_audience_and_minimum_life(monkeypatch):
    monkeypatch.setattr(T.httpx, "post", lambda *a, **k: R({"access_token": jwt(["trino-coordinator", "account"])}))
    tok, life, sub = T.mint("https://kc/realms/sso", "x")
    assert life > 80000 and sub == "svc-sub-1"
    monkeypatch.setattr(T.httpx, "post", lambda *a, **k: R({"access_token": jwt("account")}))
    with pytest.raises(ValueError, match="aud"): T.mint("https://kc/realms/sso", "x")
    monkeypatch.setattr(T.httpx, "post", lambda *a, **k: R({"access_token": jwt("trino-coordinator", life=300)}))
    with pytest.raises(ValueError, match="短すぎ"): T.mint("https://kc/realms/sso", "x")


def test_refresh_patches_openmetadata_only_after_trino_accepts(monkeypatch):
    site_env(monkeypatch)
    calls = []
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: R({"access_token": jwt("trino-coordinator")}) if "openid-connect" in url else R(code=200))
    monkeypatch.setattr(T.httpx, "get", lambda url, **k: R({"id": "svc-id"}))
    monkeypatch.setattr(T.httpx, "patch", lambda url, **k: calls.append((url, json.loads(k["content"]), k["headers"]["Content-Type"])) or R())
    assert T.refresh_site("asite") is True
    url, ops, ctype = calls[0]
    assert url.endswith("/databaseServices/svc-id") and ctype == "application/json-patch+json"
    paths = {o["path"]: o["value"] for o in ops}
    assert paths["/connection/config/hostPort"] == "trino.example:443"
    assert paths["/connection/config/username"] == "svc-sub-1"      # Trino が認証したユーザー (sub) に合わせる
    assert "jwt" in paths["/connection/config/authType"] and paths["/connection/config/connectionArguments"] == {"http_scheme": "https"}


@pytest.mark.parametrize("host", ["http://om:8585", "http://om:8585/api", "http://om:8585/api/"])
def test_openmetadata_host_with_or_without_api_suffix(monkeypatch, host):
    site_env(monkeypatch)
    monkeypatch.setenv("OPENMETADATA_HOST", host)
    urls = []
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: R({"access_token": jwt("trino-coordinator")}) if "openid-connect" in url else R(code=200))
    monkeypatch.setattr(T.httpx, "get", lambda url, **k: urls.append(url) or R({"id": "i"}))
    monkeypatch.setattr(T.httpx, "patch", lambda url, **k: urls.append(url) or R())
    assert T.refresh_site("asite") is True
    assert all(u.startswith("http://om:8585/api/v1/") for u in urls), urls


def test_success_notifies_console_but_failure_and_notify_error_do_not(monkeypatch):
    site_env(monkeypatch)
    monkeypatch.setattr(T, "CONSOLE_TOKEN", "ct")
    sent = []

    def post(url, **k):
        if "openid-connect" in url: return R({"access_token": jwt("trino-coordinator")})
        if url.endswith("/api/watch/heartbeat"):
            sent.append((k["json"], k["headers"]["X-Console-Token"])); return R()
        return R(code=200)
    monkeypatch.setattr(T.httpx, "post", post)
    monkeypatch.setattr(T.httpx, "get", lambda url, **k: R({"id": "i"}))
    monkeypatch.setattr(T.httpx, "patch", lambda *a, **k: R())
    assert T.refresh_site("asite") is True
    assert sent == [({"site": "A", "stream": "trino_token"}, "ct")]
    # Console への知らせが失敗しても、更新は成功のまま
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: R({"access_token": jwt("trino-coordinator")}) if "openid-connect" in url else (R(code=500) if "heartbeat" in url else R()))
    assert T.refresh_site("asite") is True
    # Trino が拒否したときは知らせない
    sent.clear()
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: sent.append(url) or (R({"access_token": jwt("trino-coordinator")}) if "openid-connect" in url else R(code=401)))
    assert T.refresh_site("asite") is False
    assert not any("heartbeat" in u for u in sent)


def test_refresh_does_not_touch_openmetadata_when_trino_rejects(monkeypatch):
    site_env(monkeypatch)
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: R({"access_token": jwt("trino-coordinator")}) if "openid-connect" in url else R(code=401))
    monkeypatch.setattr(T.httpx, "patch", lambda *a, **k: pytest.fail("Trino が拒否したのに OpenMetadata を更新した"))
    assert T.refresh_site("asite") is False


def test_unconfigured_sites_are_skipped_and_failures_set_exit_code(monkeypatch):
    assert T.refresh_site("bsite") is True                                  # 設定がなければ飛ばす (成功扱い)
    site_env(monkeypatch)
    monkeypatch.setattr(T.httpx, "post", lambda *a, **k: R(code=503))
    assert T.main() == 1
    monkeypatch.delenv("ASITE_CLIENT_SECRET")
    assert T.main() == 0


def test_secrets_and_tokens_never_appear_in_logs(monkeypatch, capsys):
    site_env(monkeypatch)
    tok = jwt("trino-coordinator")
    monkeypatch.setattr(T.httpx, "post", lambda url, **k: R({"access_token": tok}) if "openid-connect" in url else R(code=200))
    monkeypatch.setattr(T.httpx, "get", lambda url, **k: R({"id": "i"}))
    monkeypatch.setattr(T.httpx, "patch", lambda *a, **k: R())
    T.main()
    out = capsys.readouterr().out
    assert "s3cret" not in out and tok not in out and "omtok" not in out
