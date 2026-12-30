# diting-lineage24-kernel

为 Redmi K50 Ultra（`diting`，型号 `22081212C`）的 **LineageOS 24（Android 17）** 自动构建并校验自定义内核。每天检查一次官方更新，只有上游出现新版本或固定组件提交变化时才会编译并发布。

## 为什么基于 LineageOS 精确源码

Google 通用 `android12-5.10-lts` 符号清单与 LineageOS 24 `diting` 的 `vendor_boot` 模块存在大量符号 CRC 差异（本地曾实测 `1819` 匹配、`684` 不一致）。因此本仓库每次构建都从官方 API 获取 `build-manifest.xml`，锁定以下精确提交：

- `LineageOS/android_kernel_xiaomi_sm8450`
- `platform/prebuilts/clang/host/linux-x86`（自动匹配该提交下最新 `clang-r*`）
- `platform/system/tools/mkbootimg`

所有下载的原版 `boot.img`、`vendor_boot.img` 和 `build-manifest.xml` 均先核对官方 API 给出的 SHA256。

## 功能范围与未改动项

默认构建配置位于 [config/base-clean.fragment](config/base-clean.fragment)：

| 项目 | 状态 | 说明 |
| --- | --- | --- |
| `BakaSU` | 默认开启 | 完整克隆仓库，保留原始提交历史计算版本号，`CONFIG_KSU_MULTI_MANAGER_SUPPORT=n` |
| `SUSFS` | 默认开启 | 跟随 `WildKernels/GKI_KernelSU_SUSFS` 固定提交（可选 `latest-tip`） |
| `Ptrace` / `Unicode` 修复 | 默认应用 | 取自 `WildKernels/kernel_patches` |
| `Baseband Guard` | 默认开启 | 运行时动态插入原版 `CONFIG_LSM` 中 `selinux` 之后 |
| `OverlayFS` / `TMPFS_XATTR` / `TMPFS_POSIX_ACL` | 默认开启 | 保留 `CONFIG_KALLSYMS` / `CONFIG_KALLSYMS_ALL` |
| `CONFIG_CFI_CLANG` / `CONFIG_MODVERSIONS` | 保留 | 默认 `ThinLTO`，可在手动触发时切换 `FullLTO` |
| `WireGuard` / `BBR` / `IPSet` / `CIFS` | 默认关闭 | 手动触发时勾选 `enable_networking` 合入 [config/networking.fragment](config/networking.fragment) |
| 充电、温控、电池参数、调度器 | 未改动 | 未合入任何魔改驱动或 `ReKernel` |

## 自动调度与手动触发

工作流文件：[.github/workflows/build-kernel.yml](.github/workflows/build-kernel.yml)。

- **定时检查**：每日 `17 2 * * *`（UTC，即北京时间 10:17）。
- **去重规则**：Release tag 格式为 `los24-{YYYYMMDD}-k{kernel[:7]}-b{bakasu[:7]}-s{susfs[:7]}`（开启网络片段时追加 `-net`）。目标 tag 已存在时直接跳过。
- **重编不覆盖**：手动设置 `force_build=true` 重编同一 tag 时，发布会追加 `-r{run_number}`，保留历史版本。

手动触发（`workflow_dispatch`）参数：

| 参数 | 默认值 | 可选值与作用 |
| --- | --- | --- |
| `lineage_build_date` | `latest` | `latest` 或指定日期（如 `20261230`） |
| `component_mode` | `wildkernels-verified` | `wildkernels-verified`（取 WildKernels `main.yml` 固定提交）或 `latest-tip`（跟踪分支最新提交） |
| `lto_mode` | `thin` | `thin`（内存占用低）或 `full`（构建时自动创建 16 GiB swap） |
| `enable_networking` | `false` | 是否额外合入 `config/networking.fragment` |
| `force_build` | `false` | 即使同 tag Release 已存在也强制重编 |
| `publish_release` | `true` | ABI 校验通过后是否发布 GitHub Release |

示例：使用 `gh` 手动触发一次默认构建。

```bash
gh workflow run build-kernel.yml \
  -R ASLZ-bot/diting-lineage24-kernel \
  -f lineage_build_date=latest \
  -f component_mode=wildkernels-verified \
  -f lto_mode=thin \
  -f enable_networking=false \
  -f force_build=true \
  -f publish_release=true
```

## ABI 校验与验证边界

每次编译完成后会运行 [scripts/check_abi.py](scripts/check_abi.py)：

- 解析同版本 `vendor_boot.img` 的 LZ4 ramdisk CPIO 中所有 `.ko` 模块（校验数不少于 `200`）。
- 汇总 `__versions` 导入符号并排除 `__ksymtab_strings` 模块间导出符号（校验数不少于 `1500`）。
- 与 `out/vmlinux.symvers` 中 `vmlinux` 导出符号逐一比对 CRC，任何缺失或不匹配都会中止发布并保留 `abi-check-report.txt`。
- 校验 `Image` 内嵌 `IKCONFIG` 与 `out/.config` 字节一致，并确认关键开关已生效。

**未覆盖范围**：自动校验仅覆盖 `vendor_boot` 内核模块符号 CRC 与编译配置，**不包含** `vendor_dlkm` 模块全量核对、真机启动、硬件外设（相机/音频/基带/传感器/快充）或用户空间管理器功能测试。

## 刷入与回滚

每次 Release 提供 5 个文件：`*-boot.img`、`*-AnyKernel3.zip`、`abi-check-report.txt`、`build-info.txt`、`SHA256SUMS.txt`。两种刷入包二选一，**未捆绑任何管理器或用户空间模块**。

1. 下载文件后校验完整性：
   ```bash
   sha256sum -c SHA256SUMS.txt
   ```
2. 提前备份当前同版本官方 `boot.img` 与重要数据，确认设备已解锁 Bootloader 且系统日期与 Release 一致。
3. 刷入方式（二选一）：
   - 兼容的 Recovery：刷入 `*-AnyKernel3.zip`（已启用 `do.devicecheck=1`、`device.name1=diting`、`patch_vbmeta_flag=0`）。
   - Fastboot：刷入 `*-boot.img`（**未签名** Android boot v4，不含原版 AVB 尾部，仅适用于已解锁设备）。
     ```bash
     fastboot flash boot Wild-BakaSU-SUSFS-<kver>-LineageOS24-<date>-diting-boot.img
     ```
4. 回滚：若出现无法启动或异常，进入 Fastboot 刷回同版本 LineageOS 官方 `boot.img`：
   ```bash
   fastboot flash boot boot.img
   ```

## 目录说明

- [scripts/resolve_sources.py](scripts/resolve_sources.py)：查询 LineageOS API、解析 `build-manifest.xml` 与上游提交、执行发布去重。
- [scripts/apply_patches.sh](scripts/apply_patches.sh)：应用 GLIBC/EROFS 修复、BakaSU、SUSFS、Baseband Guard、Ptrace 与 Unicode 补丁，并严格拦截未解决的 `.rej`。
- [scripts/configure_kernel.sh](scripts/configure_kernel.sh)：从原版 `boot.img` 提取 `stock.config` 与动态 `CONFIG_LSM`，合并片段并校验最终 `.config`。
- [scripts/check_abi.py](scripts/check_abi.py)：校验 `vendor_boot` 模块符号 CRC 与内嵌 `IKCONFIG`。
- [scripts/package_release.py](scripts/package_release.py)：打包 AnyKernel3 ZIP 与未签名 boot v4 镜像，复核 `ramdisk` 与 `Image` 一致性，生成元数据、`SHA256SUMS.txt` 与 Release 说明。

## 上游致谢与许可证

本仓库自身的脚本、工作流、配置片段与文档采用 **GPL-3.0-or-later**（见 [LICENSE](LICENSE)）。构建时拉取的上游内核与第三方组件各自保留其原始许可证，每次发布的 `build-info.txt` 与 Release 正文都会记录精确提交哈希：

- [LineageOS/android_kernel_xiaomi_sm8450](https://github.com/LineageOS/android_kernel_xiaomi_sm8450)
- [Baka-SU/BakaSU](https://github.com/Baka-SU/BakaSU)
- [simonpunk/susfs4ksu](https://gitlab.com/simonpunk/susfs4ksu)
- [WildKernels/GKI_KernelSU_SUSFS](https://github.com/WildKernels/GKI_KernelSU_SUSFS)
- [WildKernels/kernel_patches](https://github.com/WildKernels/kernel_patches)
- [vc-teahouse/Baseband-guard](https://github.com/vc-teahouse/Baseband-guard)
- [WildKernels/AnyKernel3](https://github.com/WildKernels/AnyKernel3)
- AOSP `platform/system/tools/mkbootimg` 与 `platform/prebuilts/clang/host/linux-x86`
