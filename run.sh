#!/usr/bin/env bash
# 启动面板：端口/监听地址从 config.json 读取（默认 0.0.0.0:8083）
# 收紧暴露面：config.json 里设 "host": "192.168.0.70"（仅内网网卡）或 "127.0.0.1"（配合反向代理）
cd "$(dirname "$0")" || exit 1
HOST=$(/opt/conda3/bin/python3 -c "import json;print(json.load(open('config.json')).get('host', '0.0.0.0'))" 2>/dev/null || echo 0.0.0.0)
PORT=$(/opt/conda3/bin/python3 -c "import json;print(int(json.load(open('config.json')).get('port', 8083)))" 2>/dev/null || echo 8083)
exec /opt/conda3/bin/python3 -m uvicorn app:app --host "$HOST" --port "$PORT" --log-level warning
