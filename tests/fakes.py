#!/usr/bin/env python3
"""假 Prometheus + 假 Open WebUI，給測試和截圖用。數字都是編的。

  python3 tests/fakes.py <port> [log.jsonl]
"""
import json, math, sys, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from server import FINAL, INSTANT, RANGE

G = 2**30
A, B = {"name": "GPU A 24GB", "uuid": "a"}, {"name": "GPU B 12GB", "uuid": "b"}
CT = ["prometheus", "grafana", "open-webui", "langfuse", "ollama-proxy", "postgres", "nginx", "backup"]
two = lambda a, b: [(A, a), (B, b)]
DATA = {
    "cpu": 23, "cores": 16, "load": [({"w": "1"}, 2.4), ({"w": "5"}, 2.1), ({"w": "15"}, 1.8)], "cputemp": 58, "throttle": 0,
    "mem_total": 64 * G, "mem_avail": 38 * G, "swap_total": 8 * G, "swap_free": 8 * G, "boot": time.time() - 9 * 86400,
    "psi": [({"r": "CPU"}, .012), ({"r": "記憶體"}, 0), ({"r": "I/O"}, .034)],
    "fs_size": [({"mountpoint": "/"}, 930 * G), ({"mountpoint": "/data"}, 3700 * G)],
    "fs_avail": [({"mountpoint": "/"}, 410 * G), ({"mountpoint": "/data"}, 240 * G)],
    "temps": [({"chip": "platform_coretemp_0"}, 58), ({"chip": "nvme_nvme0"}, 44)],
    "disk_r": [({"device": "nvme0n1"}, 12e6)], "disk_w": [({"device": "nvme0n1"}, 5e6)], "disk_busy": [({"device": "nvme0n1"}, .08)],
    "net_rx": [({"device": "eth0"}, 3.1e6)], "net_tx": [({"device": "eth0"}, 9e5)],
    "smart_ok": [({"device": "nvme0"}, 1)], "smart_temp": [({"device": "nvme0"}, 44)], "smart_used": [({"device": "nvme0"}, 6)],
    "up": [({"job": j}, 1) for j in ("node", "nvidia", "ollama", "podman")] + [({"job": "smartctl"}, 0)],
    "gpu_util": two(.71, .18), "gpu_mem": two(21 * G, 7 * G), "gpu_mem_total": two(24 * G, 12 * G), "gpu_temp": two(86, 61),
    "gpu_power": two(290, 120), "gpu_limit": two(350, 300), "gpu_fan": two(.72, .4), "gpu_pstate": two(2, 2),
    "gpu_thermal": two(0, 0), "gpu_powercap": two(0, 0),
    "gpu_procs": [({"pid": "4242", "name": "llama-server", "kind": "ollama", "model": "demo-35b", "unit": "ollama.service"}, 1)],
    "ollama_up": 1, "models_vram": [({"model": "demo-35b"}, 21 * G)], "models_size": [({"model": "demo-35b"}, 21 * G)],
    "models_ctx": [({"model": "demo-35b"}, 65536)], "models_exp": [({"model": "demo-35b"}, 1500)],
    "req_caller": [({"caller": "open-webui"}, 34), ({"caller": "agent"}, 12)], "tok_caller": [({"caller": "open-webui"}, 18400), ({"caller": "agent"}, 7200)],
    "ptok_caller": [({"caller": "open-webui"}, 91000), ({"caller": "agent"}, 40000)], "err_1h": 0, "req_1h": 46,
    "tps_model": [({"model": "demo-35b"}, 41.5)], "ttft_p95": 1.8, "inflight": [({"caller": "open-webui"}, 1)],
    "lf_up": 1, "lf_sent": 46, "lf_drop": 0, "lf_queue": 0,
    "ct_state": [({"name": n, "owner": "app", "image": "demo/" + n}, 5 if n == "backup" else 2) for n in CT],
    "ct_health": [({"name": n, "owner": "app"}, 0) for n in CT[:3]],
    "ct_cpu": [({"name": n, "owner": "app"}, .01 * (8 - i)) for i, n in enumerate(CT[:7])],
    "ct_mem": [({"name": n, "owner": "app"}, (8 - i) * .3 * G) for i, n in enumerate(CT[:7])],
    "ct_started": [({"name": n, "owner": "app"}, time.time() - 86400 * (i + 1)) for i, n in enumerate(CT[:7])],
    "svc_mem": [({"unit": "ollama.service"}, 6 * G)], "svc_cpu": [({"unit": "ollama.service"}, .05)],
}
LOG = sys.argv[2] if len(sys.argv) > 2 else None
Q2K, R2K = {q: k for k, q in INSTANT.items()}, {q: k for k, q in RANGE.items()}
WAVE = {"cpu": (23, 9), "mem": (41, 2), "tokens": (28, 16), "net": (4e6, 1.5e6)}


def vec(k):
    v = DATA.get(k, [])
    return v if isinstance(v, list) else [({}, v)]


class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def out(self, obj, code=200):
        b = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        u = urlparse(self.path); a = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/v1/query":
            rows = vec(Q2K[a["query"]]) if a["query"] in Q2K else [({"custom": "1"}, 42)]
            return self.out({"status": "success", "data": {"result": [{"metric": m, "value": [time.time(), str(v)]} for m, v in rows]}})
        if u.path == "/api/v1/query_range":
            s, e, st = float(a["start"]), float(a["end"]), int(a["step"]); k = R2K.get(a["query"])
            ser = {"gpu_util": [(A, 71, 15), (B, 18, 8)], "gpu_temp": [(A, 82, 4), (B, 60, 2)]}.get(k) or [({}, *WAVE.get(k, (70, 16)))]
            return self.out({"status": "success", "data": {"result": [{"metric": m, "values": [
                [t, str(round(c + w * math.sin((t - s) / 420 + i), 2))] for t in range(int(s), int(e) + 1, st)]} for i, (m, c, w) in enumerate(ser)]}})
        self.out({}, 404)

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if LOG:
            open(LOG, "a").write(json.dumps({"auth": self.headers.get("Authorization"), "body": body}, ensure_ascii=False) + "\n")
        if self.headers.get("Authorization") != "Bearer test-key":
            return self.out({"error": "bad key"}, 401)
        last = body["messages"][-1]
        ask = lambda q: self.out({"choices": [{"message": {"content": "", "tool_calls": [{"id": "c1", "type": "function", "function": {
            "name": "query_prometheus", "arguments": json.dumps({"query": q, "range": "24h"})}}]}}]})
        if "LOOP" in body["messages"][1]["content"] and "tools" in body:
            return ask("up")
        first = body["messages"][1]["content"]; answer = lambda t, why="stop": self.out({"choices": [{"message": {"content": t}, "finish_reason": why}]})
        if "BLANK" in first or "LEAK" in first or "RUNAWAY" in first:  # 第一次答壞，被要求作答後才答對
            if last["content"] == FINAL: return answer("補上的答案")
            return answer("", "stop") if "BLANK" in first else answer("<tool_call>query") if "LEAK" in first else answer("重複重複", "length")
        if "NEVER" in first: return answer("")
        if last["role"] == "user" and "tools" in body:
            return ask("max(nvidia_smi_temperature_gpu)")
        self.out({"choices": [{"message": {"content": "有三件事要看：GPU A 86°C，超過 83°C 門檻，過去 24 小時最高也在這附近。/data 只剩約 6%。容器 backup 沒在跑。\n\n先執行：\nsystemctl --user status backup"}}]})


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
