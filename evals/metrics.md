可以查的指標（查歷史時直接用這些名稱）：
- 主機：node_cpu_seconds_total{mode}、node_memory_MemAvailable_bytes、node_memory_MemTotal_bytes、node_filesystem_avail_bytes{mountpoint}、node_filesystem_size_bytes{mountpoint}、node_load1
- GPU：nvidia_smi_temperature_gpu{uuid}、nvidia_smi_utilization_gpu_ratio{uuid}、nvidia_smi_memory_used_bytes{uuid}；名稱用 * on(uuid) group_left(name) nvidia_smi_gpu_info 對上
- 容器：podman_container_cpu_seconds_total{name}、podman_container_mem_usage_bytes{name}、podman_container_state{name}（2 = 執行中）
- LLM：ollama_proxy_requests_total{caller,status}、ollama_proxy_ttft_seconds_bucket{le}
- exporter 是否正常：up{job}
結尾是 _total 的是累計值，要先用 rate() 或 increase()。
