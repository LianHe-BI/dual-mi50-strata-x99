# ¥2,500 双路 AMD MI50 16GB（gfx906）+ X99 本地推理全栈复现包（v2.1.0）

> 一台约 ¥2,500 的二手 X99 + 双路 AMD Instinct MI50 16GB（32 GiB HBM2）主机，共享同一套宿主机底座、ROCm 7.14 运行容器、New API 网关与动态监控，按需部署 **路线 A（Qwen3.8-Flash-Next `IQ3_S`）** 或 **路线 B（Qwen4-35B-A3B `UD-Q4_K_XL`）**，也支持目录隔离并存互切。

---

## 1. 两条路线对比

| 维度 | 路线 A · Qwen3.8-Flash-Next（`x99-p18-v1.0`） | 路线 B · Qwen4-35B-A3B（`x99-p18-q4lite-v2.0`） |
| :--- | :--- | :--- |
| 模型架构与量化 | 48 层 MoE（36 GDN + 12 QSA，24,576 专家）`IQ3_S` | 40 层 MoE（10,240 专家全驻留显存）`UD-Q4_K_XL` |
| 并发与上下文 | `2×256K`（可选单路 `tier-c-solo`） | `4×512K` 原生 1M 窗口（无 YaRN 外推） |
| 单路生成速度 | `115.3`（代码）/ `98.0`（64K）/ `93.86 tok/s`（7 项均值） | `133.6`（对话）/ `207.2`（代码）/ `214.1 tok/s`（数学） |
| 满载并发吞吐 | `117.8 tok/s`（`short_c2` 2 路聚合）；`16K×2` `70.6–76.1 r/s` | `407.2 tok/s`（4 路稳态，峰值 `407.5`） |
| 预填充速度 | `1,278.5 tok/s`（32K 冷预填）/ `1,392.2 tok/s`（64K 冷预填） | `2,831 tok/s`（64K）/ `2,830`（128K）/ `2,703 tok/s`（256K） |
| 显存驻留 | `9,994 / 24,576` 专家在显存（40.7%），余量走主机内存 | `10,240 / 10,240` 专家 100% 驻留显存 + 1207 MTP（余 ~602 MiB） |
| 视觉方案 | GPU HIP 视觉塔（占 ~956 MiB 显存，800×480 约 `0.25s`） | AVX2 CPU 视觉塔 28 线程（0 MiB 显存，1.07 GiB 内存，800×480 约 `2.38s`） |
| 主机内存与缓存（64 GB） | 锁页 ~48.4 GiB，稳态余 `6–9 GiB`（4G RAM + 48G SSD 溢写） | 刚载余 `~10.4 GiB`（6G RAM + 32G SSD 溢写，独立目录） |
| NVMe 权重与盘需求 | 权重约 `81 GiB`，建议可用磁盘 `≥ 150 GiB` | 权重约 `37 GiB`，单路线建议 `≥ 110 GiB`（并存 `≥ 200 GiB`） |
| 编译参数 | `--build --route qfn` | `--build --route qwen4-35b`（双路线并存用 `--route both`） |

![共享底座与双路线资源分配](assets/x99-dual-route-arch.png)

---

## 2. 两条路线实测表现

### 路线 A：Qwen3.8-Flash-Next `IQ3_S`（`x99-p18-v1.0`）

![路线 A Qwen3.8-Flash-Next 实测性能](assets/perf-qfn.png)

### 路线 B：Qwen4-35B-A3B `UD-Q4_K_XL`（`x99-p18-q4lite-v2.0`）

![路线 B Qwen4-35B-A3B 并发与长上下文性能](assets/perf-qwen4-35b.png)

---

## 3. 文档树状导航

本仓库拆为「公共底座 + 双路线文档」，宿主机初始化、ROCm 容器、网关与防火墙等公共步骤只在公共底座维护一次：

```text
README.md                                   ← 总入口（选型对比、两张独立性能图与双路线架构）
├── docs/00-公共宿主机与网关底座.md            ← 两路线共用：BIOS / GRUB / 60s守护 / ROCm 7.14 / New API / Tap / Monitor / UFW / DERP
├── docs/qfn/                               ← 路线 A：Qwen3.8-Flash-Next IQ3_S（x99-p18-v1.0）
│   ├── 01-部署手册.md                       ← 编译、权重导出、档位选择（tier-d-par2/tier-c-solo）与验收排障
│   └── 02-优化与实测基准线.md                ← Stage 0→13 十三阶段演进、448/448 零漂移门禁与 47 项避坑清单
└── docs/qwen4-35b/                         ← 路线 B：Qwen4-35B-A3B UD-Q4_K_XL（x99-p18-q4lite-v2.0）
    ├── 01-部署手册.md                       ← 编译、4 个权重准备与打包工具、4×512K 启停、7 项验收与互切
    └── 02-优化与实测基准线.md                ← Sprint B18 + 1207 MTP 消融、#871 热修、16K–256K 捞针与配置约束
```

直达入口：
- 公共底座（首次装机必读）：[docs/00-公共宿主机与网关底座.md](docs/00-公共宿主机与网关底座.md)
- 路线 A（Qwen3.8-Flash-Next）：[部署手册](docs/qfn/01-部署手册.md) ｜ [优化与实测基准线](docs/qfn/02-优化与实测基准线.md)
- 路线 B（Qwen4-35B-A3B）：[部署手册](docs/qwen4-35b/01-部署手册.md) ｜ [优化与实测基准线](docs/qwen4-35b/02-优化与实测基准线.md)

---

## 4. 按需编译与双路线切换

两条路线基于同一上游版本 `Niko1221/Strata v0.2.18`（`6e38f588a`），但在补丁、调优表与发行目录上互相隔离：
- 路线 A 使用 `strata/patches/x99-p18-full-v1.0.patch`（37 笔提交），安装至 `$DATA_DIR/releases/x99-p18-v1.0`。
- 路线 B 使用 `strata/patches/x99-p18-q4lite-v2.0.patch`，安装至 `$DATA_DIR/releases/x99-p18-q4lite-v2.0`，并通过 `strata/tools/qwen4/` 自带打包工具准备权重。

首次装机按以下步骤执行（宿主机和容器细节见 [公共宿主机与网关底座](docs/00-公共宿主机与网关底座.md)）：

```bash
# 1. 硬件与前置依赖预检 + 校验全部文件 SHA256
bash ./install-fresh-ubuntu.sh --preflight

# 2. 宿主机 sysctl、journald 与 MI50 60 秒温控守护（按 docs/00 配好 GRUB 后重启一次）
sudo bash ./install-fresh-ubuntu.sh --host

# 3. 拉起 ROCm 7.14 运行容器与目录结构（普通用户执行，勿加 sudo）
bash ./install-fresh-ubuntu.sh --container

# 4. 按需编译：仅路线 B（默认）、仅路线 A 或双路线并存（可加 BUILD_VISION=0 / BUILD_TESTS=0）
bash ./install-fresh-ubuntu.sh --build --route qwen4-35b
# bash ./install-fresh-ubuntu.sh --build --route qfn
# bash ./install-fresh-ubuntu.sh --build --route both

# 5. 下载并打包所选路线权重、启动 :8080 引擎后，部署网关与监控服务
sudo MONITOR_BIND="<Tailscale_or_LAN_IP>" bash ./install-fresh-ubuntu.sh --services
```

双路线并存时切换模型：先用 `strata-q4lite.sh` 切换 `:8080` 引擎（`x99-monitor :8090` 会自动跟随刷新）；若部署了 New API 网关，再运行 `switch_newapi_model.py` 同步更新 Channel #1 与 `abilities` 路由表：

```bash
REL_Q4="$HOME/strata-data/releases/x99-p18-q4lite-v2.0"

# 切到 Qwen4-35B-A3B（4×512K）
"$REL_Q4/scripts/strata-q4lite.sh" switch-to-q4lite q4lite-par4-512k
python3 "$REL_Q4/scripts/switch_newapi_model.py" --to-35b

# 切回 Qwen3.8-Flash-Next（2×256K）
"$REL_Q4/scripts/strata-q4lite.sh" switch-to-qfn tier-d-par2
python3 "$REL_Q4/scripts/switch_newapi_model.py" --to-qfn
```

---

## 5. 上游版本锁定、热修与 SSD 会话缓存说明

- 锁定 `Niko1221/Strata v0.2.18`（`6e38f588a`）：上游主干虽然继续更新，但从 `v0.2.20` 起引入的 `gfx906` decode 回归 Issue `#6838` 尚未关闭；同时上游已主动停用 AMD HIP GPU 视觉以免视觉显存挤出 MoE 专家，与路线 B 的 AVX2 CPU 视觉设计一致。
- `#871` 流水校验同步修复：上游 `v0.2.18` 在并发长上下文切回单槽零门铃图时漏掉了 `pl_prepare` / `capture_all` 对 `ar_off_` / `exec_nr_` 的同步，会在后续短请求报 `verify: layer 21 never rang (graph finished)`。`x99-p18-q4lite-v2.0.patch` 已补齐该同步并通过 192K+2 并发与 52K 复现验证。
- 会话缓存 SSD 溢写：`Strata v0.2.18` format v2 在 `--layer-split` 下支持 2-stage `O_DIRECT` SSD 溢写。路线 A 默认 `4 GiB RAM + 48 GiB SSD`（`/data/conversation-spill`），路线 B 默认 `6 GiB RAM + 32 GiB SSD`（`/data/conversation-spill-q4lite`），两路目录隔离、互不覆盖。

---

## 6. ¥2,500 整机清单与监控界面

<details>
<summary>展开查看参考整机配置与 x99-monitor 实机界面</summary>

### 参考机配置与成本（总计 ¥2,500）

| 部件 | 实测配置 | 关键注意点 |
| :--- | :--- | :--- |
| 双路显卡 | 2× AMD Instinct MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，频顶 `1,700 MHz`） | **¥1,350**：双卡直连 PCIe 3.0 x16，`pwm1=255`，默认功耗墙 `180W×2` |
| 主机内存 | 64GB DDR3-1600 四通道（4×16GB） | **¥400**：支撑路线 A 混驻（锁页 ~48.4G）或路线 B 全驻留 + 6G 会话池 |
| 主板 | 华南 X99-AD3 | **¥250**：BIOS 开 Above 4G / 16GB BAR0，GRUB 加 `intel_iommu=off pcie_aspm=off` |
| 硬盘 | 238.5GB NVMe SSD | **¥200**：256GB 系统盘同时放下双路权重会较紧张，并存双模型建议 ≥ 512GB |
| 电源 | 二手高功率电源（适配双卡 360W / 整机 548W 瞬峰） | **¥150**：预留足够 12V 余量，避免满载预填充掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，仅 AVX2，135W） | **¥80**：32 线程支撑 CPU 补集专家 / 28 线程 AVX2 视觉 |
| 散热 | CPU 与导热硅脂/相变片等改造件 | **¥70**：老卡建议更换 PTM7950 并保证涡轮风道畅通 |

![¥2,500 整机配置参考](assets/dual-mi50-config-2500rmb.png)

### 只读监控面板（`x99-monitor :8090`）

按当前模型自动切换双卡层角色、修正全专家常驻 `100.0%` 命中率、在关联请求表中展示前缀缓存复用率（`复用 XX.X%`），并将 `6m 实时` Decode 曲线拆至独立动态纵轴。

![x99-monitor 实机界面](assets/monitor-dashboard.png)

</details>

---

## 7. 安全边界与许可证

- 本仓库仅含脚本、配置模板、源码补丁、纯 Python 打包工具与脱敏调优表，**不含**模型权重、密钥、真实内网/公网 IP 或用户业务数据。
- 自研脚本与文档按 [LICENSE](LICENSE)（MIT）发布；`Strata`、`ROCm`、`New API` 与模型权重遵循各自上游许可证。
