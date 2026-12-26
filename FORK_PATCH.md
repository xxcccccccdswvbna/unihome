# 自定义补丁分支维护说明（fork: xxcccccccdswvbna/unihome）

## 基线与补丁策略

- 补丁内容：领普 MiBeacon 零长度按键事件（单击 `0x560c` / 双击 `0x560d` / 长按 `0x560e`）本地解析与虚拟按键桥接。
- **上游已原生吸收修复（Issue #140）**：上游作者已把本补丁思路吸收进 **官方正式版 `v1.2.6`**（提交 `9efc021a`，作者回复见 Issue #140）。作者在 `main` 上的中间版本提交曾命名为 `v1.2.9`（`f09ce15a`），最终正式对外发布的版本号为 **`v1.2.6`**，二者是同一批按键修复。
  - 自 `v1.2.6` 起的上游正式包：`adapter.py` 使用 `parse_objects(plain, stop_on_zero_len=False)`，Rust `ingest_mibeacon_fast` 放行零长度事件，`hub.py` 支持 `(6,1)`/`(6,2)` 桥接与防双触发。
  - 因此本流水线对**已含原生修复的基线**自动改为**官方 zip 原样透传（0 文件改动）**，不再叠旧补丁（避免重复桥接）；仅对 `v1.2.5` 等旧基线保留锚点补丁兜底。无论哪种模式，发布前都必须在 GitHub Runner 上用原生 Rust 核心跑通逐帧冒烟测试。
- 当前商店已安装基线：`v1.2.5-linp1`（基于上游正式版 `v1.2.5`）。
- **自动跟随上游正式 Release**：新增 `linp-upstream-sync` 工作流（每 6 小时一次，cron `23 */6 * * *`）。
  - 只认上游 `elvin-li/unihome` 已正式发布的 Release（非 draft、非 prerelease、且含 `unihome.zip`）。仅有 git tag、还没出正式 Release 的版本（如检查时的 `v1.2.6`/`v1.2.7` tag）**不会**触发同步。
  - **不在 fork 编译 Rust**：直接下载上游官方 `unihome.zip`，校验官方 `SHA256SUMS.txt`（如列出该文件）后，用 `scripts/linp_apply_zip_patch.py` 在上游压缩态的两个 Python 文件上按**唯一锚点**重打补丁。
  - 相比整文件覆盖，锚点重打能保留上游在 `adapter.py`/`hub.py` 里的其他修复；且若上游改动导致锚点不再唯一或找不到，会**立即中止，绝不出包**。
  - 出包前必须在 GitHub Runner 上通过 `scripts/linp_smoke_test.py`：加载原生 Rust 核心、走 fast 通道实测合成按键广播 `0x560c/0x560d/0x560e` 解密发布 `(6,2)`，并实测 `hub._on_event` 桥接出 `click/double-click/long-press`。
  - 通过后自动创建正式 Release，tag 命名为 `<上游tag>-linp<N>`（例如上游出 `v1.2.8`，自动发 `v1.2.8-linp1`），资产为 `unihome.zip` 与 `SHA256SUMS.txt`。
  - **HA 不自动升级**：HA 商店看到新版本后仍由你手动点「更新」。配置、登录、密钥、SEQ、自动化都保存在 `.storage` 中，商店换包不会丢。
- **失败安全与提醒**：若锚点失效或冒烟测试失败，工作流不会发 Release，而会在本仓库开一个 `[linp-sync]` 开头的 Issue 说明原因（后续重复失败追加评论；之后同步成功会自动关闭该 Issue）。人工修好 `scripts/linp_apply_zip_patch.py` 中的锚点后重跑即可。

## 其他工作流状态

- `release.yml` 与 `upstream-sync.yml` 已删除（前者依赖上游私有仓库 Rust 编译令牌 `SMARTHOME_CORE_TOKEN`，fork 无法运行；后者只是旧的每日提醒）。
- `build-native-core.yml`、`tests.yml`、`validate.yml`、`linp-release.yml` 均只保留手动 `workflow_dispatch` 触发，不会因 push 或定时任务自动编译 Rust 或自动跑上游测试。
- `linp-release`（手动指定 `release_tag` + `base_tag`）仍可用于手动出任意基线的包；内部同样走锚点补丁脚本，所以 `base_tag` 填新版上游 tag 也能用。
- 同步脚本会查询已存在的 `<上游tag>-linpN`，因此同一个上游正式版默认只自动出一次包，不会每 6 小时重复发版。需要为同一上游版本重打包时，手动触发 `linp-upstream-sync` 并勾选 `force`。
- `dry_run` 输入可用于完整演练「下载上游包 → 校验 → 锚点打补丁 → 原生冒烟测试」，而不创建 Release 或改动 Issue。

## 附加扩展说明：美的 0x13 风扇灯驱动已停止打包（2026-12-26 晚起）

- 自本说明更新起，自动同步（`linp-upstream-sync`）与手动出包（`linp-release` / `linp_build_release.py`）**只重打领普按键补丁，严格只变更 `_lib/unihome/ble/adapter.py` 和 `_lib/unihome/core/hub.py` 两个 zip 条目**，不再注入美的风扇灯或其他美的驱动，也不再受美的文件基线哈希限制（上游改动美的文件不会阻塞领普补丁同步）。
- 历史上仅 `v1.2.5-linp2` 这个 Release 内置过风扇灯驱动；HA 上已退回 `v1.2.5-linp1`（纯领普补丁）。
- 源码 `unihome/platforms/midea/` 仍保留在仓库中仅作存档参考，流水线不会读取或打包它。

