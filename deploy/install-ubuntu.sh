#!/usr/bin/env bash
# 在 Ubuntu 24.04 安装单实例后端；源代码、私密配置、持久数据分别保存。
set -euo pipefail

if [[ "${EUID}" -ne 0 ]]; then
  printf '%s\n' 'Run this installer as root.' >&2
  exit 1
fi
if [[ ! -f /etc/lianji/cloud.env ]]; then
  printf '%s\n' 'Prepare /etc/lianji/cloud.env before starting the service.' >&2
  exit 1
fi
if [[ ! -f /opt/lianji/app/backend/pyproject.toml ]]; then
  printf '%s\n' 'Extract the application source into /opt/lianji/app first.' >&2
  exit 1
fi

export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3-venv ffmpeg ca-certificates curl
if ! id lianji >/dev/null 2>&1; then
  useradd --system --user-group --home-dir /var/lib/lianji --shell /usr/sbin/nologin lianji
fi
install -d -m 0700 -o lianji -g lianji /var/lib/lianji
chmod 0600 /etc/lianji/cloud.env
python3 -m venv /opt/lianji/venv
/opt/lianji/venv/bin/python -m pip install -e /opt/lianji/app/backend
install -m 0644 /opt/lianji/app/deploy/lianji.service /etc/systemd/system/lianji.service
systemctl daemon-reload
systemctl enable lianji.service
systemctl restart lianji.service
for attempt in {1..40}; do
  if curl --fail --silent http://127.0.0.1:8080/healthz; then
    printf '\n%s\n' 'Lianji backend is ready on 127.0.0.1:8080.'
    exit 0
  fi
  if ! systemctl is-active --quiet lianji.service; then
    printf '%s\n' 'Service stopped. Inspect journalctl -u lianji.service.' >&2
    exit 1
  fi
  sleep 1
done
printf '%s\n' 'Health check timed out. Inspect journalctl -u lianji.service.' >&2
exit 1
