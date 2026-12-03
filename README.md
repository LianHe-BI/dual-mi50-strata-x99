# 双路 MI50（gfx906）+ X99 推理服务完整复现包

<p>
  <a href="https://github.com/Niko1221/Strata"><img src="https://img.shields.io/badge/Built_on-Niko1221%2FStrata_v0.2.18-0ab887?logo=github" alt="Built on Niko1221/Strata v0.2.18"></a>
  <img src="https://img.shields.io/badge/Release-x99--p17--v1.0_(v1.4.0)-2563eb" alt="Release x99-p17-v1.0 v1.4.0">
  <img src="https://img.shields.io/badge/GPU-2%C3%97_AMD_MI50_16GB_(gfx906)-ED1C24?logo=amd&logoColor=white" alt="2x AMD MI50 16GB gfx906">
  <img src="https://img.shields.io/badge/ROCm-7.14_Container-4b5563" alt="ROCm 7.14">
  <img src="https://img.shields.io/badge/OS-Ubuntu_24.04_LTS-E95420?logo=ubuntu&logoColor=white" alt="Ubuntu 24.04 LTS">
  <img src="https://img.shields.io/badge/整机实装成本-¥2,500-d97706" alt="整机 2500 元">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3b82f6" alt="MIT License"></a>
</p>

本仓库面向全新安装的 Ubuntu 24.04 LTS 双路 AMD Instinct MI50 16GB（`gfx906`）服务器。推理引擎基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（锁定 `v0.2.18` / commit `6e38f588a`）叠加 35 笔线性化补丁，发布版本为 **`x99-p17-v1.0`**（Release `v1.4.0`）。

相比上一版 `x99-p14-v1.0`，`x99-p17-v1.0` 修复了 `-DSTRATA_USE_HIP` 未定义导致的 HIP 分支回落（清掉每窗口 48 个空 `l2_prefetch` 核与 48 次屏障），加入 115 个零溢出 P16+P17 GPU 融合核（HC、共享专家、`C3<GATED>` combine、`Q6_K`、GDN、QSA、Wave64 无屏障路由与 `no_pcie` 跳过）以及 Host 管线、AVX2 专家池和 `P17PrefillAuxGuard`。在 `tier-d-par2` 无 profile 对称 `A/B/A` 实测中，冷预填充维持 32K `1,220.9` / 64K `1,332.3 tok/s`（零回退），单路解码窗口耗时按固定 `tok/w` 归一化下降 `13.1%–21.0%`（实测 `code 84.1`、`sys 95.4`、`algo 124.5`、`ctx32k 75.8`、`ctx64k 87.3 tok/s`），双并发 `ctx16k_c2` 达 `210.3 tok/s`（`+14.5%`）；冻结缓存 5 域对拍 `448 / 448` 全 top-5 `max|d_lp| = 0.000000`（`KL = 0.00000000`）。包内提供宿主机温控护栏、ROCm 7.14 容器脚本、源码构建与打包脚本、单人/双并发档位、New API 网关模板、防僵尸透明代理 `x99-api-tap` 及只读监控面板 `x99-monitor`。

![双路 AMD MI50 16GB + X99 2500 元整机配置与实测基准](assets/dual-mi50-config-2500rmb.png)

---

## 硬约束、命名对照与防踩坑速查（新用户与 AI 移植必读）

![双路 MI50 推理栈硬约束、部署顺序与防踩坑对照图](assets/x99-stack-invariants.png)

### 1. 四重版本锁死链（不要单独升级或替换任意一环）

| 锁定环节 | 唯一验证值 | 擅自替换的实际后果 |
| --- | --- | --- |
| 上游引擎基座 | `Niko1221/Strata` `v0.2.18`（`6e38f588a`） | 换到 `v0.2.20`–`v0.2.22` 会命中上游 gfx906 回归 `#6838`，且 35 笔补丁无法直接应用 |
| ROCm 容器与 Target ID | `mixa3607/rocm-gfx906:7.14-complete`（引擎 `gfx906:sramecc+:xnack-`；视觉塔保持裸 `gfx906`） | 改用散装 ROCm 或 ROCm 10.x 会破坏 `rocBLAS 5.5.0` 匹配；主引擎用裸 `gfx906` 会因 `xnack=any` 拉高 VGPR；视觉塔若传 `:sramecc+:xnack-` 会被 `gpu_arch.h` 拒用并静默退回 CPU（无 ECC 的消费级 Radeon VII 可用 `HIP_ARCH=gfx906:sramecc-:xnack-` 编引擎） |
| rocBLAS 调优表 | `gfx906-rocblas-5.5.0.cd957402309.txt`（196 行 / 170 条定制解） | 换到 `rocBLAS 5.7.0` 等版本后，日志报 `cannot open ...5.7.0...txt` 并静默回退默认核，预填充损失约 `~8%` |
| FP16 预填充开关 | `STRATA_HIP_PROMPT_F16=1`（保持开启） | `engine/src/prefill/gemm.cu:475` 仅在 `f16_inplace` 路径读取上述 170 条调优解；关 F16 同时失去 FP16 核与全部调优表，40K prefill 跌回 `~760–820 tok/s` |

### 2. 历史命名沿用对照（`x99-p17-v1.0` 中保留 `p12` 内部文件名）

为兼容打包脚本、`verify-x99-p12.sh` 日志门禁与既有运维习惯，主引擎二进制、配置、日志和辅助脚本沿用 `p12` 命名，实际编译和运行的是完整 `x99-p17-v1.0`（35 提交）。宿主机默认数据目录为 `$HOME/strata-data`，容器内挂载为 `/data`：

| 逻辑角色 | 实际路径 / 名称 | 说明 |
| --- | --- | --- |
| 发布目录与原子软链 | `$HOME/strata-data/current -> releases/x99-p17-v1.0` | 目录名与 Git 标签已升级为 `x99-p17-v1.0` |
| 全量补丁与源码分支 | `strata/patches/x99-p17-full-v1.0.patch`（分支 `x99-p17-v1.0`） | 基于 `6e38f588a` 的 35 笔线性化提交 |
| 主引擎与视觉二进制 | `$HOME/strata-data/current/bin/strata-x99-p12-full`、`strata-vision-x99-hip` | 名称沿用 `p12`，不要自行改成 `p17` |
| 运行配置与日志 | 宿主机 `$HOME/strata-data/config/strata-coder-x99-p12-{c-solo,d-par2}.json`、`$HOME/strata-data/strata-coder-x99-p12-*.log`（容器内位于 `/data/`） | 由 `strata-env.sh` 生成，供 `verify-x99-p12.sh` 与排障读取（`x99-monitor` 走 `:8080` HTTP 接口，不读日志文件） |
| 构建 / 打包 / 验收脚本 | `build-x99-p12.sh`、`package-x99-p12.sh`、`verify-x99-p12.sh` | 默认打包版本已切为 `VERSION=x99-p17-v1.0`；包内 `strata/{scripts,profiles}/` 是补丁产物的只读镜像，`--build` 实际执行 `$HOME/strata-0218/x99-pack/` |
| 新机通用版本回滚 | `ln -sfn releases/<旧版本> "$HOME/strata-data/.current.new" && mv -Tf "$HOME/strata-data/.current.new" "$HOME/strata-data/current"` 后再执行 `"$HOME/strata-data/current/scripts/strata-env.sh" restart` | `strata-env.sh rollback` 仅用于参考机早期脚本回退，新机用软链回滚 |

### 3. 当前生效优化包与高频禁开项

- **默认生效（`P17_V1_EXACT=1` 30 开关 + P14 六核零溢出 + `P13_R2_EXACT=1` 16 开关）**：
  - `strata-env.sh` 在 `$SCHED_ENV`（含 `P13_R2_EXACT_ENV`）**之后**注入 30 项 `P17_V1_ENV` 开关，以 `STRATA_L2_PF=0` 和 `STRATA_MTP_SHARED_BRANCH=0` 显式覆盖 P13 的 `STRATA_L2_PF=1`：`STRATA_SH_STREAM=0`、`STRATA_P17_ROUTER_TOPK=3`、`STRATA_P16=1`、`STRATA_P16_EXP_GU=1`、`STRATA_P16_EXP_DOWN=1`、`STRATA_P16_MMVQ=1`、`STRATA_MMVQ_Q8_GFX906=1`、`STRATA_QSA_ROWS=1`、`STRATA_TOPK_MB_GFX906=1`、`STRATA_SELECT_LONG=1`、`STRATA_SELECT_LONG_AT=8192`、`STRATA_MULTI_BLOCK_ARGMAX=1`、`STRATA_ARGMAX_ROWS=1`、`STRATA_BF16_W64=0`、`STRATA_L2_PF=0`、`STRATA_MTP_SHARED_BRANCH=0`、`STRATA_NORM_ROPE=1`、`STRATA_VERIFY_QDEDUP=1`、`STRATA_AUX_CPUS=auto`（配 `P17PrefillAuxGuard`）、`STRATA_CPU_IQ_ALL_EXACT1=1`、`STRATA_ROW_PF=2048`、`STRATA_P17_HOST_PIPE=1`、`STRATA_P17_CPU_AVX2=1`、`STRATA_P17_SHEXP=1`、`STRATA_P17_COMBINE=1`、`STRATA_P17_HC=1`、`STRATA_P17_Q6K=1`、`STRATA_P17_GDN=1`、`STRATA_P17_QSA_ATTN=1`、`STRATA_P17_SKIP_NOPCIE=1`。
  - 档位默认 `P17_SH_STREAM=0`（全部 5 项单路负载快 `0.3–1.6 ms/w`，`ctx16k_c2` 批处理 `rows/s` 持平）；若服务以双并发短请求为主，可在 `tier-d-par2.env` 中改为 `P17_SH_STREAM=1`（`short_c2` 略快 `+1.5–2.1%`）。默认保留 `QSA_DOT2_FAST=1`，如需全 FP32 QSA 可改为 `0`。
  - `x99-p17-v1.0` 在 P14 六核零溢出基础上，全部 115 个 P16+P17 GPU 内核维持 `0 VSp / 0 SSp / 0 B Scratch`，所有跨 CU 原子核发射 `buffer_wbinvl1_vol`；路由器 `route_p17_w64` 零屏障零 `ds_bpermute`（250/250 位精确），AVX2 专家池 54/54 逐字节一致（`memcmp=0`）。
- **高频禁开雷区（完整 40 项见 `docs/02` §6）**：
  - HIP 下打开 `STRATA_L2_PF=1` / `STRATA_MTP_SHARED_BRANCH=1`：每窗口多发射 48 个空 `l2_prefetch` 核与 48 次跨流屏障，导致 40 图无 profile 长上下文倒退 `+1.2..+2.1 ms/w`、状态尾退 `+9.0 ms`。
  - 全局加 `-DSTRATA_USE_HIP=1` 编译：会触发 `device.cu:30 #error` 并关闭双卡 CPU prefill 切分；须保持逐点 `defined(STRATA_HIP_GFX906)` 守卫。
  - 无 `P17PrefillAuxGuard` 保护的 `STRATA_AUX_CPUS=auto`（或手设 `20-31`）：会把 7 个并行预填充线程压在单核 `CPU 16` 上，导致 `ctx32k/64k` 预填充跌 `-6.7%..-7.3%`。
  - `wave4`（`Q4_K`/`Q5_K`/`Q6_K`）权重加 `__builtin_nontemporal_load`：破坏 4-lane L1 块元数据复用，实测倒退 `-8%` 到 `-45%`。
  - `STRATA_IQ_MT_MIN=1`：非位级开关，虽省后段 PP 窗口约 `~0.10 ms`，但会引入 5 域 decode `KL=0.0242` 与 32k 续写 `KL_max=11.94`。
  - `STRATA_PIPED_MTP=2`、`STRATA_SLOT_READ_MAX > 96`、`--pcie-frac > 0`、`vm.nr_hugepages > 0`、`parallel >= 3`：分别触发双槽 `-8.2%`、槽内读慢至 `~22s`、DDR3 带宽拥塞 `-4.8%`、白占 4KB 锁页内存与 64GB 宿主机内存耗尽。

---

## 整机配置与成本明细（合计 ¥2,500）

| 部件 | 实测平台配置 | 实装成本 | 关键注意点 |
| --- | --- | ---: | --- |
| 双路显卡 | 2 × AMD Instinct MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，`1,700 MHz`，共 32GB） | **¥1,350** | 双槽直连 PCIe 3.0 x16；`mi50-guard.timer` 每 60 秒锁功耗墙与满速风扇 `pwm1=255`（默认 180W，可按 `unique_id` 给老卡限 170W） |
| 内存 | 64GB DDR3-1600 四通道（4 × 16GB，可用 62 GiB） | **¥400** | 双并发档位锁页约 `47.3–48.4 GiB`，`vm.swappiness=10`、`vm.nr_hugepages=0` |
| 主板 | 华南 X99-AD3 | **¥250** | BIOS 开 Above 4G / 16GB BAR0，内核参数加 `intel_iommu=off pcie_aspm=off` |
| 硬盘 | 238.5GB NVMe SSD（建议可用空间 ≥150 GiB） | **¥200** | 含 `48 GiB` `O_DIRECT` 会话溢写层，`>=48K` 自动落盘、`fincore` 页缓存 `0 B`、默认 48h 清理 |
| 电源 | 二手电源（适配双卡 350W 硬墙 / 整机 548W 瞬峰） | **¥150** | 预留 12V 供电余量，防止双卡满载预填充掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，全核 3.4 GHz + `0x49` 微码，PL1 135W） | **¥80** | 仅支持 AVX2（无 AVX-512），保留微码安全补丁 |
| 散热 | CPU 散热器等散热件 | **¥70** | 显卡涡轮锁满速，外部进出风道需畅通 |
| **合计** | **二手/捡漏 7 项核心硬件实装总价** | **¥2,500** | 不含约 `81 GiB` 模型权重，也不含任何 API Key、密码或个人数据库 |
| 运行模型 | `Qwen3.8-Flash-Next`（ISTA-DASLab `IQ3_S` 双分片 + HIP 视觉塔 + MTP 多词投机头，原生 256K） | 开源免费 | 采用 E1 单副本直读 GGUF（`--mmap-experts`），省去 `47 GB` 冗余 `experts.bin` |

> 说明：以上 **¥2,500**（`1350 + 400 + 250 + 200 + 150 + 80 + 70`）为参考机二手/捡漏实际花费，成交价随成色与市场波动。本仓库与 Release 压缩包不含模型权重、密钥或数据库。

---

## 性能实测与口径边界

全部数据均在参考机实测（`Qwen3.8-Flash-Next IQ3_S`、`--kv int8`、`--kv-resident 32768`、170W/180W 功耗墙、`pwm1=255`、日志 `below 512 = 0`）。下表区分 **`x99-p17-v1.0` 无 profile 对称 `A/B/A` 复测项** 与 **沿用同调度器/同存储层/同视觉塔的既有阶段实测项**：

### 1. `x99-p17-v1.0` 受控无 profile 对称 `A1 → B_sh0 → B_sh1 → A2` 实测（`tier-d-par2`，`gpu_stage=0`）

| 场景 / 指标 | `A1/A2` 基线（`x99-p14-v1.0`） | `B_p17_v1_sh0`（默认 `SH=0`） | `B_p17_v1_sh1`（`SH=1`） | 归一化 `ms/w` 与口径说明 |
| --- | ---: | ---: | ---: | --- |
| 32K / 64K 冷预填充（`c=1`） | `1,219.0` / `1,331.2 tok/s` | **`1,220.9` / `1,332.3 tok/s`** | `1,219.3` / `1,331.8` | `+0.2%` / `+0.1%`，无回退 |
| 16K×2 并发冷预填充（`ctx16k_c2`） | `44.16 s`（`999.5/900.0`） | **`43.68 s`**（`997.0/911.2`） | `43.59 s`（`997.6/911.4`） | 总耗时快于 P14 |
| 单路短上下文解码 `code` | `71.8 tok/s`（`32.03 ms/w`） | **`84.1 tok/s`（`+17.1%`）** | `80.1`（`+11.6%`） | `ms/w 27.83`（`-13.1%`），`CPU 12.3 vs 13.8 ms` |
| 单路短上下文解码 `sys` | `74.8 tok/s`（`22.36 ms/w`） | **`95.4 tok/s`（`+27.5%`）** | `84.3`（`+12.6%`） | `ms/w 18.29`（`-18.2%`，固定 `tok/w` 等效 `+22.2%`） |
| 单路短上下文解码 `algo` | `95.5 tok/s`（`23.52 ms/w`） | **`124.5 tok/s`（`+30.4%`）** | `112.0`（`+17.3%`） | `ms/w 18.58`（`-21.0%`，固定 `tok/w` 等效 `+26.6%`） |
| 单路 32K / 64K 解码 | `61.6` / `72.7 tok/s` | **`75.8`（`+23.1%`） / `87.3`（`+20.1%`）** | `73.8` / `85.8` | `ms/w -20.4%` / `-18.3%`（64K 在更低 `tok/w` 与命中率下测得） |
| 双并发短文 `short_c2/p1` & `p2` | `105.9` / `105.9 r/s` | `116.1`（`+9.6%`） / `114.1`（`+7.7%`） | **`118.5`（`+11.8%`） / `115.8`（`+9.3%`）** | 1-tok 尾 `17.4–17.9` vs `19.4–19.7 ms` |
| 双并发 16K 解码（`ctx16k_c2`） | `183.7 tok/s`（`b 49.2/65.2`） | `210.3 tok/s`（`+14.5%`，`b 55.8/75.3`） | **`219.6 tok/s`（`+19.5%`，`b 55.3/75.4`）** | 双并发 `rows/s` 两者持平，`SH=1` 第 4 尾受命中率波动拉高 |
| 数值门禁与二进制审计 | 冻结缓存 5 域 448 tok | **`448 / 448` 全 top-5 `0.000000`** | `KL = 0.00000000` | 同槽位全 top-5 误差 `0`；直比 `p14_shb0` 差 1 槽仍 `448/448` 逐字全等；`115/115` 核 `0 B` 溢出；路由 `250/250` 位精确 |

### 2. 同调度器 / 同存储层 / 视觉塔既有实测项（P17 完整保留且未改语义）

| 场景 / 指标 | 实测值 | 测量版本与说明 |
| --- | ---: | --- |
| 零气泡自适应预填充（单客 / 双人重叠） | 单客 64K `1,208.9` / 114K `1,262.8`；双人重叠 `994.3–1,031.2 tok/s` | Stage 9 实测，`YIELD_ON_DEMAND=1` 消除 16K 跨片气泡 |
| 长文中短请求插队（`BYIELD`） | `7.22s` 完成返回（长请求 `60.21s`） | Stage 12（`2026-12-03`）实测，8K 块边界按需让路（无抢占前需 `126–146s`） |
| 同槽短续写（`SLOT_READ=1, MAX=96`） | `<=96 tok` 首字 `0.71s`；`+329 tok` `2.75s` | Stage 9 实测，零 KV 拷贝且另一槽耗时降 `27%` |
| 243K 超预算冷盘回载（`#6936`） | `2.65s` 续聊召回暗语（`fincore = 0 B`） | Stage 8 实测，4,422 MiB 直通 NVMe，较 `312.6s` 冷算快 `118×` |
| HIP 视觉塔编码 | 单图 `0.25s`（800×480） / 64×64 `1.23s` | Stage 2 / Stage 12（`2026-12-03`）实测，较 CPU 版 `78.7s` 提速 `315×` |

---

## 功耗与用电表现（576–1,478 分钟实机分桶统计）

| 统计维度 | 待机均值 | 活跃推理均值 | P95 / 短时峰值 | 日耗电参考 |
| --- | ---: | ---: | ---: | --- |
| 双 MI50 显卡板载（`hwmon` 1,478 分钟窗） | `40.3 W` | `206.0 W` | `290.2 W` / `353.6 W` | 重度使用单日 `1.47 kWh` |
| 整机墙上估算（576 分钟窗） | `128.6 W` | `306.6 W` | `495.5 W` / `548.3 W` | 9.5h 重度实测 `1.52 kWh`；24h 纯待机 `3.09 kWh`；日常连轴参考 `3.5–4.5 kWh / 天` |

> 计量口径：显卡功耗直接读取 Linux `hwmon power1_input`；整机墙上功耗由 `x99-monitor` 综合双卡 `hwmon`、CPU/DRAM Intel RAPL（待机约 `24.6 W + 9.4 W`）及 `30 W` 主板风扇杂项，按 `(GPU + CPU + DRAM + 30 W) ÷ 0.85` 折算，并非物理插排功率计读数。整机 576 分钟采样窗内双卡待机均值为 `~45 W`（略高于 1,478 分钟长窗的 `40.3 W`），因此整机待机估算为 `128.6 W`。

---

## 并发路线分流：Route C vs Route D

同一套二进制与模型权重支持两条随时无损互切的路线，均默认启用 `P13_R2_EXACT=1` + P14 六核 + `P17_V1_EXACT=1`（30 开关，`P17_SH_STREAM=0`，详见 `docs/01` §7）：

| 路线 | 对应档位 | 适用场景 | 核心配置与实测口径 | 需要安装的组件 |
| --- | --- | --- | --- | --- |
| **Route C（单人极速）** | `tier-c-solo` | 仅本人独享（本机调用或 SSH 端口转发），想要 `10 GiB` RAM 热缓存与最大空闲内存 | `parallel=1`、`10 GiB` RAM + `48 GiB` SSD 溢写、`MemAvail ~15–16 GiB`；完整套用 P17 30 开关 | `--host`、`--container`、`--build`，可跳过 `--services`；验收用 `:8080` `curl` 冒烟 |
| **Route D（双人共享，推荐）** | `tier-d-par2` | 2 人同时写代码、团队共享或单人多 Agent 并发，需要令牌分发与远程监控 | `parallel=2` + 零气泡自适应预填充 + `SLOT_READ (MAX=96)` + `4 GiB` RAM + `48 GiB` SSD 溢写；32K/64K 预填充 `1,220.9 / 1,332.3`，单路解码 `code 84.1` / `32K 75.8` / `64K 87.3`，双并发 `16K×2 210.3 tok/s` | 在 Route C 基础上安装 Tailscale、`new-api` 二进制与 `--services`（网关 + 代理 + 监控面板） |

---

## 新机 6 步复现（与上方对照图步骤 0–5 一一对应）

> 关键注意点：`--container` 与 `--build` 必须用普通用户执行（不要加 `sudo`），否则 `$HOME/strata-data` 和 `$HOME/strata-0218` 会归 `root` 所有；每次宿主机重启后，Strata 引擎不会随系统自启，需手动执行一次 `strata-env.sh start`。

```bash
# 步骤 0：在全新 Ubuntu 24.04 安装基础工具、Docker 与 Node.js 22 LTS
# 注意：Ubuntu 24.04 默认 apt 装的是 Node v18.19，且 systemd 写死 /usr/bin/node，请走 NodeSource 勿用 nvm
sudo apt-get update && sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 pciutils \
  python3 python3-venv python3-pip python3-numpy docker.io
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
sudo usermod -aG docker,video,render "$USER"   # 完成后重新登录一次终端使组权限生效

# 步骤 1：获取仓库（或从 Releases 下载 dual-mi50-strata-repro-v1.4.0.tar.zst 解压）、校验并预检
git clone https://github.com/LianHe-BI/dual-mi50-strata-x99.git ~/dual-mi50-strata-x99
cd ~/dual-mi50-strata-x99
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight    # 硬件项仅打印不中断，需人工确认双卡 16G 与 >=150 GiB 磁盘

# 步骤 2：配置 GRUB（加 intel_iommu=off pcie_aspm=off）、宿主机护栏、重启，再建 ROCm 7.14 容器
# 先按 docs/01 §3.1 编辑 /etc/default/grub 并执行 sudo update-grub
sudo bash ./install-fresh-ubuntu.sh --host    # 默认双卡 180W + pwm=255，老卡如需 170W 改 /etc/mi50-guard.conf
sudo reboot                                   # 重启使 GRUB 生效；重新登录后切回仓库目录
cd ~/dual-mi50-strata-x99
bash ./install-fresh-ubuntu.sh --container    # 普通用户执行，勿加 sudo

# 步骤 3：源码拉取 $HOME/strata-0218、打 35 笔补丁、跑 5 套 ASan 测试、编译并打包到 $HOME/strata-data/current
# MI50 / Radeon Pro VII 默认 gfx906:sramecc+:xnack-；无 ECC 的消费级 Radeon VII 可加 HIP_ARCH=gfx906:sramecc-:xnack-
bash ./install-fresh-ubuntu.sh --build        # 普通用户执行，勿加 sudo

# 步骤 4：下载约 81 GiB GGUF 模型权重，并用 $HOME/strata-0218/terminal/tools/* 导出 pack-coder/ 与 mtp/rt/
# 完整下载链接、国内镜像、SHA-256 校验与 4 条导出命令见 docs/01 §6

# 步骤 5A（仅走 Route C 单人极速）：启动 tier-c-solo 并用 curl 冒烟（勿直接跑依赖 :3000 的 verify 脚本）
"$HOME/strata-data/current/scripts/strata-env.sh" switch tier-c-solo
curl -sS http://127.0.0.1:8080/health

# 步骤 5B（走 Route D 双人共享）：先装 Tailscale 并放入 new-api v1.0.0-rc.51 二进制（见 docs/01 §8.1），再启引擎与常驻服务
"$HOME/strata-data/current/scripts/strata-env.sh" switch tier-d-par2
cd ~/dual-mi50-strata-x99
sudo MONITOR_BIND="$(tailscale ip -4)" bash ./install-fresh-ubuntu.sh --services
# 安装完后务必按 docs/01 §8.1 配好 ufw 防火墙，禁止公网直连 :3000 / :3001 / :8090
```

完整操作步骤、双卡槽位映射（`GPU_A`/`GPU_B`）、模型导出、防火墙规则、私有 DERP 中继与排障速查，见两份正文文档：

1. **[全新 Ubuntu 24.04 双路 MI50 手把手部署手册](docs/01-全新Ubuntu双路MI50手把手部署手册.md)**（按物理执行顺序编排，涵盖硬件核查、Route C/D 分流、网关与防火墙、远程组网、监控面板与排障）
2. **[双路 MI50（gfx906）全阶段优化与实测基准线](docs/02-双路MI50全阶段优化与实测基准线.md)**（先列 `x99-p17-v1.0` 现役配置，再详述 Stage 0→12 演进、算子拆解、质量门禁与 5 类 40 项实测否决表）

---

## Route D 补充：远程安全接入与只读监控面板（`x99-monitor`）

- **远程组网（`docs/01` §9.1）**：引擎仅监听 `127.0.0.1:8080`，外部成员通过 Tailscale 虚拟内网访问 `:3000`（API）与 `:8090`（监控），宿主机通过 `ufw` 屏蔽公网访问 `:3000`/`:3001`/`:8090`。跨校园网或对称 NAT 退回海外官方 DERP 导致丢包时，可按 §9.1 在国内云主机自建带 `-verify-clients` 校验的私有 `derper` 中继。
- **只读监控面板 `x99-monitor`（`docs/01` §9.2）**：单文件 Liquid Glass v2.0 前端（110 KB）+ 纯 Python 标准库后端（85 KB），零前端构建依赖、零写接口（无 `POST` 路由，以只读模式打开 New API SQLite 且不读 API Key 原文）。实时展示吞吐、MTP/Expert 命中、双卡显存/结温/功耗墙、并发槽位与 `x99-api-tap` 设备归属、`24h/6m` Token 流量趋势、整机墙上估算功耗与可选电费、New API ↔ Strata 融合流水和 Tailscale 延迟；无 Intel RAPL 的主机自动隐藏整机估算功耗，其余模块正常运行。

<details>
<summary>点击展开：x99-monitor 只读监控面板预览（敏感信息已脱敏）</summary>

![x99-monitor 只读监控面板预览](assets/monitor-dashboard.png)

</details>

---

## 目录结构与上游致谢

| 路径 | 用途 |
| --- | --- |
| `install-fresh-ubuntu.sh` | 分阶段安装器（`--preflight` / `--host` / `--container` / `--build` / `--services` / `--dry-run`） |
| `host/` | 按 `unique_id` 限功的 `mi50-thermal-guard.sh`、`mi50-guard.timer`、sysctl、journald、GRUB 样例及 `strata-run` 容器初始化脚本 |
| `strata/` | 35 笔线性化补丁 `x99-p17-full-v1.0.patch`、196 行 rocBLAS 5.5.0 调优表、`expert-profile.bin`、Python 依赖清单，以及补丁内 `x99-pack/{profiles,scripts}` 的同步镜像 |
| `services/` | `new-api`（`v1.0.0-rc.51`）模板、加固版 `x99-api-tap`（15s 保活 / 90s 上传空闲 / 900s 上游头 / 600s SSE 空闲 / `:3009` 中止接口）、只读监控 `x99-monitor` 与 `rapl.py` |
| `docs/` | 手把手部署手册与全阶段实测基准线 |
| `assets/` | 整机配置基准图、硬约束与部署顺序对照图、脱敏监控面板截图 |
| `manifest.json` / `SHA256SUMS` | 固定组件 digest 与全量校验和 |

- 推理引擎核心基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（MIT License，`v0.2.18` / `6e38f588a`），本仓库的 35 笔增量补丁均以标准 `git format-patch` 提供，遵循上游 MIT 协议。
- ROCm gfx906 容器采用 `mixa3607/rocm-gfx906:7.14-complete`；网关采用 [QuantumNous/new-api](https://github.com/QuantumNous/new-api)；量化模型采用 `ISTA-DASLab` 发布的 `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S`。
