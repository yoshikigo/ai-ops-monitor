#!/usr/bin/env python3
"""evals/ 的測試：真的 Prometheus + 照劇本回答的假模型。

  PROM_DIR=~/prometheus-3.8.1.linux-amd64 python3 -m unittest discover tests
找不到 prometheus 就跳過。
"""
import json, os, shutil, subprocess, sys, tempfile, threading, unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROM = os.environ.get("PROM_DIR", "")
sys.path.insert(0, str(ROOT / "evals"))
from scenarios import CAUSES, SCENARIOS

CPU = 'topk(1, max_over_time(rate(podman_container_cpu_seconds_total[5m])[24h:5m]))'
MEM = 'topk(1, podman_container_mem_usage_bytes - podman_container_mem_usage_bytes offset 20h)'
QUERY = {"最高幾度": ('max(nvidia_smi_temperature_gpu{uuid="a"})', "24h"), "突然增加": ('node_filesystem_avail_bytes{mountpoint="/data"}', "24h"),
         "吃掉的": (CPU, None), "一直增加": (MEM, None)}
seen = []


class Model(BaseHTTPRequestHandler):
    """good：查對指標，把看到的資料原文當答案，所以重點對不對取決於 Prometheus 真的算出什麼。lazy：不查，一律說沒有異常。"""
    def log_message(self, *a): pass

    def do_POST(self):
        b = json.loads(self.rfile.read(int(self.headers["Content-Length"]))); seen.append(b); m = b["messages"]
        ctx, ask, last = m[0]["content"], m[1]["content"].split("\n")[0], m[-1]
        q = next((v for k, v in QUERY.items() if k in ask), None)
        if b["model"] == "lazy":
            msg = {"content": "看起來都正常。\n結論代碼：none"}
        elif q and last["role"] == "user":
            msg = {"content": "", "tool_calls": [{"id": "1", "type": "function", "function": {"name": "query_prometheus",
                   "arguments": json.dumps({"query": q[0], **({"range": q[1]} if q[1] else {})})}}]}
        else:
            msg = {"content": (last["content"] + "\n突然增加" if q else ctx) + f"\n**結論代碼：{self.cause(ctx, ask)}**"}
        out = json.dumps({"choices": [{"message": msg}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(out))); self.end_headers(); self.wfile.write(out)

    @staticmethod
    def cause(ctx, ask):
        for k, c in (("最高幾度", "gpu_hot"), ("突然", "disk_full"), ("吃掉的", "cpu"), ("一直增加", "memory"), ("壞了", "exporter_down"),
                     ("沒有回應", "llm_errors"), ("幾個連線", "no_data")):
            if k in ask: return c
        if "回應時間" in ask: return "none" if "生成請求 3 次" in ctx else "llm_slow"
        return "gpu_hot" if "，88°C" in ctx else "none" if "沒在跑：無" in ctx else "container_down"


@unittest.skipUnless(shutil.which("prometheus", path=os.path.expanduser(PROM) or None), "沒有 prometheus，用 PROM_DIR 指定")
class EvalTest(unittest.TestCase):
    @classmethod
    def setUpClass(c):
        c.http = ThreadingHTTPServer(("127.0.0.1", 0), Model); threading.Thread(target=c.http.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(c): c.http.shutdown(); c.http.server_close()

    def run_eval(self, model, *args, url=None):
        seen.clear()
        with tempfile.TemporaryDirectory() as out:
            p = subprocess.run([sys.executable, str(ROOT / "evals/run_eval.py"), "--out", out, "--runs", "1", *(["--prom-dir", PROM] if PROM else []), *args],
                               capture_output=True, text=True, env=dict(os.environ, OSMON_OWUI_URL=url or f"http://127.0.0.1:{self.http.server_port}",
                                                                         OSMON_OWUI_KEY="k", OSMON_OWUI_MODEL=model))
            f = list(Path(out).glob("*.json"))
            return p, {r["scenario"]: r for r in json.loads(f[0].read_text())["rows"]} if f else {}

    def test_good_model_passes_every_scenario(self):
        p, rows = self.run_eval("good")
        self.assertEqual(p.returncode, 0, p.stderr); self.assertEqual(len(rows), len(SCENARIOS))
        self.assertEqual([(k, r["calls"], r["answer"][-1500:]) for k, r in rows.items() if not r["pass"]], [])

    def test_lazy_model_only_passes_when_nothing_is_wrong(self):
        _, rows = self.run_eval("lazy")
        self.assertEqual({k for k, r in rows.items() if r["pass"]}, {"healthy", "llm-slow-too-few"})
        self.assertFalse(rows["disk-jump"]["query"])

    def test_healthy_world_has_no_alarms(self):
        self.run_eval("good", "--only", "healthy")
        ctx = seen[0]["messages"][0]["content"]
        for s in ("exporter：無", "沒在跑：無", "unhealthy：無", "非 2xx 0 次", "丟棄 0 筆", "SMART：nvme0 正常"): self.assertIn(s, ctx)
        self.assertNotIn("查詢失敗（", ctx)

    def test_extra_text_is_only_in_the_variant(self):
        p, _ = self.run_eval("good", "--only", "healthy", "--extra", str(ROOT / "evals/metrics.md"))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(["可以查的指標" in b["messages"][0]["content"] for b in seen], [False, True])
        self.assertIn("node_cpu_seconds_total{mode}", seen[1]["messages"][0]["content"]); self.assertIn("情境太少", p.stdout)

    def test_unreachable_model_is_an_error_not_a_wrong_answer(self):
        p, rows = self.run_eval("good", "--only", "healthy", url="http://127.0.0.1:9")
        self.assertNotEqual(p.returncode, 0); self.assertIn("連不到", rows["healthy"]["error"])

    def test_causes_are_known(self):
        self.assertTrue(all(s["cause"] in CAUSES for s in SCENARIOS))


if __name__ == "__main__":
    unittest.main()
