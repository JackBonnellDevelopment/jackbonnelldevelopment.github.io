#!/bin/sh
# Start the NPU HTTP server so it survives SSH logout.
# Run this as the FIRST NPU user after a board reboot.
set -eu
pkill -f 'server.py --snapshot' 2>/dev/null || true
echo petalinux | sudo -S systemctl stop npu-ip-server 2>/dev/null || true
sleep 1

. /home/amd-edf/npu/vartml/env.sh
export LD_LIBRARY_PATH=/home/amd-edf/npu/vartml/lib:${LD_LIBRARY_PATH:-}
cd /home/amd-edf/npu/ip_infer

# system scope → not killed when your SSH session ends
echo petalinux | sudo -S systemd-run --unit=npu-ip-server --collect \
  --working-directory=/home/amd-edf/npu/ip_infer \
  --uid=amd-edf --gid=amd-edf \
  --setenv=VAISW_INSTALL_DIR="${VAISW_INSTALL_DIR}" \
  --setenv=XRT_INI_PATH="${XRT_INI_PATH}" \
  --setenv=LD_LIBRARY_PATH="${LD_LIBRARY_PATH}" \
  --setenv=PYTHONPATH="${PYTHONPATH}" \
  --setenv=NPU_XCLBIN_PATH="${NPU_XCLBIN_PATH}" \
  --setenv=VAISW_SNAPSHOT_MODE="${VAISW_SNAPSHOT_MODE:-embedded}" \
  --setenv=HOME=/home/amd-edf \
  /usr/bin/python3 -u server.py --model yolox --snapshot /home/amd-edf/snapshot_yolox \
    --host 0.0.0.0 --port 8080 --xclbin /tmp/skip-xclbin-program

echo "waiting for /health ..."
i=0
while [ "$i" -lt 30 ]; do
  if curl -sS --max-time 2 http://127.0.0.1:8080/health 2>/dev/null | grep -q '"ok"'; then
    curl -sS http://127.0.0.1:8080/health
    echo
    echo "live board log (latency per request):"
    echo "  sudo journalctl -u npu-ip-server -f"
    exit 0
  fi
  i=$((i + 1))
  sleep 1
done
echo "server did not become healthy — check: sudo journalctl -u npu-ip-server -n 50" >&2
exit 1
