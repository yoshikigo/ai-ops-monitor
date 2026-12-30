#!/usr/bin/env bash
# 主機監控：build image、接 Open WebUI 聊天、裝 Quadlet、開 tailscale serve。可重跑。
#   ./install.sh              安裝或更新
#   ./install.sh uninstall    停掉並移除（image 與 secret 保留）
# 選項：NO_TAILSCALE=1、NO_CHAT=1、OSMON_PORT=8462、TS_HTTPS_PORT=8462、OSMON_PROM=http://127.0.0.1:9090、
#       OSMON_OWUI_URL=http://127.0.0.1:8787、OSMON_OWUI_MODEL=<模型 id>、OSMON_LINKS="名稱=網址,..."
set -euo pipefail
cd "$(dirname "$0")"
PORT=${OSMON_PORT:-8462}; TSP=${TS_HTTPS_PORT:-$PORT}; PROM=${OSMON_PROM:-http://127.0.0.1:9090}
OWUI=${OSMON_OWUI_URL:-http://127.0.0.1:8787}
UNIT_DIR=~/.config/containers/systemd; UNIT=$UNIT_DIR/os-monitor.container; IMG=localhost/os-monitor:latest
say(){ printf '\n==> %s\n' "$*"; }
die(){ printf '錯誤：%s\n' "$*" >&2; exit 1; }
old(){ sed -n "s/^Environment=$1=//p" "$UNIT" 2>/dev/null || true; }

if [ "${1:-}" = uninstall ]; then
  systemctl --user stop os-monitor.service 2>/dev/null || true
  rm -f "$UNIT"; systemctl --user daemon-reload
  tailscale serve --https="$TSP" off 2>/dev/null || sudo tailscale serve --https="$TSP" off 2>/dev/null || true
  echo "已移除。image（$IMG）保留：podman rmi $IMG"; exit 0
fi

command -v podman >/dev/null || die "找不到 podman"
if ss -ltnH "sport = :$PORT" | grep -q . && ! systemctl --user -q is-active os-monitor.service; then
  die "port $PORT 已被占用（ss -ltnp | grep :$PORT 看是誰）。換一個：OSMON_PORT=8463 ./install.sh"
fi

say "build $IMG"
podman build -q -t "$IMG" . >/dev/null

say "Prometheus（$PROM）"
chk=$(podman run --rm --network host -e OSMON_PROM="$PROM" "$IMG" python3 /app/server.py --check 2>&1) \
  || die "查不到 Prometheus（確認它在跑：curl -s $PROM/-/ready）：$(printf '%s' "$chk" | tail -1)"
printf '%s\n' "$chk" | head -1

say "聊天面板（經由 Open WebUI $OWUI）"
# Open WebUI 每個帳號只有一把 API key，重新產生會讓舊的失效。要共用既有的 secret：OSMON_OWUI_SECRET=<名稱>
models(){ curl -sf -m 10 -H "Authorization: Bearer $1" "$OWUI/api/models" | python3 -c 'import json,sys;[print(m["id"]) for m in json.load(sys.stdin).get("data",[])]'; }
KSECRET=${OSMON_OWUI_SECRET:-$(sed -n 's/^Secret=\([^,]*\),type=env,target=OSMON_OWUI_KEY/\1/p' "$UNIT" 2>/dev/null || true)}
if [ -z "$KSECRET" ]; then
  KSECRET=osmon-owui-key
fi
MODEL=${OSMON_OWUI_MODEL:-$(old OSMON_OWUI_MODEL)}
if [ "${NO_CHAT:-}" = 1 ]; then
  echo "略過（NO_CHAT=1）"; MODEL=
else
  if ! podman secret exists "$KSECRET"; then
    echo "需要 Open WebUI 的 API key（Open WebUI → 設定 → 帳號 → API 金鑰）。"
    read -rsp "貼上 API key（直接 Enter 先不接聊天）：" key; echo
    if [ -n "$key" ]; then
      if models "$key" >/dev/null; then printf '%s' "$key" | podman secret create "$KSECRET" - >/dev/null; echo "已建立 secret $KSECRET"
      else echo "這把 key 連 $OWUI/api/models 失敗，先不接聊天"; fi
    fi; unset key
  fi
  if podman secret exists "$KSECRET"; then
    key=$(podman secret inspect --showsecret --format '{{.SecretData}}' "$KSECRET")
    mapfile -t ML < <(models "$key" || true); unset key
    if [ ${#ML[@]} -eq 0 ]; then
      echo "讀不到 Open WebUI 的模型清單（key 失效或 Open WebUI 沒在跑）：聊天先關閉"; MODEL=
    elif [ -z "$MODEL" ] || ! printf '%s\n' "${ML[@]}" | grep -qxF "$MODEL"; then
      def=1; for pat in 'qwen4*64k*' 'qwen4*'; do
        for i in "${!ML[@]}"; do case "${ML[$i]}" in *ocr*) ;; $pat) def=$((i+1)); break 2;; esac; done; done
      for i in "${!ML[@]}"; do printf '  %2d) %s\n' $((i+1)) "${ML[$i]}"; done
      read -rp "聊天要用哪個模型？[$def] " n; n=${n:-$def}
      [[ "$n" =~ ^[0-9]+$ ]] && [ "$n" -ge 1 ] && [ "$n" -le ${#ML[@]} ] || die "沒有這個編號"
      MODEL=${ML[$((n-1))]}
    fi
    [ -n "$MODEL" ] && echo "聊天模型：$MODEL"
  else MODEL=; fi
fi

say "頁面上的捷徑"
LINKS=${OSMON_LINKS:-$(old OSMON_LINKS)}
if [ -z "$LINKS" ]; then
  # 從 tailscale serve 找出已經開在 tailnet 上的服務（依本機 port 認名字）
  LINKS=$( (tailscale serve status --json 2>/dev/null || sudo -n tailscale serve status --json 2>/dev/null || echo '{}') | python3 -c '
import json, re, sys
names = {"8888": "Cockpit", "9090": "Prometheus", "9999": "Grafana", "8787": "Open WebUI"}
try: web = json.load(sys.stdin).get("Web") or {}
except ValueError: web = {}
out = []
for host, cfg in web.items():
    for h in (cfg.get("Handlers") or {}).values():
        m = re.search(r":(\d+)", h.get("Proxy", "") or "")
        name = names.get(m.group(1)) if m else None
        if not name and host.endswith(":8447"): name = "Langfuse"
        if name: out.append(f"{name}=https://{host}")
print(",".join(sorted(set(out))))')
fi
echo "${LINKS:-（沒有找到；可用 OSMON_LINKS=\"Cockpit=https://...\" 指定）}" | tr ',' '\n'

say "安裝 Quadlet 並啟動"
mkdir -p "$UNIT_DIR"
unit=$(sed -e "s|^Environment=OSMON_PORT=.*|Environment=OSMON_PORT=$PORT|" -e "s|^Environment=OSMON_PROM=.*|Environment=OSMON_PROM=$PROM|" \
  -e "s|^Environment=OSMON_OWUI_URL=.*|Environment=OSMON_OWUI_URL=$OWUI|" -e "s|^Secret=OWUI_SECRET,|Secret=$KSECRET,|" os-monitor.container)
unit=$(printf '%s\n' "$unit" | awk -v l="$LINKS" '/^Environment=OSMON_LINKS=/{print "Environment=OSMON_LINKS=" l; next}1')
if [ -n "$MODEL" ]; then unit=$(printf '%s\n' "$unit" | awk -v m="$MODEL" '/^Environment=OSMON_OWUI_MODEL=/{print "Environment=OSMON_OWUI_MODEL=" m; next}1')
else unit=$(printf '%s\n' "$unit" | grep -v -e '^Secret=.*OSMON_OWUI_KEY' -e '^Environment=OSMON_OWUI_MODEL='); fi  # 沒聊天就不掛 secret，否則容器起不來
printf '%s\n' "$unit" > "$UNIT"
systemctl --user daemon-reload
systemctl --user restart os-monitor.service
for _ in $(seq 30); do curl -sf "http://127.0.0.1:$PORT/healthz" >/dev/null && ok=1 && break; sleep 1; done
[ "${ok:-}" ] || die "服務 30 秒內沒起來：journalctl --user -u os-monitor -n 50 --no-pager"
code=$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/api/snapshot")
[ "$code" = 200 ] || die "服務起來了但查詢失敗（HTTP $code）：journalctl --user -u os-monitor -n 50 --no-pager"

if [ "${NO_TAILSCALE:-}" != 1 ]; then
  say "tailscale serve https :$TSP"
  tailscale serve --bg --https="$TSP" "http://127.0.0.1:$PORT" >/dev/null 2>&1 \
    || sudo tailscale serve --bg --https="$TSP" "http://127.0.0.1:$PORT" >/dev/null
  host=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin)["Self"]["DNSName"].rstrip("."))' 2>/dev/null || echo '<你的 tailnet 主機>')
  echo "完成：https://$host:$TSP"
else
  echo "完成：http://127.0.0.1:$PORT（沒有開 tailscale serve）"
fi
