"""米国で GPU が取れないときの、APAC の単体 EC2 (Qwen4) の確保・終了と、接続先 (Secret gpu-llm-remote) の読み書き。

設計: docs/implementation/gpu-provisioning-tool-design.md の 7 章。シェル側の同じ処理は、
quarkusdroneshop-ansible の script/gpu-ec2-vllm.sh (起動時の初期化の内容は、同じにすること)。
- AWS の認証情報は、環境変数 AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (Secret aws-gpu-agent から、ensure Job だけに渡す)。
  クラスターに保存されている AWS の認証情報は使わない。
- 確保したものは、タグ Project=droneshop-gpu-llm を付ける。終了と SG の削除は、Secret に記録した ID のものだけ。
- 接続先とキーは、Secret に書く。Coding Agent は、呼ぶたびに読む (60 秒のキャッシュ)。
- boto3 は、使うときに読み込む (無い環境でも、読み取りの側は動く)。
"""
from __future__ import annotations

import base64
import calendar
import os
import secrets
import time
from typing import Any, Callable

import httpx

_SA = "/var/run/secrets/kubernetes.io/serviceaccount"
AGENT_NS = os.getenv("AGENT_NAMESPACE", "ai-agent-platform")
SECRET_NAME = os.getenv("GPU_REMOTE_SECRET", "gpu-llm-remote")
TAG = "droneshop-gpu-llm"
OWNER = "coding-ensure"
DEFAULT_REGIONS = "ap-northeast-1 ap-northeast-3 ap-northeast-2 ap-southeast-1 ap-southeast-2 ap-south-1"
DEFAULT_TYPES = "g6e.12xlarge g6e.24xlarge p4d.24xlarge"      # 米国の GPU_TARGETS と同じ順
MODEL_REPO = os.getenv("GPU_REMOTE_MODEL_REPO", "Qwen/Qwen4-35B-A3B-FP8")
SERVED_NAME = os.getenv("GPU_REMOTE_MODEL", "qwen4-35b-a3b")
VLLM_IMAGE = os.getenv("GPU_REMOTE_VLLM_IMAGE", "docker.io/vllm/vllm-openai:qwen4")
CAPACITY_ERRORS = ("InsufficientInstanceCapacity", "Unsupported", "VcpuLimitExceeded", "InstanceLimitExceeded",
                   "MaxSpotInstanceCountExceeded", "InsufficientFreeAddressesInSubnet")
CACHE_SECONDS = 60
_cache: dict = {"at": 0.0, "val": None}


def enabled() -> bool:
    """ENSURE_APAC=0 で無効、=1 で有効。既定 (auto) は、AWS の認証情報が、環境にあるときだけ有効。"""
    v = os.getenv("ENSURE_APAC", "auto").strip().lower()
    if v in ("0", "false", "no"):
        return False
    if v in ("1", "true", "yes"):
        return True
    return bool(os.getenv("AWS_ACCESS_KEY_ID") and os.getenv("AWS_SECRET_ACCESS_KEY"))


def regions() -> list[str]:
    return os.getenv("GPU_REMOTE_REGIONS", DEFAULT_REGIONS).split()


def types() -> list[str]:
    return os.getenv("GPU_REMOTE_TYPES", DEFAULT_TYPES).split()


def tensor_parallel(itype: str) -> int:
    return 8 if itype in ("g6e.48xlarge", "p4d.24xlarge", "p5.48xlarge") else 4


# ---------------- Kubernetes (Secret) ----------------
def _k8s(method: str, path: str, body: dict | None = None) -> tuple[bool, Any]:
    try:
        token = open(f"{_SA}/token").read().strip()
        r = httpx.request(method, "https://kubernetes.default.svc" + path, headers={"Authorization": f"Bearer {token}"},
                          json=body, verify=f"{_SA}/ca.crt", timeout=20)
        if r.status_code >= 400:
            return False, f"HTTP {r.status_code}"      # 本文は、返さない (Secret の中身を、ログに出さない)
        return True, (r.json() if r.content else {})
    except Exception as e:  # noqa: BLE001
        return False, type(e).__name__


_SECRET_PATH = "/api/v1/namespaces/{ns}/secrets/{name}"


def _parse_iso(v: str | None) -> float | None:
    try:
        return calendar.timegm(time.strptime(str(v), "%Y-%m-%dT%H:%M:%SZ")) if v else None
    except ValueError:
        return None


def _iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def read_remote(include_expired: bool = False) -> dict | None:
    """Secret gpu-llm-remote の中身 (期限内のものだけ。include_expired=True で期限切れも)。無ければ None。60 秒キャッシュ。"""
    now = time.monotonic()
    if now - _cache["at"] < CACHE_SECONDS and not include_expired:
        return _cache["val"]
    ok, out = _k8s("GET", _SECRET_PATH.format(ns=AGENT_NS, name=SECRET_NAME))
    val = None
    if ok and isinstance(out, dict):
        data = {k: base64.b64decode(v).decode() for k, v in (out.get("data") or {}).items()}
        exp = _parse_iso(data.get("expires_at"))
        if data.get("base_url") and data.get("model") and (include_expired or exp is None or exp > time.time()):
            val = data
    if not include_expired:
        _cache.update(at=now, val=val)
    return val


def write_remote(info: dict) -> bool:
    body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": SECRET_NAME, "namespace": AGENT_NS,
            "labels": {"app": "datamesh-gpu-remote"}}, "type": "Opaque",
            "data": {k: base64.b64encode(str(v).encode()).decode() for k, v in info.items()}}
    ok, _ = _k8s("PUT", _SECRET_PATH.format(ns=AGENT_NS, name=SECRET_NAME), body)
    if not ok:
        ok, _ = _k8s("POST", f"/api/v1/namespaces/{AGENT_NS}/secrets", body)
    _cache.update(at=0.0, val=None)
    return ok


def delete_remote() -> bool:
    ok, _ = _k8s("DELETE", _SECRET_PATH.format(ns=AGENT_NS, name=SECRET_NAME))
    _cache.update(at=0.0, val=None)
    return ok


def summary(info: dict | None) -> dict | None:
    """画面・ログに出してよい項目だけ (キーは含めない)。"""
    if not info:
        return None
    return {k: info.get(k) for k in ("region", "instance_id", "instance_type", "expires_at", "base_url", "model")}


# ---------------- EC2 ----------------
def _client(service: str, region: str):
    import boto3      # 使うときだけ読み込む

    return boto3.client(service, region_name=region)


def _code(e: Exception) -> str:
    resp = getattr(e, "response", None) or {}
    return str((resp.get("Error") or {}).get("Code") or type(e).__name__)


def user_data(tp: int, api_key: str, hours: float) -> str:
    """起動時の初期化。script/gpu-ec2-vllm.sh の user_data と同じ内容にすること。"""
    minutes = int(float(hours) * 60)
    return f"""#!/bin/bash
set -eux
exec > /var/log/gpu-llm-init.log 2>&1
shutdown -h +{minutes} 'droneshop gpu-llm: 自動終了'
if ! command -v docker >/dev/null 2>&1; then
  apt-get update -y && apt-get install -y docker.io
fi
if ! docker info 2>/dev/null | grep -qi nvidia; then
  curl -fsSL https://nvidia.github.io/libnvidia-container/gpgkey | gpg --dearmor -o /usr/share/keyrings/nvidia-container-toolkit-keyring.gpg || true
  curl -s -L https://nvidia.github.io/libnvidia-container/stable/deb/nvidia-container-toolkit.list | sed 's#deb https://#deb [signed-by=/usr/share/keyrings/nvidia-container-toolkit-keyring.gpg] https://#g' > /etc/apt/sources.list.d/nvidia-container-toolkit.list || true
  apt-get update -y && apt-get install -y nvidia-container-toolkit && nvidia-ctk runtime configure --runtime=docker && systemctl restart docker
fi
mkdir -p /opt/models && cd /opt/models
docker run --rm -v /opt/models:/mnt/models python:3.11-slim sh -c "pip install -q huggingface_hub && python3 -c \\"from huggingface_hub import snapshot_download; snapshot_download(repo_id='{MODEL_REPO}', local_dir='/mnt/models/{SERVED_NAME}')\\""
docker run -d --name vllm --restart unless-stopped --gpus all --ipc=host -p 127.0.0.1:8000:8000 -v /opt/models:/mnt/models {VLLM_IMAGE} \\
  /mnt/models/{SERVED_NAME} --served-model-name={SERVED_NAME} --trust-remote-code --enable-prefix-caching \\
  --tensor-parallel-size={tp} --max-model-len=65536 --disable-flashinfer-autotune \\
  --enable-auto-tool-choice --tool-call-parser=qwen4 --reasoning-parser=qwen4 --api-key={api_key} --port=8000
TOKEN=$(curl -s -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 300')
IP=$(curl -s -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/public-ipv4)
mkdir -p /opt/caddy
printf '%s.sslip.io {{\\n  reverse_proxy 127.0.0.1:8000\\n}}\\n' "$IP" > /opt/caddy/Caddyfile
docker run -d --name caddy --restart unless-stopped --network host -v /opt/caddy:/etc/caddy -v caddy_data:/data caddy:2
"""


def _sg(ec2, vpc: str) -> str:
    try:
        sid = ec2.create_security_group(GroupName=TAG, Description=TAG, VpcId=vpc, TagSpecifications=[
            {"ResourceType": "security-group", "Tags": [{"Key": "Project", "Value": TAG}]}])["GroupId"]
    except Exception:  # noqa: BLE001  既にある
        sid = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [TAG]}, {"Name": "vpc-id", "Values": [vpc]}])["SecurityGroups"][0]["GroupId"]
    cidr = os.getenv("GPU_REMOTE_ALLOW_CIDR", "0.0.0.0/0")
    try:
        ec2.authorize_security_group_ingress(GroupId=sid, IpPermissions=[
            {"IpProtocol": "tcp", "FromPort": p, "ToPort": p, "IpRanges": [{"CidrIp": cidr}]} for p in (80, 443)])
    except Exception:  # noqa: BLE001  既にある
        pass
    return sid


def acquire(hours: float, log: Callable[[str], None] = print, *, client=_client, sleep=time.sleep, now=time.time) -> dict | None:
    """リージョン → タイプ → AZ の順に EC2 を試す。容量不足は、次へ進む。起動できたら、記録 (キーを含む) を返す。
    どこでも取れなければ None (作ったセキュリティグループは、消す)。"""
    api_key = secrets.token_hex(24)
    for region in regions():
        try:
            ec2 = client("ec2", region)
            vpcs = ec2.describe_vpcs(Filters=[{"Name": "isDefault", "Values": ["true"]}])["Vpcs"]
            if not vpcs:
                log(f"{region}: 既定の VPC が無いため、飛ばします")
                continue
            ssm = client("ssm", region)
            ami = ssm.get_parameter(Name="/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-22.04/latest/ami-id")["Parameter"]["Value"]
        except Exception as e:  # noqa: BLE001
            log(f"{region}: 準備できません ({_code(e)})。飛ばします")
            continue
        vpc, sid = vpcs[0]["VpcId"], None
        for itype in types():
            tp = tensor_parallel(itype)
            try:
                azs = [o["Location"] for o in ec2.describe_instance_type_offerings(LocationType="availability-zone",
                       Filters=[{"Name": "instance-type", "Values": [itype]}])["InstanceTypeOfferings"]]
            except Exception as e:  # noqa: BLE001
                log(f"{region}/{itype}: 提供を確認できません ({_code(e)})")
                continue
            for az in azs:
                subnets = ec2.describe_subnets(Filters=[{"Name": "availability-zone", "Values": [az]}, {"Name": "default-for-az", "Values": ["true"]}])["Subnets"]
                if not subnets:
                    continue
                sid = sid or _sg(ec2, vpc)
                log(f"試します: {region} / {az} / {itype}")
                try:
                    res = ec2.run_instances(
                        ImageId=ami, InstanceType=itype, MinCount=1, MaxCount=1, UserData=user_data(tp, api_key, hours),
                        NetworkInterfaces=[{"DeviceIndex": 0, "SubnetId": subnets[0]["SubnetId"], "Groups": [sid], "AssociatePublicIpAddress": True}],
                        BlockDeviceMappings=[{"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": int(os.getenv("GPU_REMOTE_ROOT_GB", "300")), "VolumeType": "gp3", "DeleteOnTermination": True}}],
                        MetadataOptions={"HttpTokens": "required"}, InstanceInitiatedShutdownBehavior="terminate",
                        TagSpecifications=[{"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": TAG}, {"Key": "Project", "Value": TAG}]}])
                except Exception as e:  # noqa: BLE001
                    code = _code(e)
                    log(f"  {'空きなし/使えません' if code in CAPACITY_ERRORS else '失敗'}: {code} → 次へ")
                    continue
                iid = res["Instances"][0]["InstanceId"]
                ip = None
                for _ in range(40):                      # 公開 IP が付くまで (最大 約 2 分)
                    d = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
                    ip = d.get("PublicIpAddress")
                    if ip:
                        break
                    sleep(3)
                if not ip:
                    terminate({"region": region, "instance_id": iid, "security_group": sid}, client=client)
                    log("  公開 IP が付かなかったため、終了しました。次へ")
                    continue
                return {"base_url": f"https://{ip}.sslip.io/v1", "model": SERVED_NAME, "api_key": api_key, "region": region,
                        "instance_id": iid, "instance_type": itype, "security_group": sid,
                        "expires_at": _iso(now() + float(hours) * 3600), "owner": OWNER}
        if sid:                                          # このリージョンでは取れなかった
            try:
                ec2.delete_security_group(GroupId=sid)
            except Exception:  # noqa: BLE001
                pass
    log("どのリージョン・タイプ・AZ でも、確保できませんでした")
    return None


def terminate(info: dict, *, client=_client) -> tuple[bool, str]:
    """記録した EC2 を終了し、SG を消す。タグ Project=droneshop-gpu-llm のものだけ (IAM のポリシーも、同じ条件)。"""
    region, iid, sid = info.get("region"), info.get("instance_id"), info.get("security_group")
    if not region or not iid:
        return False, "region / instance_id が記録にありません"
    try:
        ec2 = client("ec2", region)
        ec2.terminate_instances(InstanceIds=[iid])
        if sid:
            try:
                ec2.get_waiter("instance_terminated").wait(InstanceIds=[iid], WaiterConfig={"Delay": 5, "MaxAttempts": 60})
                ec2.delete_security_group(GroupId=sid)
            except Exception:  # noqa: BLE001  SG は、残っても課金されない
                pass
        return True, "終了しました"
    except Exception as e:  # noqa: BLE001
        return False, _code(e)


def reap_expired(log: Callable[[str], None] = print, *, client=_client) -> bool:
    """期限切れの記録があれば、EC2 を終了して、Secret を消す。何かしたら True。"""
    info = read_remote(include_expired=True)
    if not info:
        return False
    exp = _parse_iso(info.get("expires_at"))
    if exp is not None and exp > time.time():
        return False
    if not enabled():       # 定期実行 (AWS の認証情報なし) は、記録を消すだけ。EC2 は、起動時の設定で、自分で終了する
        log(f"APAC の EC2 の期限切れ: {info.get('region')} {info.get('instance_id')}。記録を消します (EC2 は、自動終了します。残っていないか、AWS で確認してください)")
        delete_remote()
        return True
    return force_down(log, client=client, info=info)


def force_down(log: Callable[[str], None] = print, *, client=_client, info: dict | None = None) -> bool:
    """記録した EC2 を、期限を待たずに終了し、Secret を消す。終了できなければ、記録を残す (再実行できるように)。"""
    info = info or read_remote(include_expired=True)
    if not info:
        return False
    ok, msg = terminate(info, client=client)
    log(f"APAC の EC2 を終了: {info.get('region')} {info.get('instance_id')} → {msg}")
    if ok:
        delete_remote()
    return ok
