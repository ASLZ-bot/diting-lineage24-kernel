#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 6 ]; then
  echo "Usage: $0 <KERNEL_DIR> <OUT_DIR> <STOCK_BOOT> <REPO_DIR> <LTO_MODE:thin|full> <ENABLE_NETWORKING:true|false>" >&2
  exit 1
fi

KERNEL_DIR="$(cd "$1" && pwd)"
OUT_DIR="$2"
STOCK_BOOT="$(cd "$(dirname "$3")" && pwd)/$(basename "$3")"
REPO_DIR="$(cd "$4" && pwd)"
LTO_MODE="$5"
ENABLE_NETWORKING="$6"

if [ "$LTO_MODE" != "thin" ] && [ "$LTO_MODE" != "full" ]; then
  echo "ERROR: invalid LTO_MODE: $LTO_MODE (expected thin or full)" >&2
  exit 1
fi
if [ "$ENABLE_NETWORKING" != "true" ] && [ "$ENABLE_NETWORKING" != "false" ]; then
  echo "ERROR: invalid ENABLE_NETWORKING: $ENABLE_NETWORKING (expected true or false)" >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
OUT_DIR="$(cd "$OUT_DIR" && pwd)"
STOCK_CFG="$OUT_DIR/stock.config"
LSM_FRAG="$OUT_DIR/lsm.fragment"

# Extract IKCONFIG and compiler version banner from stock boot v4 image.
python3 - "$STOCK_BOOT" "$STOCK_CFG" "$LSM_FRAG" <<'PY'
import gzip
from pathlib import Path
import re
from struct import unpack_from
import sys

boot_path, cfg_out, lsm_out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
raw = boot_path.read_bytes()
if raw[:8] != b"ANDROID!":
    raise SystemExit("ERROR: stock boot.img missing ANDROID! magic")
header_version = unpack_from("<I", raw, 40)[0]
if header_version != 4:
    raise SystemExit(f"ERROR: expected stock boot header v4, got {header_version}")
kernel_size = unpack_from("<I", raw, 8)[0]
kernel = raw[4096 : 4096 + kernel_size]
if len(kernel) != kernel_size or kernel_size == 0:
    raise SystemExit("ERROR: invalid kernel payload bounds in stock boot.img")

ver_match = re.search(rb"Linux version 5\.10\.[^\x00\n]+", kernel)
if ver_match:
    print(f"[*] Stock kernel banner: {ver_match.group(0).decode('utf-8', errors='replace')}")
else:
    print("[!] Warning: stock Linux version 5.10.* banner not found")

if b"IKCFG_ST" not in kernel or b"IKCFG_ED" not in kernel:
    raise SystemExit("ERROR: stock kernel missing IKCONFIG markers")
gz_blob = kernel.split(b"IKCFG_ST", 1)[1].split(b"IKCFG_ED", 1)[0]
cfg_bytes = gzip.decompress(gz_blob)
cfg_out.write_bytes(cfg_bytes)

lsm_match = re.search(rb'^CONFIG_LSM="([^"]+)"$', cfg_bytes, re.MULTILINE)
if not lsm_match:
    raise SystemExit("ERROR: CONFIG_LSM not found in stock.config")
stock_lsm = lsm_match.group(1).decode("utf-8")
parts = [p for p in stock_lsm.split(",") if p]
if "baseband_guard" not in parts:
    if "selinux" not in parts:
        raise SystemExit(f"ERROR: selinux not found in stock CONFIG_LSM: {stock_lsm}")
    selinux_idx = parts.index("selinux")
    parts.insert(selinux_idx + 1, "baseband_guard")
new_lsm = ",".join(parts)
lsm_out.write_text(f'CONFIG_LSM="{new_lsm}"\n', encoding="utf-8")
print(f"[*] Dynamic CONFIG_LSM: {new_lsm}")
PY

MAKE_ARGS=(
  -C "$KERNEL_DIR"
  O="$OUT_DIR"
  ARCH=arm64
  LLVM=1
  LLVM_IAS=1
  TARGET_PRODUCT=diting
  LOCALVERSION=
)

make "${MAKE_ARGS[@]}" \
  gki_defconfig \
  vendor/waipio_GKI.config \
  vendor/xiaomi_GKI.config \
  vendor/diting_GKI.config \
  vendor/debugfs.config

FRAGMENTS=("$REPO_DIR/config/base-clean.fragment" "$LSM_FRAG")
if [ "$ENABLE_NETWORKING" = "true" ]; then
  FRAGMENTS+=("$REPO_DIR/config/networking.fragment")
  echo "[*] Including optional networking fragment (WireGuard/BBR/IPSet/CIFS)"
fi

"$KERNEL_DIR/scripts/kconfig/merge_config.sh" -m -O "$OUT_DIR" "$OUT_DIR/.config" "${FRAGMENTS[@]}"
make "${MAKE_ARGS[@]}" olddefconfig

if [ "$LTO_MODE" = "thin" ]; then
  "$KERNEL_DIR/scripts/config" --file "$OUT_DIR/.config" -d LTO_CLANG_FULL -e LTO_CLANG_THIN
else
  "$KERNEL_DIR/scripts/config" --file "$OUT_DIR/.config" -d LTO_CLANG_THIN -e LTO_CLANG_FULL
fi
make "${MAKE_ARGS[@]}" olddefconfig

# Strictly verify resulting .config
FINAL_CFG="$OUT_DIR/.config"
require_cfg() {
  local line="$1"
  if ! grep -qxF "$line" "$FINAL_CFG"; then
    echo "ERROR: expected config line missing: $line" >&2
    exit 1
  fi
}

require_disabled() {
  local sym="$1"
  if grep -qE "^${sym}=[ym]$" "$FINAL_CFG"; then
    echo "ERROR: expected config to be disabled: $sym" >&2
    exit 1
  fi
}

require_cfg "CONFIG_KSU=y"
require_disabled "CONFIG_KSU_MULTI_MANAGER_SUPPORT"
require_cfg "CONFIG_KSU_SUSFS=y"
require_cfg "CONFIG_KSU_SUSFS_SUS_PATH=y"
require_cfg "CONFIG_KSU_SUSFS_SUS_MOUNT=y"
require_cfg "CONFIG_KSU_SUSFS_SUS_KSTAT=y"
require_cfg "CONFIG_KSU_SUSFS_SPOOF_UNAME=y"
require_cfg "CONFIG_KSU_SUSFS_ENABLE_LOG=y"
require_disabled "CONFIG_KSU_SUSFS_HIDE_KSU_SUSFS_SYMBOLS"
require_cfg "CONFIG_KSU_SUSFS_SPOOF_CMDLINE_OR_BOOTCONFIG=y"
require_cfg "CONFIG_KSU_SUSFS_SUS_MAP=y"
require_cfg "CONFIG_KSU_SUSFS_OPEN_REDIRECT=y"
require_cfg "CONFIG_BBG=y"
require_cfg "CONFIG_OVERLAY_FS=y"
require_cfg "CONFIG_TMPFS_XATTR=y"
require_cfg "CONFIG_TMPFS_POSIX_ACL=y"
require_cfg "CONFIG_KALLSYMS=y"
require_cfg "CONFIG_KALLSYMS_ALL=y"
require_cfg "CONFIG_MODVERSIONS=y"
require_cfg "CONFIG_CFI_CLANG=y"
require_cfg "CONFIG_CFI_CLANG_SHADOW=y"
require_disabled "CONFIG_DEBUG_FS"

if ! grep -q '^CONFIG_LSM=".*selinux,baseband_guard.*"' "$FINAL_CFG"; then
  echo "ERROR: CONFIG_LSM missing selinux,baseband_guard" >&2
  exit 1
fi

if [ "$LTO_MODE" = "thin" ]; then
  require_cfg "CONFIG_LTO_CLANG_THIN=y"
else
  require_cfg "CONFIG_LTO_CLANG_FULL=y"
fi

if [ "$ENABLE_NETWORKING" = "true" ]; then
  require_cfg "CONFIG_WIREGUARD=y"
  require_cfg "CONFIG_TCP_CONG_BBR=y"
  require_cfg "CONFIG_DEFAULT_BBR=y"
  require_cfg 'CONFIG_DEFAULT_TCP_CONG="bbr"'
  require_cfg "CONFIG_CIFS=y"
fi

echo "[+] Kernel configuration verified successfully ($LTO_MODE LTO)."
