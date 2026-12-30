#!/usr/bin/env python3
"""Verify vendor_boot module symbol CRCs against vmlinux.symvers and check Image IKCONFIG."""
from __future__ import annotations

import argparse
import gzip
from pathlib import Path
import re
from struct import unpack_from
import subprocess
import sys


def extract_vendor_boot_imports(vendor_boot_path: Path) -> tuple[int, dict[str, int]]:
    raw = vendor_boot_path.read_bytes()
    if raw[:8] != b"VNDRBOOT":
        raise SystemExit(f"ERROR: {vendor_boot_path} is not a VNDRBOOT image")
    header_version, page_size, _, _, ramdisk_size = unpack_from("<5I", raw, 8)
    if header_version != 4:
        raise SystemExit(f"ERROR: unsupported vendor_boot header version: {header_version}")
    if page_size == 0 or ramdisk_size == 0 or page_size + ramdisk_size > len(raw):
        raise SystemExit("ERROR: invalid vendor_boot ramdisk bounds")

    proc = subprocess.run(
        ["lz4", "-dc"],
        input=raw[page_size : page_size + ramdisk_size],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        raise SystemExit(f"ERROR: lz4 decompression failed: {proc.stderr.decode(errors='replace')}")
    cpio = proc.stdout

    imports: dict[str, int] = {}
    exports: set[str] = set()
    modules: set[str] = set()
    pos = 0
    while True:
        idx = cpio.find(b"070701", pos)
        if idx < 0:
            break
        if idx + 110 > len(cpio):
            raise SystemExit("ERROR: truncated CPIO header")
        filesize = int(cpio[idx + 54 : idx + 62], 16)
        namesize = int(cpio[idx + 94 : idx + 102], 16)
        name_end = idx + 110 + namesize
        if name_end > len(cpio):
            raise SystemExit("ERROR: truncated CPIO filename")
        name = cpio[idx + 110 : name_end - 1].decode("utf-8", errors="replace")
        data_start = (name_end + 3) & ~3
        data_end = data_start + filesize
        if data_end > len(cpio):
            raise SystemExit(f"ERROR: truncated CPIO payload for {name}")
        pos = (data_end + 3) & ~3

        if not name.endswith(".ko"):
            continue
        elf = cpio[data_start:data_end]
        if elf[:6] != b"\x7fELF\x02\x01":
            raise SystemExit(f"ERROR: {name} is not a little-endian ELF64 module")
        if name in modules:
            raise SystemExit(f"ERROR: duplicate module in vendor_boot: {name}")
        modules.add(name)

        shoff = unpack_from("<Q", elf, 40)[0]
        shentsize, shnum, shstrndx = unpack_from("<HHH", elf, 58)
        if shoff == 0 or shstrndx >= shnum:
            raise SystemExit(f"ERROR: invalid ELF section table in {name}")
        shstr_off = unpack_from("<Q", elf, shoff + shstrndx * shentsize + 24)[0]
        found_versions = False

        for sec_idx in range(shnum):
            ent = shoff + sec_idx * shentsize
            name_off = unpack_from("<I", elf, ent)[0]
            str_start = shstr_off + name_off
            str_end = elf.index(b"\0", str_start)
            sec_name = elf[str_start:str_end]
            sec_off, sec_size = unpack_from("<QQ", elf, ent + 24)
            sec_data = elf[sec_off : sec_off + sec_size]

            if sec_name == b"__ksymtab_strings":
                exports.update(
                    sym for sym in sec_data.decode("utf-8", errors="replace").split("\0") if sym
                )
            elif sec_name == b"__versions":
                if sec_size == 0 or sec_size % 64 != 0:
                    raise SystemExit(f"ERROR: malformed __versions section in {name}")
                found_versions = True
                for item_off in range(0, sec_size, 64):
                    crc, raw_sym = unpack_from("<Q56s", sec_data, item_off)
                    sym = raw_sym.split(b"\0", 1)[0].decode("utf-8")
                    crc32 = crc & 0xFFFFFFFF
                    prev = imports.get(sym)
                    if prev is not None and prev != crc32:
                        raise SystemExit(
                            f"ERROR: conflicting CRC for {sym} in vendor_boot: {prev:08x} vs {crc32:08x}"
                        )
                    imports[sym] = crc32

        if not found_versions:
            raise SystemExit(f"ERROR: module {name} missing __versions section")

    required = {sym: crc for sym, crc in imports.items() if sym not in exports}
    return len(modules), required


def load_vmlinux_symvers(symvers_path: Path) -> dict[str, int]:
    symbols: dict[str, int] = {}
    for line in symvers_path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) < 3:
            continue
        crc_str, sym, mod = parts[0], parts[1], parts[2]
        if mod == "vmlinux":
            symbols[sym] = int(crc_str, 16)
    return symbols


def verify_image_and_ikconfig(image_path: Path, config_path: Path) -> str:
    image = image_path.read_bytes()
    ver_match = re.search(rb"Linux version 5\.10\.[^\x00\n]+", image)
    if not ver_match:
        raise SystemExit("ERROR: could not find 'Linux version 5.10.*' string in built Image")
    version_line = ver_match.group(0).decode("utf-8", errors="replace")

    if b"IKCFG_ST" not in image or b"IKCFG_ED" not in image:
        raise SystemExit("ERROR: built Image does not contain embedded IKCONFIG markers")
    gz_blob = image.split(b"IKCFG_ST", 1)[1].split(b"IKCFG_ED", 1)[0]
    embedded_cfg = gzip.decompress(gz_blob)
    disk_cfg = config_path.read_bytes()
    if embedded_cfg != disk_cfg:
        raise SystemExit("ERROR: embedded IKCONFIG in Image does not match .config")

    cfg_lines = set(embedded_cfg.splitlines())
    required_flags = [
        b"CONFIG_KSU=y",
        b"CONFIG_KSU_SUSFS=y",
        b"CONFIG_BBG=y",
        b"CONFIG_OVERLAY_FS=y",
        b"CONFIG_TMPFS_POSIX_ACL=y",
        b"CONFIG_TMPFS_XATTR=y",
        b"CONFIG_MODVERSIONS=y",
        b"CONFIG_CFI_CLANG=y",
        b"CONFIG_CFI_CLANG_SHADOW=y",
    ]
    missing_flags = [flag.decode() for flag in required_flags if flag not in cfg_lines]
    if missing_flags:
        raise SystemExit(f"ERROR: missing required flags in embedded IKCONFIG: {', '.join(missing_flags)}")
    return version_line


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vendor-boot", required=True, type=Path)
    parser.add_argument("--symvers", required=True, type=Path)
    parser.add_argument("--image", required=True, type=Path)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--build-date", required=True)
    parser.add_argument("--min-modules", type=int, default=200)
    parser.add_argument("--min-imports", type=int, default=1500)
    args = parser.parse_args()

    mod_count, required = extract_vendor_boot_imports(args.vendor_boot)
    if mod_count < args.min_modules:
        raise SystemExit(
            f"ERROR: vendor_boot module count {mod_count} is below minimum {args.min_modules}"
        )
    if len(required) < args.min_imports:
        raise SystemExit(
            f"ERROR: vmlinux import count {len(required)} is below minimum {args.min_imports}"
        )

    built_symbols = load_vmlinux_symvers(args.symvers)
    if not built_symbols:
        raise SystemExit(f"ERROR: no vmlinux symbols found in {args.symvers}")

    missing = sorted(sym for sym in required if sym not in built_symbols)
    mismatched = sorted(
        sym for sym in required if sym in built_symbols and built_symbols[sym] != required[sym]
    )
    matched_count = len(required) - len(missing) - len(mismatched)

    report_lines = [
        f"LineageOS 24.0 diting {args.build_date} vendor_boot only: {mod_count} modules",
        f"Matches {matched_count}/{len(required)}, missing {len(missing)}, CRC mismatch {len(mismatched)}",
    ]
    for sym in ("module_layout", "__kmalloc", "printk"):
        if sym in built_symbols:
            report_lines.append(f"Sample {sym}=0x{built_symbols[sym]:08x}")
    report_lines.extend(f"MISSING {sym}" for sym in missing)
    report_lines.extend(
        f"MISMATCH {sym} stock={required[sym]:08x} built={built_symbols[sym]:08x}"
        for sym in mismatched
    )

    # Always write the ABI report before failing so CI can upload it for inspection.
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(report_lines) + "\n", encoding="utf-8")
    print("\n".join(report_lines[:20]))

    if missing or mismatched:
        print(
            f"ERROR: ABI gate failed (missing={len(missing)}, mismatch={len(mismatched)})",
            file=sys.stderr,
        )
        raise SystemExit(1)

    version_line = verify_image_and_ikconfig(args.image, args.config)
    print(f"Image version: {version_line}")
    print("IKCONFIG check: OK")


if __name__ == "__main__":
    main()
