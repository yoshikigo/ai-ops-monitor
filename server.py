#!/usr/bin/env python3
"""Linux 主機監控：讀 Prometheus（主機、GPU、Ollama、Langfuse、容器），提供 index.html、/api/snapshot、/api/chat。

環境變數：
  OSMON_PORT (8462)  OSMON_BIND (127.0.0.1)
  OSMON_PROM (http://127.0.0.1:9090)  OSMON_CACHE (10) 秒
  OSMON_LINKS  頁面上的捷徑，格式 "名稱=網址,名稱=網址"
  OSMON_OWUI_URL (http://127.0.0.1:8787)  OSMON_OWUI_KEY  OSMON_OWUI_MODEL
    設了 KEY 和 MODEL 才會開啟旁邊的聊天面板
  OSMON_MAX_TOKENS (8192)  每次生成的上限。沒有上限時，模型停不下來會寫滿整個 context，卡住 GPU 好幾分鐘
  OSMON_CHAT_TOOLS (1)  讓聊天模型可以呼叫 query_prometheus 查歷史（0 = 只看頁面快照）

`server.py --check` 只測試 Prometheus 查詢，印出摘要後結束。
"""
import datetime as dt
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).resolve().parent
E = os.environ.get
PROM = E("OSMON_PROM", "http://127.0.0.1:9090").rstrip("/")
CACHE_S = int(E("OSMON_CACHE", "10"))
OWUI_URL = E("OSMON_OWUI_URL", "http://127.0.0.1:8787").rstrip("/")
OWUI_KEY = E("OSMON_OWUI_KEY", "")
OWUI_MODEL = E("OSMON_OWUI_MODEL", "")
MAX_TOKENS = int(E("OSMON_MAX_TOKENS", "8192"))
CHAT_ON = bool(OWUI_KEY and OWUI_MODEL)
LINKS = [l.split("=", 1) for l in E("OSMON_LINKS", "").split(",") if "=" in l]

FS = 'fstype!~"tmpfs|devtmpfs|overlay|squashfs|nsfs|ramfs|fuse.*",mountpoint!~"/run/.*|/var/lib/containers/.*|/boot.*"'
CORES = 'scalar(count(count by (cpu) (node_cpu_seconds_total{job="node"})))'
GEN = 'endpoint=~"/api/chat|/api/generate|/v1/chat/completions|/v1/completions"'
GPU = ' * on(uuid) group_left(name) nvidia_smi_gpu_info'

# 名稱 → PromQL（即時值）。指標名稱照 Grafana 現有儀表板（host-podman、ollama-ps、llm-traces、Nvidia GPU Metrics）
INSTANT = {
    "cpu": '100 - avg(rate(node_cpu_seconds_total{job="node",mode="idle"}[2m])) * 100',
    "cores": f'count(count by (cpu) (node_cpu_seconds_total{{job="node"}}))',
    "load": 'label_replace(node_load1,"w","1","","") or label_replace(node_load5,"w","5","","") or label_replace(node_load15,"w","15","","")',
    "cputemp": 'max(node_hwmon_temp_celsius{chip="platform_coretemp_0",sensor="temp1"})',
    "throttle": 'sum(increase(node_cpu_package_throttles_total[1h])) or vector(0)',
    "mem_total": 'node_memory_MemTotal_bytes', "mem_avail": 'node_memory_MemAvailable_bytes',
    "swap_total": 'node_memory_SwapTotal_bytes', "swap_free": 'node_memory_SwapFree_bytes',
    "boot": 'node_boot_time_seconds',
    "psi": 'label_replace(rate(node_pressure_cpu_waiting_seconds_total[5m]),"r","CPU","","") or label_replace(rate(node_pressure_memory_waiting_seconds_total[5m]),"r","記憶體","","") or label_replace(rate(node_pressure_io_waiting_seconds_total[5m]),"r","I/O","","")',
    "fs_size": f'max by (mountpoint) (node_filesystem_size_bytes{{{FS}}})',
    "fs_avail": f'max by (mountpoint) (node_filesystem_avail_bytes{{{FS}}})',
    "temps": 'max by (chip) (node_hwmon_temp_celsius{chip=~"platform_coretemp_0|nvme_nvme.*|i2c_.*|acpitz.*"})',
    "disk_r": 'sum by (device) (rate(node_disk_read_bytes_total{device!~"dm-.*|loop.*|zram.*"}[5m]))',
    "disk_w": 'sum by (device) (rate(node_disk_written_bytes_total{device!~"dm-.*|loop.*|zram.*"}[5m]))',
    "disk_busy": 'max by (device) (rate(node_disk_io_time_seconds_total{device!~"dm-.*|loop.*|zram.*"}[5m]))',
    "net_rx": 'sum by (device) (rate(node_network_receive_bytes_total{device!~"lo|veth.*|podman.*|cni.*"}[5m]))',
    "net_tx": 'sum by (device) (rate(node_network_transmit_bytes_total{device!~"lo|veth.*|podman.*|cni.*"}[5m]))',
    "smart_ok": 'max by (device) (smartctl_device_smart_status)',
    "smart_temp": 'max by (device) (smartctl_device_temperature{temperature_type="current"})',
    "smart_used": 'max by (device) (smartctl_device_percentage_used)',
    "up": 'max by (job) (up)',
    # GPU（每張卡用 uuid 對上名稱）
    "gpu_util": 'nvidia_smi_utilization_gpu_ratio' + GPU,
    "gpu_mem": 'nvidia_smi_memory_used_bytes' + GPU, "gpu_mem_total": 'nvidia_smi_memory_total_bytes' + GPU,
    "gpu_temp": 'nvidia_smi_temperature_gpu' + GPU, "gpu_power": 'nvidia_smi_power_draw_watts' + GPU,
    "gpu_limit": 'nvidia_smi_enforced_power_limit_watts' + GPU, "gpu_fan": 'nvidia_smi_fan_speed_ratio' + GPU,
    "gpu_pstate": 'nvidia_smi_pstate' + GPU,
    "gpu_thermal": '(nvidia_smi_clocks_event_reasons_hw_thermal_slowdown or nvidia_smi_clocks_event_reasons_sw_thermal_slowdown)' + GPU,
    "gpu_powercap": 'nvidia_smi_clocks_event_reasons_sw_power_cap' + GPU,
    "gpu_procs": 'max by (pid, name, kind, model, unit) (cuda_process_info)',
    # Ollama
    "ollama_up": 'max(ollama_up)',
    "models_vram": 'max by (model) (ollama_model_vram_bytes)', "models_size": 'max by (model) (ollama_model_size_bytes)',
    "models_ctx": 'max by (model) (ollama_model_context_length)', "models_exp": 'max by (model) (ollama_model_expires_seconds)',
    "req_caller": f'sum by (caller) (increase(ollama_proxy_requests_total{{{GEN}}}[1h]))',
    "tok_caller": 'sum by (caller) (increase(ollama_proxy_completion_tokens_total[1h]))',
    "ptok_caller": 'sum by (caller) (increase(ollama_proxy_prompt_tokens_total[1h]))',
    "err_1h": 'sum(increase(ollama_proxy_requests_total{status!~"2.."}[1h])) or vector(0)',
    "req_1h": f'sum(increase(ollama_proxy_requests_total{{{GEN}}}[1h])) or vector(0)',
    "tps_model": 'sum by (model) (increase(ollama_proxy_completion_tokens_total[1h])) / (sum by (model) (increase(ollama_proxy_eval_seconds_total[1h])) > 0)',
    "ttft_p95": 'histogram_quantile(0.95, sum by (le) (increase(ollama_proxy_ttft_seconds_bucket[1h])))',
    "inflight": 'sum by (caller) (ollama_proxy_inflight_requests)',
    "lf_up": 'max(ollama_proxy_langfuse_up)',
    "lf_sent": 'sum(increase(ollama_proxy_traces_exported_total[1h])) or vector(0)',
    "lf_drop": 'sum(increase(ollama_proxy_trace_dropped_total[1h])) or vector(0)',
    "lf_queue": 'max(ollama_proxy_trace_queue_length)',
    # 容器與服務
    "ct_state": 'max by (name, owner, image) (podman_container_state)',
    "ct_health": 'max by (name, owner) (podman_container_health)',
    "ct_cpu": f'max by (name, owner) (rate(podman_container_cpu_seconds_total[2m])) / {CORES}',
    "ct_mem": 'max by (name, owner) (podman_container_mem_usage_bytes)',
    "ct_started": 'max by (name, owner) (podman_container_started_seconds)',
    "svc_mem": 'topk(10, max by (unit) (systemd_unit_memory_bytes))',
    "svc_cpu": f'topk(10, max by (unit) (rate(systemd_unit_cpu_seconds_total[5m])) / {CORES})',
}
# 過去 1 小時（每分鐘一點）
RANGE = {
    "cpu": INSTANT["cpu"],
    "mem": '(1 - node_memory_MemAvailable_bytes / node_memory_MemTotal_bytes) * 100',
    "gpu_util": '100 * nvidia_smi_utilization_gpu_ratio' + GPU,
    "gpu_temp": INSTANT["gpu_temp"],
    "tokens": 'sum(rate(ollama_proxy_completion_tokens_total[2m])) or vector(0)',
    "net": 'sum(rate(node_network_receive_bytes_total{device!~"lo|veth.*|podman.*|cni.*"}[2m])) + sum(rate(node_network_transmit_bytes_total{device!~"lo|veth.*|podman.*|cni.*"}[2m]))',
}


def prom(path, **q):
    url = f"{PROM}/api/v1/{path}?" + urllib.parse.urlencode(q)
    with urllib.request.urlopen(url, timeout=8) as r:
        d = json.load(r)
    if d.get("status") != "success":
        raise RuntimeError(d.get("error", "prometheus error"))
    return d["data"]["result"]


def num(v):
    try:
        f = float(v)
        return None if f != f or f in (float("inf"), float("-inf")) else f
    except (TypeError, ValueError):
        return None


def strip(m):
    return {k: v for k, v in m.items() if k not in ("__name__", "instance")}


def snapshot():
    now = time.time()
    errors = []

    def one(item):
        k, q = item
        try:
            return k, [{"m": strip(r["metric"]), "v": num(r["value"][1])} for r in prom("query", query=q, time=now)]
        except Exception as e:  # 單一查詢失敗不影響其他
            errors.append(k)
            return k, None

    def rng(item):
        k, q = item
        try:
            res = prom("query_range", query=q, start=now - 3600, end=now, step=60)
            return k, [{"m": strip(r["metric"]), "s": [[int(t), num(v)] for t, v in r["values"]]} for r in res]
        except Exception:
            errors.append("range:" + k)
            return k, None

    with ThreadPoolExecutor(8) as ex:
        inst = dict(ex.map(one, INSTANT.items()))
        ranges = dict(ex.map(rng, RANGE.items()))
    if all(v is None for v in inst.values()):
        raise RuntimeError("Prometheus 查不到任何資料")
    return {"t": now, "i": inst, "r": ranges, "errors": sorted(errors),
            "links": [{"name": n, "url": u} for n, u in LINKS],
            "chat": {"on": CHAT_ON, "model": OWUI_MODEL if CHAT_ON else None, "tools": bool(CHAT_ON and CHAT_TOOLS)},
            "generated": dt.datetime.now().astimezone().isoformat(timespec="seconds")}


_cache, _lock = [0.0, None], threading.Lock()


def cached():
    with _lock:
        if _cache[1] and time.monotonic() - _cache[0] < CACHE_S:
            return _cache[1]
    body = json.dumps(snapshot(), ensure_ascii=False).encode()
    with _lock:
        _cache[:] = [time.monotonic(), body]
    return body


# ---------- 給模型看的文字摘要 ----------
def gb(b):
    return "—" if b is None else f"{b / 2**30:.1f} GB"


def first(v, default=None):
    return v[0]["v"] if v else default


def context():
    s = json.loads(cached())
    i = s["i"]
    by = lambda k, lab: {r["m"].get(lab, ""): r["v"] for r in (i.get(k) or [])}
    L = [f"主機即時狀態（{s['generated']}，來源 Prometheus）。"]
    mt, ma = first(i["mem_total"]), first(i["mem_avail"])
    st, sf = first(i["swap_total"]), first(i["swap_free"])
    L.append(f"CPU {first(i['cpu'], 0):.0f}%（{first(i['cores'], 0):.0f} 執行緒），負載 " +
             "/".join(f"{v:.2f}" for v in by("load", "w").values() if v is not None) +
             f"，封裝溫度 {first(i['cputemp'], 0):.0f}°C，過去 1 小時封裝降頻 {first(i['throttle'], 0):.0f} 次。")
    if mt and ma is not None:
        L.append(f"記憶體 {gb(mt - ma)} / {gb(mt)}；swap {gb((st or 0) - (sf or 0))} / {gb(st)}。")
    psi = by("psi", "r")
    if psi:
        L.append("PSI 等待比例（5 分鐘）：" + "、".join(f"{k} {v * 100:.1f}%" for k, v in psi.items() if v is not None))
    size, av = by("fs_size", "mountpoint"), by("fs_avail", "mountpoint")
    L.append("檔案系統：" + "、".join(f"{m} 剩 {gb(av.get(m))}（{(1 - (av.get(m) or 0) / sz) * 100:.0f}% 已用）" for m, sz in size.items() if sz))
    L.append("溫度：" + "、".join(f"{k} {v:.0f}°C" for k, v in by("temps", "chip").items() if v is not None))
    down = [k for k, v in by("up", "job").items() if v == 0]
    L.append("Prometheus 抓不到的 exporter：" + ("、".join(down) if down else "無"))
    smart = by("smart_ok", "device")
    if smart:
        L.append("SMART：" + "、".join(f"{d} {'正常' if v == 1 else '異常'}" for d, v in smart.items()))
    for r in i.get("gpu_util") or []:
        n = r["m"].get("name", "GPU")
        g = lambda k: next((x["v"] for x in (i.get(k) or []) if x["m"].get("name") == n), None)
        L.append(f"GPU {n}：使用率 {r['v'] * 100:.0f}%，VRAM {gb(g('gpu_mem'))} / {gb(g('gpu_mem_total'))}，"
                 f"{(g('gpu_temp') or 0):.0f}°C，{(g('gpu_power') or 0):.0f}W / {(g('gpu_limit') or 0):.0f}W，"
                 f"溫度降頻 {'是' if g('gpu_thermal') else '否'}，功耗上限降頻 {'是' if g('gpu_powercap') else '否'}。")
    if not i.get("gpu_util"):
        L.append("GPU：nvidia exporter 沒有資料（可能驅動升級後還沒重開機）。")
    procs = i.get("gpu_procs") or []
    if procs:
        L.append("GPU 上的程式：" + "、".join(f"{p['m'].get('name') or p['m'].get('kind')}（{p['m'].get('unit', '')}）" for p in procs))
    L.append(f"Ollama {'正常' if first(i['ollama_up']) == 1 else '沒有回應'}；已載入：" +
             ("、".join(f"{m}（VRAM {gb(v)}）" for m, v in by("models_vram", "model").items()) or "無"))
    L.append(f"過去 1 小時：生成請求 {first(i['req_1h'], 0):.0f} 次，非 2xx {first(i['err_1h'], 0):.0f} 次，TTFT p95 "
             f"{(first(i['ttft_p95']) or 0):.1f} 秒；依呼叫者：" +
             "、".join(f"{c or '(舊 proxy)'} {v:.0f} 次" for c, v in by("req_caller", "caller").items() if v))
    tps = by("tps_model", "model")
    if tps:
        L.append("生成速度（1 小時平均）：" + "、".join(f"{m} {v:.1f} tok/s" for m, v in tps.items() if v))
    L.append(f"Langfuse {'正常' if first(i['lf_up']) == 1 else '異常'}，1 小時送出 {first(i['lf_sent'], 0):.0f} 筆、丟棄 {first(i['lf_drop'], 0):.0f} 筆。")
    cts = i.get("ct_state") or []
    bad = [c["m"].get("name") for c in cts if c["v"] != 2]
    unh = [c["m"].get("name") for c in (i.get("ct_health") or []) if c["v"] == 1]
    L.append(f"容器 {len(cts)} 個，執行中 {len(cts) - len(bad)}；沒在跑：{'、'.join(bad) or '無'}；unhealthy：{'、'.join(unh) or '無'}。")
    top = sorted((c for c in (i.get("ct_cpu") or []) if c["v"]), key=lambda c: -c["v"])[:5]
    if top:
        L.append("容器 CPU 前五（佔整台）：" + "、".join(f"{c['m'].get('name')} {c['v'] * 100:.1f}%" for c in top))
    topm = sorted((c for c in (i.get("ct_mem") or []) if c["v"]), key=lambda c: -c["v"])[:5]
    if topm:
        L.append("容器記憶體前五：" + "、".join(f"{c['m'].get('name')} {gb(c['v'])}" for c in topm))
    if s["errors"]:
        L.append("這些查詢失敗（沒有資料）：" + "、".join(s["errors"]))
    return "\n".join(L)


SYSTEM = """你是這台 Linux 主機的維運助手，嵌在主機監控頁面旁邊。用繁體中文（台灣用語）回答，簡短直接。
只根據下面的即時狀態回答；沒有的資料就說沒有，不要猜數字。發現異常要明講，並給可以直接貼到終端機的下一步指令
（systemctl --user / journalctl / podman / nvidia-smi 等）。
異常門檻：GPU >83°C；磁碟剩 <10%；CPU 持續 >90%；記憶體可用 <10%；PSI >20%；TTFT p95 >5 秒（1 小時內至少 10 次請求才算，太少時 p95 只是最慢那一次）；容器沒在跑或 unhealthy；exporter down；Langfuse 異常或有丟棄。

{ctx}"""


# ---------- 聊天：由這個服務自己提供查 Prometheus 的工具並執行（不經過 Open WebUI 的 MCP） ----------
CHAT_TOOLS = E("OSMON_CHAT_TOOLS", "1") != "0"
STATUS, ERR = "\x1e", "\x15"  # 給前端的控制字元：狀態行、錯誤結尾
TOOLS = [{"type": "function", "function": {
    "name": "query_prometheus",
    "description": "查這台主機的 Prometheus。只給 query 是即時值；給 range（例如 6h、24h、7d）就回傳這段時間每條序列的最小、平均、最大、最新值與幾個取樣點。指標名稱照系統提示裡的目錄。",
    "parameters": {"type": "object", "required": ["query"], "properties": {
        "query": {"type": "string", "description": "PromQL，先在 PromQL 裡聚合（sum/avg/max by、topk），避免回傳太多序列"},
        "range": {"type": "string", "description": "可省略。例如 1h、6h、24h、7d"},
        "step": {"type": "string", "description": "可省略。例如 1m、5m、1h"}}}}}]
DUR = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def secs(t, default):
    try:
        return int(float(t[:-1]) * DUR[t[-1]]) if t and t[-1] in DUR else int(t) if t else default
    except (ValueError, KeyError):
        return default


def run_tool(name, args):
    if name != "query_prometheus" or not args.get("query"):
        return "錯誤：只有 query_prometheus，而且要給 query"
    q, now = str(args["query"])[:2000], time.time()
    try:
        if args.get("range"):
            span = min(secs(str(args["range"]), 3600), 30 * 86400)
            step = max(secs(str(args.get("step") or ""), max(span // 120, 15)), span // 1000, 15)
            res = prom("query_range", query=q, start=now - span, end=now, step=step)
            lines = []
            for r in res[:25]:
                pts = [(int(t), num(v)) for t, v in r["values"] if num(v) is not None]
                if not pts:
                    continue
                vs = [v for _, v in pts]
                samp = pts[:: max(len(pts) // 8, 1)][-8:]
                lines.append(f"{json.dumps(strip(r['metric']), ensure_ascii=False)} 最小 {min(vs):.4g} 平均 {sum(vs) / len(vs):.4g} "
                             f"最大 {max(vs):.4g}（{dt.datetime.fromtimestamp(pts[vs.index(max(vs))][0]).astimezone():%m-%d %H:%M}）最新 {vs[-1]:.4g}；取樣 "
                             + "、".join(f"{dt.datetime.fromtimestamp(t).astimezone():%m-%d %H:%M}={v:.4g}" for t, v in samp))
            more = f"（還有 {len(res) - 25} 條沒列出）" if len(res) > 25 else ""
            return (f"範圍 {args['range']}，step {step}s，{len(res)} 條序列{more}\n" + "\n".join(lines)) if lines else "沒有資料"
        res = prom("query", query=q, time=now)
        if not res:
            return "沒有資料"
        lines = [f"{json.dumps(strip(r['metric']), ensure_ascii=False)} {r['value'][1]}" for r in res[:40]]
        return "\n".join(lines) + (f"\n（還有 {len(res) - 40} 條沒列出）" if len(res) > 40 else "")
    except urllib.error.HTTPError as e:
        return f"PromQL 錯誤：{e.read()[:300].decode('utf-8', 'replace')}"
    except Exception as e:
        return f"查詢失敗：{e}"


FINAL = "查詢次數已經用完，不能再呼叫工具。現在就用上面已經查到的資料，直接用文字回答我最初的問題（包含問題裡要求的格式）；還不確定的地方就說不確定。"


def owui(payload):
    req = urllib.request.Request(OWUI_URL + "/api/chat/completions", data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + OWUI_KEY, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        d = json.load(r)
    ch = (d.get("choices") or [{}])[0]
    return ch.get("message") or {}, ch.get("finish_reason")


class H(BaseHTTPRequestHandler):
    server_version = "os-monitor"

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def jerr(self, code, msg):
        self.send(code, json.dumps({"error": msg}, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        p = urlparse(self.path).path
        if p in ("/", "/index.html"):
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        if p == "/healthz":
            return self.send(200, b"ok", "text/plain")
        if p == "/api/snapshot":
            try:
                return self.send(200, cached(), "application/json; charset=utf-8")
            except Exception as e:
                self.log_error("snapshot failed: %r", e)
                return self.jerr(503, "Prometheus 暫時連不上")
        self.send(404, b"not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path != "/api/chat":
            return self.send(404, b"not found", "text/plain")
        if not CHAT_ON:
            return self.jerr(503, "聊天還沒設定（install.sh 會問 Open WebUI 的 API key）")
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 64_000:
            return self.send(413, b"too large", "text/plain")
        try:
            req = json.loads(self.rfile.read(n))
            msgs = [{"role": m["role"], "content": str(m["content"])[:4000]} for m in req.get("messages", [])
                    if m.get("role") in ("user", "assistant")][-20:]
            assert msgs and msgs[-1]["role"] == "user"
        except Exception:
            return self.send(400, b"bad request", "text/plain")
        try:
            sysmsg = SYSTEM.format(ctx=context())
        except Exception as e:
            self.log_error("chat context failed: %r", e)
            return self.jerr(503, "Prometheus 暫時連不上")
        sysmsg += f"\n\n現在時間：{dt.datetime.now().astimezone().isoformat(timespec='seconds')}。" + (
            "需要上面摘要以外的資料（歷史、其他指標）時，呼叫 query_prometheus 查；查不到就說查不到。" if CHAT_TOOLS else "")
        convo = [{"role": "system", "content": sysmsg}] + msgs
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        out = lambda t: (self.wfile.write(t.encode()), self.wfile.flush())
        try:
            rounds = final = 0  # 最多 5 輪查詢，再要求作答；答案是空的或漏出工具語法就再要一次
            while final < 2:
                if rounds >= 5 or final:
                    final += 1
                    if convo[-1]["content"] != FINAL:
                        convo.append({"role": "user", "content": FINAL})
                payload = {"model": OWUI_MODEL, "stream": False, "max_tokens": MAX_TOKENS, "messages": convo}
                if CHAT_TOOLS and not final:
                    payload["tools"] = TOOLS
                try:
                    msg, why = owui(payload)
                except urllib.error.HTTPError as e:
                    self.log_error("open webui %s: %s", e.code, e.read()[:300])
                    return out(STATUS + ("Open WebUI 拒絕了請求（API key 失效？）" if e.code in (401, 403) else f"Open WebUI 回應 {e.code}") + "\n" + ERR)
                except Exception as e:
                    self.log_error("open webui failed: %r", e)
                    slow = isinstance(getattr(e, "reason", e), TimeoutError)
                    return out(STATUS + ("Open WebUI 超過 5 分鐘沒有回應（GPU 可能在忙）" if slow else "連不到 Open WebUI") + "\n" + ERR)
                calls = msg.get("tool_calls") or []
                if final or not calls:
                    text = msg.get("content") or ""
                    if text.strip() and "<tool_call" not in text and why != "length":
                        return out(text)
                    self.log_error("no usable answer: finish_reason=%s keys=%s content=%r", why, sorted(msg), text[:200])
                    rounds = 5
                    continue
                rounds += 1
                convo.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
                for c in calls:
                    f = c.get("function") or {}
                    args = f.get("arguments") or {}
                    if isinstance(args, str):
                        try:
                            args = json.loads(args or "{}")
                        except ValueError:
                            args = {}
                    out(STATUS + f"查詢 Prometheus：{str(args.get('query', ''))[:120]}\n")
                    res = run_tool(f.get("name"), args)
                    convo.append({"role": "tool", "tool_call_id": c.get("id", ""), "name": f.get("name"), "content": res})
            out(STATUS + f"模型查完資料卻沒有寫出答案（finish_reason={why}），請再問一次\n" + ERR)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, fmt, *a):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % a))


if __name__ == "__main__":
    if "--check" in sys.argv:
        s = snapshot()
        ok = sum(1 for v in s["i"].values() if v)
        print(f"OK：{ok}/{len(INSTANT)} 個查詢有資料" + (f"；失敗或沒資料：{', '.join(s['errors'])}" if s["errors"] else ""))
        print(context())
        sys.exit(0)
    addr = (E("OSMON_BIND", "127.0.0.1"), int(E("OSMON_PORT", "8462")))
    print(f"os-monitor on http://{addr[0]}:{addr[1]}", flush=True)
    ThreadingHTTPServer(addr, H).serve_forever()
