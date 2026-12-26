# UniHome 领普按键本地补丁与上游自动同步方案说明

> 适用仓库：`xxcccccccdswvbna/unihome`（上游 `elvin-li/unihome` 的 fork）
> 文档日期：2026-12-26
> 当前首个固化版本：`v1.2.5-linp1`（基线：上游正式版 `v1.2.5`）

---

## 1. 背景：为什么要做这套方案

家里的领普温湿度与按键传感器（型号 `linp.sensor_ht.ks2bb`，走蓝牙 MiBeacon / FE95 广播，**不是** Mesh 子设备）在 UniHome 官方 `v1.2.5` 上存在三个叠加问题：

1. **云端依赖问题**：UniHome 默认把这类 BLE 传感器当云端设备轮询，米家网关离线或云端停用时只回放旧数据，温湿度不刷新、按键不响应。
2. **本地广播解析缺陷**：按键广播解密后其实是零长度对象（`0c5600` 单击 / `0d5600` 双击 / `0e5600` 长按），上游解析器遇到长度字节 `0x00` 就提前停止，导致对象列表为空。
3. **官方升级覆盖风险与闭源核心限制**：
   - 直接在 HA 服务器上改文件属于「一次性本地补丁」，下次商店升级就会被覆盖；
   - 想从源码自己编译整个插件也不行：UniHome 的核心 Rust 库在私有仓库 `elvin-li/smarthome-core`，官方编译流水线需要私有令牌 `SMARTHOME_CORE_TOKEN`，个人 fork 拿不到；
   - 如果 fork 直接照搬上游的每日同步或自动编译 workflow，只会失败，或者把上游未适配的新代码直接推给用户。

**因此目标定为三件事：**
- 补丁**永久固化**到自有 fork，不依赖手动登录服务器重打；
- 补丁**自动跟随上游正式 Release**（上游修 bug、出新功能时不用人工守着同步）；
- **绝不碰私有 Rust 编译**，且任何环节出问题都「安全失败（fail-closed）」，宁可不发包也不发坏包到 HA。

---

## 2. 总体架构与运行流程

整套自动化完全运行在 **GitHub Actions** 上，HA 主机平时零额外负担。

```text
每 6 小时定时（或手动 Run workflow）
        │
        ▼
查询上游 elvin-li/unihome 正式 Release
（非 draft、非 prerelease、含 unihome.zip）
        │
        ├─ 无新正式版 / 该上游版本已有 -linpN 包 ──► 直接结束（不重复发包）
        │
        ▼
下载上游官方 unihome.zip
校验上游官方 SHA256SUMS.txt（若包含该文件）
        │
        ▼
锚点重打补丁（只改 zip 内 2 个压缩态 .py 文件）
- adapter.py：零长度对象解析 + fast 空对象补解析
- hub.py：按键事件桥接修正
（其余文件和全部 Rust .so 保持上游原字节不变）
        │
        ▼
离线冒烟测试（Ubuntu Runner 真加载 Rust .so）
1. 合成加密广播走原生 fast 通道 → 必须收到 single/double/hold
2. hub._on_event 桥接 → 必须收到 click/double-click/long-press
        │
        ├─ 任何一步失败 ──► 拦截不发 Release + 自动开/更新 [linp-sync] Issue
        │
        ▼
自动发布 fork 正式 Release：vX.Y.Z-linpN
（附带 unihome.zip 和 SHA256SUMS.txt）
        │
        ▼
HA 内置商店显示 UniHome 有更新（来源指向你的 fork）
        │
        ▼
【人工点击「更新」】HA 才换包并重启；不点就不动 HA
```

---

## 3. 补丁修复了什么（开发向）

补丁只涉及 zip 内的两个 Python 文件，Rust 原生核心和其余 510 个文件与上游完全一致。

### 3.1 `_lib/unihome/ble/adapter.py`（收包、解密、解析）

| 位置 | 问题原因 | 补丁做法 |
| --- | --- | --- |
| Python 回退解析 | 原 `parse_objects(plain)` 内部 `stop_on_zero_len=True`，遇到零长度按键对象 `0x560c/d/e` 返回空列表 | 封装 `_parse_objects_incl_zero(plain)`，调用 `protocol_core.parse_mibeacon_objects(..., stop_on_zero_len=False)` |
| Rust fast 通道 | 线上 `_devs` 非空时走 `ingest_mibeacon_fast`；fast 消费了帧计数器但返回 `f_objs=[]`，**只改 Python 解析器完全不会被执行到** | 在 `status==1` 且 `not f_objs` 分支中调用 `_recover_zero_len_pairs`：重新 `parse_frame` + `decrypt_payload` 做**无状态重解密**（不二次推进序号计数器），用 `stop_on_zero_len=False` 补回对象再发布；正常帧有 `f_objs` 时零开销直达原路径 |
| 容错边界 | 广播环境存在心跳帧、非加密帧、坏包 | 所有补解析包在 `try/except` 中，任何异常返回 `[]` 回落到原逻辑，不影响其他蓝牙设备收包 |

### 3.2 `_lib/unihome/core/hub.py`（事件分发与桥接）

上游 BLE 按键桥接器 `_bridge_ble_button_event` 与实际发出的数据格式错位：
- 原逻辑只桥接 `(siid=6, eiid=1)`，但 catalog 对 `0x560c/d/e` 实际发出的是 **`(siid=6, eiid=2)`**；
- 原逻辑只从参数 `press` / `action` 取值，实际值在 **`piid=1` 的 `value`** 字段里，值为字符串 `'single' / 'double' / 'hold'`；
- 原防重入键 `ev_key` 写死为虚拟 `(6,1)`，多按键设备会互相抢占。

补丁修正后：
- 允许 `(6,1)` 与 `(6,2)` 都进入桥接，防重入键改为真实 `(did, siid, eiid)`；
- 补齐 `piid==1` 的字符串 `value` 读取；
- 将 `single / double / hold` 映射为 MIoT 习惯的 **`click / double-click / long-press`**，桥接到规格里的目标事件（本机为 `(5, 1012) / (5, 1013) / (5, 1014)`）；
- **桥接后不提前 `return`**，原 `(6,2)` 事件照常发布。

这样每个按键设备上两组实体同时可用，符合多路冗余触发习惯：
- 「按键事件」实体：收到 `single` / `double` / `hold`（`source=ble`）；
- 「单击 / 双击 / 长按」专用实体：分别收到 `click` / `double-click` / `long-press`。

---

## 4. 为什么用「锚点重打」而不是「整文件覆盖」

早期手动固化的做法是直接把 v1.2.5 打补丁后的两个压缩文件整文件替换进 zip，并在脚本里写死原文件 SHA256。这种方式虽然安全，但**一旦上游新版本改了 `adapter.py` 或 `hub.py`，SHA256 就变了，同步直接卡死**；如果强行覆盖，又会把上游在这两个文件里的修复抹掉。

现在的 `scripts/linp_apply_zip_patch.py` 改为：
- 在**上游新版压缩包自带的两个 `.py` 文件**上执行 7 条精确字符串锚点替换（保留原压缩/混淆风格）；
- 每条锚点都检查出现次数（必须为 1 次或预期的 2 次），**找不到或出现多次一律抛错中止**；
- 自动做 AST 语法解析检查，并断言：
  1. zip 条目列表与上游完全一致；
  2. **全 zip 只有这 2 个条目哈希发生变化**，其余条目（含全部平台 Rust `.so`）逐字节不变。
- 实测验证：在官方 `v1.2.5` 包上运行该锚点脚本，产出的 zip 与最初人工实测固化的 `v1.2.5-linp1` **逐字节完全相同**（SHA256 均为 `322210fd08d40d49a669d63126222bf9480b694ad57433f30f61f5932fa18861`）。

> 注意：zip 内 `_lib/unihome/...` 是压缩构建产物，仓库根目录 `unihome/...` 是未压缩源码。两者缩进/换行风格不同，给 zip 打补丁必须用 `scripts/linp_apply_zip_patch.py`，不要用源码文件直接覆盖 zip。

---

## 5. 自动化规则说明

### 5.1 工作流清单

| 文件 | 名称 | 触发方式 | 用途 |
| --- | --- | --- | --- |
| `.github/workflows/linp-upstream-sync.yml` | `linp-upstream-sync` | **定时**：cron `23 */6 * * *`（UTC，约北京时间 02:23 / 08:23 / 14:23 / 20:23）<br>**手动**：`workflow_dispatch` | 自动检测上游正式版、打补丁、跑冒烟测试、发 Release |
| `.github/workflows/linp-release.yml` | `linp-release` | 仅手动 | 人工指定 `release_tag` 和 `base_tag` 打包（内部同样走锚点脚本，支持新基线） |
| `build-native-core.yml` / `tests.yml` / `validate.yml` | 上游遗留工作流 | **仅手动**（已去掉 push / PR / schedule 触发） | 防止 push 代码时自动触发 Rust 编译失败或无关测试 |
| 原 `release.yml`、`upstream-sync.yml` | — | **已删除** | 前者依赖私有 `SMARTHOME_CORE_TOKEN`；后者只是旧的每日提醒，已被本方案替代 |

### 5.2 手动触发参数（`linp-upstream-sync`）

在 GitHub 页面 `Actions → linp-upstream-sync → Run workflow` 可填写：

| 参数 | 默认值 | 说明 |
| --- | --- | --- |
| `base_tag` | 空 | 留空 = 自动取上游最新正式 Release；也可填指定上游 tag（如 `v1.2.5`），但该 tag 也必须已有正式 Release 和 `unihome.zip` |
| `force` | `false` | 即使该上游版本已经出过 `-linp1`，也强制再出一个递增的 `-linp(N+1)`（用于修好锚点后重发） |
| `dry_run` | `false` | **只演练**：完整跑「下载 → 校验 → 打补丁 → 原生冒烟测试」，但不创建 Release、不改 Issue。排查时优先用它 |

### 5.3 版本号与更新识别

- Release tag 规则：`<上游tag>-linp<N>`，例如上游出 `v1.2.8` 时自动发 `v1.2.8-linp1`；同一上游版本手动 `force` 重发则递增为 `-linp2`。
- 所有自动发布的 Release 都是**正式版**（`draft=false, prerelease=false`），HA 商店才会正常识别为可用更新。
- 已实测 HA 的 `AwesomeVersion`（SEMVER 策略）比较结果：
  - `v1.2.5-linp2 > v1.2.5-linp1` → True
  - `v1.2.5-linp10 > v1.2.5-linp1` → True
  - `v1.2.6-linp1 > v1.2.5-linp1` → True
- **只认正式 Release，不认裸 tag**：上游可能先推 tag（如当前 `v1.2.6`/`v1.2.7` 只有 tag、Release 接口返回 404），自动同步只认带 `unihome.zip` 的正式 Release，避免抓到半成品。

### 5.4 失败告警与自愈机制

`linp_auto_sync.py` 在任何阶段失败时：
1. **绝不创建正式 Release**，也绝不碰 HA；
2. 自动在本仓库查找标题以 `[linp-sync]` 开头的未关闭 Issue：
   - 已有：追加一条评论说明本次失败原因；
   - 没有：新建一条标题为 `[linp-sync] 上游 <tag> 自动同步已安全拦截` 的 Issue，附具体报错；
3. 工作流状态标记为失败（红色），方便邮件/GitHub 通知感知；
4. 后续某次自动同步成功，或检测到上游版本已有人工出的包，会**自动评论并关闭**这些 `[linp-sync]` Issue。

---

## 6. 上线验证记录（可复核）

- **代码提交**：`main` 分支提交 `a6f4242`（`feat: auto-sync upstream official releases every 6h with anchor patch + native smoke test`）。
- **演练运行（dry_run）**：[Actions Run #51888482622](https://github.com/xxcccccccdswvbna/unihome/actions/runs/51888482622) — **success**
  - 实际加载 `linux_x86_64_gnu.abi3.so` 原生核心（`backend=rust-native-abi3`）；
  - 走 Rust fast 通道收到合成按键帧，补解析出 `['single', 'double', 'hold']`（`siid=6, eiid=2`）；
  - hub 桥接实测输出 `[(5, 1012), (5, 1013), (5, 1014)]`；
  - 未创建任何 Release 或 Issue。
- **真实默认路径运行**：[Actions Run #51888557059](https://github.com/xxcccccccdswvbna/unihome/actions/runs/51888557059) — **success**
  - 正确输出 `Already synced: v1.2.5-linp1 covers upstream v1.2.5. Nothing to publish.`；
  - 验证完成后仓库内仍只有 `v1.2.5-linp1` 一个正式 Release，开放 Issue 为 0。
- **HA 线上实测基线**：两个补丁文件哈希与当前线上运行文件一致：
  - `adapter.py`：`c0ede87baef81b861db37cc9e1ec6ef34b5501b06da64e4e55da86a037595b45`
  - `hub.py`：`85d142e1da89cfd9790d25b642aac509f148e1232e1401ddbd38033498f9379c`
- **本地实测结论**：两台领普温湿度与按键的单击、双击均已实测以 `source=ble` 本地触发，温湿度本地刷新；双击可正常驱动已有本地自动化。长按（`hold` → `long-press`）已通过离线仿真与 CI 冒烟测试，可在方便时做一次线上长按复核。

---

## 7. 团队日常 SOP

### 7.1 正常升级（用户侧）

1. 等上游发正式版后，fork 会在 6 小时内自动产出 `-linp1` 包（也可在 Actions 手动跑，不用等）。
2. 到 HA 商店的 UniHome 页面确认来源是 **`xxcccccccdswvbna/unihome`**，点击「更新」。
3. 更新会自动替换 `/config/custom_components/unihome` 并重启 HA。登录态、设备配置、密钥、Mesh SEQ、双代理、自动化都在 `.storage` 或数据库中，**换包不会丢**。
4. **给 BLE 一点预热时间**：UniHome 重启后原生引擎初始化 + BLE 密钥同步通常需要约 **2～6 分钟**，期间温湿度实体短暂显示 `unavailable` 属于启动预热现象，不要马上反复重启；预热完成后按一次按键验证即可。

### 7.2 收到 `[linp-sync]` Issue 时的处理流程（维护者侧）

1. 看 Issue 正文报错属于哪一类：
   - **锚点不匹配**（`Anchor mismatch ... expected X, found Y`）：上游改了对应代码片段。
   - **冒烟测试失败**（`Smoke test failed`）：补丁语法能解析但运行行为变了（例如原生 fast 接口返回值结构变了）。
   - **上游包哈希不符**：下载损坏或上游重发了同名资产（罕见）。
2. 下载对应上游 tag 的官方 `unihome.zip`，解压查看 `_lib/unihome/ble/adapter.py` 和 `_lib/unihome/core/hub.py`，对比 `PATCH_OPS` 里的 `old` 字符串差在哪。
3. 修改仓库内 `scripts/linp_apply_zip_patch.py` 的 `PATCH_OPS` 锚点。
   - **本地快速自检（不依赖 Linux `.so`）**：运行
     `python scripts/linp_apply_zip_patch.py --base-zip <官方zip路径> --out dist/test.zip`
     能生成 zip 且打印 `OK` 即说明锚点唯一且 AST 合法。
4. 推送到 `main`。
5. 到 `Actions → linp-upstream-sync → Run workflow`：
   - 先跑一次 `dry_run=true` 确认原生冒烟测试通过；
   - 再跑一次 `force=true`（若上游该版本之前没出过包，`force` 填 `false` 也会自动出新 `-linp1`）正式发布；
   - 发布成功后 `[linp-sync]` Issue 会被脚本自动关闭。
6. 通知团队成员在 HA 商店手动点更新。

### 7.3 回滚方式

- 如果新版上游引入其他 bug（不是补丁本身的问题），可在 fork 的 Releases 页面重新下载旧版本（如 `v1.2.5-linp1`）的 `unihome.zip`，停 HA 容器后替换 `/config/custom_components/unihome` 再启动，或重新指定回旧版 Release。
- 注意不要点商店里的「卸载集成」（`uninstall`）：存在 config entries 时商店会拒绝或涉及清理配置，换包只需要替换文件目录。

---

## 8. 边界与注意事项

1. **HA 永不自动升级**：本方案只在 GitHub 侧产出 Release。任何「自动把 HA 也一起升级」的需求都需要额外在 GitHub Secrets 存 HA 令牌并允许 CI 重启家庭 HA，当前明确不开启。
2. **不要在 fork 上手动跑 `build-native-core`**：上游 Rust 核心仓库是私有的，fork 没有令牌，手动跑只会报红，与本补丁无关。
3. **定时任务的 GitHub 平台规则**：
   - cron 按 UTC 运行，排队延迟几分钟属正常；
   - GitHub 对连续 60 天无任何提交活动的仓库会自动暂停定时 workflow。如果很久没提交，去 Actions 页面看到提示时点一下「重新启用」即可。
4. **上游版本滞后属正常现象**：上游发了 tag 但还没发布 Release（或 Release workflow 失败）时，fork 不会跟进。等上游正式 Release 出来，6 小时内自动跟上。
5. **云端与本地冗余保持不变**：补丁只增强本地 BLE 接收链路，没有删除或禁用 UniHome 的云端互备能力；仓库原有的 Xiaomi Mesh 等其他集成状态也未改动。

> 更新补充（2026-12-26 晚，以此为准）：
> 1. `v1.2.5-linp2` 曾短暂内置美的 `0x13` 风扇灯驱动，但自当日晚些时候的流水线修订起，**所有出包均不再注入美的风扇灯驱动**，也不受美的文件基线哈希逻辑影响。`unihome/platforms/midea/` 源码仅作存档保留，不参与打包。
> 2. 上游已正式在 **`v1.2.6`**（Issue #140，作者内部提交曾叫 `v1.2.9`）原生修复领普零长度按键问题。流水线检测到基线 zip 已含原生修复时，**直接原样透传官方 `unihome.zip`（0 文件修改）**；对 `v1.2.5` 等旧基线才继续打锚点补丁（严格只改 `adapter.py` 与 `hub.py`）。两种模式都必须通过 CI 上的原生逐帧按键 + hub 桥接冒烟测试才允许发 Release。
