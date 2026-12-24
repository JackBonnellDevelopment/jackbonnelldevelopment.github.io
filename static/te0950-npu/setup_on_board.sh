#!/bin/sh
# Run once on the board after a WIC reflash (FAT artifacts under /boot or bootfat).
set -eu
DEST="${1:-$HOME/npu}"
mkdir -p "$DEST" "$HOME"
HERE=$(CDPATH= cd -- "$(dirname "$0")" && pwd)

# Prefer mounted FAT
BOOT=""
for d in /boot /run/media/boot /mnt/bootfat; do
  if [ -f "$d/npu-yolox.tgz" ] || [ -f "$d/npu-bundle.tgz" ]; then
    BOOT="$d"
    break
  fi
done
# If invoked from extracted bundle on a tmp path, still look for FAT
if [ -z "$BOOT" ]; then
  for d in /boot /run/media/boot /mnt/bootfat; do
    [ -d "$d" ] && BOOT="$d" && break
  done
fi

echo "[setup] installing ip_infer + bin -> $DEST"
cp -a "$HERE/ip_infer" "$DEST/"
cp -a "$HERE/bin" "$DEST/"
chmod +x "$DEST/bin/"* 2>/dev/null || true

# YOLOX snapshot (primary)
YOLOX_TGZ=""
for f in "$BOOT/npu-yolox.tgz" "$HERE/../npu-yolox.tgz"; do
  [ -f "$f" ] && YOLOX_TGZ="$f" && break
done
if [ -n "$YOLOX_TGZ" ]; then
  rm -rf "$HOME/snapshot_yolox"
  mkdir -p "$HOME/snapshot_yolox"
  tar -xzf "$YOLOX_TGZ" -C "$HOME"
  # normalize nested top-level di
  if [ -d "$HOME/snapshot_yolox/embedded_export" ]; then
    :
  elif [ -d "$HOME/snapshot_yolox/snapshot_yolox/embedded_export" ]; then
    mv "$HOME/snapshot_yolox/snapshot_yolox" "$HOME/snapshot_yolox_tmp"
    rm -rf "$HOME/snapshot_yolox"
    mv "$HOME/snapshot_yolox_tmp" "$HOME/snapshot_yolox"
  fi
  echo "[setup] YOLOX snapshot -> $HOME/snapshot_yolox"
else
  echo "[setup] WARNING: npu-yolox.tgz not found" >&2
fi

# Optional SSD fallback snap (legacy name npu-snap.tgz)
if [ -f "$BOOT/npu-snap.tgz" ]; then
  tar -xzf "$BOOT/npu-snap.tgz" -C "$HOME"
  echo "[setup] SSD snapshot -> $HOME/snapshot"
fi

# Prebuilt vartml + vai (required for real NPU)
if [ -f "$BOOT/npu-vartml.tgz" ]; then
  tar -xzf "$BOOT/npu-vartml.tgz" -C "$HOME"
  echo "[setup] vartml/vai -> $HOME/npu/vartml"
elif [ -f "$BOOT/vart_ml_src.tgz" ]; then
  echo "[setup] only vart_ml sources on FAT — build with restore/finish scripts"
fi

# CMA hint (needs reboot to apply if missing)
if [ -f /boot/loader/entries/edf-linux.conf ]; then
  if ! grep -q 'cma=2048M@0x880000000' /boot/loader/entries/edf-linux.conf 2>/dev/null; then
    echo "[setup] NOTE: set cma=2048M@0x880000000 in /boot/loader/entries/edf-linux.conf then reboot"
  fi
fi

if [ -f "$DEST/ip_infer/photo.jpg" ]; then
  cp -a "$DEST/ip_infer/photo.jpg" "$HOME/photo.jpg"
fi

echo "[setup] Installed under $DEST"
echo "After reboot (first NPU user):"
echo "  $DEST/bin/start_sticky_server.sh"
echo "  # or: $DEST/bin/npu-ip-server"
echo "PC: python app/ip_infer/client.py --host BOARD_IP photo.jpg"
