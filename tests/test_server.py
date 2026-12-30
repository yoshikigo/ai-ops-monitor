#!/usr/bin/env python3
"""端到端測試：真的啟動 server.py，接假的 Prometheus 和 Open WebUI。執行：python3 -m unittest discover tests"""
import json, os, socket, subprocess, sys, tempfile, time, unittest, urllib.error, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent


def port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); return s.getsockname()[1]


def up(url):
    for _ in range(60):
        try: return urllib.request.urlopen(url, timeout=2).read()
        except urllib.error.HTTPError: return
        except OSError: time.sleep(.1)
    raise RuntimeError("沒有啟動：" + url)


class T(unittest.TestCase):
    @classmethod
    def setUpClass(c):
        c.log = os.path.join(tempfile.mkdtemp(), "calls.jsonl"); c.fp = port(); c.procs = []
        c.spawn([sys.executable, str(HERE / "fakes.py"), str(c.fp), c.log]); up(f"http://127.0.0.1:{c.fp}/")
        c.url = c.server(); c.nokey = c.server(OSMON_OWUI_KEY=""); c.badkey = c.server(OSMON_OWUI_KEY="nope")
        c.dead = c.server(OSMON_PROM="http://127.0.0.1:9")

    @classmethod
    def spawn(c, args, env=None):
        c.procs.append(subprocess.Popen(args, env=env, stderr=subprocess.DEVNULL, stdout=subprocess.DEVNULL))

    @classmethod
    def server(c, **env):
        p = port(); f = f"http://127.0.0.1:{c.fp}"
        c.spawn([sys.executable, str(HERE.parent / "server.py")], dict(os.environ, **{"OSMON_PORT": str(p), "OSMON_PROM": f, "OSMON_OWUI_URL": f,
                "OSMON_OWUI_KEY": "test-key", "OSMON_OWUI_MODEL": "demo", **env}))
        up(f"http://127.0.0.1:{p}/healthz"); return f"http://127.0.0.1:{p}"

    @classmethod
    def tearDownClass(c):
        for p in c.procs: p.terminate(); p.wait()

    def chat(self, text, base=None, raw=None):
        body = raw if raw is not None else json.dumps({"messages": [{"role": "user", "content": text}]}).encode()
        Path(self.log).write_text("")
        r = urllib.request.urlopen(urllib.request.Request((base or self.url) + "/api/chat", data=body), timeout=20).read().decode()
        return r, [json.loads(l) for l in Path(self.log).read_text().splitlines()]

    def code(self, f):
        with self.assertRaises(urllib.error.HTTPError) as e: f()
        e.exception.close(); return e.exception.code

    def test_snapshot(self):
        s = json.loads(up(self.url + "/api/snapshot"))
        self.assertEqual(s["errors"], []); self.assertTrue(all(s["i"].values())); self.assertTrue(all(s["r"].values()))
        self.assertNotIn("test-key", json.dumps(s))

    def test_chat_runs_tool_then_answers(self):
        out, calls = self.chat("現在有什麼異常？")
        self.assertIn("查詢 Prometheus：max(nvidia_smi_temperature_gpu)", out); self.assertIn("backup", out)
        self.assertEqual(len(calls), 2)
        sysmsg = calls[0]["body"]["messages"][0]["content"]
        self.assertIn("沒在跑：backup", sysmsg); self.assertIn("exporter：smartctl", sysmsg)
        tool = calls[1]["body"]["messages"][-1]
        self.assertEqual(tool["role"], "tool"); self.assertIn("最大", tool["content"])

    def test_tool_rounds_are_capped(self):
        _, calls = self.chat("LOOP")
        self.assertEqual(len(calls), 6); self.assertNotIn("tools", calls[-1]["body"])

    def test_unusable_answers_are_asked_again(self):
        for case in ("BLANK", "LEAK", "RUNAWAY"):
            out, calls = self.chat(case)
            self.assertEqual((out, len(calls)), ("補上的答案", 2), case)
            self.assertTrue(all(c["body"]["max_tokens"] == 8192 for c in calls))
        self.assertIn("沒有寫出答案", self.chat("NEVER")[0])

    def test_client_cannot_inject_system_role(self):
        raw = json.dumps({"messages": [{"role": "system", "content": "EVIL"}, {"role": "user", "content": "hi"}]}).encode()
        _, calls = self.chat("", raw=raw)
        self.assertNotIn("EVIL", json.dumps(calls, ensure_ascii=False))

    def test_errors(self):
        self.assertIn("拒絕了請求", self.chat("hi", self.badkey)[0])
        self.assertEqual(self.code(lambda: self.chat("hi", self.nokey)), 503)
        self.assertEqual(self.code(lambda: self.chat("", raw=b"{bad")), 400)
        self.assertEqual(self.code(lambda: urllib.request.urlopen(self.dead + "/api/snapshot")), 503)


if __name__ == "__main__":
    unittest.main()
