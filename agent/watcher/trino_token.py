"""OpenMetadata の Trino 接続のトークンを更新する (CronJob 用。6 時間ごと)。

各サイトの Trino は、Keycloak の OAuth2 で守られている。OpenMetadata のコネクタは、OAuth2 を話せないので、
Keycloak のクライアント openmetadata-trino (client_credentials) で取ったアクセストークンを、JWT として接続に設定する。
トークンの有効期間は 24 時間なので、期限前 (6 時間ごと) に取り直して、OpenMetadata のデータベースサービスの接続を更新する。

サイトごとの設定 (Secret openmetadata-trino-oidc / ConfigMap trino-token-config。script/dataproducts-om-trino-client.sh が書く):
  <ASITE|BSITE|CSITE>_ISSUER / _HOSTPORT / _CLIENT_SECRET。無いサイトは飛ばす。
トークンと秘密は、ログに出さない。Trino がそのトークンを受け入れる (HTTP 200) ことを確かめてから、OpenMetadata を更新する。
"""
from __future__ import annotations

import base64
import json
import os
import sys
import time
import urllib.parse

import httpx

SITES = {"asite": "ASITE", "bsite": "BSITE", "csite": "CSITE"}
CONSOLE = os.getenv("DATAMESH_CONSOLE_URL", "http://datamesh-console.datamesh-console.svc.cluster.local:8080").rstrip("/")
CONSOLE_TOKEN = os.getenv("DATAMESH_CONSOLE_TOKEN", "")
LETTER = {"asite": "A", "bsite": "B", "csite": "C"}
CLIENT_ID = os.getenv("OM_TRINO_CLIENT_ID", "openmetadata-trino")
AUDIENCE = "trino-coordinator"
MIN_LIFE = int(os.getenv("OM_TRINO_MIN_LIFE_SEC", "3600"))      # 残りがこれより短いトークンは、使わない


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


def mint(issuer: str, secret: str) -> tuple[str, int, str]:
    """client_credentials でアクセストークンを取り、aud と有効期間を確かめる。 (トークン, 残り秒, sub) を返す。"""
    r = httpx.post(issuer.rstrip("/") + "/protocol/openid-connect/token", timeout=20,
                   data={"grant_type": "client_credentials", "client_id": CLIENT_ID, "client_secret": secret,
                         "scope": "openid"})   # Trino は userinfo で検証するので、openid スコープが要る
    r.raise_for_status()
    token = r.json()["access_token"]
    p = token.split(".")[1]
    claims = json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))
    aud = claims.get("aud")
    aud = [aud] if isinstance(aud, str) else (aud or [])
    if AUDIENCE not in aud:
        raise ValueError(f"トークンの aud に {AUDIENCE} がありません (Keycloak の Audience Mapper を確認)")
    life = int(claims["exp"] - time.time())
    if life < MIN_LIFE:
        raise ValueError(f"トークンの残りが短すぎます ({life} 秒。クライアントの Access Token Lifespan を確認)")
    return token, life, str(claims.get("sub") or "")


def trino_accepts(hostport: str, token: str) -> bool:
    host = hostport.rsplit(":", 1)[0]
    r = httpx.post(f"https://{host}/v1/statement", content=b"SELECT 1", timeout=30,
                   headers={"Authorization": f"Bearer {token}", "X-Trino-User": "openmetadata"})
    return r.status_code == 200


def om_patch(site: str, hostport: str, token: str, username: str) -> None:
    """データベースサービス dataproducts-trino-<site> の接続を、HTTPS + JWT にする。"""
    base = os.environ["OPENMETADATA_HOST"].rstrip("/")
    if base.endswith("/api"):                       # ConfigMap の値は /api まで含む。以降の API パスは /api/v1/... で書く
        base = base[: -len("/api")]
    headers = {"Authorization": "Bearer " + os.environ["OPENMETADATA_JWT_TOKEN"]}
    name = f"dataproducts-trino-{site}"
    svc = httpx.get(f"{base}/api/v1/services/databaseServices/name/{urllib.parse.quote(name)}", headers=headers, timeout=30)
    svc.raise_for_status()
    # Trino が認証したユーザーは、トークンの sub (サービスアカウント)。接続の username が違うと、なりすましとして拒否される。
    ops = [
        {"op": "add", "path": "/connection/config/username", "value": username},
        {"op": "add", "path": "/connection/config/hostPort", "value": hostport},
        {"op": "add", "path": "/connection/config/authType", "value": {"jwt": token}},
        {"op": "add", "path": "/connection/config/connectionArguments", "value": {"http_scheme": "https"}},
    ]
    r = httpx.patch(f"{base}/api/v1/services/databaseServices/{svc.json()['id']}", content=json.dumps(ops), timeout=30,
                    headers={**headers, "Content-Type": "application/json-patch+json"})
    r.raise_for_status()


def notify_console(site: str) -> None:
    """更新に成功したことを Console に知らせる。Console は、一定時間 (既定 8 時間) 知らせが無いと「巡回の停止」の提案を作る。
    知らせに失敗しても、更新そのものは成功しているので、Job は失敗にしない (失敗は、時間が経てば検知される)。"""
    if not CONSOLE_TOKEN:
        return
    try:
        httpx.post(CONSOLE + "/api/watch/heartbeat", json={"site": LETTER[site], "stream": "trino_token"},
                   headers={"X-Console-Token": CONSOLE_TOKEN}, timeout=15).raise_for_status()
    except Exception as e:  # noqa: BLE001
        log(f"{site}: Console への知らせに失敗: {type(e).__name__}")


def refresh_site(site: str) -> bool:
    p = SITES[site]
    issuer, hostport, secret = (os.getenv(f"{p}_{k}", "").strip() for k in ("ISSUER", "HOSTPORT", "CLIENT_SECRET"))
    if not (issuer and hostport and secret):
        log(f"{site}: 設定がありません (飛ばします)")
        return True
    try:
        token, life, sub = mint(issuer, secret)
        if not sub:
            raise ValueError("トークンに sub がありません")
        if not trino_accepts(hostport, token):
            log(f"{site}: Trino がトークンを受け入れません。OpenMetadata は更新しません")
            return False
        om_patch(site, hostport, token, sub)
    except Exception as e:  # noqa: BLE001
        log(f"{site}: 失敗: {type(e).__name__}: {str(e)[:160]}")      # 例外の文面にトークンは含まれない
        return False
    log(f"{site}: 更新しました (トークンの残り {life // 3600} 時間)")
    notify_console(site)
    return True


def main() -> int:
    if not os.getenv("OPENMETADATA_HOST") or not os.getenv("OPENMETADATA_JWT_TOKEN"):
        log("OPENMETADATA_HOST / OPENMETADATA_JWT_TOKEN が未設定です")
        return 1
    results = [refresh_site(s) for s in SITES]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
