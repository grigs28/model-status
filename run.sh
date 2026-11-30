#!/usr/bin/env bash
# 启动面板：端口从 config.json 的 port 字段读取（默认 8083）
cd "$(dirname "$0")" || exit 1
PORT=$(/opt/conda3/bin/python3 -c "import json;print(int(json.load(open('config.json')).get('port', 8083)))" 2>/dev/null || echo 8083)
exec /opt/conda3/bin/python3 -m uvicorn app:app --host 0.0.0.0 --port "$PORT" --log-level warning
