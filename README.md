# 双路 MI50（gfx906）+ X99 运行 Qwen4-35B-A3B 完整复现包（v2.0.0）

<p>
  <a href="https://github.com/Niko1221/Strata"><img src="https://img.shields.io/badge/Built_on-Niko1221%2FStrata_v0.2.18-0ab887?logo=github" alt="Built on Niko1221/Strata v0.2.18"></a>
  <img src="https://img.shields.io/badge/Release-x99--p18--q4lite--v2.0_(v2.0.0)-2563eb" alt="Release x99-p18-q4lite-v2.0 v2.0.0">
  <img src="https://img.shields.io/badge/Model-Qwen4--35B--A3B_UD--Q4__K__XL-7c3aed" alt="Qwen4-35B-A3B UD-Q4_K_XL">
  <img src="https://img.shields.io/badge/Context-4%C3%97512K_(Native_1M)-0891b2" alt="4x512K Native 1M">
  <img src="https://img.shields.io/badge/GPU-2%C3%97_AMD_MI50_16GB_(gfx906)-ED1C24?logo=amd&logoColor=white" alt="2x AMD MI50 16GB gfx906">
  <img src="https://img.shields.io/badge/整机实装成本-¥2,500-d97706" alt="整机 2500 元">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3b82f6" alt="MIT License"></a>
</p>

> 分支说明：当前分支 **`qwen4-35b-a3b`**（Release `v2.0.0` / `x99-p18-q4lite-v2.0`）面向 **`Qwen4-35B-A3B UD-Q4_K_XL`**（`q4_lite`，原生 1M 上下文，生产 `4×512K` 并发 + 官方 2026-12-07 MTP + Own-Tower AVX2 CPU 视觉塔）。上一代 `Qwen3.8-Flash-Next IQ3_S`（`x99-p18-v1.0` / `v1.5.0`）完整保留在 `main` 分支，两者在宿主机采用独立目录共存，可随时一键互切。

本仓库面向全新安装的 Ubuntu 24.04 LTS 双路 AMD Instinct MI50 16GB（`gfx906`）服务器。推理引擎基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（锁定 `v0.2.18` / commit `6e38f588a`）叠加全量 `q4_lite` 优化补丁 `x99-p18-q4lite-v2.0.patch`，在 ¥2,500 整机硬件上实现以下线上规格：

1. **全专家显存驻留（`10,240 / 10,240`）**：采用 `--layer-split 21` 切分，40 层全部 MoE 专家常驻 32 GiB HBM2，CUDA0 预填充缓冲自持（`no loan`），推理过程零 PCIe 专家换页，加载后双卡仍余 `247 / 355 MiB` 显存，主机内存 `MemAvailable = 10.4 GiB`。
2. **官方 2026-12-07 MTP + `Q6_K Down v2`（`SUB16=4`）+ `MMQ_FAST=0` 四路叠加**：
   - 单路中文 Chat 中位 **`133.6 tok/s`**（`134.3 / 133.6 / 133.2`，draft 接收 `37/46 = 80.4%`）；
   - 单路 Code **`207.2 tok/s`**（draft `138/154 = 89.6%`）、Math 思考链 **`214.1 tok/s`**（draft `80/91 = 87.9%`）；
   - 4 路并发 `PAR4` 稳态聚合 **`407.2 tok/s`**（峰值 `407.5`，`225 steps / 392.5 rows/s`，`585/797` 接收）；
   - `16K / 64K / 128K / 256K` 长上下文捞针 **4/4 PASS**：Prefill 分别为 **`2,435.1` / `2,830.9` / `2,830.0` / `2,702.6 tok/s`**（64K 到 128K 零衰减，256K 耗时 `97.09s`、续解码 `112.6 tok/s`）。
3. **零显存 Own-Tower AVX2 CPU 视觉塔**：使用 `mmproj-BF16.gguf`（`gpu: false, threads: 28, max_tokens: 1024`），保留 4 个逻辑核给 Strata 宿主机与网关。纯视觉编码 `64×64` 耗时 `62 ms`、`800×480` 耗时 `2.38 s`、`1024×1024` 耗时 `10.11 s`；线上 800×480 端到端中文识图冷载 `3.69 s` / 热态 `0.94 s`，常驻内存 `~1.07 GiB`，**双卡显存增量 `0 MiB`**，不挤占全专家驻留。
4. **全链路生产配套**：包含 1M 上下文 `262144` 假告警修复、宿主机 180W/180W 温控护栏、ROCm 7.14 容器脚本、`strata-q4lite.sh` 双模型互切脚本、`switch_newapi_model.py`（同步更新 `channels`、`abilities` 与零价 `ModelPrice`）、防僵尸透明代理 `x99-api-tap`、只读监控面板 `x99-monitor` 以及 7 项强断言线上验收脚本 `verify_q4lite_v2_prod.py`。

![双路 AMD MI50 16GB + X99 2500 元整机配置与 Qwen4-35B-A3B 实测基准](assets/dual-mi50-config-2500rmb.png)

---

## 硬约束、部署顺序与防踩坑速查（新机与跨机移植必读）

![双路 MI50 Qwen4-35B-A3B 推理栈硬约束、部署顺序与防踩坑对照图](assets/x99-stack-invariants.png)

### 1. 四重版本与路径锁死链

| 锁定环节 | 唯一验证值 | 擅自替换的实际后果 |
| --- | --- | --- |
| 上游引擎基座 | `Niko1221/Strata` `v0.2.18`（`6e38f588a`） | 换到 `v0.2.20+` 会命中上游 gfx906 回归 `#6838`，且 `x99-p18-q4lite-v2.0.patch` 无法直接应用 |
| ROCm 容器与 ISA | `mixa3607/rocm-gfx906:7.14-complete`（引擎 `gfx906:sramecc+:xnack-`；视觉二进制保持裸 `gfx906`） | 改用散装 ROCm 或 ROCm 10.x 会破坏 `rocBLAS 5.5.0` 匹配；主引擎用裸 `gfx906` 会因 `xnack=any` 拉高 VGPR；无 ECC 的消费级 Radeon VII 可改用 `HIP_ARCH=gfx906:sramecc-:xnack-` |
| 35B 专属调优表 | `q4lite-gfx906-rocblas-5.5.0.cd957402309.txt`（独立存放于 `$DATA_DIR/tuning/`） | 与 QFN 调优表必须隔离，严禁覆盖原 `gfx906-rocblas-5.5.0.cd957402309.txt`；换高版本 rocBLAS 会静默回退默认核 |
| 视觉与 1207 MTP | Own-Tower AVX2 CPU 视觉（`gpu=false, threads=28, max_tokens=1024`）+ `mtp-rt-1207` | 35B 全专家驻留后双卡仅余 `247 + 355 = 602 MiB`，强塞 `861 MiB` 视觉塔进 GPU 会打穿全驻留永久拖慢所有纯文本请求；`--vram-elastic` 在 `--layer-split` 下不可用 |

### 2. 封版核心优化与高频禁开项

- **封版默认生效组合（`q4lite-par4-512k.env`）**：
  - 几何与并发：`--layer-split 21`、`parallel=4`、`--max-context 524288`、`--kv int8`、`--kv-resident 6144`、`--vram-reserve-mib 512`、`--vram-reserve-later-mib 96`、`--pipeline-windows 2`、`STRATA_PW_WITH_BATCH=1`、`STRATA_PIPED_MTP=2`、`--batch-mtp --batch-groups auto`。
  - 官方 1207 MTP 与精准阈值：`--mtp mtp-rt-1207`、`--mtp-q4 all`、`--spec 3 --spec-min-p 0.85`、`STRATA_BATCH_SPEC_MIN_P=0.55`。
  - B18 算子冠军开关：`STRATA_Q4LITE_Q6_DOWN_SUB16=4`（4B 对齐合并加载 + `NC<=2` LDS 复用，微基准 `Q6_K Down` 从 `77.4 → 49.0 μs / 491 GB/s (+55%)`，`63 VGPR / 0 B spill`，`T=1` 逐比特 `0.000e+00`，`T=2/4` 最大误差 `4.768e-7` = 1 ULP FP32）、`STRATA_DENSE_MMQ=1` + `STRATA_DENSE_MMQ_FAST=0` + 5 投影跳过表（16K `2,435` / 64K `2,831`）、`STRATA_HC_Q8=2` + `STRATA_HC_BF16_INJ_FAST=1`、`STRATA_GROUP_COPY=0`。
  - 视觉与告警修复：`--vision` + `gpu: false, threads: 28, max_tokens: 1024`；`generate.cpp` 回退读取 `<arch>.context_length`（`1,048,576`），彻底消除 512K 启动时的 `trained context of 262144` 假告警。
- **严禁开启的已证伪项（完整清单见 `docs/02` §6）**：
  - **视觉放 GPU（`"gpu": true`）或 `--vram-elastic`**：打穿 `10,240/10,240` 全驻留或直接报错拒绝。
  - **用 DFlash2 替代官方 1207 MTP**：DFlash2 与 `--pipeline-windows 2` / `PIPED_MTP=2` 互斥，双 MI50 4 路并发带宽受限场景负收益。
  - **`STRATA_HC_Q8=1/3/4`、`STRATA_Q8_PACKED=1/2`、`STRATA_Q6_PACKED=1/2`**：`HC_Q8=3` 在 `T=1` 下 Chat 倒退 `-2.5 tok/s`；保持 `HC_Q8=2`。
  - **`--spec 4`、`--spec-min-p <= 0.70`、`STRATA_BATCH_SPEC_MIN_P=0.45`（叠加 `Q6_DOWN=4` 时）**：`s4p85` 导致 Chat 跌 `-5.6 tok/s`；`Q6_DOWN=4` 配 `b=0.45` 导致 PAR4 落回 `389.5`（比 `0.55` 慢 `17.7 tok/s`）。
  - **只改 `new-api` 的 `channels.models` 漏改 `abilities` 表或漏设 `ModelPrice=0`**：New API 实际按 `abilities` 表路由，漏改会直接 503，漏设零价会按默认倍率扣额度。
  - **`--layer-split 22` 或 `CONV_SPILL_MIB > 0`**：`split 22` 破坏全驻留；`layer-split` 下 Strata 暂不支持磁盘会话溢写，保持 `4 GiB` 内存 8 槽会话缓存。

---

## 整机配置与成本明细（合计 ¥2,500）

| 部件 | 实测平台配置 | 实装成本 | 关键注意点 |
| --- | --- | ---: | --- |
| 双路显卡 | 2 × AMD Instinct MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，`1,700 MHz`，共 32GB） | **¥1,350** | 双槽直连 PCIe 3.0 x16；双卡均跑 `180W / 180W` + `pwm1=255`；务必 `systemctl mask sddm` 清空桌面显存 |
| 内存 | 64GB DDR3-1600 四通道（4 × 16GB，可用 62 GiB） | **¥400** | 35B 生产线上含 4 GiB 会话缓存与 1.07 GiB 视觉塔后仍余 **`10.4 GiB`**（`MemAvailable 10,606 MiB`） |
| 主板 | 华南 X99-AD3 | **¥250** | BIOS 开 Above 4G / 16GB BAR0，内核参数加 `intel_iommu=off pcie_aspm=off` |
| 硬盘 | 238.5GB NVMe SSD（仅跑 35B 建议可用 ≥80 GiB；与 QFN 共存建议 ≥150 GiB） | **¥200** | 35B 全量模型（`trunk40` 23G + Shard2 11G + 1207 MTP 2G + `mmproj` 0.9G）共占约 **37 GiB** |
| 电源 | 二手电源（适配双卡 360W 墙 / 整机 548W 瞬峰） | **¥150** | 预留 12V 供电余量，256K 连续预填充双卡满载 97s 稳定不掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，全核 3.4 GHz + `0x49` 微码） | **¥80** | 仅支持 AVX2（无 AVX-512）；28 线程承担 Own-Tower 视觉塔编码，留 4 线程给宿主机与网关 |
| 散热 | CPU 散热器 + 显卡 PTM7950 硅脂 | **¥70** | 显卡涡轮锁 `pwm1=255`，连续 256K 满载结温峰值 `96°C / 86°C`（低于 110°C Tjmax） |
| **合计** | **二手/捡漏 7 项核心硬件实装总价** | **¥2,500** | 本仓库不含模型权重、API Key、密码或个人数据库 |
| 运行模型 | `Qwen4-35B-A3B UD-Q4_K_XL`（40 层 `trunk40` + PLE + 官方 2026-12-07 MTP + `mmproj-BF16.gguf`） | 开源免费 | 原生 1,048,576 上下文（`rope.freq_base=1e7`，无需 YaRN），生产开 `4×512K` 并发 |

---

## 封版权威实测与同平台代际对照

全部 `v2.0.0` 基准均在参考机同一份冻结二进制（`releases/x99-p18-q4lite-v2.0/bin/strata-x99-q4lite`，基准测试版 SHA-256 `dd43c8e0f396bb3898c73e7eb2fc12fadb5dd52097693828bb0ced7a25c73df2`；2026-12-08 线上热修版 SHA-256 `b22fc880b43652c5723b40b705b5065eb8aaeb3338c7bbd7b11e7a02d380189b`，仅修复上游 `#871` `--pipeline-windows` 并发长提示词借槽后 `ar_off_`/`exec_nr_` 不同步导致的 `verify: layer 21 never rang (graph finished)` 控制面缺陷，未改动任何计算内核）与同一组冠军参数（`--vision` 开启、`180W/180W`、`pwm1=255`）下测得：

### 1. `x99-p18-q4lite-v2.0` 权威基准（vs B17 基线 `b17-a4`）

| 测试项 | B17 基线（`b17-a4`，12-06 MTP） | **v2.0 封版（1207 MTP + B18）** | 相对变化与关键数据 |
| --- | ---: | ---: | --- |
| 单路中文 Chat（3 次中位） | `124.4 tok/s` | **`133.6 tok/s`** | **`+7.4%` (`+9.2`)**；3 次原值 `134.3 / 133.6 / 133.2`，draft `37/46`（80.4%） |
| 单路 Code（256t Python） | `161.1 tok/s` | **`207.2 tok/s`** | **`+28.6%` (`+46.1`)**；draft `138/154`（**89.6%**） |
| 单路 Math（含思考链） | `168.4 tok/s` | **`214.1 tok/s`** | **`+27.1%` (`+45.7`)**；draft `80/91`（**87.9%**） |
| 4 路并发 `PAR4` 稳态中位 | `383.8 tok/s` | **`407.2 tok/s`** | **`+6.1%` (`+23.4`)**；波峰 `407.5`，`225 steps / 392.5 rows/s`，`585/797`（73.4%） |
| 16K Needle 预填充 / 解码 | `2,353.7 tok/s` / PASS | **`2,435.1` / `157.9 tok/s`** | **`+3.5%` (`+81.4`)**，`6.73 s`，**PASS** |
| 64K Needle 预填充 / 解码 | `2,763.9 tok/s` / PASS | **`2,830.9` / `127.0 tok/s`** | **`+2.4%` (`+67.0`)**，`23.17 s`，**PASS** |
| 128K Needle 预填充 / 解码 | — | **`2,830.0` / `130.2 tok/s`** | `46.36 s`（64K→128K 零衰减），**PASS** |
| 256K Needle 预填充 / 解码 | — | **`2,702.6` / `112.6 tok/s`** | `97.09 s`，双卡峰值结温 `96°C / 86°C`，**PASS** |
| 视觉塔（AVX2 CPU 28 线程） | 未启用 | **800×480 `2.38s` 编码 / `3.69s` 冷 `0.94s` 热 E2E** | `64×64` 编码 `62ms` / 端到端 `0.40s`；**双卡显存增量 `0 MiB`**，RSS `1.07 GiB` |
| 护栏与数值门禁 | `1× 262144` 假告警 | **0 假告警 / 0 溢出 / 0 nonfinite** | `10,240/10,240` 全驻留、`no loan`、B18 26 核全 `0 B` Scratch |

### 2. 同硬件平台两代生产方案对照（`main` QFN `v1.5.0` vs 本分支 `Qwen4-35B` `v2.0.0`）

| 对比维度 | `main` 分支（`v1.5.0` / `Qwen3.8-Flash-Next 80B IQ3_S`） | **`qwen4-35b-a3b` 分支（`v2.0.0` / `Qwen4-35B-A3B UD-Q4_K_XL`）** |
| --- | --- | --- |
| 量化精度与磁盘占用 | `IQ3_S`（约 `81 GiB` 模型 + 48 GiB NVMe 溢写） | **`UD-Q4_K_XL`（约 `37 GiB` 全量模型含视觉+MTP）** |
| 专家显存驻留 | `9,994 / 24,576`（40.7%，补集专家走内存 CPU AVX2） | **`10,240 / 10,240`（100% 全驻留 HBM2，零换页）** |
| 生产并发与上下文 | `2 × 256K`（`tier-d-par2`） | **`4 × 512K`（`q4lite-par4-512k`，原生 1M 上下文）** |
| 64K 冷预填充 | `1,392.2 tok/s` | **`2,830.9 tok/s`（`2.03×`）** |
| 单路代码 / 聊天解码 | `115.3` / `88–98 tok/s` | **`207.2` / `133.6 tok/s`** |
| 多并发稳态聚合 | `117.8 tok/s`（2 路短文） | **`407.2 tok/s`（4 路并发，`3.46×`）** |
| 视觉实现 | GPU HIP 视觉塔（占 ~956 MiB 显存，800×480 `0.25s`） | **Own-Tower AVX2 CPU 28 线程（占 0 MiB 显存，800×480 `2.38s` 编码 / `0.94s–3.69s` E2E）** |
| 宿主机空闲内存 | `MemAvailable ~3–5 GiB` | **`MemAvailable 10.4 GiB`** |

---

## 新机 6 步复现（详细命令见 `docs/01`）

> 注意：`--container` 与 `--build` 必须由普通用户执行（不要加 `sudo`）；每次宿主机重启后，Strata 引擎需手动执行一次 `strata-q4lite.sh start`。

```bash
# 步骤 0：在全新 Ubuntu 24.04 安装基础工具、Docker 与 Node.js 22 LTS（>=22.5，勿用 nvm）
sudo apt-get update && sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 pciutils \
  python3 python3-venv python3-pip python3-numpy docker.io
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
sudo usermod -aG docker,video,render "$USER"   # 完成后重新登录一次终端

# 步骤 1：克隆本分支、校验完整性并运行预检
git clone -b qwen4-35b-a3b https://github.com/LianHe-BI/dual-mi50-strata-x99.git ~/dual-mi50-strata-x99
cd ~/dual-mi50-strata-x99
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight

# 步骤 2：配置 GRUB（加 intel_iommu=off pcie_aspm=off）、停用 sddm、装宿主机护栏并重启
sudo bash ./install-fresh-ubuntu.sh --host
sudo reboot
cd ~/dual-mi50-strata-x99
bash ./install-fresh-ubuntu.sh --container    # 普通用户执行，勿加 sudo

# 步骤 3：拉取 Strata v0.2.18 (6e38f588a)、打 v2.0.0 补丁、编译并打包到 releases/x99-p18-q4lite-v2.0
bash ./install-fresh-ubuntu.sh --build        # 普通用户执行，勿加 sudo

# 步骤 4：下载 Qwen4-35B-A3B UD-Q4_K_XL、官方 1207 MTP 与 mmproj-BF16.gguf，并执行切分与打包
# 完整下载链接、SHA-256 校验与 trunk40 / iq_pack / mtp_qwen4_rt 命令见 docs/01 §6

# 步骤 5：启动 35B 生产服务（4x512K + AVX2 视觉塔）
"$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/strata-q4lite.sh" switch-to-q4lite q4lite-par4-512k
curl -sS http://127.0.0.1:8080/health

# 步骤 6（多人网关与监控）：装 Tailscale 与 new-api v1.0.0-rc.51，配置服务、切模型并跑 7/7 验收
cd ~/dual-mi50-strata-x99
sudo MONITOR_BIND="$(tailscale ip -4)" bash ./install-fresh-ubuntu.sh --services
python3 "$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/switch_newapi_model.py" --to-35b
python3 "$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/verify_q4lite_v2_prod.py"
```

详细分步命令、模型下载与校验、`new-api` 建通道与防掉坑、防火墙收口及与 QFN 双模型共存互切，见两份正文文档：

1. **[全新 Ubuntu 24.04 双路 MI50 手把手部署手册](docs/01-全新Ubuntu双路MI50手把手部署手册.md)**
2. **[双路 MI50（gfx906）Qwen4-35B-A3B 全阶段优化与实测基准线](docs/02-双路MI50全阶段优化与实测基准线.md)**

---

## 实时只读监控面板预览（`x99-monitor`，已脱敏）

上线后真实 152K 长文本流量实测截图（可见 `qwen4-35b-a3b`、`512K / 6K (INT8)`、`10.2K / 10.2K (19.9 GiB)` 全驻留、`MTP 接受 88.4%`，150.9K 冷请求 `56.44s / 161.5 tok/s`，152.3K 命中缓存续聊 `1.26s / 222.4 tok/s`）：

<details>
<summary>点击展开：x99-monitor Qwen4-35B 线上只读监控面板预览（设备名与 IP 已脱敏）</summary>

![x99-monitor Qwen4-35B 只读监控面板预览](assets/monitor-dashboard.png)

</details>

---

## 目录结构与上游致谢

| 路径 | 用途 |
| --- | --- |
| `install-fresh-ubuntu.sh` | 分阶段安装器（`--preflight` / `--host` / `--container` / `--build` / `--services` / `--dry-run`） |
| `host/` | 按 `unique_id` 限功的 `mi50-thermal-guard.sh`、`mi50-guard.timer`、sysctl、journald、GRUB 样例及 `strata-run` 容器初始化脚本 |
| `strata/` | `x99-p18-q4lite-v2.0.patch`、35B 专属 rocBLAS 5.5.0 调优表、`expert-profile-q4lite.bin`、`q4lite-par4-512k.env`、`strata-q4lite.sh`、`build/package-q4lite-v2.sh`、`switch_newapi_model.py` 与 `verify_q4lite_v2_prod.py` |
| `services/` | `new-api`（`v1.0.0-rc.51`）模板、加固版 `x99-api-tap`（`15s` 保活 / `90s` 上传超时 / `900s` 上游头 / `600s` SSE 空闲）、只读监控 `x99-monitor` 与 `rapl.py` |
| `docs/` | 手把手部署手册与 B1–B18 全阶段优化实测基准线 |
| `assets/` | 整机配置基准图、硬约束与部署顺序对照图、脱敏线上监控面板截图 |
| `manifest.json` / `SHA256SUMS` | 固定组件 digest 与全量校验和 |

- 推理引擎核心基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（MIT License，`v0.2.18` / `6e38f588a`）；
- ROCm gfx906 容器采用 `mixa3607/rocm-gfx906:7.14-complete`；网关采用 [QuantumNous/new-api](https://github.com/QuantumNous/new-api)；
- 模型采用 `unsloth/Qwen4-35B-A3B-GGUF`（`UD-Q4_K_XL` 主干、`mmproj-BF16.gguf` 与官方 2026-12-07 `Qwen/Qwen4-35B-A3B@e45bb9529f` 更新版 `mtp-Qwen4-35B-A3B-Q8_0.gguf`）。
