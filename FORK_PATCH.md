# 自定义补丁分支维护说明（fork: xxcccccccdswvbna/unihome）

- **基线固定**：上游 `v1.2.5`（commit `dbd3a14`），不自动跟随上游新版。
- **已移除的自动化**：
  - `upstream-sync.yml`（每天定时对比上游并发提醒 issue）
  - `release.yml`（需上游私有仓库 `elvin-li/smarthome-core` 编译令牌 `SMARTHOME_CORE_TOKEN`，fork 无法运行）
- **补丁内容**：领普 MiBeacon 零长度按键事件（单击 `0x560c` / 双击 `0x560d` / 长按 `0x560e`）本地解析与桥接修复。
  - 仓库源码补丁：`unihome/ble/adapter.py`、`unihome/core/hub.py`
  - zip 注入专用（与 HA 1.2.5 线上实测文件逐字节一致）：`fork_patch/_lib/unihome/...`
  - 原因：官方 `build_release_zip.py` 会压缩/混淆源码，直接用未压缩源码覆盖 zip 内文件会改变格式；用实测过的压缩态文件注入官方 zip，可保证只改这两处、Rust 预编译库与上游完全一致。
- **如何出新版本（手动）**：
  - 方式 A（网页）：Actions → `linp-release` → Run workflow → 填新 `release_tag`（如 `v1.2.5-linp2`），`base_tag` 保持 `v1.2.5` → 自动构建并发布正式版 Release（非 prerelease）。
  - 方式 B（本地）：运行 `python scripts/linp_build_release.py --base-tag v1.2.5 --out dist/unihome.zip`，将 `dist/unihome.zip` 上传到对应 tag 的 GitHub Release（正式版，非 draft/prerelease，资产名必须为 `unihome.zip`）。
- **HA 商店**：通过自定义仓库 `xxcccccccdswvbna/unihome` 安装。以后商店只提示本仓库新版本；若要重新跟随上游某个版本，需人工核对上游改动并重打补丁后更新 `TARGETS` 的基准 SHA256。
