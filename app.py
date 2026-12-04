import hmac
import ipaddress
import json
import os
import re
import socket
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
CONFIG = BASE_DIR / "config.json"
STATUS_TOKEN = os.environ.get("STATUS_TOKEN", "").strip()   # 配置了则 /api/config 需要 Bearer
INLINE_TOKEN = os.environ.get("INLINE_TOKEN", "0") == "1"    # 1 = 把令牌注入首页（风险自担）
MAX_BODY = 1 << 20                                          # 单次抓取最多读 1MB

app = FastAPI(title="模型服务状态")


@app.middleware("http")
async def security_headers(request, call_next):
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self' 'unsafe-inline'; connect-src 'self'; frame-ancestors 'self'")
    return resp
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

_last = {}   # name -> (ts, gen_total, prompt_total)
_models_cache = {}   # (base, key) -> (ts, ok, models/err)
_metrics_cache = {}  # (base, key) -> (ts, metrics, gen_per_s, prompt_per_s)
MODELS_TTL = 1800    # /v1/models 探测缓存：30 分钟一次，模型列表基本不变
METRICS_TTL = 5      # /metrics 探测缓存
_bal = {}    # name -> (ts, balance_total)
_bal_cache = {}   # name -> (ts, payload)  余额调用缓存 600s
_gpu_cache = {}   # idx -> (ts, data)  GPU 指标缓存
_gpu_lock = threading.Lock()


def load_config():
    try:
        return json.loads(CONFIG.read_text("utf-8"))
    except Exception:
        return {"title": "模型服务状态", "services": []}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None     # 不跟随重定向，避免被配置里的地址牵着跳到别处


# 显式禁用环境代理，且不跟随重定向
_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def check_base(url: str) -> str:
    """校验 base：只允许 http/https，禁止云元数据/链路本地地址"""
    u = urllib.parse.urlparse(url or "")
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError("base 必须是 http(s)://host[:port]")
    if u.username or u.password:
        raise ValueError("base 里不能带用户名/密码")
    try:
        infos = socket.getaddrinfo(u.hostname, None)
    except OSError as e:
        raise ValueError(f"无法解析主机：{e}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        cgnat = ip in ipaddress.ip_network("100.64.0.0/10")
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_reserved or cgnat:
            raise ValueError(f"禁止访问该地址：{ip}")
    return url.rstrip("/")


def _resolve_checked(url: str) -> set:
    """解析主机并返回全部通过策略的 IP；同时把 host 也校验一遍"""
    check_base(url)
    host = urllib.parse.urlparse(url).hostname
    ips = set()
    for info in socket.getaddrinfo(host, None):
        ips.add(info[4][0])
    return ips


def http_get(url: str, timeout: float = 2.5, api_key: str = "") -> str:
    allowed = _resolve_checked(url)          # 先校验并记下允许的 IP
    headers = {"User-Agent": "model-status/1.0"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = urllib.request.Request(url, headers=headers)
    with _opener.open(req, timeout=timeout) as r:
        # 再校验实际连上的对端地址，堵住 DNS rebinding（校验后重新解析到别处）
        try:
            peer = r.fp.raw._sock.getpeername()[0]
        except Exception:  # noqa: BLE001
            peer = None
        if peer is None or peer not in allowed:
            raise ValueError("无法确认对端地址")
        return r.read(MAX_BODY).decode("utf-8", "ignore")


M_PATTERNS = {
    "running": re.compile(r'^vllm:num_requests_running\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "waiting": re.compile(r'^vllm:num_requests_waiting\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "kv": re.compile(r'^vllm:kv_cache_usage_perc\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "prefix_hits": re.compile(r'^vllm:prefix_cache_hits_total\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "prefix_queries": re.compile(r'^vllm:prefix_cache_queries_total\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "gen_total": re.compile(r'^vllm:generation_tokens_total\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "prompt_total": re.compile(r'^vllm:prompt_tokens_total\{[^}]*\}\s+([\d.eE+]+)', re.M),
    "success": re.compile(r'^vllm:request_success_total\{[^}]*\}\s+([\d.eE+]+)', re.M),
}


def parse_metrics(txt: str) -> dict:
    out = {}
    for k, pat in M_PATTERNS.items():
        m = pat.search(txt)
        if m:
            try:
                out[k] = float(m.group(1))
            except ValueError:
                pass
    if "prefix_hits" in out and "prefix_queries" in out and out["prefix_queries"] > 0:
        out["prefix_hit_rate"] = out["prefix_hits"] / out["prefix_queries"]
    return out


def gpu_stats(idx) -> dict | None:
    """从宿主机读 GPU 指标（容器内 nvidia-smi 可能因 NVML 故障不可用，宿主总是可读）。
    带 8 秒缓存 + 单飞锁：无论多少人刷新页面，最多每 8 秒调一次 nvidia-smi。"""
    try:
        idx = int(idx)
    except (TypeError, ValueError):
        return None
    now = time.time()
    c = _gpu_cache.get(idx)
    if c and now - c[0] < 8:
        return c[1]
    if not _gpu_lock.acquire(blocking=False):
        return c[1] if c else None      # 已有采样在进行，先用旧值
    try:
        data = _gpu_query(idx)
        _gpu_cache[idx] = (time.time(), data)
        return data
    finally:
        _gpu_lock.release()


def _gpu_query(idx: int) -> dict | None:
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw",
                            "--format=csv,noheader,nounits", "-i", str(idx)],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        used, total, util, temp, power = [x.strip() for x in r.stdout.strip().split(",")[:5]]
        return {"used_mib": float(used), "total_mib": float(total), "util": float(util),
                "temp_c": float(temp), "power_w": float(power)}
    except Exception:  # noqa: BLE001
        return None


def probe(svc: dict, idx: int = 0, include_balance: bool = False, include_private: bool = False,
          include_detail: bool = False, models_ttl: int = 1800, balance_ttl: int = 600,
          metrics_ttl: float = 5.0) -> dict:
    # 默认只构造公开字段；base/note/内部错误只有带令牌的调用方才拿得到
    # 余额与详情按需单独开放（内网面板需要展示）
    name = svc.get("name") or f"service-{idx + 1}"
    base = (svc.get("base") or "").rstrip("/")
    res = {"name": name, "up": False, "models": [], "error": "", "metrics": {}}
    # 分组与类型只用于展示（多服务合并成一张卡片），不算敏感信息
    if svc.get("group"):
        res["group"] = svc["group"]
    if svc.get("kind"):
        res["kind"] = svc["kind"]
    if include_private:
        res["base"] = base
        res["note"] = svc.get("note", "")
    # 端口不算敏感，公开给面板展示
    try:
        pu = urllib.parse.urlparse(base)
        res["port"] = pu.port or (443 if pu.scheme == "https" else 80)
    except Exception:  # noqa: BLE001
        pass

    def fail(msg_public: str, msg_private: str):
        res["error"] = msg_private if include_private else msg_public
        return res

    if not base:
        return fail("not configured", "未配置 base")
    try:
        base = check_base(base)
    except ValueError as e:
        return fail("invalid config", str(e))
    host = (urllib.parse.urlparse(base).hostname or "").lower().rstrip(".")

    models_url = base + "/models" if base.rstrip("/").endswith("/v1") else base + "/v1/models"
    # /v1/models 探测结果缓存 15s：页面上多人轮询时不再每次都打到上游
    mkey = (base, svc.get("api_key", ""))
    mc = _models_cache.get(mkey)
    now_m = time.time()
    if mc and now_m - mc[0] < (models_ttl if mc[1] else 60):
        if not mc[1]:
            return fail("unreachable", mc[2])
        res["up"] = True
        res["models"] = mc[2]
    else:
        try:
            j = json.loads(http_get(models_url, api_key=svc.get("api_key", "")))
            models = [{"id": m.get("id"), "max_len": m.get("max_model_len")} for m in j.get("data", [])]
            _models_cache[mkey] = (now_m, True, models)
            res["up"] = True
            res["models"] = models
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:160]
            _models_cache[mkey] = (now_m, False, err)
            return fail("unreachable", err)

    # 只对本地/内网服务抓 /metrics
    is_local = host in ("localhost", "127.0.0.1", "::1")
    if not is_local:
        try:
            ip = ipaddress.ip_address(socket.getaddrinfo(host, None)[0][4][0])
            is_local = ip.is_private or ip.is_loopback
        except Exception:  # noqa: BLE001
            is_local = False
    if svc.get("metrics", True) and is_local:
        mkey2 = (base, svc.get("api_key", ""))
        now_s = time.time()
        mc2 = _metrics_cache.get(mkey2)
        if mc2 and now_s - mc2[0] < max(1.0, float(metrics_ttl or METRICS_TTL)):
            m, gens, prompts = mc2[1], mc2[2], mc2[3]
            res["metrics"] = m
            res["metrics_ok"] = bool(m)
            if gens is not None:
                res["gen_per_s"] = gens
                res["prompt_per_s"] = prompts
        else:
            try:
                m = parse_metrics(http_get(base + "/metrics", timeout=3, api_key=svc.get("api_key", "")))
                gens = prompts = None
                prev = _last.get(name)
                if prev and "gen_total" in m:
                    dt = now_s - prev[0]
                    if dt > 0.5:
                        gens = max(0.0, (m.get("gen_total", 0) - prev[1]) / dt)
                        prompts = max(0.0, (m.get("prompt_total", 0) - prev[2]) / dt)
                if "gen_total" in m:
                    _last[name] = (now_s, m.get("gen_total", 0), m.get("prompt_total", 0))
                _metrics_cache[mkey2] = (now_s, m, gens, prompts)
                res["metrics"] = m
                res["metrics_ok"] = bool(m)
                if gens is not None:
                    res["gen_per_s"] = gens
                    res["prompt_per_s"] = prompts
            except Exception:  # noqa: BLE001
                res["metrics_ok"] = False

    if svc.get("gpu") is not None:
        res["gpu"] = gpu_stats(svc.get("gpu"))

    det = svc.get("detail")
    if det and include_detail:
        try:
            check_base(det)
            res["detail"] = json.loads(http_get(det, timeout=3, api_key=svc.get("api_key", "")))
        except Exception:  # noqa: BLE001
            res["detail_error"] = "详情接口不可用"

    key = svc.get("api_key", "")
    if include_balance and key and host == "api.deepseek.com":
        try:
            cached = _bal_cache.get(name)
            if cached and time.time() - cached[0] < balance_ttl:
                res.update(cached[1])
                return res
            bj = json.loads(http_get("https://api.deepseek.com/user/balance", api_key=key))
            info = (bj.get("balance_infos") or [{}])[0]
            total = float(info.get("total_balance") or 0)
            res["balance"] = {"currency": info.get("currency") or "CNY", "total": total,
                              "available": bool(bj.get("is_available"))}
            now = time.time()
            prev = _bal.get(name)
            if prev and now - prev[0] > 300:
                res["spend_per_h"] = max(0.0, (prev[1] - total) / ((now - prev[0]) / 3600))
            _bal[name] = (now, total)
            snap = {k: res[k] for k in ("balance", "spend_per_h") if k in res}
            _bal_cache[name] = (now, snap)
        except Exception:  # noqa: BLE001
            pass
    return res


@app.get("/")
def index():
    # 令牌不写死在静态文件里（仓库可能公开），由服务端在渲染时注入
    html = (BASE_DIR / "static" / "index.html").read_text("utf-8")
    if INLINE_TOKEN and STATUS_TOKEN:
        html = html.replace("__STATUS_TOKEN__", STATUS_TOKEN)
    else:
        html = html.replace("__STATUS_TOKEN__", "")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


_refresh_at = {}      # (base, api_key) -> 上次手动刷新时间
_refresh_lock = threading.Lock()


@app.post("/api/refresh/{name}")
def refresh_service(name: str, request: Request):
    """手动刷新一个服务：清空其缓存并立即重新探测。
    余额/详情只回传给内网来源或持令牌的调用方；公网来源只得到 ok。"""
    cfg = load_config()
    svc = next((x for x in cfg.get("services", []) if (x.get("name") or "") == name), None)
    if not svc:
        raise HTTPException(404, "没有这个服务")
    admin = _token_ok(request)
    internal = _internal_client(request)
    base = (svc.get("base") or "").rstrip("/")
    ck = (base, svc.get("api_key", ""))
    now = time.time()
    # 按上游 (base, key) 限流，且检查与写入原子，避免并发绕过
    with _refresh_lock:
        if now - _refresh_at.get(ck, 0) < 5:
            return {"ok": False, "detail": "刷新太频繁，5 秒后再试"}
        _refresh_at[ck] = now
    _models_cache.pop(ck, None)
    _metrics_cache.pop(ck, None)
    _bal_cache.pop(name, None)       # 只清结果缓存，保留 _bal 基线用于消耗计算
    if not (admin or internal):
        return {"ok": True}          # 公网来源不回传余额/详情
    res = probe(svc, include_balance=True, include_detail=True,
                include_private=admin,
                models_ttl=int(cfg.get("models_ttl", 1800)),
                balance_ttl=int(cfg.get("balance_ttl", 600)),
                metrics_ttl=cfg.get("refresh", 5))
    return {"ok": True, "service": res}


def _internal_client(request: Request) -> bool:
    """只对本机/内网来源开放余额与详情；公网来源一律拿不到"""
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private


@app.get("/api/status")
def status(request: Request):
    cfg = load_config()
    admin = _token_ok(request)
    internal = _internal_client(request)
    models_ttl = int(cfg.get("models_ttl", 1800))
    balance_ttl = int(cfg.get("balance_ttl", 600))
    # /metrics 采集间隔跟随「刷新间隔」：页面 5 秒刷一次，就不会更快去打上游
    metrics_ttl = max(2, min(600, int(cfg.get("refresh", 5))))
    return {"title": cfg.get("title", "模型服务状态"),
            "refresh": cfg.get("refresh", 5),
            "services": [probe(s, idx,
                               include_balance=(admin or internal),
                               include_detail=(admin or internal),
                               include_private=admin,
                               models_ttl=models_ttl,
                               balance_ttl=balance_ttl,
                               metrics_ttl=metrics_ttl)
                         for idx, s in enumerate(cfg.get("services", []))]}


def _validate_config(payload) -> dict:
    if not isinstance(payload, dict) or not isinstance(payload.get("services"), list):
        raise HTTPException(400, "配置必须包含 services 数组")
    if payload.get("title") is not None and not isinstance(payload["title"], str):
        raise HTTPException(400, "title 必须是字符串")
    out = {"title": payload.get("title") or "模型服务状态", "services": []}
    if payload.get("port") is not None:
        try:
            port = int(payload["port"])
        except (TypeError, ValueError):
            raise HTTPException(400, "port 必须是整数")
        if not (1024 <= port <= 65535):
            raise HTTPException(400, "port 需在 1024~65535 之间")
        out["port"] = port
    if payload.get("refresh") is not None:
        try:
            refresh = int(payload["refresh"])
        except (TypeError, ValueError):
            raise HTTPException(400, "refresh 必须是整数")
        if not (2 <= refresh <= 600):
            raise HTTPException(400, "refresh 需在 2~600 秒之间")
        out["refresh"] = refresh
    for key, lo, hi in (("models_ttl", 60, 86400), ("balance_ttl", 60, 86400)):
        if payload.get(key) is not None:
            try:
                v = int(payload[key])
            except (TypeError, ValueError):
                raise HTTPException(400, f"{key} 必须是整数")
            if not (lo <= v <= hi):
                raise HTTPException(400, f"{key} 需在 {lo}~{hi} 秒之间")
            out[key] = v
    for i, svc in enumerate(payload["services"]):
        if not isinstance(svc, dict):
            raise HTTPException(400, f"services[{i}] 必须是对象")
        base = svc.get("base")
        if not isinstance(base, str) or not base:
            raise HTTPException(400, f"services[{i}].base 必须是非空字符串")
        try:
            base = check_base(base)
        except ValueError as e:
            raise HTTPException(400, f"services[{i}].base 非法：{e}")
        item = {"base": base}
        if svc.get("api_key"):
            if not isinstance(svc["api_key"], str):
                raise HTTPException(400, f"services[{i}].api_key 必须是字符串")
            item["api_key"] = svc["api_key"]
        for k in ("name", "note", "group"):
            if svc.get(k) is not None:
                if not isinstance(svc[k], str) or len(svc[k]) > 60:
                    raise HTTPException(400, f"services[{i}].{k} 必须是不超过 60 字的字符串")
                item[k] = svc[k]
        if svc.get("kind") is not None:
            if svc["kind"] not in ("image", "tts"):
                raise HTTPException(400, f"services[{i}].kind 只能是 image 或 tts")
            item["kind"] = svc["kind"]
        if svc.get("metrics") is False:
            item["metrics"] = False
        if svc.get("detail"):
            if not isinstance(svc["detail"], str):
                raise HTTPException(400, f"services[{i}].detail 必须是字符串")
            try:
                det = check_base(svc["detail"])
            except ValueError as e:
                raise HTTPException(400, f"services[{i}].detail 非法：{e}")
            # 详情接口必须与 base 同一主机，避免配置被用来探测其它地址
            if (urllib.parse.urlparse(det).hostname or "").lower() != \
               (urllib.parse.urlparse(base).hostname or "").lower():
                raise HTTPException(400, f"services[{i}].detail 必须与 base 同主机")
            item["detail"] = det
        if svc.get("gpu") is not None:
            try:
                item["gpu"] = int(svc["gpu"])
            except (TypeError, ValueError):
                raise HTTPException(400, f"services[{i}].gpu 必须是数字")
        out["services"].append(item)
    return out


def _bearer(request) -> bytes:
    """取 Bearer 值并按字节比较（非 ASCII 头不会抛 TypeError）"""
    auth = (request.headers.get("authorization") or "").strip()
    given = auth[7:] if auth.startswith("Bearer ") else ""
    return given.encode("utf-8", "ignore")


def _token_ok(request) -> bool:
    if not STATUS_TOKEN:
        return False
    given = _bearer(request)
    return bool(given) and hmac.compare_digest(given, STATUS_TOKEN.encode())


def _require_admin(request) -> None:
    """配置读写一律要求 Bearer 令牌；未配置令牌时直接关闭（fail-closed）。
    不再依赖 request.client.host——反向代理下它不可信。"""
    if not STATUS_TOKEN:
        raise HTTPException(403, "未配置 STATUS_TOKEN，配置接口已关闭（在 unit 里设置环境变量后重启）")
    given = _bearer(request)
    if not given or not hmac.compare_digest(given, STATUS_TOKEN.encode()):
        client = request.client.host if request.client else "-"
        print(f"[cfg] 拒绝配置请求 ip={client} token_len={len(given)}", flush=True)
        raise HTTPException(403, "令牌不正确")


@app.get("/api/config")
def get_config(request: Request):
    _require_admin(request)
    cfg = load_config()
    out = []
    for sv in cfg.get("services", []):
        d = {k: sv[k] for k in ("name", "base", "note", "metrics") if k in sv}
        d["has_key"] = bool(sv.get("api_key"))
        out.append(d)
    return {"title": cfg.get("title", "模型服务状态"),
            "port": cfg.get("port", 8083), "refresh": cfg.get("refresh", 5),
            "models_ttl": cfg.get("models_ttl", 1800), "balance_ttl": cfg.get("balance_ttl", 600),
            "services": out}


@app.post("/api/admin/restart")
def restart_service(request: Request):
    """重启面板服务（改端口后生效）；--no-block 立即返回，前端再跳新端口"""
    _require_admin(request)
    subprocess.Popen(["systemctl", "restart", "--no-block", "model-status"])
    return {"ok": True}


@app.put("/api/config")
def put_config(payload: dict, request: Request):
    _require_admin(request)
    cfg = _validate_config(payload)
    old = load_config()
    old_by = {(o.get("name"), o.get("base")): o for o in old.get("services", []) if isinstance(o, dict)}
    for item in cfg["services"]:
        o = old_by.get((item.get("name"), item["base"]))
        if not o:
            continue
        # 前端配置弹窗只提交 name/base/note/metrics，detail/gpu/api_key 要按旧配置继承，避免保存后丢字段
        if not item.get("api_key") and o.get("api_key"):
            item["api_key"] = o["api_key"]
        if not item.get("detail") and o.get("detail"):
            item["detail"] = o["detail"]
        if item.get("gpu") is None and o.get("gpu") is not None:
            item["gpu"] = o["gpu"]
        for k in ("group", "kind"):
            if not item.get(k) and o.get(k):
                item[k] = o[k]
    tmp = CONFIG.with_suffix(".tmp")
    data = json.dumps(cfg, ensure_ascii=False, indent=2).encode()
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)
    os.chmod(CONFIG, 0o600)
    _last.clear()
    return {"ok": True}
