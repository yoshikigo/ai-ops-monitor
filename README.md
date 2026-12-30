# ai-ops-monitor

**A one-page monitor for a Linux AI host, with an assistant that queries Prometheus itself before it answers.**

![Overview and assistant](docs/overview.png)

*Demo data. Every number in the screenshot comes from `tests/fakes.py`, and the assistant's reply is scripted.*

## What it does

- Shows host, GPU, local LLM and container health on one page, with a plain-language list of what needs attention.
- Lets you ask "what's wrong right now?" next to the numbers, using any model served by your own Open WebUI.
- Python standard library only on the server, one HTML file on the client.

## AI workflow

```mermaid
flowchart TD
    U["Question:<br/>what is wrong right now?"]:::person --> SRV["os-monitor server<br/>adds the current<br/>state as text"]:::code
    PROM[("Prometheus")]:::code -- "58 instant + 6 range queries" --> SRV
    SRV --> M{"Local model<br/>via Open WebUI"}:::local
    M -- "needs more data<br/>(max 5 rounds)" --> T["Server runs<br/>query_prometheus"]:::code
    T -- "min, avg,<br/>max, latest" --> M
    T <--> PROM
    M -- "enough data" --> A["Answer and suggested commands"]:::local
    A --> H["Person decides<br/>what to run"]:::person

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

Green = local model · blue = person · grey = code or data

| Design choice | Why |
|---|---|
| The current state goes into the prompt as a text summary | Most questions need no tool call |
| One tool, `query_prometheus`; the model gets min / avg / max / latest and a few samples, not raw series | Keeps a 24-hour query small enough for a local model |
| Tool rounds are capped at 5, then the model is told to answer | A small model can loop, or stop after its queries without answering |
| Blank, cut-off or leaked tool-call answers are requested once more | In a 36-answer eval run, 14 answers were lost this way |
| Output is capped at 8,192 tokens | A runaway answer can fill the whole context and hold the GPU for minutes |
| The server runs the tool and keeps the API key; client messages with a `system` role are dropped | The browser never sees the key and cannot replace the instructions |
| The assistant is read-only: it suggests commands and never runs them | A person stays in control of changes |

## Quick start

Try it with fake data (Python 3.10+, nothing to install):

```bash
python3 tests/fakes.py 9190 &
OSMON_PROM=http://127.0.0.1:9190 OSMON_OWUI_URL=http://127.0.0.1:9190 \
OSMON_OWUI_KEY=test-key OSMON_OWUI_MODEL=demo python3 server.py
# open http://127.0.0.1:8462
```

Install on a host with rootless Podman and Prometheus:

```bash
./install.sh             # builds the image, asks for an Open WebUI key, installs a Quadlet unit
./install.sh uninstall
```

The page has no login. It listens on 127.0.0.1, and `install.sh` publishes it to your tailnet with `tailscale serve` (skip with `NO_TAILSCALE=1`). Do not expose it to the internet.

## Metrics it expects

| Source | Metrics |
|---|---|
| node_exporter, smartctl_exporter, systemd_exporter | `node_*`, `smartctl_*`, `systemd_unit_*` |
| nvidia_gpu_exporter | `nvidia_smi_*` |
| Podman exporter | `podman_container_*` |
| Ollama exporter and a tracing proxy | `ollama_*`, `ollama_proxy_*` |
| CUDA process exporter | `cuda_process_info` |

The Ollama proxy and CUDA process metrics come from my own small exporters, which are not in this repo. Queries with no data leave their panel empty and do not affect the rest. To use other metric names, edit `INSTANT` and `RANGE` in `server.py`.

## How good are the answers?

`evals/run_eval.py` gives the assistant 12 incidents with known causes: a disk that filled up in half an hour, a GPU that overheated last night, a container leaking memory, a slow p95 that comes from only 3 requests, and so on. Some have nothing wrong at all.

```mermaid
flowchart TD
    S["12 incidents<br/>with known causes"]:::code -- "26 h of raw metrics" --> P[("Temporary<br/>Prometheus")]:::code
    S -- "question" --> M["Same server and<br/>local model as above"]:::local
    P <-- "PromQL" --> M
    M -- "answer +<br/>queries it ran" --> G["Code checks 3 things:<br/>right metric, right cause,<br/>key fact"]:::code
    G --> V["Pass rate per incident"]:::person

    classDef local fill:#d9f2e3,stroke:#1a7f4b,color:#0b2e1c
    classDef claude fill:#fde3d3,stroke:#c4562a,color:#4a1d0a
    classDef person fill:#dbe9ff,stroke:#2f6fdb,color:#0c2450
    classDef code fill:#eceff3,stroke:#6b7685,color:#1c232c
```

```bash
export OSMON_OWUI_URL=... OSMON_OWUI_KEY=... OSMON_OWUI_MODEL=...
python3 evals/run_eval.py --prom-dir ~/prometheus-3.8.1.linux-amd64
python3 evals/run_eval.py --prom-dir ... --extra evals/metrics.md    # does adding this text to the prompt help?
```

- **Real PromQL:** each incident is written as 26 hours of raw metrics into a temporary, real Prometheus, so whatever query the model writes is evaluated properly. Download it from [prometheus.io](https://prometheus.io/download/).
- **Three checks per answer:** it queried the right metric when history was needed, named the right cause, and mentioned the key fact, such as which container.
- **Limit:** the question lists the possible causes so code can grade the answer. That is easier than an open question.

## Tests

```bash
python3 -m unittest discover tests
```

These start the real server against a fake Prometheus and a fake Open WebUI. They cover the snapshot, the tool loop and its limit, system-role injection, and failure messages. They do not measure how good a model's answers are; the eval does. Its own tests run when `PROM_DIR` points to a Prometheus download, and are skipped otherwise.

## 中文說明

把 Linux 主機、GPU、Ollama、Langfuse 和 Podman 容器整理成一頁，旁邊可以直接問「現在有什麼異常」。

- 助手先看目前的即時摘要，不夠才自己下 PromQL 查歷史，最多 5 輪。
- 助手只讀資料、給建議指令，不會執行任何動作。
- 異常門檻：GPU 超過 83°C、磁碟剩不到 10%、CPU 超過 90%、可用記憶體不到 10%、PSI 超過 20%、TTFT p95 超過 5 秒、容器沒在跑或 unhealthy、exporter 抓不到。
- `evals/run_eval.py` 用 12 個固定的故障情境考助手：有沒有查對指標、說對原因。也能比較提示多加一段文字有沒有幫助。
- 設定都是環境變數，寫在 `server.py` 開頭；安裝選項寫在 `install.sh` 開頭。

介面和助手的回答是繁體中文。

## License

Apache-2.0
