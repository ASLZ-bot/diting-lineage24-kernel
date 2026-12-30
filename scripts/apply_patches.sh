#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -ne 1 ]; then
  echo "Usage: $0 <WORK_DIR>" >&2
  exit 1
fi

WORK_DIR="$(cd "$1" && pwd)"
KERNEL_DIR="$WORK_DIR/kernel"
BAKASU_DIR="$WORK_DIR/BakaSU"
SUSFS_DIR="$WORK_DIR/susfs4ksu"
WILD_DIR="$WORK_DIR/wildkernels"
PATCHES_DIR="$WORK_DIR/kernel_patches"
BBG_SRC_DIR="$WORK_DIR/Baseband-guard"

for d in "$KERNEL_DIR" "$BAKASU_DIR" "$SUSFS_DIR" "$WILD_DIR" "$PATCHES_DIR" "$BBG_SRC_DIR"; do
  if [ ! -d "$d" ]; then
    echo "ERROR: required directory missing: $d" >&2
    exit 1
  fi
done

if [ ! -d "$BAKASU_DIR/.git" ]; then
  echo "ERROR: BakaSU must be a full git clone containing .git (needed by Kbuild version calculation)" >&2
  exit 1
fi

list_rejs() {
  (cd "$KERNEL_DIR" && find . -path './.git' -prune -o -name '*.rej' -print | sort)
}

check_no_new_rejs() {
  local baseline_file="$1"
  local label="$2"
  local current_file
  current_file="$(mktemp)"
  list_rejs > "$current_file"
  local new_rejs
  new_rejs="$(comm -13 "$baseline_file" "$current_file")"
  rm -f "$current_file"
  if [ -n "$new_rejs" ]; then
    echo "ERROR: unresolved .rej files after $label:" >&2
    echo "$new_rejs" >&2
    exit 1
  fi
}

REJ_BASELINE="$(mktemp)"
trap 'rm -f "$REJ_BASELINE"' EXIT
list_rejs > "$REJ_BASELINE"
echo "[*] Pre-existing .rej count: $(wc -l < "$REJ_BASELINE")"

# 1. Host GLIBC >= 2.38 resolve_btfids fix & EROFS LZ4 margin fix
GLIBC_VERSION="$(ldd --version 2>/dev/null | head -n 1 | awk '{print $NF}')"
echo "[*] Detected GLIBC version: ${GLIBC_VERSION:-unknown}"
if [ -n "$GLIBC_VERSION" ] && [ "$(printf '%s\n' "2.38" "$GLIBC_VERSION" | sort -V | head -n 1)" = "2.38" ]; then
  BTF_MAKEFILE="$KERNEL_DIR/tools/bpf/resolve_btfids/Makefile"
  if [ -f "$BTF_MAKEFILE" ]; then
    if grep -q '\$(Q)\$(MAKE) -C \$(SUBCMD_SRC) OUTPUT=\$(abspath \$(dir \$@))\/ \$(abspath \$@)' "$BTF_MAKEFILE"; then
      sed -i '/\$(Q)\$(MAKE) -C \$(SUBCMD_SRC) OUTPUT=\$(abspath \$(dir \$@))\/ \$(abspath \$@)/s//$(Q)$(MAKE) -C $(SUBCMD_SRC) EXTRA_CFLAGS="$(CFLAGS)" OUTPUT=$(abspath $(dir $@))\/ $(abspath $@)/' "$BTF_MAKEFILE"
      echo "[+] Applied GLIBC >= 2.38 EXTRA_CFLAGS fix to resolve_btfids/Makefile"
    elif grep -q 'EXTRA_CFLAGS' "$BTF_MAKEFILE"; then
      echo "[*] EXTRA_CFLAGS already present in resolve_btfids/Makefile"
    else
      echo "[!] Expected SUBCMD_SRC make pattern not found in resolve_btfids/Makefile; continuing"
    fi
  fi
fi

python3 "$WILD_DIR/.github/scripts/patch-erofs-lz4-margin.py" "$KERNEL_DIR"
echo "[+] Applied EROFS LZ4 margin fix"

# 2. Integrate BakaSU (no Kbuild edits; full git clone preserves clean version)
ln -sfn ../../BakaSU/kernel "$KERNEL_DIR/drivers/kernelsu"
# Symlink resolves relative to kernel/drivers/, so ensure BakaSU sits beside kernel/.
if [ ! -e "$KERNEL_DIR/drivers/kernelsu/Kconfig" ]; then
  echo "ERROR: BakaSU symlink broken: $KERNEL_DIR/drivers/kernelsu/Kconfig not accessible" >&2
  exit 1
fi

if ! grep -q 'kernelsu/' "$KERNEL_DIR/drivers/Makefile"; then
  printf '\nobj-$(CONFIG_KSU) += kernelsu/\n' >> "$KERNEL_DIR/drivers/Makefile"
  echo "[+] Added kernelsu entry to drivers/Makefile"
fi

if ! grep -q 'drivers/kernelsu/Kconfig' "$KERNEL_DIR/drivers/Kconfig"; then
  awk '
    { lines[NR] = $0 }
    END {
      last = 0
      for (i = 1; i <= NR; i++) {
        if (lines[i] ~ /^endmenu[[:space:]]*$/) last = i
      }
      if (last == 0) exit 1
      for (i = 1; i <= NR; i++) {
        if (i == last) print "source \"drivers/kernelsu/Kconfig\""
        print lines[i]
      }
    }' "$KERNEL_DIR/drivers/Kconfig" > "$KERNEL_DIR/drivers/Kconfig.tmp"
  mv "$KERNEL_DIR/drivers/Kconfig.tmp" "$KERNEL_DIR/drivers/Kconfig"
  echo "[+] Added kernelsu Kconfig source to drivers/Kconfig"
fi

# 3. Integrate SUSFS (BakaSU does not use 10_enable_susfs_for_ksu.patch)
cp -f "$SUSFS_DIR/kernel_patches/fs/"* "$KERNEL_DIR/fs/"
cp -f "$SUSFS_DIR/kernel_patches/include/linux/"* "$KERNEL_DIR/include/linux/"

python3 "$WILD_DIR/.github/scripts/susfs_guard_priority_helpers.py" "$KERNEL_DIR/fs/susfs.c"
if ! grep -q 'i_user_ns' "$KERNEL_DIR/include/linux/fs.h"; then
  python3 "$WILD_DIR/.github/scripts/susfs_idmap_compat.py" "$KERNEL_DIR/fs/susfs.c"
fi

SUSFS_PATCH="$SUSFS_DIR/kernel_patches/50_add_susfs_in_gki-android12-5.10.patch"
if [ ! -f "$SUSFS_PATCH" ]; then
  echo "ERROR: missing SUSFS patch: $SUSFS_PATCH" >&2
  exit 1
fi

set +e
(cd "$KERNEL_DIR" && patch -p1 --forward -F 3 < "$SUSFS_PATCH")
SUSFS_RC=$?
set -e
echo "[*] SUSFS patch exited with status $SUSFS_RC"

# Resolve only known LTS reject files using upstream WildKernels fixup patches.
if [ -f "$KERNEL_DIR/fs/stat.c.rej" ]; then
  STAT_FIX="$WILD_DIR/.github/actions/susfs-patches/stat_vfs_statx_lts.patch"
  echo "[*] Applying known fs/stat.c LTS compatibility fix"
  (cd "$KERNEL_DIR" && patch -p1 --forward < "$STAT_FIX")
  rm -f "$KERNEL_DIR/fs/stat.c.rej"
  echo "[+] Resolved fs/stat.c.rej"
fi

if [ -f "$KERNEL_DIR/scripts/kallsyms.c.rej" ]; then
  KALLSYMS_FIX="$WILD_DIR/.github/actions/susfs-patches/scripts_kallsyms_no_lto_clang.patch"
  echo "[*] Applying known scripts/kallsyms.c compatibility fix"
  (cd "$KERNEL_DIR" && patch -p1 --forward < "$KALLSYMS_FIX")
  rm -f "$KERNEL_DIR/scripts/kallsyms.c.rej"
  echo "[+] Resolved scripts/kallsyms.c.rej"
fi

check_no_new_rejs "$REJ_BASELINE" "SUSFS patch"

python3 "$WILD_DIR/.github/scripts/susfs_fdinfo_fanotify_arity.py" "$KERNEL_DIR"
if grep -q 'VMA_PAD_START(' "$KERNEL_DIR/fs/proc/task_mmu.c" \
   && ! grep -qE '#include <linux/pgsize_migration(_inline)?\.h>|define VMA_PAD_START' "$KERNEL_DIR/fs/proc/task_mmu.c"; then
  sed -i '1a #ifndef VMA_PAD_START\n#define VMA_PAD_START(vma) ((vma)->vm_end)\n#endif' "$KERNEL_DIR/fs/proc/task_mmu.c"
  echo "[+] Added VMA_PAD_START fallback macro to fs/proc/task_mmu.c"
fi

# 4. Integrate Baseband Guard locally from pre-fetched checkout (modern DEFINE_LSM kernel)
if ! grep -q '#define DEFINE_LSM(lsm)' "$KERNEL_DIR/include/linux/lsm_hooks.h"; then
  echo "ERROR: expected modern DEFINE_LSM infrastructure in include/linux/lsm_hooks.h" >&2
  exit 1
fi

rm -rf "$KERNEL_DIR/Baseband-guard"
cp -a "$BBG_SRC_DIR" "$KERNEL_DIR/Baseband-guard"
ln -sfn ../Baseband-guard "$KERNEL_DIR/security/baseband-guard"

if ! grep -q 'baseband-guard/' "$KERNEL_DIR/security/Makefile"; then
  printf '\nobj-$(CONFIG_BBG) += baseband-guard/\n' >> "$KERNEL_DIR/security/Makefile"
  echo "[+] Added baseband-guard entry to security/Makefile"
fi

if ! grep -q 'security/baseband-guard/Kconfig' "$KERNEL_DIR/security/Kconfig"; then
  awk '
    { lines[NR] = $0 }
    END {
      last = 0
      for (i = 1; i <= NR; i++) {
        if (lines[i] ~ /^endmenu[[:space:]]*$/) last = i
      }
      if (last == 0) exit 1
      for (i = 1; i <= NR; i++) {
        if (i == last) print "source \"security/baseband-guard/Kconfig\""
        print lines[i]
      }
    }' "$KERNEL_DIR/security/Kconfig" > "$KERNEL_DIR/security/Kconfig.tmp"
  mv "$KERNEL_DIR/security/Kconfig.tmp" "$KERNEL_DIR/security/Kconfig"
  echo "[+] Added baseband-guard Kconfig source to security/Kconfig"
fi

python3 "$WILD_DIR/.github/scripts/bbg_618_compat.py" "$KERNEL_DIR/security/baseband-guard"
sed -i '/^config LSM$/,/^help$/{ /^[[:space:]]*default/ { /baseband_guard/! s/selinux/selinux,baseband_guard/ } }' "$KERNEL_DIR/security/Kconfig"
if ! grep -q 'baseband_guard' "$KERNEL_DIR/security/Kconfig"; then
  echo "ERROR: failed to register baseband_guard in security/Kconfig" >&2
  exit 1
fi
echo "[+] Integrated Baseband Guard"

# 5. Apply Ptrace and Unicode bypass fix patches
(cd "$KERNEL_DIR" && patch -p1 -F 3 < "$PATCHES_DIR/gki_ptrace.patch")
(cd "$KERNEL_DIR" && patch -p1 --forward < "$PATCHES_DIR/common/unicode_bypass_fix_6.1-.patch")
check_no_new_rejs "$REJ_BASELINE" "Ptrace and Unicode patches"

echo "[+] All patches applied cleanly with zero new reject files."
