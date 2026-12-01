# 双路 MI50（gfx906）+ X99 推理服务完整复现包

<p>
  <a href="https://github.com/Niko1221/Strata"><img src="https://img.shields.io/badge/Built_on-Niko1221%2FStrata_v0.2.18-0ab887?logo=github" alt="Built on Niko1221/Strata v0.2.18"></a>
  <img src="https://img.shields.io/badge/Release-x99--p13--v1.0_(R2__Exact)-2563eb" alt="Release x99-p13-v1.0 R2_Exact">
  <img src="https://img.shields.io/badge/GPU-2%C3%97_AMD_MI50_16GB_(gfx906)-ED1C24?logo=amd&logoColor=white" alt="2x AMD MI50 16GB gfx906">
  <img src="https://img.shields.io/badge/ROCm-7.14_Container-4b5563" alt="ROCm 7.14">
  <img src="https://img.shields.io/badge/OS-Ubuntu_24.04_LTS-E95420?logo=ubuntu&logoColor=white" alt="Ubuntu 24.04 LTS">
  <img src="https://img.shields.io/badge/整机实装成本-¥2,500-d97706" alt="整机 2500 元">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3b82f6" alt="MIT License"></a>
</p>

基于上游开源推理引擎 **[Niko1221/Strata](https://github.com/Niko1221/Strata)**（锁定稳定版 `v0.2.18` / commit `6e38f588a`），面向**全新安装的 Ubuntu 24.04 LTS 双路 AMD Instinct MI50 16GB（gfx906）** 主机，提供从 BIOS/宿主机初始化、功耗风扇守护、ROCm 7.14 容器、全量 **31 提交补丁**（`x99-p13-v1.0` / `R2_Exact`，5 域 4,995 位 decode `KL = 0.000000`）源码构建、双档位运维切换到 New API 网关、防僵尸透明代理与只读监控面板的完整复现环境与实测阶段基准线。

![双路 AMD MI50 16GB + X99 2500 元整机配置与实测基准](assets/dual-mi50-config-2500rmb.png)

---

## 整机配置与成本明细（合计 ¥2,500）

| 部件 | 实测平台配置 | 实装成本 | 关键注意点 |
| --- | --- | ---: | --- |
| 双路显卡 | 2 × AMD Instinct MI50 16GB HBM2（Vega 20 / gfx906 / 60 CU，合计 32GB） | **¥1,350** | 双槽直连 PCIe 3.0 x16；`mi50-guard.timer` 每 60 秒锁 `170W/180W` 与满速风扇 `pwm1=255` |
| 内存 | 64GB DDR3-1600 四通道（4 × 16GB，可用 62 GiB） | **¥400** | 双并发档位锁页约 `47.3 GiB`，`vm.swappiness=10` |
| 主板 | 华南 X99-AD3 | **¥250** | BIOS 开启 Above 4G / 16GB BAR，内核关闭 `intel_iommu` 与 `pcie_aspm` |
| 硬盘 | 238.5GB NVMe SSD（空闲 ≥150 GiB 建议） | **¥200** | 含 `48 GiB` `O_DIRECT` 会话溢写层（`>=48K` 自动溢写、`fincore` 实证页缓存 `0 B`、默认 48h 自动清理） |
| 电源 | 二手电源（适配实测双卡 350W 墙 / 整机 548W 瞬峰） | **¥150** | 预留 12V 供电余量，避免双卡满载预填充掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，全核 3.4 GHz + `0x49` 微码，PL1 135W） | **¥80** | 无锁鸡血 BIOS + 保留微码安全补丁 |
| 散热 | CPU 散热器等散热件 | **¥70** | 显卡自带涡轮锁满速，需保证外部进出风道畅通 |
| **合计** | **二手/捡漏 7 项核心硬件实装总价** | **¥2,500** | 不含约 `81 GiB` 模型权重，也不含任何 API Key、密码或个人数据库 |
| 运行模型 | `Qwen3.8-Flash-Next`（ISTA-DASLab `IQ3_S` 双分片 + HIP 视觉塔 + MTP，原生 256K） | 开源免费 | 采用 E1 单副本直读 GGUF，无需 `47 GB` 冗余 `experts.bin` |

> 说明：以上 **¥2,500**（`1350 + 400 + 250 + 200 + 150 + 80 + 70`）为本机二手/捡漏渠道的实际硬件花费，具体成交价随成色与市场行情浮动。本仓库与 Release 压缩包不含约 `81 GiB` 的大模型权重，也不含任何 API Key、密码或个人数据库。

---

## 性能峰值与日常实测速度（`x99-p13-v1.0` / `R2_Exact`）

全部数据均来自本机实测（`Qwen3.8-Flash-Next IQ3_S`、`--kv int8`、`--kv-resident 32768`、`170W/180W` 功耗墙、`pwm1=255`、`reused=0` 冷启、`below 512 = 0`）：

| 场景 / 指标 | `x99-p13-v1.0`（`R2_Exact`）实测 | 上一版 `x99-p12-v1.2` 对照 | 说明与测试口径 |
| --- | ---: | ---: | --- |
| **单客解码（长文贪心 512t）** | **`75.5 tok/s`**（`7.10s`） | `69.2 tok/s`（`7.76s`） | `tier-d-par2` 受控冷启实测，生成 **`+9.1%`** / 墙钟 **`+9.3%`** |
| **单客解码（C++ 代码贪心 512t）** | **`92.2 tok/s`**（`5.91s`） | `86.3 tok/s`（`6.29s`） | 同口径高 MTP 接受率代码生成 **`+6.8%`** |
| **单客解码（采样输出 512t）** | **`71.9 tok/s`**（`7.47s`） | `67.2 tok/s`（`7.99s`） | 生产采样参数（`T=0.8, top_p=0.95`）**`+7.0%`** |
| **双人并发解码（`2×384`）** | 聚合 **`117.0 rows/s`**（`7.09s`） | `107.1 rows/s`（`7.76s`） | `tier-d-par2` 双槽同时生成 765 rows，吞吐 **`+9.2%`** / 墙钟 **`+9.5%`**；24K 长上下文双槽基线 `84.9–85.3 tok/s` |
| **GPU 窗口周期（X-Ray）** | Stage 1 **`11.93 ms`** / Stage 2 **`14.33 ms`** | `13.10 ms` / `15.48 ms` | 分别缩短 **`-8.93%`** / **`-7.43%`**；CPU `diag-pool` `6,823.5 → 6,521.3 ms`（`-4.4%`） |
| **Prefill 4K / 8K / 16K / 32K** | **`622–639` / `827–842` / `972–978` / `1,148–1,149 tok/s`** | `594–610` / `769–773` / `934–941` / `1,098–1,100 tok/s` | 14 段自然文本/代码冷算门禁全段 **`+4.0% ~ +8.0%`**（`32K` 即达到原 `40K` `1,150 tok/s` 水平） |
| **50K–114K 长文本冷预填充** | 50K **`1,144.5`**（续解 `52.4`） / 86.5K **`1,231.6 tok/s`** | 50K `1,136.0`（`50.8`） / 86.5K `1,218.5 tok/s` | 86.5K 暗语召回通过且 `0` major fault；零气泡自适应预填充（`YIELD_ON_DEMAND=1`）114K 单客达 **`1,262.8`**、双人重叠 **`994.3–1,031.2 tok/s`** |
| **数值质量与位级门禁** | Decode 5 域 **`KL = 0.000000`**（`100.00%` Top-1） | 基准 PPL `4.1022 → 4.1022`（`0.000%`） | 14 段 `2k–32k` 全 `248,320` 词表 Prefill Top-1/Top-5 **`14/14`**、`KL_mean = 0.011646`；`896`-tok 续写 Top-1 `95.31%` |
| **长文中短请求插队（`BYIELD`）** | 首字 **`9.33s`**（总 `9.41s`） | 旧 `16K` 切段 `13.96s` | 8K 块边界按需 `BYIELD`（无抢占前需 `126–146s`） |
| **243K 超预算冷盘回载** | **`2.65s`** 续聊召回暗语 | 冷预填充 `312.6s` | `#6936` 直通 NVMe（`48K` 起写盘、`48 GiB` 上限、`48h TTL`），提速 **`118×`** |
| **短续写 / 同槽并发续轮** | `<=96 tok` 首字 **`0.71s`**；`+329 tok` **`2.75s`** | — | `SLOT_READ=1 (MAX=96)` 零 KV 拷贝且让另一槽耗时降 `27%` |
| **HIP 视觉塔编码** | 单图 **`0.25s`**（800×480） / 64×64 **`1.28–1.36s`** | CPU 版 `78.7s` | 较 CPU 版提速 **`315×`** |

---

## 功耗与用电表现（576–1,478 分钟实机分桶统计）

| 统计维度 | 待机均值 | 活跃推理均值 | P95 / 短时峰值 | 日耗电参考 |
| --- | ---: | ---: | ---: | --- |
| **双 MI50 显卡板载**（`hwmon` 1,478 分钟） | **`40.3 W`** | **`206.0 W`** | `290.2 W` / **`353.6 W`** | 重度使用单日 `1.47 kWh` |
| **整机墙上估算**（576 分钟） | **`128.6 W`** | **`306.6 W`** | `495.5 W` / **`548.3 W`** | 9.5h 重度实测 `1.52 kWh`；24h 纯待机 `3.09 kWh`；日常连轴参考 **`3.5–4.5 kWh / 天`** |

> 计量口径说明：显卡功耗直接读取 Linux `hwmon power1_input`；整机墙上功耗由 `x99-monitor` 综合双卡 `hwmon`、CPU/DRAM Intel RAPL（待机约 `24.6 W + 9.4 W`）及 `30 W` 主板风扇杂项，按 `85%` 电源转换效率折算，并非物理插排功率计读数。

---

## 并发路线分流：先选 Route C 还是 Route D

同一套引擎与模型权重支持两条随时可无损互切的路线，均默认启用 `P13_R2_EXACT=1`（16 项位级一致内核开关），按使用场景选择即可（详见 `docs/01` §7）：

| 路线 | 对应档位 | 适用场景 | 核心配置与性能 | 需要装的组件 |
| --- | --- | --- | --- | --- |
| **Route C（单人极速）** | `tier-c-solo` | 仅本人独享（本机或 SSH 隧道转发），追求更大热缓存与最大空闲内存 | `parallel=1` + `P13_R2_EXACT=1`、`10 GiB` RAM 缓存 + `48 GiB` SSD 溢写（`>=48K`）；`MemAvail ~15–16 GiB`（P12 基线中位 `71.4 / 峰 89.3 tok/s`，同套 P13 内核在双槽档位单客已达 `75.5–92.2 tok/s`） | 仅需 `--host`、`--container`、`--build`，可跳过 `--services` 与远程网关 |
| **Route D（双人共享，推荐）** | `tier-d-par2` | 2 人同时写代码、小团队共享或单人多 Agent 并发，需要令牌分发与远程监控 | `parallel=2` + `P13_R2_EXACT=1` + 零气泡自适应预填充（50K `1,144.5` / 86.5K `1,231.6` / 114K `1,262.8` tok/s，`9.33s` `BYIELD` 插队）+ `SLOT_READ (MAX=96)` + `4 GiB` RAM + `48 GiB` SSD 溢写；单客 **`71.9–92.2 tok/s`**，双槽 `2×384` 聚合 **`117.0 rows/s`** | 在 Route C 基础上追加 `--services`（New API + `x99-api-tap` + `x99-monitor`）与 Tailscale 远程组网 |

---

## 新机快速复现

```bash
# 步骤 0：全新 Ubuntu 24.04 先安装 Docker、zstd、Python 依赖与 Node.js 22 LTS
# 注意：Ubuntu 24.04 官方 apt 默认装的是 Node v18.19，缺少 x99-api-tap 依赖的 node:sqlite（需 >= 22.5）
sudo apt-get update && sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 \
  python3 python3-venv python3-pip python3-numpy docker.io
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
sudo usermod -aG docker,video,render "$USER"   # 完成后重新登录一次使组权限生效

# 步骤 1：克隆本仓库（或从 Releases 下载 dual-mi50-strata-repro-v1.2.0.tar.zst 解压）
git clone https://github.com/LianHe-BI/dual-mi50-strata-x99.git
cd dual-mi50-strata-x99

# 步骤 2：校验包内文件完整性并做只读硬件/依赖预检（强制校验 Node >= 22.5 与 Docker/zstd）
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight

# 步骤 3：核心环境与引擎编译（Route C / Route D 共通；模型与 pack-coder/mtp 导出命令见 docs/01 §5.2）
sudo bash ./install-fresh-ubuntu.sh --host
bash ./install-fresh-ubuntu.sh --container
bash ./install-fresh-ubuntu.sh --build

# 步骤 4A（仅走 Route C 单人极速）：启动 tier-c-solo，直连 127.0.0.1:8080/v1 或用 SSH 端口转发
"$HOME/strata-data/current/scripts/strata-env.sh" switch tier-c-solo

# 步骤 4B（走 Route D 双人共享）：启动 tier-d-par2 并安装网关、防僵尸代理与只读监控面板
"$HOME/strata-data/current/scripts/strata-env.sh" switch tier-d-par2
sudo MONITOR_BIND="<服务器Tailscale或内网IP>" bash ./install-fresh-ubuntu.sh --services
```

完整的每一步操作说明、模型下载地址与 `pack-coder/`、`mtp/rt/` 导出命令、C/D 分流细节、远程组网与客户端 `dsh`/`pi` 压缩参数，请直接阅读两份正文文档：

1. **[全新 Ubuntu 24.04 双路 MI50 手把手部署手册](docs/01-全新Ubuntu双路MI50手把手部署手册.md)**（含 §7 C/D 路线分流、§8 多人网关、§9 远程组网与监控面板）
2. **[双路 MI50（gfx906）全阶段优化与实测基准线](docs/02-双路MI50全阶段优化与实测基准线.md)**（Stage 0 单卡 `27.7 tok/s` 到 Stage 10 `x99-p13-v1.0` 完整演进、PPL/KLD 质量门禁与 28 项实测否决表）

---

## Route D 补充：远程安全接入与只读监控面板（`x99-monitor`）

- **远程组网（`docs/01` §9.1）**：引擎与网关均不暴露公网端口，推荐全部成员通过 **Tailscale** 虚拟内网访问 `:3000`（API）与 `:8090`（监控）。若跨校园网/对称 NAT 退回海外官方 DERP 导致高延迟丢包，可按 §9.1 在一台国内轻量云主机部署带 `-verify-clients` 防白嫖校验的私有 `derper` 中继。
- **只读监控面板 `x99-monitor`（`docs/01` §9.2）**：内置单文件液态玻璃前端（110 KB）+ 纯 Python 标准库后端（85 KB），**零构建依赖、零写接口（无 `POST` 路由，只读打开 SQLite 不碰密钥）**。实时呈现推理吞吐与 MTP/Expert 命中、双 MI50 显存/结温/风扇、并发槽位与 `x99-api-tap` 设备归属、`24h/6m` Token 流量趋势、整机墙上估算功耗与电费（配置 `PRICE_PER_KWH` 后开启）、New API ↔ Strata 融合调用流水以及 Tailscale 节点延迟；无 Intel RAPL 的主机自动降级仅隐藏整机估算功耗，其余指标均正常。安装时传入 `MONITOR_BIND=<Tailscale或内网IP>` 即可在浏览器访问 `http://<IP>:8090`。

<details>
<summary>点击展开：x99-monitor 只读监控面板预览（敏感信息已脱敏）</summary>

![x99-monitor 只读监控面板预览](assets/monitor-dashboard.png)

</details>

---

## 目录结构

| 路径 | 用途 |
| --- | --- |
| `install-fresh-ubuntu.sh` | 分阶段安装器（`--preflight` / `--host` / `--container` / `--build` / `--services` / `--dry-run`） |
| `host/` | 参数化功耗风扇守护 `mi50-thermal-guard.sh`（按 `unique_id` 配置）、`mi50-guard.timer`、sysctl、journald、GRUB 样例及 `strata-run` 容器初始化脚本 |
| `strata/` | 基于 `Niko1221/Strata` `v0.2.18`（`6e38f588a`）的 31 提交线性化补丁 `x99-p13-full-v1.0.patch`、196 行 rocBLAS 调优表、`expert-profile.bin`、Python 依赖清单、Route C/D（`tier-c-solo`/`tier-d-par2`）配置与构建/打包/运维/验收脚本 |
| `services/` | `new-api`（`v1.0.0-rc.51`）模板、加固版 `x99-api-tap`（保活/90s 上传超时/900s 上游头上限/回环 `/abort/<id>`）、只读监控 `x99-monitor`（Liquid Glass v2.0）与 `rapl.py` |
| `docs/` | 手把手部署手册（含 C/D 路线分流、远程组网与监控说明）与全阶段实测基准线 |
| `assets/` | 整机配置基准图与脱敏监控面板截图 |
| `manifest.json` / `SHA256SUMS` | 固定组件 digest 与全量校验和 |

---

## 上游项目与致谢

- 推理引擎核心基于 **[Niko1221/Strata](https://github.com/Niko1221/Strata)**（MIT License，`v0.2.18` / `6e38f588a`），本仓库的 31 笔增量补丁（gfx906 Group B decode、PR `#6622`、单遍 FP16 QSA、Scheme C 双阶段 `O_DIRECT` 溢写、`#6936` 超预算直通落盘、NVMe 溢写 48h TTL、零气泡自适应预填充、KFD 零驱逐，以及 `x99-p13-v1.0` 1 周期 DPP / `Q5_K` wave4 / `IQ4_NL` 1-`dp4a` / 无进位 4 指令 `Q2_0` / Wave64 `router_top10` / 零溢出 `gr_up` + 2 行流水 `gr_down` / AVX2 256-bit `iq4nl_rows`）均以标准 `git format-patch` 形式提供，遵循上游 MIT 协议。
- ROCm gfx906 构建与运行容器使用 `mixa3607/rocm-gfx906:7.14-complete`；网关组件采用 [QuantumNous/new-api](https://github.com/QuantumNous/new-api)；量化模型采用 `ISTA-DASLab` 发布的 `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S`。
