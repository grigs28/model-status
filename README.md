# model-status

A tiny, configurable status dashboard for OpenAI-compatible model services (vLLM, DeepSeek, …).
Single-page web UI, 5-second polling, bilingual (中文 / English).

---

## English

### Features

- **Multi-service dashboard** — add any OpenAI-compatible endpoint (`base` + optional `api_key`).
- **vLLM metrics** — running / waiting requests, generation & prefill tok/s, KV usage, prefix-cache hit rate, all read from `/metrics` (only for local/private hosts).
- **GPU telemetry** — per-service `gpu: N` reads host `nvidia-smi` (works even when the container's own NVML is broken), cached 8 s and single-flight.
- **Cloud balances** — for `api.deepseek.com` services the account balance and hourly spend are shown (cached 10 min).
- **Detail drawer** — full read-out from a HyperInkling-style `detail` endpoint, translated, with red/amber/green grading (MLPerf-style thresholds).
- **Live sparklines**, cyberpunk-styled cards, two per row, responsive down to phones.
- **i18n** — toggle 中文/EN in the header; choice is remembered in `localStorage`.

### Configuration

`config.json` (see `config.example.json`; keep it `chmod 600`, it may hold API keys):

```json
{
  "title": "Model Service Status",
  "port": 8083,
  "refresh": 5,
  "models_ttl": 1800,
  "balance_ttl": 600,
  "services": [
    { "name": "Inkling-2-Mini", "base": "http://127.0.0.1:5563",
      "note": "GPU3 · qwen-3", "gpu": 3,
      "detail": "http://127.0.0.1:8082/api/status" },
    { "name": "DeepSeek", "base": "https://api.deepseek.com/v1",
      "api_key": "sk-…", "metrics": false }
  ]
}
```

| Field | Meaning |
|---|---|
| `host` | Bind address (default `0.0.0.0`). Set a LAN IP or `127.0.0.1` behind a reverse proxy to reduce exposure. |
| `port` | Panel listen port (default 8083). Restart the service to apply. |
| `refresh` | Auto-refresh interval in seconds (2-600, default 5). |
| `models_ttl` | Upstream `/v1/models` cache in seconds (60-86400, default 1800). |
| `balance_ttl` | Balance query cache in seconds (60-86400, default 600). |
| `base` | OpenAI-compatible base URL. Both `…/v1` and `…` work (the client appends `/models` correctly). |
| `api_key` | Sent as `Authorization: Bearer …` (needed for DeepSeek etc.). Never echoed back by the API. |
| `metrics` | `false` to skip `/metrics`; third-party hosts are skipped automatically anyway. |
| `gpu` | GPU index on the host to read with `nvidia-smi`. |
| `detail` | Optional JSON endpoint (e.g. HyperInkling status) shown in the detail drawer; must be on the same host as `base`. |

The page itself has a **Configure** dialog (token-protected). `STATUS_TOKEN` lives in the systemd unit
(`/root/model-status.token` on the server); the token is also embedded in the page so the dialog works
without typing — remove that line if you want it protected.

### Security notes

- The panel is an intranet tool: balance/detail are only returned to private/loopback clients; config writes require `Bearer STATUS_TOKEN`; the token is not inlined by default.
- Config API requires `Bearer STATUS_TOKEN` (`hmac.compare_digest`), fails closed when unset.
- `detail` / `base` are validated (http/https only, no link-local/metadata addresses, no redirects, 1 MB response cap).
- Uploaded/queried content is rendered with `textContent` / escaped before `innerHTML`.

### Run

```bash
pip install fastapi uvicorn
STATUS_TOKEN=$(cat /root/model-status.token | cut -d= -f2) ./run.sh   # 端口读 config.json 的 port
```

or use the bundled unit `model-status.service`.

---

## 中文

### 功能

- **多服务面板**：任意 OpenAI 兼容地址（`base` + 可选 `api_key`）都能加进来。
- **vLLM 指标**：运行/排队请求、生成与预填 tok/s、KV 占用、前缀缓存命中率（只对本地/内网地址抓 `/metrics`）。
- **GPU 监控**：给服务配置 `gpu: 3`，直接从**宿主机**读 `nvidia-smi`（容器内 NVML 坏了也能看），8 秒缓存 + 单飞锁。
- **云服务余额**：`api.deepseek.com` 的服务会显示账户余额与每小时消耗（10 分钟缓存）。
- **详情抽屉**：读取 HyperInkling 风格的状态接口，中文/英文展示，带红黄绿评级（MLPerf 阈值）。
- **实时火花线**、赛博朋克风格卡片、一行两个、手机自适应。
- **中英切换**：右上角按钮，选择记在 `localStorage`。

### 配置

`config.json`（参考 `config.example.json`，权限建议 600，可能含 API Key）：

```json
{
  "title": "模型服务状态",
  "port": 8083,
  "refresh": 5,
  "models_ttl": 1800,
  "balance_ttl": 600,
  "services": [
    { "name": "Inkling-2-Mini", "base": "http://127.0.0.1:5563",
      "note": "GPU3 · qwen-3", "gpu": 3,
      "detail": "http://127.0.0.1:8082/api/status" },
    { "name": "DeepSeek", "base": "https://api.deepseek.com/v1",
      "api_key": "sk-…", "metrics": false }
  ]
}
```

| 字段 | 说明 |
|---|---|
| `host` | 监听地址（默认 `0.0.0.0`）；建议改成具体内网 IP，或 `127.0.0.1` 配合反向代理，减少暴露面 |
| `port` | 面板监听端口（默认 8083），改后重启服务生效 |
| `refresh` | 页面自动刷新间隔（2~600 秒，默认 5） |
| `models_ttl` | 上游 `/v1/models` 查询缓存（60~86400 秒，默认 1800） |
| `balance_ttl` | 余额查询缓存（60~86400 秒，默认 600） |
| `base` | OpenAI 兼容地址，带不带 `/v1` 都可以 |
| `api_key` | 以 `Authorization: Bearer` 发送（DeepSeek 等需要）；接口不会回显 |
| `metrics` | 设 `false` 不抓 `/metrics`；外部地址本来就会自动跳过 |
| `gpu` | 宿主机上的 GPU 序号，用于读取显存/温度/功耗 |
| `detail` | 可选，详情接口（如 HyperInkling 状态页），必须与 `base` 同主机 |

页面右上角「配置」可直接编辑（需令牌 `STATUS_TOKEN`，见服务器 `/root/model-status.token`）。
令牌内置在页面里以便免输入；要收紧就删掉那行常量。

### 运行

```bash
pip install fastapi uvicorn
STATUS_TOKEN=$(cat /root/model-status.token | cut -d= -f2) ./run.sh   # 端口读 config.json 的 port
```

或直接用 `model-status.service`。

---

## License

Internal tool — use as you like.
