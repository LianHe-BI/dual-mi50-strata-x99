# 双路 MI50（gfx906）+ X99 推理服务完整复现包

<p>
  <a href="https://github.com/Niko1221/Strata"><img src="https://img.shields.io/badge/Built_on-Niko1221%2FStrata_v0.2.18-0ab887?logo=github" alt="Built on Niko1221/Strata v0.2.18"></a>
  <img src="https://img.shields.io/badge/Release-x99--p18--v1.0_(v1.5.0)-2563eb" alt="Release x99-p18-v1.0 v1.5.0">
  <img src="https://img.shields.io/badge/GPU-2%C3%97_AMD_MI50_16GB_(gfx906)-ED1C24?logo=amd&logoColor=white" alt="2x AMD MI50 16GB gfx906">
  <img src="https://img.shields.io/badge/ROCm-7.14_Container-4b5563" alt="ROCm 7.14">
  <img src="https://img.shields.io/badge/OS-Ubuntu_24.04_LTS-E95420?logo=ubuntu&logoColor=white" alt="Ubuntu 24.04 LTS">
  <img src="https://img.shields.io/badge/整机实装成本-¥2,500-d97706" alt="整机 2500 元">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-3b82f6" alt="MIT License"></a>
</p>

本仓库面向全新安装的 Ubuntu 24.04 LTS 双路 AMD Instinct MI50 16GB（`gfx906`）服务器。推理引擎基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（锁定 `v0.2.18` / commit `6e38f588a`）叠加 37 笔线性化补丁，发布版本为 `x99-p18-v1.0`（Release `v1.5.0`）。

相比上一版 `x99-p17-v1.0`，`x99-p18-v1.0` 新增 4 项经受控验证的改动：
1. 参考机老卡换 PTM7950 并调换双卡插槽，双卡恢复 `180W / 180W + pwm1=255`，同时彻底停用 `sddm.service`（冷启空载显存 `10 / 16368 MiB`）；背靠背 `48K + 98K` 满载峰值结温由 `97°C` 降至 `88°C / 91°C`（温差由 `11°C` 缩至 `3°C`）；
2. 将流水线层切分由 `--layer-split 23` 调至 `24`（双卡 6 QSA vs 6 QSA），消除 82K 预填充中 Stage 0 约 `4,854 ms`（`8.6%`）饥饿等待；
3. 将投机采样门槛由 `--spec-min-p 0.90` 调至 `0.75`，经拉丁方复验在 `temp=0.0`（`+3.79%`）、`temp=0.7`（`+4.39%`）与 `46K` 长文（`+12.8%`）均正收益；
4. 在 `Gemm::f16_io_` 单 slice 路径新增 6 路 0-ULP FP16 输出直连内核（跳过 `widen_rows_f16`），80K 预填充省去约 `1.28 TB` 冗余 HBM2 读写与每 chunk `456` 次核发射，`20/20` 个 P18 核 `0 B` Scratch（连同 P17 `115` 核共 `135` 核零溢出）。

在 `tier-d-par2` 无 profile 对称 `A1(P17) → B(P18) → A2(P17)` 实测中，`ctx32k` 预填充由 `1,223.6` 升至 `1,278.5 tok/s`（`+4.49%`，`-1.38 s`），`ctx64k` 预填充由 `1,327.2` 升至 `1,392.2 tok/s`（`+4.89%`，`-2.83 s`），`ctx64k` 解码升至 `98.0 tok/s`（`+6.18%`），`short_c2` 双并发聚合升至 `117.8 tok/s`（`+2.52%`），7 项单路解码几何均值由 `92.75` 升至 `93.86 tok/s`（`+1.2%`）；5 域 448 token 冻结缓存对拍 `448 / 448` 全等（`max|d_lp| = 0.000000`、`KL = 0.00000000`）；线上 `verify-x99-p12.sh --byield` 6/6 全过（66.8K 途中 `BYIELD` 短请求 `6.85s` 返回、长请求 `55.62s` 完成）。包内提供宿主机温控护栏、ROCm 7.14 容器脚本、源码构建与打包脚本、单人/双并发档位、New API 网关模板、防僵尸透明代理 `x99-api-tap` 及只读监控面板 `x99-monitor`。

![双路 AMD MI50 16GB + X99 2500 元整机配置与实测基准](assets/dual-mi50-config-2500rmb.png)

---

## 硬约束、命名对照与防踩坑速查（新用户与 AI 移植必读）

![双路 MI50 推理栈硬约束、部署顺序与防踩坑对照图](assets/x99-stack-invariants.png)

### 1. 四重版本锁死链（不要单独升级或替换任意一环）

| 锁定环节 | 唯一验证值 | 擅自替换的实际后果 |
| --- | --- | --- |
| 上游引擎基座 | `Niko1221/Strata` `v0.2.18`（`6e38f588a`） | 换到 `v0.2.20`–`v0.2.22` 会命中上游 gfx906 回归 `#6838`，且 37 笔补丁无法直接应用 |
| ROCm 容器与 Target ID | `mixa3607/rocm-gfx906:7.14-complete`（引擎 `gfx906:sramecc+:xnack-`；视觉塔保持裸 `gfx906`） | 改用散装 ROCm 或 ROCm 10.x 会破坏 `rocBLAS 5.5.0` 匹配；主引擎用裸 `gfx906` 会因 `xnack=any` 拉高 VGPR；视觉塔若传 `:sramecc+:xnack-` 会被 `gpu_arch.h` 拒用并静默退回 CPU（无 ECC 的消费级 Radeon VII 可用 `HIP_ARCH=gfx906:sramecc-:xnack-` 编引擎） |
| rocBLAS 调优表 | `gfx906-rocblas-5.5.0.cd957402309.txt`（196 行 / 170 条定制解） | 换到 `rocBLAS 5.7.0` 等版本后，日志报 `cannot open ...5.7.0...txt` 并静默回退默认核，预填充损失约 `~8%` |
| FP16 预填充开关 | `STRATA_HIP_PROMPT_F16=1`（保持开启） | `engine/src/prefill/gemm.cu:475` 仅在 `f16_inplace` 路径读取上述 170 条调优解，且 P18 的 6 路 FP16 输出直连依赖 `f16_io_`；关 F16 会同时失去 FP16 核、调优表与 P18 直连，40K 预填充跌回 `~760–820 tok/s` |

### 2. 历史命名沿用对照（`x99-p18-v1.0` 中保留 `p12` 内部文件名）

为兼容打包脚本、`verify-x99-p12.sh` 日志门禁与既有运维习惯，主引擎二进制、配置、日志和辅助脚本沿用 `p12` 命名，实际编译和运行的是完整 `x99-p18-v1.0`（37 提交）。宿主机默认数据目录为 `$HOME/strata-data`，容器内挂载为 `/data`：

| 逻辑角色 | 实际路径 / 名称 | 说明 |
| --- | --- | --- |
| 发布目录与原子软链 | `$HOME/strata-data/current -> releases/x99-p18-v1.0` | 目录名与 Git 标签已升级为 `x99-p18-v1.0` |
| 全量补丁与源码分支 | `strata/patches/x99-p18-full-v1.0.patch`（分支 `x99-p18-v1.0`） | 基于 `6e38f588a` 的 37 笔线性化提交 |
| 主引擎与视觉二进制 | `$HOME/strata-data/current/bin/strata-x99-p12-full`、`strata-vision-x99-hip` | 名称沿用 `p12`，不要自行改成 `p18` |
| 运行配置与日志 | 宿主机 `$HOME/strata-data/config/strata-coder-x99-p12-{c-solo,d-par2}.json`、`$HOME/strata-data/strata-coder-x99-p12-*.log`（容器内位于 `/data/`） | 由 `strata-env.sh` 生成，供 `verify-x99-p12.sh` 与排障读取（`x99-monitor` 走 `:8080` HTTP 接口，不读日志文件） |
| 构建 / 打包 / 验收脚本 | `build-x99-p12.sh`、`package-x99-p12.sh`、`verify-x99-p12.sh` | 默认打包版本已切为 `VERSION=x99-p18-v1.0`；包内 `strata/{scripts,profiles}/` 是补丁产物的只读镜像，`--build` 实际执行 `$HOME/strata-0218/x99-pack/` |
| 新机通用版本回滚 | `ln -sfn releases/<旧版本> "$HOME/strata-data/.current.new" && mv -Tf "$HOME/strata-data/.current.new" "$HOME/strata-data/current"` 后再执行 `"$HOME/strata-data/current/scripts/strata-env.sh" restart` | `strata-env.sh rollback` 仅用于参考机早期脚本回退，新机用软链回滚 |

### 3. 当前生效优化包与高频禁开项

- **默认生效（`P18_V1_EXACT=1` 6 开关 + `P17_V1_EXACT=1` 30 开关 + P14 六核零溢出 + `P13_R2_EXACT=1` 16 开关）**：
  - 档位默认开启 `--layer-split 24`、`--spec 3`、`--spec-min-p 0.75` 与 `P18_V1_EXACT=1` 6 项预填充 FP16 直连开关：`STRATA_HC_MIX_H16=1`、`STRATA_GDN_Z_H16=1`、`STRATA_PF_QKV_H16=1`、`STRATA_PF_BO_H16=1`、`STRATA_PF_SHEXP_H16=1`、`STRATA_PF_LO_H16=1`。
  - `strata-env.sh` 在 `$SCHED_ENV`（含 `P13_R2_EXACT_ENV`）**之后**注入 30 项 `P17_V1_ENV` 开关（以 `STRATA_L2_PF=0` 与 `STRATA_MTP_SHARED_BRANCH=0` 显式覆盖 P13 的 `STRATA_L2_PF=1`）及 6 项 `P18_V1_ENV` 开关：`STRATA_SH_STREAM=0`、`STRATA_P17_ROUTER_TOPK=3`、`STRATA_P16=1`、`STRATA_P16_EXP_GU=1`、`STRATA_P16_EXP_DOWN=1`、`STRATA_P16_MMVQ=1`、`STRATA_MMVQ_Q8_GFX906=1`、`STRATA_QSA_ROWS=1`、`STRATA_TOPK_MB_GFX906=1`、`STRATA_SELECT_LONG=1`、`STRATA_SELECT_LONG_AT=8192`、`STRATA_MULTI_BLOCK_ARGMAX=1`、`STRATA_ARGMAX_ROWS=1`、`STRATA_BF16_W64=0`、`STRATA_L2_PF=0`、`STRATA_MTP_SHARED_BRANCH=0`、`STRATA_NORM_ROPE=1`、`STRATA_VERIFY_QDEDUP=1`、`STRATA_AUX_CPUS=auto`（配 `P17PrefillAuxGuard`）、`STRATA_CPU_IQ_ALL_EXACT1=1`、`STRATA_ROW_PF=2048`、`STRATA_P17_HOST_PIPE=1`、`STRATA_P17_CPU_AVX2=1`、`STRATA_P17_SHEXP=1`、`STRATA_P17_COMBINE=1`、`STRATA_P17_HC=1`、`STRATA_P17_Q6K=1`、`STRATA_P17_GDN=1`、`STRATA_P17_QSA_ATTN=1`、`STRATA_P17_SKIP_NOPCIE=1`。
  - 档位默认 `P17_SH_STREAM=0`（单路全面更快，`ctx16k_c2` 持平）；若服务以双并发短请求为主，可在 `tier-d-par2.env` 中改为 `P17_SH_STREAM=1`。默认保留 `QSA_DOT2_FAST=1`，如需全 FP32 QSA 可改为 `0`。
  - 全量 `.hip_fatbin` 审计确认 P16+P17 `115` 核与 P18 `20` 核（共 `135` 核）全部 `0 B` Scratch；路由器 `route_p17_w64` 零屏障零 `ds_bpermute`（250/250 位精确），AVX2 专家池 54/54 逐字节一致（`memcmp=0`）。
- **高频禁开雷区（完整 47 项见 `docs/02` §6）**：
  - `--spec 4` 或 `--spec-min-p <= 0.65`：`--spec 4` 把单窗耗时推高到 `19.5–22.2 ms/w` 多数倒退；`min-p 0.60/0.65` 在 `temp=0.7` 下拒绝率上升导致净掉速 `-2.4% / -1.4%`。
  - 未经验证的 decode 同步微调（`STRATA_VERIFY_COHERENT=1`、方向性 fence + `REL_EVENT` + doorbell、`c3_combine` 40-block 自旋）：在双 MI50 PCIe 3.0 + CPU 专家架构下收益被掩盖，甚至因多 block 轮询 PCIe 拖慢 decode `0.5%–1.7%`，已全部回退不入库。
  - HIP 下打开 `STRATA_L2_PF=1` / `STRATA_MTP_SHARED_BRANCH=1`：每窗口多发 48 个空 `l2_prefetch` 核与 48 次跨流屏障，导致长文解码倒退 `+1.2..+2.1 ms/w`。
  - 全局加 `-DSTRATA_USE_HIP=1` 编译：会触发 `device.cu:30 #error` 并关闭双卡 CPU prefill 切分；须保持逐点 `defined(STRATA_HIP_GFX906)` 守卫。
  - 无 `P17PrefillAuxGuard` 保护的 `STRATA_AUX_CPUS=auto`（或手设 `20-31`）：会把 7 个并行预填充线程压在单核 `CPU 16` 上，导致 32K/64K 预填充跌 `-6.7%..-7.3%`。
  - `wave4`（`Q4_K`/`Q5_K`/`Q6_K`）权重加 `__builtin_nontemporal_load`：破坏 4-lane L1 块元数据复用，实测倒退 `-8%` 到 `-45%`。
  - `STRATA_IQ_MT_MIN=1`：非位级开关，会引入 5 域 decode `KL=0.0242` 与 32k 续写 `KL_max=11.94`。
  - `STRATA_PIPED_MTP=2`、`STRATA_SLOT_READ_MAX > 96`、`--pcie-frac > 0`、`vm.nr_hugepages > 0`、`parallel >= 3`：分别触发双槽 `-8.2%`、槽内读慢至 `~22s`、DDR3 带宽拥塞 `-4.8%`、白占 4KB 锁页内存与 64GB 宿主机内存耗尽。

---

## 整机配置与成本明细（合计 ¥2,500）

| 部件 | 实测平台配置 | 实装成本 | 关键注意点 |
| --- | --- | ---: | --- |
| 双路显卡 | 2 × AMD Instinct MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，`1,700 MHz`，共 32GB） | **¥1,350** | 双槽直连 PCIe 3.0 x16；老卡换 PTM7950 并调换插槽后双卡均跑 `180W / 180W` + `pwm1=255`（如老卡硅脂老化可按 `unique_id` 单独限 `170W`）；建议 `systemctl mask sddm` 释放桌面显存 |
| 内存 | 64GB DDR3-1600 四通道（4 × 16GB，可用 62 GiB） | **¥400** | 双并发档位锁页约 `48.4 GiB`，`vm.swappiness=10`、`vm.nr_hugepages=0` |
| 主板 | 华南 X99-AD3 | **¥250** | BIOS 开 Above 4G / 16GB BAR0，内核参数加 `intel_iommu=off pcie_aspm=off` |
| 硬盘 | 238.5GB NVMe SSD（建议可用空间 ≥150 GiB） | **¥200** | 含 `48 GiB` `O_DIRECT` 会话溢写层，`>=48K` 自动落盘、`fincore` 页缓存 `0 B`、默认 48h 清理 |
| 电源 | 二手电源（适配双卡 360W 硬墙 / 整机 548W 瞬峰） | **¥150** | 预留 12V 供电余量，防止双卡满载预填充掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，全核 3.4 GHz + `0x49` 微码，PL1 135W） | **¥80** | 仅支持 AVX2（无 AVX-512），保留微码安全补丁 |
| 散热 | CPU 散热器等散热件 | **¥70** | 显卡涡轮锁满速，外部进出风道需畅通 |
| **合计** | **二手/捡漏 7 项核心硬件实装总价** | **¥2,500** | 不含约 `81 GiB` 模型权重，也不含任何 API Key、密码或个人数据库 |
| 运行模型 | `Qwen3.8-Flash-Next`（ISTA-DASLab `IQ3_S` 双分片 + HIP 视觉塔 + MTP 多词投机头，原生 256K） | 开源免费 | 采用 E1 单副本直读 GGUF（`--mmap-experts`），省去 `47 GB` 冗余 `experts.bin` |

> 说明：以上 **¥2,500**（`1350 + 400 + 250 + 200 + 150 + 80 + 70`）为参考机二手/捡漏实际花费，成交价随成色与市场波动。本仓库与 Release 压缩包不含模型权重、密钥或数据库。

---

## 性能实测与口径边界

全部数据均在参考机实测（`Qwen3.8-Flash-Next IQ3_S`、`--kv int8`、`--kv-resident 32768`、`180W/180W`、`pwm1=255`、日志 `below 512 = 0`）。下表区分 **`x99-p18-v1.0` 无 profile 对称 `A/B/A` 复测项** 与 **沿用同调度器/同存储层/同视觉塔的既有阶段实测项**：

### 1. `x99-p18-v1.0` 受控无 profile 对称 `A1(P17) → B(P18) → A2(P17)` 实测（`tier-d-par2`）

| 场景 / 指标 | `A1/A2` 基线均值（`x99-p17-v1.0`） | `B` 实测（`x99-p18-v1.0`） | 相对变化与口径说明 |
| --- | ---: | ---: | --- |
| `ctx32k` 冷预填充（`c=1`） | `1,223.6 tok/s`（`A1 1224.8 / A2 1222.4`） | **`1,278.5 tok/s`** | **`+4.49%`**（`-1.38 s`） |
| `ctx64k` 冷预填充（`c=1`） | `1,327.2 tok/s`（`A1 1327.2 / A2 1327.3`） | **`1,392.2 tok/s`** | **`+4.89%`**（`-2.83 s`） |
| `ctx64k` 单路解码 | `92.3 tok/s`（`A1 95.9 / A2 88.7`） | **`98.0 tok/s`** | **`+6.18%`** |
| 单路解码 `code`（`t=0.0`） | `113.2 tok/s`（`A1 109.0 / A2 117.3`） | **`115.3 tok/s`** | **`+1.90%`** |
| 单路解码 `sys`（`t=0.0`） | `85.2 tok/s`（`A1 83.2 / A2 87.2`） | **`88.4 tok/s`** | **`+3.76%`** |
| 单路解码 `code_t07`（`t=0.7`） | `94.2 tok/s`（`A1 98.0 / A2 90.4`） | **`97.3 tok/s`** | **`+3.29%`** |
| 双并发短文 `short_c2` 聚合 | `114.9 tok/s`（`A1 114.7 / A2 115.1`） | **`117.8 tok/s`** | **`+2.52%`** |
| 双并发 `16K×2` 解码（现役专项复测） | P17 batch `75.3 r/s` | **`70.6–76.1 r/s`**（重合窗 `70.4–74.5 tok/s`） | 引擎 `strata batch` + 客户端严格双槽重合窗（冷启 `37.64s`，`below_512=0`） |
| 7 项单路解码几何均值（含 `ctx32k`/`zh`/`zh_t07`） | `92.75 tok/s` | **`93.86 tok/s`** | **`+1.2%`**；单次 `ctx32k`/`zh`/`zh_t07` 的 `-1.1%..-3.0%` 落在动态缓存 `6%–9%` 轮次波动内 |
| 数值门禁与二进制审计 | 冻结缓存 5 域 448 tok | **`448 / 448` 全等、`5/5` SHA 一致** | `max|d_lp| = 0.000000`、`KL = 0.00000000`；`135` 核（P17 `115` + P18 `20`）`0 B` 溢出；`below_512 = 0` |

### 2. 同调度器 / 同存储层 / 视觉塔既有实测项（P18 完整保留且未改语义）

| 场景 / 指标 | 实测值 | 测量版本与说明 |
| --- | ---: | --- |
| 零气泡自适应预填充（单客 / 双人重叠） | 单客 64K `1,208.9` / 114K `1,262.8`；双人重叠 `994.3–1,031.2 tok/s` | Stage 9 实测，`YIELD_ON_DEMAND=1` 消除 16K 跨片气泡 |
| 长文中短请求插队（`BYIELD`） | `6.85s` 完成返回（长请求 `55.62s`） | Stage 13（`2026-12-04`）实测，8K 块边界让路（`112.4 ms`；无抢占前需 `126–146s`） |
| 同槽短续写（`SLOT_READ=1, MAX=96`） | `<=96 tok` 首字 `0.71s`；`+329 tok` `2.75s` | Stage 9 实测，零 KV 拷贝且另一槽耗时降 `27%` |
| 243K 超预算冷盘回载（`#6936`） | `2.65s` 续聊召回暗语（`fincore = 0 B`） | Stage 8 实测，4,422 MiB 直通 NVMe，较 `312.6s` 冷算快 `118×` |
| HIP 视觉塔编码 | 单图 `0.25s`（800×480） / 64×64 `1.33s` | Stage 2 / Stage 13（`2026-12-04`）实测，较 CPU 版 `78.7s` 提速 `315×` |

---

## 功耗与用电表现（576–1,478 分钟实机分桶统计）

| 统计维度 | 待机均值 | 活跃推理均值 | P95 / 短时峰值 | 日耗电参考 |
| --- | ---: | ---: | ---: | --- |
| 双 MI50 显卡板载（`hwmon` 1,478 分钟窗） | `40.3 W` | `206.0 W` | `290.2 W` / `353.6 W` | 重度使用单日 `1.47 kWh` |
| 整机墙上估算（576 分钟窗） | `128.6 W` | `306.6 W` | `495.5 W` / `548.3 W` | 9.5h 重度实测 `1.52 kWh`；24h 纯待机 `3.09 kWh`；日常连轴参考 `3.5–4.5 kWh / 天` |

> 计量口径：显卡功耗直接读取 Linux `hwmon power1_input`；整机墙上功耗由 `x99-monitor` 综合双卡 `hwmon`、CPU/DRAM Intel RAPL（待机约 `24.6 W + 9.4 W`）及 `30 W` 主板风扇杂项，按 `(GPU + CPU + DRAM + 30 W) ÷ 0.85` 折算，并非物理插排功率计读数。上述历史采样窗基于早期 `170W/180W` 配置；Stage 13 恢复双卡 `180W/180W` 后满载瞬峰上限抬高 `~10 W`，待机功耗因停用 `sddm` 持平或略降。

---

## 并发路线分流：Route C vs Route D

同一套二进制与模型权重支持两条随时无损互切的路线，均默认启用 `P13_R2_EXACT=1` + P14 六核 + `P17_V1_EXACT=1`（30 开关）+ `P18_V1_EXACT=1`（6 开关）+ `S24` + `min-p 0.75`（详见 `docs/01` §7）：

| 路线 | 对应档位 | 适用场景 | 核心配置与实测口径 | 需要安装的组件 |
| --- | --- | --- | --- | --- |
| **Route C（单人极速）** | `tier-c-solo` | 仅本人独享（本机调用或 SSH 端口转发），想要 `10 GiB` RAM 热缓存与最大空闲内存 | `parallel=1`、`--layer-split 24`、`--spec-min-p 0.75`、`10 GiB` RAM + `48 GiB` SSD 溢写、`MemAvail ~15–16 GiB`；完整套用 P17+P18 开关 | `--host`、`--container`、`--build`，可跳过 `--services`；验收用 `:8080` `curl` 冒烟 |
| **Route D（双人共享，推荐）** | `tier-d-par2` | 2 人同时写代码、团队共享或单人多 Agent 并发，需要令牌分发与远程监控 | `parallel=2` + `--layer-split 24` + `--spec-min-p 0.75` + 零气泡自适应预填充 + `SLOT_READ (MAX=96)` + `4 GiB` RAM + `48 GiB` SSD 溢写；32K/64K 预填充 `1,278.5 / 1,392.2`，单路 `code 115.3` / `64K 98.0`，双并发 `short_c2 117.8 tok/s` | 在 Route C 基础上安装 Tailscale、`new-api` 二进制与 `--services`（网关 + 代理 + 监控面板） |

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

# 步骤 1：获取仓库（或从 Releases 下载 dual-mi50-strata-repro-v1.5.0.tar.zst 解压）、校验并预检
git clone https://github.com/LianHe-BI/dual-mi50-strata-x99.git ~/dual-mi50-strata-x99
cd ~/dual-mi50-strata-x99
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight    # 硬件项仅打印不中断，需人工确认双卡 16G 与 >=150 GiB 磁盘

# 步骤 2：配置 GRUB（加 intel_iommu=off pcie_aspm=off）、宿主机护栏、重启，再建 ROCm 7.14 容器
# 先按 docs/01 §3.1 编辑 /etc/default/grub 并执行 sudo update-grub；桌面版建议 sudo systemctl mask sddm
sudo bash ./install-fresh-ubuntu.sh --host    # 默认双卡 180W + pwm=255，老卡如需 170W 改 /etc/mi50-guard.conf
sudo reboot                                   # 重启使 GRUB 生效；重新登录后切回仓库目录
cd ~/dual-mi50-strata-x99
bash ./install-fresh-ubuntu.sh --container    # 普通用户执行，勿加 sudo

# 步骤 3：源码拉取 $HOME/strata-0218、打 37 笔补丁、跑 5 套 ASan 测试、编译并打包到 $HOME/strata-data/current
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
2. **[双路 MI50（gfx906）全阶段优化与实测基准线](docs/02-双路MI50全阶段优化与实测基准线.md)**（先列 `x99-p18-v1.0` 现役配置，再详述 Stage 0→13 演进、算子拆解、质量门禁与 5 类 47 项实测否决表）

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
| `strata/` | 37 笔线性化补丁 `x99-p18-full-v1.0.patch`、196 行 rocBLAS 5.5.0 调优表、`expert-profile.bin`、Python 依赖清单，以及补丁内 `x99-pack/{profiles,scripts}` 的同步镜像 |
| `services/` | `new-api`（`v1.0.0-rc.51`）模板、加固版 `x99-api-tap`（15s 保活 / 90s 上传空闲 / 900s 上游头 / 600s SSE 空闲 / `:3009` 中止接口）、只读监控 `x99-monitor` 与 `rapl.py` |
| `docs/` | 手把手部署手册与全阶段实测基准线 |
| `assets/` | 整机配置基准图、硬约束与部署顺序对照图、脱敏监控面板截图 |
| `manifest.json` / `SHA256SUMS` | 固定组件 digest 与全量校验和 |

- 推理引擎核心基于 [Niko1221/Strata](https://github.com/Niko1221/Strata)（MIT License，`v0.2.18` / `6e38f588a`），本仓库的 37 笔增量补丁均以标准 `git format-patch` 提供，遵循上游 MIT 协议。
- ROCm gfx906 容器采用 `mixa3607/rocm-gfx906:7.14-complete`；网关采用 [QuantumNous/new-api](https://github.com/QuantumNous/new-api)；量化模型采用 `ISTA-DASLab` 发布的 `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S`。
