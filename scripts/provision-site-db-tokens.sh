#!/bin/bash
# 注意: 新しいクラスターでは、サイトのパスワードを使わない方式を推奨する。
#   quarkusdroneshop-ansible で `./droneshop.sh secrets check` / `secrets apply` (サイトの kubeconfig から、同じ Secret を作る)。
#   このスクリプトは、kubeconfig が無い場合の代替として残している。
set -e
# =============================================================================
# Script Name: provision-site-db-tokens.sh
# Description: A/B/C サイトの PostgreSQL (PGO) のテーブル一覧とデータを、OpsManager に出すための
#              専用 ServiceAccount (ai-agent-db-reader) とトークンを作る。
#              watcher が、プライマリ Pod の中で、読み取り専用の psql を実行するのに使う。
#
#              権限 (サイトの namespace 内だけ。ClusterRole は付けない):
#                - pods: get / list
#                - pods/exec: get, create   ← (get は WebSocket 方式の exec に必要) Pod の中でコマンドを実行できる権限。watcher のコードは
#                                        固定の読み取り SQL (SET default_transaction_read_only=on) しか
#                                        実行しないが、トークンの持ち主は、この namespace の Pod で
#                                        任意のコマンドを実行できる。トークンの扱いに注意すること。
#              閲覧専用の ai-agent-k8s-viewer とは別のトークンにして、view 権限に exec を足さない。
#
# Usage:
#   ./scripts/provision-site-db-tokens.sh     (provision-site-view-tokens.sh と同じ環境変数)
#     ASITE_API_SERVER / ASITE_ADMIN_USER / ASITE_ADMIN_PASSWORD (B, C も同様。未設定のサイトはスキップ)
#   作成する Secret: ai-agent-platform namespace の <site>-db-reader-token (key: token)
#   取り消し: 各サイトで `oc delete sa ai-agent-db-reader -n quarkusdroneshop-demo` (Secret も消す)
# =============================================================================

NAMESPACE="${NAMESPACE:-ai-agent-platform}"
SITE_NAMESPACE="${SITE_NAMESPACE:-quarkusdroneshop-demo}"
SA="ai-agent-db-reader"

command -v oc &>/dev/null || { echo "エラー: oc が必要です" >&2; exit 1; }
oc whoami &>/dev/null || { echo "エラー: 先に AI Agent Platform 本体クラスタへ oc login してください" >&2; exit 1; }
ORIGINAL_CONTEXT="$(oc config current-context)"

provision_site() {
  local site="$1" prefix
  prefix="$(echo "$site" | tr '[:lower:]' '[:upper:]')"
  local server_var="${prefix}_API_SERVER" user_var="${prefix}_ADMIN_USER" pass_var="${prefix}_ADMIN_PASSWORD"
  local server="${!server_var:-}" user="${!user_var:-}" pass="${!pass_var:-}"
  if [ -z "$server" ] || [ -z "$user" ] || [ -z "$pass" ]; then
    echo "[${site}] スキップ: ${server_var}/${user_var}/${pass_var} が未設定です"; return 0
  fi
  oc login "$server" -u "$user" -p "$pass" --insecure-skip-tls-verify=true >/dev/null
  oc create serviceaccount "$SA" -n "$SITE_NAMESPACE" --dry-run=client -o yaml | oc apply -f - >/dev/null
  cat <<YAML | oc apply -f - >/dev/null
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: ${SA}, namespace: ${SITE_NAMESPACE}}
rules:
  - {apiGroups: [""], resources: [pods], verbs: [get, list]}
  - {apiGroups: [""], resources: [pods/exec], verbs: [get, create]}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata: {name: ${SA}, namespace: ${SITE_NAMESPACE}}
roleRef: {apiGroup: rbac.authorization.k8s.io, kind: Role, name: ${SA}}
subjects: [{kind: ServiceAccount, name: ${SA}, namespace: ${SITE_NAMESPACE}}]
---
apiVersion: v1
kind: Secret
metadata:
  name: ${SA}-longlived-token
  namespace: ${SITE_NAMESPACE}
  annotations: {kubernetes.io/service-account.name: ${SA}}
type: kubernetes.io/service-account-token
YAML
  sleep 3
  local token
  token="$(oc get secret "${SA}-longlived-token" -n "$SITE_NAMESPACE" -o jsonpath='{.data.token}' | base64 -d)"
  [ -n "$token" ] || { echo "[${site}] エラー: トークンの取得に失敗しました" >&2; return 1; }
  printf '%s' "$token" > "/tmp/${site}_db_token.txt"
  echo "[${site}] 完了 (トークン長: ${#token})"
}

for site in asite bsite csite; do provision_site "$site"; done

oc config use-context "$ORIGINAL_CONTEXT" >/dev/null
for site in asite bsite csite; do
  [ -f "/tmp/${site}_db_token.txt" ] || continue
  oc create secret generic "${site}-db-reader-token" -n "$NAMESPACE" --from-file=token="/tmp/${site}_db_token.txt" --dry-run=client -o yaml | oc apply -f - >/dev/null
  rm -f "/tmp/${site}_db_token.txt"
  echo "  → ${site}-db-reader-token を作成しました"
done
echo "watcher が使うには、orchestrator の Deployment に <SITE>_DB_TOKEN の環境変数 (deployment.yaml に追加済み) が必要です。再起動してください。"
