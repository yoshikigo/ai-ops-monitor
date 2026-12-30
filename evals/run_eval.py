#!/usr/bin/env python3
"""給監控助手考固定的故障情境：有沒有查對指標、說對原因。

  python3 evals/run_eval.py --prom-dir ~/prometheus-3.8.1.linux-amd64       每個情境跑 3 次
  python3 evals/run_eval.py ... --extra evals/metrics.md                    比較「提示多加這份文字」有沒有比較好
  python3 evals/run_eval.py ... --only disk-jump,gpu-hot-past --runs 5

模型用和正式服務相同的環境變數：OSMON_OWUI_URL、OSMON_OWUI_KEY、OSMON_OWUI_MODEL。
需要 prometheus 和 promtool 執行檔（PATH 裡，或用 --prom-dir 指定），會開在 127.0.0.1 的隨機 port，不碰正式的 Prometheus。

一題要通過，三項都要對：
  查詢  需要歷史資料的題目，真的查過該查的指標而且有拿到資料
  原因  最後的結論代碼正確（問題後面會附上全部代碼，所以比開放式作答容易一點）
  重點  答案裡有關鍵事實，例如哪個容器、最高幾度
"""
import argparse
import datetime as dt
import json
import os
import random
import re
import shutil
import socket
import statistics as st
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent)]
import server  # noqa: E402
from scenarios import CAUSES, SCENARIOS, openmetrics  # noqa: E402

MARK = "結論代碼"
SUFFIX = (f"\n\n回答最後另起一行，寫「{MARK}：」加上下面最符合的一個代碼：\n"
          + "\n".join(f"{k}（{v}）" for k, v in CAUSES.items()))


class Prom:
    """把一個情境的資料匯入暫存目錄，開一個真的 Prometheus。"""

    def __init__(self, bin_dir, changes):
        exe = {n: shutil.which(n, path=str(Path(bin_dir).expanduser()) if bin_dir else None) for n in ("prometheus", "promtool")}
        if not all(exe.values()):
            sys.exit("找不到 prometheus / promtool：從 https://prometheus.io/download/ 下載後用 --prom-dir 指定")
        self.proc, self.dir = None, tempfile.mkdtemp(prefix="osmon-eval-")
        try:
            self._start(exe, changes)
        except BaseException:
            self.close()
            raise

    def _start(self, exe, changes):
        d = Path(self.dir)
        with open(d / "data.om", "w", encoding="utf-8") as f:
            f.writelines(openmetrics(changes, time.time()))
        subprocess.run([exe["promtool"], "tsdb", "create-blocks-from", "openmetrics", "-q", str(d / "data.om"), str(d / "tsdb")],
                       check=True, stdout=subprocess.DEVNULL)
        (d / "data.om").unlink()
        (d / "prometheus.yml").write_text("scrape_configs: []\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.proc = subprocess.Popen([exe["prometheus"], f"--config.file={d / 'prometheus.yml'}", f"--storage.tsdb.path={d / 'tsdb'}",
                                      "--storage.tsdb.retention.time=10y", f"--web.listen-address=127.0.0.1:{port}"],
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                urllib.request.urlopen(self.url + "/-/ready", timeout=1).close()
                return
            except OSError:
                if self.proc.poll() is not None:
                    break
                time.sleep(0.1)
        raise RuntimeError("Prometheus 沒有啟動")

    def close(self):
        if self.proc:
            self.proc.terminate()
            self.proc.wait()
        shutil.rmtree(self.dir, ignore_errors=True)


class Chat:
    """在這個程序裡跑正式的 server.H，另外記下模型呼叫了哪些查詢。"""

    def __init__(self):
        self.calls, real, self.system = [], server.run_tool, server.SYSTEM

        def spy(name, args):
            out = real(name, args)
            self.calls.append({"query": str(args.get("query", "")), "range": args.get("range"),
                               "ok": not out.startswith(("沒有資料", "錯誤", "PromQL 錯誤", "查詢失敗"))})
            return out
        server.run_tool, server.CACHE_S = spy, 0
        server.H.log_message = lambda *_a: None
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=self.http.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.http.server_port}/api/chat"

    def ask(self, text, extra=""):
        self.calls.clear()
        # SYSTEM 之後會用 .format() 填值，附加的文字要先跳脫大括號
        server.SYSTEM = self.system + ("\n\n" + extra.replace("{", "{{").replace("}", "}}") if extra else "")
        body = json.dumps({"messages": [{"role": "user", "content": text}]}).encode()
        t0 = time.monotonic()
        with urllib.request.urlopen(urllib.request.Request(self.url, data=body), timeout=1800) as r:
            raw = r.read().decode()
        failed = raw.endswith(server.ERR)
        lines = raw.rstrip(server.ERR).split("\n")
        status = [x[1:] for x in lines if x.startswith(server.STATUS)]
        answer = "\n".join(x for x in lines if not x.startswith(server.STATUS)).strip()
        return {"answer": answer, "calls": list(self.calls), "seconds": round(time.monotonic() - t0, 1),
                "error": (status[-1] if failed and status else "模型回了空白答案") if failed or not answer else None}


def grade(sc, res):
    codes = re.findall(MARK + r"\W*([a-z_]+)", res["answer"])
    text = res["answer"].split(MARK)[0]
    needs = sc.get("needs")
    g = {"query": not needs or any(c["ok"] and re.search(needs, c["query"]) for c in res["calls"]),
         "cause": bool(codes) and codes[-1] == sc["cause"],
         "facts": all(re.search(f, text, re.I) for f in sc.get("facts", []))}
    return {**g, "code": codes[-1] if codes else None, "pass": all(g.values()) and not res["error"]}


def compare(rows, base, other, seed=0):
    """每個情境的通過率相減，再對情境做 bootstrap 估 95% 區間。"""
    rate = lambda s, v: st.fmean(r["pass"] for r in rows if r["scenario"] == s and r["variant"] == v)
    ids = list(dict.fromkeys(r["scenario"] for r in rows))
    d = [rate(s, other) - rate(s, base) for s in ids]
    rng = random.Random(seed)
    boot = sorted(st.fmean(rng.choices(d, k=len(d))) for _ in range(5000))
    lo, hi = boot[124], boot[4874]
    if len(ids) < 8:
        verdict = "情境太少，先不下結論"
    else:
        verdict = "有幫助，值得保留" if lo > 0 else "反而變差，建議拿掉" if hi < 0 else "看不出差別：先增加 --runs 或情境，再決定要不要留"
    return {"mean_diff": st.fmean(d), "ci95": [lo, hi], "verdict": verdict}


def report(meta, rows, variants, comp):
    L = ["# ai-ops-monitor eval", "", f"{meta['time']}｜模型 {meta['model']}｜每題 {meta['runs']} 次", "",
         "| 做法 | 通過 | 查對指標（需要查的題目） | 說對原因 | 有講到重點 | 平均秒數 | 連線或模型錯誤 |", "|---|--:|--:|--:|--:|--:|--:|"]
    frac = lambda xs: f"{sum(xs)}/{len(xs)}" if xs else "—"
    for v in variants:
        r = [x for x in rows if x["variant"] == v]
        L.append(f"| {v} | {frac([x['pass'] for x in r])} | {frac([x['query'] for x in r if x['needs']])} | "
                 f"{frac([x['cause'] for x in r])} | {frac([x['facts'] for x in r])} | "
                 f"{st.fmean(x['seconds'] for x in r):.1f} | {sum(bool(x['error']) for x in r)} |")
    L += ["", "| 情境 | 正確原因 | " + " | ".join(variants) + " | 答錯時的結論 |", "|---|---|" + "--:|" * len(variants) + "---|"]
    for s in dict.fromkeys(x["scenario"] for x in rows):
        r = [x for x in rows if x["scenario"] == s]
        wrong = sorted({x["error"] or x["code"] or "沒寫代碼" for x in r if x["error"] or not x["cause"]})
        L.append(f"| {s} | {r[0]['expected']} | " + " | ".join(frac([x["pass"] for x in r if x["variant"] == v]) for v in variants)
                 + f" | {'、'.join(wrong)} |")
    if comp:
        L += ["", f"**{variants[1]} 對 {variants[0]}：{comp['verdict']}**",
              f"通過率差 {comp['mean_diff'] * 100:+.0f} 個百分點（95% 區間 {comp['ci95'][0] * 100:+.0f} 到 {comp['ci95'][1] * 100:+.0f}）。"]
    return "\n".join(L) + "\n"


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--prom-dir", help="prometheus 和 promtool 所在的目錄")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--only", help="只跑這些情境，逗號分開")
    p.add_argument("--extra", help="加在系統提示後面的文字檔，會和原本的提示比較")
    p.add_argument("--out", default=str(HERE / "results"))
    p.add_argument("--list", action="store_true", help="列出情境後結束")
    a = p.parse_args()
    if a.list:
        for s in SCENARIOS:
            print(f"{s['id']:18} {s['cause']:15} {s['ask']}")
        return
    if a.runs < 1:
        p.error("--runs 至少是 1")
    want = set(a.only.split(",")) if a.only else {s["id"] for s in SCENARIOS}
    if want - {s["id"] for s in SCENARIOS}:
        p.error("沒有這些情境：" + "、".join(sorted(want - {s["id"] for s in SCENARIOS})))
    if not server.CHAT_ON:
        sys.exit("要先設 OSMON_OWUI_KEY 和 OSMON_OWUI_MODEL")
    variants = {"base": ""}
    if a.extra:
        variants["extra"] = Path(a.extra).read_text(encoding="utf-8").strip()

    chat, rows = Chat(), []
    for sc in (s for s in SCENARIOS if s["id"] in want):
        prom = Prom(a.prom_dir, sc["world"])
        server.PROM = prom.url
        try:
            for run in range(a.runs):
                for v, extra in variants.items():
                    res = chat.ask(sc["ask"] + SUFFIX, extra)
                    g = grade(sc, res)
                    rows.append({"scenario": sc["id"], "variant": v, "run": run, "expected": sc["cause"],
                                 "needs": bool(sc.get("needs")), **g, **res})
                    print(f"  {'✅' if g['pass'] else '❌'} {sc['id']} [{v}] {res['seconds']} 秒"
                          + (f"：{res['error']}" if res["error"] else ""), file=sys.stderr)
        finally:
            prom.close()

    comp = compare(rows, "base", "extra") if a.extra else None
    meta = {"time": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "model": server.OWUI_MODEL, "runs": a.runs}
    text = report(meta, rows, list(variants), comp)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    name = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    (out / f"{name}.json").write_text(json.dumps({"meta": meta, "comparison": comp, "rows": rows}, ensure_ascii=False, indent=1), encoding="utf-8")
    (out / f"{name}.md").write_text(text, encoding="utf-8")
    print(text)
    print(f"明細（含每題的查詢和回答）：{out / name}.json", file=sys.stderr)
    if all(r["error"] for r in rows):
        sys.exit("全部沒有得到答案，第一個原因：" + rows[0]["error"])


if __name__ == "__main__":
    main()
