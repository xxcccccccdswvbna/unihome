# 自定义补丁分支维护说明（fork: xxcccccccdswvbna/unihome）

## 基线与补丁策略

- 补丁内容：领普 MiBeacon 零长度按键事件（单击 `0x560c` / 双击 `0x560d` / 长按 `0x560e`）本地解析与虚拟按键桥接。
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

## 附加扩展：美的 0x13 风扇灯本地驱动（2026-12-26）

- 除领普按键补丁外，fork 在源码 `unihome/platforms/midea/`（`__init__.py`、`protocol.py`、`security.py`、`client.py`、`converter.py`、`transport.py`）增加了美的 `0x13` 风扇灯原生本地驱动：支持风扇开关与 6 个固定风速档位（`1/21/41/61/81/100`）以及灯开关、亮度、色温，生成 `fan` + `light` 两类 HA 实体。
- 底层使用 T_ 内层 AES-ECB V2 包（`security.py` 中 `encode_t_inner_v2`/`decode_t_inner_v2`）+ `0xAA`（无 CRC8）UART 帧；与美的官方 Lua `build_control` 对拍 500/500 字节级一致。
- `scripts/linp_apply_zip_patch.py` 通过上游自带的 `strip_python` 把上述 6 个正常源码文件压成 `_lib` 格式注入 zip（连同两个锚点补丁文件，共严格变更 8 个条目，其余 504 个文件逐字节不变）。
- **美的上游改动保护（fail-closed）**：注入前会比对基线 zip 中这 6 个 `_lib` 文件的哈希是否等于 `MIDEA_V125_BASE_HASHES`（v1.2.5 官方值）。若上游新版本改动了这些美的文件，自动同步会主动中止（不覆盖上游美的改动），自动开 `[linp-sync]` Issue 提醒人工合并源码后更新哈希表。领普按键锚点补丁本身仍可独立跟随上游。
- 不支持 `0x13` 以外的新设备类型（如 `0xDB` 洗衣机、`0xCA` 冰箱不会匹配 `MODEL_FANLIGHT`；不要把非 0x13/0xAC/0xCC 的美的设备填进 `options.midea`）。

