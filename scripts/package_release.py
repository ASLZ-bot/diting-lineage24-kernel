#!/usr/bin/env python3
"""Package AnyKernel3 ZIP, unsigned boot v4 image, metadata, checksums, and release notes."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import shlex
import shutil
from struct import unpack_from
import subprocess
import tempfile
import zipfile

MAX_BOOT_SIZE = 192 * 1024 * 1024  # 192 MiB stock boot partition size


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def extract_numeric_kver(kernel_release: str) -> str:
    match = re.match(r"^(\d+\.\d+\.\d+)", kernel_release.strip())
    if not match:
        raise SystemExit(f"ERROR: cannot parse numeric kernel version from {kernel_release!r}")
    return match.group(1)


def patch_anykernel_script(ak_sh: Path, kernel_string: str) -> None:
    text = ak_sh.read_text(encoding="utf-8")
    replacements = [
        (r"^kernel\.string=.*$", f"kernel.string={kernel_string}"),
        (r"^do\.devicecheck=.*$", "do.devicecheck=1"),
        (r"^device\.name1=.*$", "device.name1=diting"),
        (r"^patch_vbmeta_flag=.*$", "patch_vbmeta_flag=0"),
    ]
    for pattern, repl in replacements:
        new_text, count = re.subn(pattern, repl, text, flags=re.MULTILINE)
        if count != 1:
            raise SystemExit(f"ERROR: expected 1 match for {pattern!r} in anykernel.sh, got {count}")
        text = new_text
    ak_sh.write_text(text, encoding="utf-8")


def build_anykernel_zip(anykernel_dir: Path, image_path: Path, output_zip: Path, kernel_string: str) -> None:
    with tempfile.TemporaryDirectory(prefix="ak3-stage-") as tmp:
        stage = Path(tmp) / "ak3"
        stage.mkdir()
        for entry in ("LICENSE", "META-INF", "anykernel.sh", "banner", "tools"):
            src = anykernel_dir / entry
            if not src.exists():
                raise SystemExit(f"ERROR: missing AnyKernel3 entry: {src}")
            dst = stage / entry
            if src.is_dir():
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)

        patch_anykernel_script(stage / "anykernel.sh", kernel_string)
        shutil.copy2(image_path, stage / "Image")

        if output_zip.exists():
            output_zip.unlink()
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for item in sorted(stage.rglob("*")):
                arcname = item.relative_to(stage).as_posix()
                if item.is_dir():
                    continue
                st = item.stat()
                zi = zipfile.ZipInfo.from_file(item, arcname)
                zi.compress_type = zipfile.ZIP_DEFLATED
                # Preserve POSIX permission bits (especially executable scripts/binaries).
                zi.external_attr = (st.st_mode & 0xFFFF) << 16
                zf.writestr(zi, item.read_bytes())

    with zipfile.ZipFile(output_zip, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise SystemExit(f"ERROR: AnyKernel3 zip corruption detected at {bad}")
        if zf.read("Image") != image_path.read_bytes():
            raise SystemExit("ERROR: Image inside AnyKernel3 zip does not match built Image")


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if proc.returncode != 0:
        raise SystemExit(
            f"ERROR: command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"stdout: {proc.stdout}\nstderr: {proc.stderr}"
        )
    return proc


def build_unsigned_boot_img(
    stock_boot: Path,
    image_path: Path,
    mkbootimg_dir: Path,
    output_boot: Path,
) -> tuple[str, int, str]:
    unpack_py = mkbootimg_dir / "unpack_bootimg.py"
    mkboot_py = mkbootimg_dir / "mkbootimg.py"
    if not unpack_py.is_file() or not mkboot_py.is_file():
        raise SystemExit(f"ERROR: mkbootimg scripts not found under {mkbootimg_dir}")

    with tempfile.TemporaryDirectory(prefix="boot-repack-") as tmp:
        stock_unpack = Path(tmp) / "stock"
        check_unpack = Path(tmp) / "check"
        stock_unpack.mkdir()
        check_unpack.mkdir()

        unpack_res = run_cmd(
            [
                "python3",
                str(unpack_py),
                "--boot_img",
                str(stock_boot),
                "--out",
                str(stock_unpack),
                "--format=mkbootimg",
            ]
        )
        tokens = shlex.split(unpack_res.stdout.strip())
        if not tokens:
            raise SystemExit("ERROR: unpack_bootimg.py returned empty mkbootimg arguments")

        rebuilt_args: list[str] = []
        replaced_kernel = False
        idx = 0
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--kernel" and idx + 1 < len(tokens):
                rebuilt_args.extend(["--kernel", str(image_path)])
                replaced_kernel = True
                idx += 2
                continue
            rebuilt_args.append(tok)
            idx += 1

        if not replaced_kernel:
            raise SystemExit("ERROR: --kernel argument not found in unpack_bootimg output")

        run_cmd(["python3", str(mkboot_py), *rebuilt_args, "-o", str(output_boot)])

        size = output_boot.stat().st_size
        if size <= 0 or size >= MAX_BOOT_SIZE:
            raise SystemExit(f"ERROR: repacked boot.img size {size} out of bounds (< {MAX_BOOT_SIZE})")

        boot_bytes = output_boot.read_bytes()
        if boot_bytes[:8] != b"ANDROID!":
            raise SystemExit("ERROR: repacked boot.img missing ANDROID! magic")
        header_version = unpack_from("<I", boot_bytes, 40)[0]
        if header_version != 4:
            raise SystemExit(f"ERROR: expected boot header v4, got {header_version}")
        if b"AVBf" in boot_bytes[-4096:]:
            raise SystemExit("ERROR: unexpected AVB footer detected in unsigned boot.img")

        info_res = run_cmd(
            [
                "python3",
                str(unpack_py),
                "--boot_img",
                str(output_boot),
                "--out",
                str(check_unpack),
                "--format=info",
            ]
        )

        stock_ramdisk = stock_unpack / "ramdisk"
        check_ramdisk = check_unpack / "ramdisk"
        check_kernel = check_unpack / "kernel"
        if not stock_ramdisk.is_file() or not check_ramdisk.is_file() or not check_kernel.is_file():
            raise SystemExit("ERROR: unpacked kernel or ramdisk missing during verification")

        if check_kernel.read_bytes() != image_path.read_bytes():
            raise SystemExit("ERROR: repacked boot.img kernel does not match built Image")

        stock_rd_sha = sha256_file(stock_ramdisk)
        check_rd_sha = sha256_file(check_ramdisk)
        if stock_rd_sha != check_rd_sha:
            raise SystemExit(
                f"ERROR: ramdisk SHA256 mismatch after repack: {stock_rd_sha} != {check_rd_sha}"
            )

        return stock_rd_sha, size, info_res.stdout.strip()


def write_and_verify_checksums(release_dir: Path, filenames: list[str], checksum_file: Path) -> None:
    lines: list[str] = []
    for name in filenames:
        digest = sha256_file(release_dir / name)
        lines.append(f"{digest}  {name}")
    checksum_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Immediately verify every checksum entry from release_dir.
    for line in checksum_file.read_text(encoding="utf-8").splitlines():
        expected, name = line.split("  ", 1)
        actual = sha256_file(release_dir / name)
        if actual != expected:
            raise SystemExit(f"ERROR: checksum verification failed for {name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--stock-boot", required=True, type=Path)
    parser.add_argument("--anykernel-dir", required=True, type=Path)
    parser.add_argument("--mkbootimg-dir", required=True, type=Path)
    parser.add_argument("--abi-report", required=True, type=Path)
    parser.add_argument("--release-dir", required=True, type=Path)
    parser.add_argument("--lineage-date", required=True)
    parser.add_argument("--meta-json", required=True, type=Path)
    args = parser.parse_args()

    meta = json.loads(args.meta_json.read_text(encoding="utf-8"))
    image_path = args.out_dir / "arch/arm64/boot/Image"
    release_file = args.out_dir / "include/config/kernel.release"
    if not image_path.is_file() or not release_file.is_file():
        raise SystemExit(f"ERROR: missing kernel build outputs under {args.out_dir}")

    kernel_release = release_file.read_text(encoding="utf-8").strip()
    kver = extract_numeric_kver(kernel_release)
    date_compact = args.lineage_date.replace("-", "").strip()

    args.release_dir.mkdir(parents=True, exist_ok=True)
    base_name = f"Wild-BakaSU-SUSFS-{kver}-LineageOS24-{date_compact}-diting"
    boot_name = f"{base_name}-boot.img"
    ak3_name = f"{base_name}-AnyKernel3.zip"
    abi_name = "abi-check-report.txt"
    info_name = "build-info.txt"
    sums_name = "SHA256SUMS.txt"

    boot_out = args.release_dir / boot_name
    ak3_out = args.release_dir / ak3_name
    abi_out = args.release_dir / abi_name
    if args.abi_report.resolve() != abi_out.resolve():
        shutil.copy2(args.abi_report, abi_out)

    kernel_string = f"{kernel_release} | LineageOS 24 {date_compact} | diting"
    build_anykernel_zip(args.anykernel_dir, image_path, ak3_out, kernel_string)
    ramdisk_sha256, boot_size, _boot_info = build_unsigned_boot_img(
        args.stock_boot, image_path, args.mkbootimg_dir, boot_out
    )

    abi_lines = abi_out.read_text(encoding="utf-8").splitlines()
    abi_summary = " | ".join(abi_lines[:2])
    lto_label = "FullLTO" if meta.get("lto_mode") == "full" else "ThinLTO"
    net_enabled = str(meta.get("enable_networking", "false")).lower() == "true"
    features = "BakaSU + SUSFS + Ptrace/Unicode + Baseband Guard + OverlayFS/TMPFS"
    if net_enabled:
        features += " + Networking (WireGuard/BBR/IPSet/CIFS)"

    build_info_lines = [
        f"Redmi K50 Ultra (diting) | LineageOS 24.0 {date_compact} nightly | {kernel_release}",
        features,
        f"Clang: {meta.get('clang_dir', 'unknown')}, {lto_label}, CFI and MODVERSIONS retained.",
        f"Component mode: {meta.get('component_mode', 'unknown')}",
        f"kernel {meta.get('kernel_rev', 'unknown')}",
        f"BakaSU {meta.get('bakasu_commit', 'unknown')}",
        f"susfs4ksu {meta.get('susfs_commit', 'unknown')}",
        f"kernel/Baseband-guard {meta.get('bbg_commit', 'unknown')}",
        f"wildkernels {meta.get('wildkernels_commit', 'unknown')}",
        f"kernel_patches {meta.get('kernel_patches_commit', 'unknown')}",
        f"AnyKernel3 {meta.get('anykernel3_commit', 'unknown')}",
        f"mkbootimg {meta.get('mkbootimg_commit', 'unknown')}",
        f"boot.img size: {boot_size} bytes (unsigned header v4, no AVB footer)",
        f"ramdisk SHA256: {ramdisk_sha256}",
        abi_summary,
        "Scope: vendor_boot modules only. Does NOT cover vendor_dlkm, real-device boot, hardware peripherals, or root manager behavior.",
    ]
    (args.release_dir / info_name).write_text("\n".join(build_info_lines) + "\n", encoding="utf-8")

    write_and_verify_checksums(
        args.release_dir,
        [boot_name, ak3_name, abi_name, info_name],
        args.release_dir / sums_name,
    )

    notes_lines = [
        f"## Redmi K50 Ultra (`diting`) LineageOS 24 自定义内核 — `{date_compact}`",
        "",
        f"- **内核版本**：`{kernel_release}`",
        f"- **功能组合**：{features}",
        f"- **编译工具链**：`{meta.get('clang_dir', 'unknown')}`（`{lto_label}`，保留 `CONFIG_CFI_CLANG` 与 `CONFIG_MODVERSIONS`）",
        f"- **组件来源模式**：`{meta.get('component_mode', 'unknown')}`",
        f"- **ABI 校验（仅 `vendor_boot`）**：{abi_summary}",
        "",
        "### 上游源码与提交",
        "",
        "| 组件 | 提交哈希 |",
        "| --- | --- |",
        f"| `LineageOS/android_kernel_xiaomi_sm8450` | `{meta.get('kernel_rev', 'unknown')}` |",
        f"| `Baka-SU/BakaSU` | `{meta.get('bakasu_commit', 'unknown')}` |",
        f"| `simonpunk/susfs4ksu` | `{meta.get('susfs_commit', 'unknown')}` |",
        f"| `vc-teahouse/Baseband-guard` | `{meta.get('bbg_commit', 'unknown')}` |",
        f"| `WildKernels/GKI_KernelSU_SUSFS` | `{meta.get('wildkernels_commit', 'unknown')}` |",
        f"| `WildKernels/kernel_patches` | `{meta.get('kernel_patches_commit', 'unknown')}` |",
        f"| `WildKernels/AnyKernel3` | `{meta.get('anykernel3_commit', 'unknown')}` |",
        f"| `platform/system/tools/mkbootimg` | `{meta.get('mkbootimg_commit', 'unknown')}` |",
        "",
        "### 使用与风险提示",
        "",
        f"- 两种刷入包二选一：`{ak3_name}`（兼容的 Recovery）或 `{boot_name}`（**未签名** Android boot v4，不含原版 AVB 尾部，仅限已解锁 Bootloader 且系统版本匹配的 `diting`）。",
        "- 刷入前请先备份同版本原版 `boot.img` 与重要数据；若无法启动，进 Fastboot 刷回同版本官方 `boot.img` 即可恢复。",
        "- **验证边界**：本次自动校验仅覆盖 `vendor_boot` 内核模块的导入符号 CRC 和 `Image` 内嵌配置，未覆盖 `vendor_dlkm` 模块、真机启动、硬件外设与管理器行为。未捆绑任何管理器或用户空间模块。",
        f"- 原版 ramdisk SHA256：`{ramdisk_sha256}`。",
        "",
        "### 校验文件",
        "",
        "下载所有文件后可执行 `sha256sum -c SHA256SUMS.txt` 复核完整性。",
        "",
    ]
    (args.release_dir / "release-notes.md").write_text("\n".join(notes_lines), encoding="utf-8")
    print(f"Packaged release artifacts into {args.release_dir}")
    print(f"  {boot_name} ({boot_size} bytes)")
    print(f"  {ak3_name} ({ak3_out.stat().st_size} bytes)")


if __name__ == "__main__":
    main()
