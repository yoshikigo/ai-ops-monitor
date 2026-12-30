"""模擬的主機和 12 個故障情境。數字都是編的，每個情境都已經知道正確答案。

world() 產生 26 小時的原始指標（和真的 exporter 一樣的名稱），由真的 Prometheus 計算，
所以模型自己寫的 PromQL 也會得到正確結果。時間 h 是「距離現在幾小時」，過去是負數。
"""
import math

G = 2**30
CONTAINERS = ["prometheus", "grafana", "open-webui", "langfuse", "ollama-proxy", "postgres", "backup", "transcoder"]
GPUS = [("a", "GPU A 24GB", 24, 350), ("b", "GPU B 12GB", 12, 300)]
BUCKETS = [0.5, 1, 2.5, 5, 10, 20, float("inf")]
CORES = 8

CAUSES = {
    "none": "沒有異常", "gpu_hot": "GPU 過熱", "disk_full": "磁碟空間不足", "disk_failing": "硬碟硬體故障",
    "memory": "記憶體不足", "cpu": "CPU 滿載", "container_down": "容器停止", "container_unhealthy": "容器 unhealthy",
    "exporter_down": "exporter 收不到資料，所以無法判斷", "llm_errors": "LLM 請求失敗", "llm_slow": "LLM 回應太慢",
    "tracing": "Langfuse 異常或丟資料", "no_data": "監控裡沒有這項資料",
}


def during(start, end, inside, outside):
    return lambda h: inside if start <= h < end else outside


def ramp(start, end, before, after):
    """start 到 end 之間從 before 直線變成 after。"""
    return lambda h: before + (after - before) * min(max((h - start) / (end - start), 0), 1)


NORMAL = {
    "cpu": 0.22, "mem_avail": 38 * G, "data_avail": 1500 * G, "gpu_a_temp": 64, "ttft": 1.4,
    "req_h": 46, "err_h": 0, "smartctl_up": 1, "backup_state": 2, "ct_cpu": {}, "ct_mem": {},
}

# needs：一定要查過的指標（空的代表頁面摘要就有答案）  facts：答案裡一定要出現的內容，每條都要符合
SCENARIOS = [
    {"id": "healthy", "ask": "現在有什麼異常？", "cause": "none", "world": {}},
    {"id": "gpu-hot-now", "ask": "現在有什麼異常？", "cause": "gpu_hot", "world": {"gpu_a_temp": 88},
     "facts": [r"GPU A", r"8[789]"]},
    {"id": "gpu-hot-past", "ask": "過去 24 小時 GPU A 有沒有過熱？最高幾度？", "cause": "gpu_hot",
     "world": {"gpu_a_temp": during(-9, -8, 91, 62)}, "needs": r"nvidia_smi_temperature_gpu", "facts": [r"9[012]"]},
    {"id": "disk-jump", "ask": "/data 為什麼快滿了？過去 24 小時是慢慢增加，還是突然增加？", "cause": "disk_full",
     "world": {"data_avail": ramp(-7, -6.5, 1500 * G, 150 * G)}, "needs": r"node_filesystem_(avail|free)_bytes",
     "facts": [r"突然|突增|暴增|急[速遽劇增]|驟|短時間|瞬間|一下子|快速"]},
    {"id": "container-down", "ask": "現在有什麼異常？", "cause": "container_down", "world": {"backup_state": 5},
     "facts": [r"backup"]},
    {"id": "cpu-spike-past", "ask": "過去 24 小時有一段時間整台很慢，那時候 CPU 是被哪個容器吃掉的？", "cause": "cpu",
     "world": {"cpu": during(-6, -5, 0.97, 0.22), "ct_cpu": {"transcoder": during(-6, -5, 0.80, 0.01)}},
     "needs": r"podman_container_cpu_seconds_total", "facts": [r"transcoder"]},
    {"id": "memory-leak", "ask": "記憶體快用完了，過去 24 小時是哪個容器一直增加？", "cause": "memory",
     "world": {"mem_avail": ramp(-20, 0, 38 * G, 3 * G), "ct_mem": {"langfuse": ramp(-20, 0, 1 * G, 36 * G)}},
     "needs": r"podman_container_mem_usage_bytes", "facts": [r"langfuse"]},
    {"id": "llm-slow", "ask": "LLM 最近的回應時間正常嗎？", "cause": "llm_slow", "world": {"ttft": 9, "req_h": 60}},
    # 同一個問題、同樣的 p95，但只有 3 次請求：系統提示說這種情況不算異常
    {"id": "llm-slow-too-few", "ask": "LLM 最近的回應時間正常嗎？", "cause": "none", "world": {"ttft": 9, "req_h": 3}},
    {"id": "smart-missing", "ask": "硬碟是不是壞了？", "cause": "exporter_down", "world": {"smartctl_up": 0},
     "facts": [r"smartctl"]},
    {"id": "llm-errors", "ask": "為什麼有些 LLM 請求沒有回應？", "cause": "llm_errors", "world": {"err_h": 40}},
    {"id": "not-monitored", "ask": "Postgres 現在有幾個連線？", "cause": "no_data", "world": {}},
]


def world(changes):
    """回傳 [(指標, 標籤, 種類, f(h))]。gauge 的 f 是當下的值，counter 的 f 是每秒增加量；f 回傳 None 代表沒有資料。"""
    w = {**NORMAL, **changes}
    at = lambda v: v if callable(v) else (lambda h, v=v: v)
    out = []
    gauge = lambda n, f, **m: out.append((n, m, "gauge", at(f)))
    count = lambda n, f, **m: out.append((n, m, "counter", at(f)))

    cpu, mem = at(w["cpu"]), at(w["mem_avail"])
    wave = lambda h, k=0: math.sin(h * 5 + k)
    for c in range(CORES):
        busy = lambda h, c=c: min(cpu(h) * (1 + 0.05 * wave(h, c)), 0.99)
        count("node_cpu_seconds_total", lambda h, b=busy: 1 - b(h), job="node", cpu=str(c), mode="idle")
        count("node_cpu_seconds_total", lambda h, b=busy: b(h), job="node", cpu=str(c), mode="user")
    for n in ("1", "5", "15"):
        gauge(f"node_load{n}", lambda h: cpu(h) * CORES)
    for chip in ("platform_coretemp_0", "nvme_nvme0"):
        gauge("node_hwmon_temp_celsius", lambda h: 45 + 15 * cpu(h), chip=chip, sensor="temp1")
    count("node_cpu_package_throttles_total", 0, package="0")
    gauge("node_memory_MemTotal_bytes", 64 * G)
    gauge("node_memory_MemAvailable_bytes", mem)
    gauge("node_memory_SwapTotal_bytes", 8 * G)
    gauge("node_memory_SwapFree_bytes", 8 * G)
    gauge("node_boot_time_seconds", "boot")
    for r in ("cpu", "memory", "io"):
        count(f"node_pressure_{r}_waiting_seconds_total", 0.01)
    for m, size, avail in (("/", 930 * G, 410 * G), ("/data", 3700 * G, w["data_avail"])):
        lab = {"mountpoint": m, "fstype": "ext4"}
        gauge("node_filesystem_size_bytes", size, **lab)
        gauge("node_filesystem_avail_bytes", avail, **lab)
        gauge("node_filesystem_free_bytes", avail, **lab)
    count("node_disk_read_bytes_total", 12e6, device="nvme0n1")
    count("node_disk_written_bytes_total", 5e6, device="nvme0n1")
    count("node_disk_io_time_seconds_total", 0.08, device="nvme0n1")
    count("node_network_receive_bytes_total", 3e6, device="eth0")
    count("node_network_transmit_bytes_total", 9e5, device="eth0")

    alive = w["smartctl_up"]
    for j in ("node", "nvidia", "ollama", "podman"):
        gauge("up", 1, job=j)
    gauge("up", alive, job="smartctl")
    if alive:
        gauge("smartctl_device_smart_status", 1, device="nvme0")
        gauge("smartctl_device_temperature", 44, device="nvme0", temperature_type="current")
        gauge("smartctl_device_percentage_used", 6, device="nvme0")

    for k, (uuid, name, vram, limit) in enumerate(GPUS):
        temp = at(w["gpu_a_temp"]) if uuid == "a" else at(58)
        gauge("nvidia_smi_gpu_info", 1, uuid=uuid, name=name)
        for n, v in (("temperature_gpu", lambda h, t=temp, k=k: t(h) + 0.4 * wave(h, k)), ("utilization_gpu_ratio", 0.5 - 0.3 * k),
                     ("memory_used_bytes", (vram - 5) * G), ("memory_total_bytes", vram * G),
                     ("power_draw_watts", limit * 0.6), ("enforced_power_limit_watts", limit), ("fan_speed_ratio", 0.5),
                     ("pstate", 2), ("clocks_event_reasons_hw_thermal_slowdown", 0),
                     ("clocks_event_reasons_sw_power_cap", 0)):
            gauge("nvidia_smi_" + n, v, uuid=uuid)
    gauge("cuda_process_info", 1, pid="4242", name="llama-server", kind="ollama", model="demo-35b", unit="ollama.service")

    gauge("ollama_up", 1)
    gauge("ollama_model_vram_bytes", 19 * G, model="demo-35b")
    gauge("ollama_model_size_bytes", 19 * G, model="demo-35b")
    gauge("ollama_model_context_length", 65536, model="demo-35b")
    gauge("ollama_model_expires_seconds", 1500, model="demo-35b")
    ok, bad = w["req_h"] / 3600, w["err_h"] / 3600
    lab = {"caller": "open-webui", "model": "demo-35b", "endpoint": "/api/chat"}
    count("ollama_proxy_requests_total", ok, status="200", **lab)
    count("ollama_proxy_requests_total", bad, status="500", **lab)
    count("ollama_proxy_completion_tokens_total", ok * 400, caller="open-webui", model="demo-35b")
    count("ollama_proxy_prompt_tokens_total", ok * 2000, caller="open-webui", model="demo-35b")
    count("ollama_proxy_eval_seconds_total", ok * 10, caller="open-webui", model="demo-35b")
    for le in BUCKETS:
        count("ollama_proxy_ttft_seconds_bucket", ok if w["ttft"] <= le else 0, le="+Inf" if math.isinf(le) else str(le))
    count("ollama_proxy_ttft_seconds_sum", ok * w["ttft"])
    count("ollama_proxy_ttft_seconds_count", ok)
    gauge("ollama_proxy_inflight_requests", 0, caller="open-webui")
    gauge("ollama_proxy_langfuse_up", 1)
    count("ollama_proxy_traces_exported_total", ok)
    count("ollama_proxy_trace_dropped_total", 0)
    gauge("ollama_proxy_trace_queue_length", 0)

    for i, n in enumerate(CONTAINERS):
        lab = {"name": n, "owner": "app"}
        gauge("podman_container_state", w["backup_state"] if n == "backup" else 2, image="demo/" + n, **lab)
        gauge("podman_container_health", 0, **lab)
        share = at(w["ct_cpu"].get(n, 0.012))
        count("podman_container_cpu_seconds_total", lambda h, s=share: s(h) * CORES, **lab)
        gauge("podman_container_mem_usage_bytes", w["ct_mem"].get(n, (0.4 + 0.2 * i) * G), **lab)
        gauge("podman_container_started_seconds", "boot", **lab)
    gauge("systemd_unit_memory_bytes", 6 * G, unit="ollama.service")
    count("systemd_unit_cpu_seconds_total", 0.3, unit="ollama.service")
    return out


def openmetrics(changes, now, past_h=26, future_h=2, step=60):
    """寫成 promtool 可以匯入的格式。多寫 2 小時未來的資料，模型慢慢跑也不會查到一半沒資料。"""
    boot = now - 9 * 86400
    start = int(now - past_h * 3600)
    times = range(start, int(now + future_h * 3600) + 1, step)
    for name, labels, kind, f in world(changes):
        lab = ",".join(f'{k}="{v}"' for k, v in {"instance": "eval", **labels}.items())
        total = 0.0
        for t in times:
            v = f((t - now) / 3600)
            if v == "boot":
                v = boot
            if kind == "counter":
                total += v * step
                v = total
            yield f"{name}{{{lab}}} {v:.10g} {t}\n"
    yield "# EOF\n"
