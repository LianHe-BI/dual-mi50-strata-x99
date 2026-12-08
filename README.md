# ¥2,500 双路 AMD MI50 16GB（gfx906）+ X99 本地推理全栈复现包（v2.1.0 双路线统一版）

> 一台约 ¥2,500 的二手 X99 + 双路 AMD Instinct MI50 16GB（32 GiB HBM2）主机，共享同一套宿主机底座、ROCm 7.14 运行容器、New API 网关与动态监控，按需部署 **路线 A（Qwen3.8-Flash-Next `IQ3_S`）** 或 **路线 B（Qwen4-35B-A3B `UD-Q4_K_XL`）**，也支持目录隔离并存、单条命令互切。

---

## 1. 两条路线怎么选

| 维度 | 路线 A · Qwen3.8-Flash-Next（`x99-p18-v1.0`） | 路线 B · Qwen4-35B-A3B（`x99-p18-q4lite-v2.0`） |
| :--- | :--- | :--- |
| 权重与定位 | 48 层 MoE（36 GDN + 12 QSA，24,576 专家）`IQ3_S` | 40 层 MoE（10,240 专家全驻留显存）`UD-Q4_K_XL` |
| 并发与上下文 | `2×256K`（可选单路 `tier-c-solo`） | `4×512K` 原生 1M 窗口（无 YaRN 外推） |
| 单路生成速度 | `115.3`（代码）/ `98.0`（64K）/ `93.86 tok/s`（7 项均值） | `133.6`（对话）/ `207.2`（代码）/ `214.1 tok/s`（数学） |
| 满载并发吞吐 | `117.8 tok/s`（`short_c2` 2 路聚合）；`16K×2` `70.6–76.1 r/s` | `407.2 tok/s`（4 路稳态，峰值 `407.5`） |
| 预填充速度 | `1,278.5 tok/s`（32K 冷预填）/ `1,392.2 tok/s`（64K 冷预填） | `2,831 tok/s`（64K）/ `2,830`（128K）/ `2,703 tok/s`（256K） |
| 显存驻留 | `9,994 / 24,576` 专家在显存（40.7%），余量走主机内存 | `10,240 / 10,240` 专家 100% 驻留显存 + 1207 MTP（余 ~602 MiB） |
| 视觉方案 | GPU 视觉塔（占 956 MiB 显存，800×480 约 `0.25s`） | AVX2 CPU 视觉塔 28 线程（0 MiB 显存，1.1 GiB 内存，800×480 约 `2.38s`） |
| 主机内存余量（64 GB） | 空载约 `3–5 GiB`（4G 会话内存池 + 48G SSD 溢写） | 稳态约 `8–10 GiB`（6G 会话内存池 + 32G SSD 溢写） |
| NVMe 权重占用 | 约 `81 GiB`（含 `pack-coder` 与 `mtp/rt`） | 约 `37 GiB`（含 `pack-trunk40`、`mtp-rt-1207` 与 `mmproj`） |
| 独立安装参数 | `--build --route qfn` | `--build --route qwen4-35b`（双路线并存用 `--route both`） |

![共享底座与双路线资源分配](assets/x99-dual-route-arch.png)

---

## 2. 两条路线独立实测表现

### 路线 A：Qwen3.8-Flash-Next `IQ3_S`（`x99-p18-v1.0` 实测基准）

![路线 A Qwen3.8-Flash-Next 实测性能](assets/perf-qfn.png)

### 路线 B：Qwen4-35B-A3B `UD-Q4_K_XL`（`x99-p18-q4lite-v2.0` 并发吞吐与 16K–256K 预填充）

![路线 B Qwen4-35B-A3B 并发与长上下文性能](assets/perf-qwen4-35b.png)

---

## 3. 文档树状导航

本仓库按「共享底座 + 双模型路线」分层组织，各文档顶部与底部均保留树状返回链接：

```text
README.md                                   ← 当前总入口（选型对比、两张独立性能图与双路线架构）
├── docs/00-公共宿主机与网关底座.md            ← 两路线共用：BIOS / GRUB / 温控 / ROCm 7.14 / New API / Tap / Monitor
├── docs/qfn/                               ← 路线 A：Qwen3.8-Flash-Next IQ3_S（x99-p18-v1.0）
│   ├── 01-部署手册.md                       ← 源码打补丁、权重导出、tier-d-par2 / tier-c-solo 启停与验收
│   └── 02-优化与实测基准线.md                ← Stage 0→13 十三阶段演进、448/448 零漂移门禁与 47 项避坑清单
└── docs/qwen4-35b/                         ← 路线 B：Qwen4-35B-A3B UD-Q4_K_XL（x99-p18-q4lite-v2.0）
    ├── 01-部署手册.md                       ← 编译打包、4 个权重文件校验、4×512K 启停、7 项验收与互切回滚
    └── 02-优化与实测基准线.md                ← Sprint B18 + 1207 MTP 消融、#871 流水校验修复、16K–256K 捞针与反例表
```

直达入口：
- 公共底座（首次装机必读）：[docs/00-公共宿主机与网关底座.md](docs/00-公共宿主机与网关底座.md)
- 路线 A（Qwen3.8-Flash-Next）：[部署手册](docs/qfn/01-部署手册.md) ｜ [优化与实测基准线](docs/qfn/02-优化与实测基准线.md)
- 路线 B（Qwen4-35B）：[部署手册](docs/qwen4-35b/01-部署手册.md) ｜ [优化与实测基准线](docs/qwen4-35b/02-优化与实测基准线.md)

---

## 4. 按需编译与双路线一键互切

两条路线共享同一个 Strata 基线版本 `v0.2.18`（commit `6e38f588a`），但在发行目录和补丁包上严格隔离：
- `strata/patches/x99-p18-full-v1.0.patch` 固定对应 448/448 KL=0 验证过的 Qwen3.8-Flash-Next 路线（安装至 `$DATA_DIR/releases/x99-p18-v1.0`）。
- `strata/patches/x99-p18-q4lite-v2.0.patch` 对应 Qwen4-35B-A3B 路线（在保留全部 QFN P17/P18 `IQ3_S` 优化的基础上新增 `q4_lite` 算子、1M 上下文适配与 `#871` 流水校验修复，安装至 `$DATA_DIR/releases/x99-p18-q4lite-v2.0`）。

从一台刚装好 Ubuntu 24.04 的机器起步，按以下五步顺序执行（先看 [公共宿主机与网关底座](docs/00-公共宿主机与网关底座.md)）：

```bash
# 1. 硬件与前置依赖预检 + 校验全部文件 SHA256
bash ./install-fresh-ubuntu.sh --preflight

# 2. 宿主机 sysctl、journald 与 MI50 温控守护（核对 GRUB 关闭 IOMMU/ASPM 后重启一次）
sudo bash ./install-fresh-ubuntu.sh --host

# 3. 拉起 ROCm 7.14 运行容器与目录结构（普通用户执行，勿加 sudo）
bash ./install-fresh-ubuntu.sh --container

# 4. 按需选择编译哪一条路线（支持 qwen4-35b / qfn / both；可用 BUILD_VISION=0 跳过视觉塔编译）
bash ./install-fresh-ubuntu.sh --build --route qwen4-35b   # 仅路线 B（默认）
# bash ./install-fresh-ubuntu.sh --build --route qfn       # 仅路线 A
# bash ./install-fresh-ubuntu.sh --build --route both      # 双路线并存

# 5. 下载所选路线权重并启动引擎后，安装网关、防僵尸代理与动态监控
sudo MONITOR_BIND=<本机Tailscale或内网IP> bash ./install-fresh-ubuntu.sh --services
```

双路线并存时的零手工互切（自动停止旧引擎、启动目标引擎并同步更新 New API Channel #1 映射与 `x99-monitor` 面板）：

```bash
# 切到 Qwen4-35B-A3B（4×512K）
~/strata-data/releases/x99-p18-q4lite-v2.0/scripts/strata-q4lite.sh switch-to-q4lite q4lite-par4-512k

# 切回 Qwen3.8-Flash-Next（2×256K）
~/strata-data/releases/x99-p18-q4lite-v2.0/scripts/strata-q4lite.sh switch-to-qfn tier-d-par2
```

---

## 5. 上游 Strata 现状与版本锁定说明（截至 2026-12-08）

- 为什么仍锁定 `Niko1221/Strata v0.2.18`（`6e38f588a`）：上游 `main` 已推至 `v0.2.29`，但 `gfx906` 自 `v0.2.20` 起引入的 decode 回归 Issue `#6838` 尚未关闭。此外上游已主动关闭 AMD HIP GPU 视觉（避免视觉显存把 MoE 驻留专家挤出显存），与本仓库路线 B 的 AVX2 CPU 视觉设计一致。
- 关于 `#871` 流水校验热修：上游 `v0.2.18` 在并发长上下文切出单槽时遗漏了 `pl_prepare` / `capture_all` 对 `ar_off_` / `exec_nr_` 的同步，会在退出长上下文后的短请求上触发 `verify: layer 21 never rang (graph finished)`。本仓库 `x99-p18-q4lite-v2.0.patch` 已完整修复并通过 192K+2 并发往返与 52K 复现用例验证。
- 关于会话缓存 SSD 溢写：`Strata v0.2.18` format v2 在 `--layer-split` 双卡流水线模式下已支持 2-stage SSD 溢写。路线 A 默认 `4 GiB RAM + 48 GiB SSD`，路线 B 默认 `6 GiB RAM + 32 GiB SSD`（独立目录 `/data/conversation-spill-q4lite`，互不混用）。

---

## 6. ¥2,500 整机清单与监控实拍

<details>
<summary>展开查看整机采购配置清单与 x99-monitor 实机界面</summary>

### 整机硬件与成本（双卡加装涡轮散热改造后总价约 ¥2,500）

| 部件 | 实机规格 | 关键说明 |
| :--- | :--- | :--- |
| CPU | Intel Xeon E5-2698B v3（16C/32T，AVX2，135W） | 32 逻辑线程支撑 28 线程 CPU 视觉编码与宿主辅助任务 |
| 主板 | 华南 X99-AD3（双槽直连 PCIe 3.0 x16） | BIOS 开 Above 4G / 16GB BAR0，关闭 `VT-d / IOMMU` 与 `ASPM` |
| 内存 | 64 GiB DDR3 四通道（`1600 MHz`） | 足够 Qwen3.8-Flash-Next 混驻或 35B 全驻留 + 6G 会话池 + CPU 视觉 |
| GPU | 2× AMD Instinct MI50 16GB HBM2（Vega 20 / `gfx906`） | 总显存 32 GiB，单卡 `1,024 GB/s` 理论带宽，功耗锁 `180W×2` |
| 存储 | 256 GB NVMe SSD（PCIe Gen3） | 建议仅留单条路线权重或扩至 512 GB 以上以留足双模型 + SSD 溢写空间 |

![¥2,500 整机配置参考](assets/dual-mi50-config-2500rmb.png)

### 只读监控面板（`x99-monitor :8090`）

支持自动识别当前运行的是 Qwen3.8-Flash-Next 还是 Qwen4-35B，动态切换双卡层角色、`Expert 命中` 统计、预填充块间平滑插值进度以及独立的 Decode 动态纵轴（最高自适应 450+ tok/s）。

![x99-monitor 实机界面](assets/monitor-dashboard.png)

</details>

---

## 7. 安全边界与许可证

- 本仓库仅包含脚本、配置模板、源码补丁与脱敏调优表，**不含**任何模型权重、个人密钥、真实内网/公网 IP 或用户业务日志。
- 除特别标注外，仓库内自研脚本与文档按 [LICENSE](LICENSE)（MIT）发布；`Strata`、`ROCm`、`New API` 与模型权重均遵循各自上游许可证。
