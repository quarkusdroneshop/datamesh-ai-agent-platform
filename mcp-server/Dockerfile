FROM python:3.11-slim AS builder

WORKDIR /app

# 依存パッケージをインストール（レイヤーキャッシュを最大化）
COPY mcp-server/requirements.txt mcp-server/requirements.txt
COPY tools/requirements.txt      tools/requirements.txt
# /root 配下は OpenShift の任意 UID 実行だと辿れないため /app 配下にインストールする
ENV PYTHONUSERBASE=/app/.local
# NOTE: tools/requirements.txt は pydantic==1.10.17 / openmetadata-ingestion==1.3.0 を固定しているが、
# mcp==1.9.4 は pydantic v2 を要求し衝突する。mcp-server では両者を除外し、
# pydantic v2 対応の openmetadata-ingestion 1.5.0 を使う。
RUN grep -v -E '^(pydantic|openmetadata-ingestion)==' tools/requirements.txt > /tmp/tools-requirements.txt && \
    pip install --no-cache-dir --user \
    -r mcp-server/requirements.txt \
    -r /tmp/tools-requirements.txt \
    "pydantic>=2.10,<2.12" "psycopg[binary]==3.2.1" openmetadata-ingestion==1.5.0

# ===== Runtime stage =====
FROM python:3.11-slim

WORKDIR /app

COPY --from=builder /app/.local /app/.local
ENV PYTHONUSERBASE=/app/.local
ENV PATH=/app/.local/bin:$PATH
# server.py が `tools.openmetadata...` を絶対importするため、
# WORKDIR (/app) を import 探索パスに含める
ENV PYTHONPATH=/app

# アプリケーションコードをコピー
COPY mcp-server/ mcp-server/
COPY tools/      tools/

# 非 root ユーザーで実行（OpenShift SCC 対応）
RUN useradd -u 1001 -r -g 0 -m appuser && \
    chown -R 1001:0 /app && \
    chmod -R g=u /app

USER 1001

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD python -c "import httpx; httpx.get('http://localhost:8000/healthz').raise_for_status()"

CMD ["python", "mcp-server/server.py"]
