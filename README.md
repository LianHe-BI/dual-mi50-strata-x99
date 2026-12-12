# ¥2,500 双路 AMD MI50 16GB（gfx906）+ X99 本地推理全栈复现包（v2.2.0）

> 一台约 ¥2,500 的二手 X99 + 双路 AMD Instinct MI50 16GB（32 GiB HBM2）主机，共享同一套宿主机底座、ROCm 7.14 运行容器、New API 网关与动态监控，按需部署路线 A（Qwen3.8-Flash-Next `IQ3_S`）或路线 B（Qwen4-35B-A3B `UD-Q4_K_XL`），也支持目录隔离并存互切。

---

## 1. 两条路线对比

| 维度 | 路线 A · Qwen3.8-Flash-Next（`x99-p18-v1.0`） | 路线 B · Qwen4-35B-A3B（现役 `x99-p18-q4lite-v2.2`，保留 `v2.1 / v2.0` 回滚） |
| :--- | :--- | :--- |
| 模型架构与量化 | 48 层 MoE（36 GDN + 12 QSA，24,576 专家）`IQ3_S` | 40 层 MoE（10,240 专家全驻留显存）`UD-Q4_K_XL` |
| 并发与上下文 | `2×256K`（可选单路 `tier-c-solo`） | `4×512K` 原生 1M 窗口（无 YaRN 外推） |
| 受控基准纯解码（`reused=0`，路线 B 为 `v2.2` 同温实测） | 单路 `115.3`（代码）/ `98.0`（64K）/ `93.86 tok/s`（7 项均值）；2 路 `short_c2 117.8`、`16K×2 70.6–76.1 r/s` | 单路 `T=0`：`chat_en 192.0 (+9.84%)`、`chat_zh 151.3 (+8.61%)`、`code_py 245.0 (+9.23%)`、`edit_typo 301.8 (+7.79%)`；`1/2/3/4` 并发 `T=0` `steady_N` `211.1 / 308.6 / 314.8 / 414.3`（`+4.55%..+6.16%`），`T=1.0` `188.1 / 272.6 / 292.5 / 391.0`；Par4 `tech_T0` 稳态 `435.4 (+5.94%)`、`tech_T1.0` `389.3 (+4.88%)` |
| 真实线上长上下文参考（历史基线） | 同上（`2×256K` 双并发） | **`v2.1` 历史线上混合长上下文基线**（未按 `v2.2` 重测，作超长上下文容量参考）：独享单流 `72` 条（`3.6K–269K`）中位 `164.6` / 持续峰值 `265.9`（`131.5K` 实测 `255.7`）；叠加 `142K–250K` + 4 路 TB2 Pi：`N=2/3/4` 聚合 `223.4 / 248.6 / 318.5 tok/s`（峰值 `267.0 / 281.8 / 357.2`） |
| 预填充速度 | `1,278.5 tok/s`（32K 冷预填）/ `1,392.2 tok/s`（64K 冷预填） | `v2.2` 冷预填（`reused=0`）：`pp5300` 引擎 `1,984.4 (+1.33%)`、`pp64k` 引擎 `2,839.9 tok/s (+2.89%, -652.0 ms)`（64K 后置 `dec32 +6.93%`）；D2 独立 QSA Top-K 16K–512K 加速 `4.17×–2.55×`（`v2.0` 128K/256K 历史参考 `2,830 / 2,703 tok/s`；`v2.1` 302K `2,590 tok/s`） |
| 显存驻留 | `9,994 / 24,576` 专家在显存（40.7%），余量走主机内存 | `10,240 / 10,240` 专家 100% 驻留显存 + 1207 MTP（`v2.2` 零显存自适应 `40K` 英文草稿词表切片）+ `KV_RESIDENT=9216`（`CUDA0: no loan`，启动余显存 `CUDA0 419 MiB / CUDA1 211 MiB`，较 `v2.1` 在 `CUDA1` 多出 `+8 MiB`） |
| 视觉方案 | GPU HIP 视觉塔（占 ~956 MiB 显存，800×480 约 `0.25s`） | AVX2 CPU 视觉塔 28 线程（0 MiB 显存，1.07 GiB 内存，800×480 约 `2.38–3.25s`） |
| 主机内存与缓存（64 GB） | 锁页 ~48.4 GiB，稳态余 `6–9 GiB`（4G RAM + 48G SSD 溢写） | PLE 迁 NVMe 直读（`--ple-io direct --ple-row-cache 1048576`，`Mlocked=0`）；`v2.2` 扩至 `PROMPT_CACHE=4` + 会话缓存 `14 GiB RAM（16 槽 / 8 短槽）+ 32 GiB SSD`，冷载可用 DDR3 约 `21 GiB`（`21,870 MiB`），高负载稳态约 `6.6–10.7 GiB` |
| NVMe 权重与盘需求 | 权重约 `81 GiB`，建议可用磁盘 `≥ 150 GiB` | 权重约 `37 GiB`，单路线建议 `≥ 110 GiB`（并存 `≥ 200 GiB`） |
| 编译参数 | `--build --route qfn` | `--build --route qwen4-35b`（双路线并存用 `--route both`） |

![共享底座与双路线资源分配](assets/x99-dual-route-arch.png)

---

## 2. 两条路线实测表现

### 路线 A：Qwen3.8-Flash-Next `IQ3_S`（`x99-p18-v1.0`）

![路线 A Qwen3.8-Flash-Next 实测性能](assets/perf-qfn.png)

### 路线 B：Qwen4-35B-A3B `UD-Q4_K_XL`（现役 `x99-p18-q4lite-v2.2`，保留 `v2.1 / v2.0` 回滚）

![路线 B Qwen4-35B-A3B 并发与长上下文性能](assets/perf-qwen4-35b.png)

#### 路线 B `v2.1 → v2.2` 同温同条件正式包实测对照

以下对比在双卡冷机同温条件下（`v2.1` 起点 `27/33°C`、`v2.2` 起点 `28/35°C`）使用各自正式发行包 `strata-q4lite.sh start q4lite-par4-512k` 跑同序 3 套基准（`reused=0`，无前缀复用）。`v2.2` 全部 4 项 `T=0` 单流输出 SHA-256 与 `v2.1` 逐字一致（`348fadefa823`、`4cb6641317aa`、`58e7e0539a08`、`1cb41ddcf768`），64K 双文档捞针 `2/2` 准确召回，`pp5300 + pp64k` 全部 `4/4` 输出比特一致。启动后 `10,240/10,240` 专家全驻留、`CUDA0: no loan`，空载余显存 `CUDA0 419 MiB / CUDA1 211 MiB`（`CUDA1` 较 `v2.1` 的 `203 MiB` 多出 `+8 MiB`），`Mlocked=0`，DDR3 冷载可用约 `21 GiB`。

**单流解码、Par4 与冷预填充（`bench_v22_ab` & `bench_prefill64k`，`reused=0`）**

| 测试项 | 正式包 `v2.1` | 正式包 `v2.2` `r1`（同温） | **增幅（`v2.2` vs `v2.1`）** | `v2.2` `r2`（热机参考） / 校验备注 |
| :--- | ---: | ---: | ---: | :--- |
| 单流 `chat_en`（256t, `T=0`） | `174.8 tok/s` | **`192.0 tok/s`** | **`+9.84%`**（`+17.2`） | 热机 `188.8`（`+8.01%`）；SHA `348fadefa823` 一致 |
| 单流 `chat_zh`（256t, `T=0`） | `139.3 tok/s` | **`151.3 tok/s`** | **`+8.61%`**（`+12.0`） | 热机 `149.2`（`+7.11%`）；SHA `4cb6641317aa` 一致 |
| 单流 `code_py`（256t, `T=0`） | `224.3 tok/s` | **`245.0 tok/s`** | **`+9.23%`**（`+20.7`） | 热机 `239.9`（`+6.95%`）；SHA `58e7e0539a08` 一致 |
| 单流 `edit_typo`（256t, `T=0`） | `280.0 tok/s` | **`301.8 tok/s`** | **`+7.79%`**（`+21.8`） | 热机 `296.6`（`+5.93%`）；SHA `1cb41ddcf768` 一致 |
| Par4 `tech_T0` `steady4` / `e2e` | `411.0 / 311.8` | **`435.4 / 328.4`** | **`+5.94% / +5.32%`** | 热机 `426.5 / 321.2`；同接受率 `77% / 79%` |
| Par4 `prose_T0` `steady4` | `334.0 tok/s` | **`347.5 tok/s`** | **`+4.04%`**（`+13.5`） | 热机 `340.2`；同接受率 `55%`（`510/933`） |
| Par4 `tech_T1.0` `steady4` / `e2e` | `371.2 / 273.6` | **`389.3 / 290.8`** | **`+4.88% / +6.29%`** | 热机 `385.3 / 285.7`；4 路采样均连贯 |
| 冷预填充 `pp5300` TTFT / 引擎 | `1,930.5 / 1,958.3` | **`1,957.1 / 1,984.4`** | **`+1.38% / +1.33%`** | `2/2` SHA 比特一致 |
| 冷预填充 `pp64k` 引擎耗时 / 速率 | `23,192.5 ms` (`2,760.1`) | **`22,540.5 ms` (`2,839.9`)** | **`-2.81% / +2.89%`**（`-652.0 ms`） | `2/2` 捞针准确且 `2/2` SHA 一致（含 `pp5300` 共 `4/4`）；TTFT `2,747.6 → 2,826.6` |
| 64K 后置解码 `dec32`（双文档 `d1 / d2`） | `262.7 / 268.1` | **`280.9 / 286.7`** | **`+6.93%`** | 同接受率 `13/15`、`14/14`；D2 独立 QSA Top-K 16K–512K 提速 `4.17×–2.55×` |

**`1 / 2 / 3 / 4` 并发扩展实测（`bench_conc_1234`，每档 2 轮，`reused=0`）**

> 口径区分：上表 `Par4 tech_T0` `435.4 tok/s` 为冷起 `28/35°C`、4×256t 技术套题（MTP `77%–79%`）；下表 `N=4 T=0` `414.3 tok/s` 紧随其后在 `41/50°C` 结温与多档扩展套题下测得（MTP 约 `73%`），两套基准在各自同温同题下对 `v2.1` 均稳定提速 `+5.3% ~ +5.9%`。

| 并发流数 `N` | `T=0` `steady_N`（`v2.1 → v2.2`） | `T=0` `e2e_agg`（`v2.1 → v2.2`） | `T=1.0, top_p=0.95` `steady_N`（`v2.1 → v2.2`） | `T=1.0` `e2e_agg`（`v2.1 → v2.2`） |
| :---: | :--- | :--- | :--- | :--- |
| `N = 1` | `199.5 → 211.1`（**`+5.81%`**） | `181.2 → 191.3`（`+5.57%`） | `178.0 → 188.1`（**`+5.67%`**） | `163.2 → 172.1`（`+5.45%`） |
| `N = 2` | `290.7 → 308.6`（**`+6.16%`**） | `223.1 → 235.1`（`+5.38%`） | `258.1 → 272.6`（**`+5.62%`**） | `198.8 → 209.1`（`+5.18%`） |
| `N = 3` | `301.1 → 314.8`（**`+4.55%`**） | `234.3 → 242.5`（`+3.50%`） | `276.6 → 292.5`（**`+5.75%`**） | `216.2 → 227.3`（`+5.13%`） |
| `N = 4` | `393.6 → 414.3`（**`+5.26%`**） | `285.9 → 301.9`（`+5.60%`） | `382.1 → 391.0`\*（**`+2.33%`**） | `285.2 → 292.2`（`+2.45%`） |

\* 注：`T=1.0` `N=4` 中，接受率匹配的 `R1`（`73.4%` vs `73.7%`）由 `377.1` 提至 `400.9 tok/s`（**`+6.3%`**）；`R2` 因随机采样轨迹接受率偏低（`68.4%` vs `77.1%`）拉低了 2 轮均值，端到端仍快于 `v2.1`（`288.1` vs `283.0`）。

#### 路线 B `v2.1` 历史线上混合长上下文基线（超长上下文与 TB2 参考）

以下表格记录 `x99-p18-q4lite-v2.1` 在真实生产流量与 Terminal-Bench 2 四路代理压测下的纯解码表现，用于保留 `3.6K–269K` 长上下文与多轮工具交互的容量参考，不与上表 `v2.2` 受控基准混算。独享单流（solo `GEN` 态）采自 `v2.1` 上线后的连续 `72` 条线上单流请求（累计 `127,570` 输出 token，上下文 `3.6K–269K`，MTP 接受率 `86.9%`；全量 `v2.0+v2.1` `648` 条中位 `161.9` / 加权 `162.8 tok/s`）；`N=2..4` 多流并发采自 4 路官方 Terminal-Bench 2 Pi 压测叠加同期 `142K–250K` 线上长上下文的引擎 0.5s 实时采样（`1,204` 帧 / `601.6s` 窗口，剔除 sleep、本地工具与预填充重叠）。

| 活跃纯解码模式 / 并发（`N`） | 样本规模 / 统计时长 | 累计生成 Token | 聚合纯解码速度 | 单客均值 | 实测峰值 / 分布参考 |
| :--- | ---: | ---: | ---: | ---: | ---: |
| `N=1`（独享单流 `GEN` 态） | `72` 条（`3.6K–269K`） | `127,570` | `164.7 tok/s` | `164.6 tok/s`（中位） | 持续峰值 **`265.9`**（`v2.1` 131.5K `255.7`；`p25–p75: 148.4–203.1`，`p90: 246.8`） |
| `N=1`（批处理态单槽滞留）\* | `31.0 s / 25.5 s` | `3,064` | `120.2 tok/s` | `120.2 tok/s` | `p50 / p90: 102.9 / 118.6 tok/s` |
| `N=2`（2 路并发纯解码） | `96.5 s / 91.0 s` | `20,334` | `223.4 tok/s` | `111.7 tok/s` | 峰值 **`267.0`**（Run 1 纯双槽 `300s` 稳态 `265.3`；Run 2 `p50/p90: 202.6/226.0`） |
| `N=3`（3 路并发纯解码） | `18.5 s / 15.0 s` | `3,730` | `248.6 tok/s` | `82.9 tok/s` | 峰值 `p90:` **`281.8`**（`p50: 248.0 tok/s`） |
| `N=4`（4 路并发纯解码） | `87.0 s / 79.5 s` | `25,327` | `318.5 tok/s` | `79.6 tok/s` | 峰值 `p90:` **`357.2`**（`p50: 326.0`；Pi 4 槽短窗 `368.9 tok/s`） |

\* 说明：Strata 在多并发刚退回 1 客时会先保留在 `batch` 模式内等待 `PARALLEL_STICKY_S=6` 秒（期间单槽缺乏单流双卡直通重叠，约 `120.2 tok/s`）；静默满 6 秒切回独享 `GEN` 态后恢复 `164.6 tok/s` 线上中位（同次 TB2 Run 2 内独立切回单流的 T6/T7 实测为 `180.3 / 163.8 tok/s`；线上 `128K–269K` 单流中位仍有 `162.8 tok/s`）。单流持续峰值 `265.9 tok/s` 采自全量线上日志 `4.4K` ctx 持续生成 `1,838` tok（MTP `96.1%`），`v2.1` 在 `131.5K` 长上下文下实测达 `255.7 tok/s`（`1,905` tok，MTP `99.0%`），`268.7K` 超长上下文实测达 `206.4 tok/s`。

- 网关并发对齐（`TAP_INFERENCE_PARALLEL=2 → 4`）：`x99-api-tap` 沿用 QFN 旧值 `2` 时，4 路请求在入口层被截流为 2 并发（引擎 `max_running=2`），Pi 端 TTFT 中位数 `14.85s`、最大排队首字 `173.38s`；改为 `TAP_INFERENCE_PARALLEL=4`、`TAP_INFERENCE_MAX_QUEUE=12` 后，引擎跑满 `4/4` 并发，Pi 端 TTFT 中位数降至 `5.20s`、最大首字降至 `18.46s`（网关侧最大首字同步由 `129.59s` 降至 `14.32s`），有效解码并发从 `1.35` 升至 `1.97`。
- 官方 Terminal-Bench 2 四路并发结果（`v2.1`，`thinking=xhigh`，每任务 `600s` 超时）：`3/4 PASS`（`log-summary-date-ranges` `221.4s`、`git-leak-recovery` `231.8s`、`constraints-scheduling` `142.0s` 均通过官方校验；全窗口 `54` 次请求前缀复用率 `96.3%`、MTP 接受率 `75.3%`、`0 nonfinite / 0 OOM`）。第 4 项 `llm-inference-batching-scheduler` 未通过，原因是在 `xhigh` 思考档下累计输出约 `43K` 推理与代码 token（前 8 轮 `28,039` token + 第 9 轮在 `263.4s` 内生成 `14,673` token）触及 `600s` 超时未能落盘最终输出文件，并非引擎报错或卡死。
- `KV_RESIDENT=9216` 隔离复测与采样温度（`T=0.0 / 0.7 / 1.0`）实测：同温度（`T=0.0`）下扩至 `KV_RESIDENT=9216` 对 1/2/3/4 并发无回退（`S2d / S3 / S4a / S4b` 聚合 `84.5 / 82.8 / 85.6 / 88.6 tok/s`，`0 KV OVERFLOW / 0 rar`）。3 小时纯线上流量（`v2.1` `T=1.0`，`133` 条完成请求 / `142,970` tok）加权 `162.7 tok/s`、MTP `89.9%`（含 1 条 `189.5K` 超长断连生成共 `134` 条为 `159.5 tok/s` / `88.9%`）；单流长上下文思考在 `T=1.0` 与 `T=0.7` 下基本持平（4K / 64K 差值 `-0.1% ~ +1.5%`）。但在非思考短代码与 4 路并发思考下，`T=1.0` 会因随机采样减少 MTP 有效命中，较 `T=0.7` 分别慢 `-5.1%`（`157.2 → 149.2 tok/s`，相对 `T=0.0` `175.1` 为 `-14.8%`）和 `-12.3%`（批处理 `248.5 → 218.0 rows/s`、客户端聚合 `311.7 → 272.7 tok/s`，MTP `63.4% → 58.6%`）；吞吐优先场景下客户端可显式传 `temperature=0.0` 或 `0.6–0.7`，详见 [路线 B 优化与实测基准线 §7.5](docs/qwen4-35b/02-优化与实测基准线.md)。

---

## 3. 文档树状导航

本仓库拆为「公共底座 + 多流并发专题 + 双路线文档」，宿主机初始化、ROCm 容器、网关与防火墙等公共步骤只在公共底座维护一次：

```text
README.md                                   ← 总入口（选型对比、v2.2 实测对照、两张独立性能图与双路线架构）
├── docs/00-公共宿主机与网关底座.md            ← 两路线共用：BIOS / GRUB / 60s守护 / ROCm 7.14 / New API / Tap / Monitor / UFW / DERP
├── docs/01-多流并发实现完整手册.md            ← 1/2/3/4 并发调度、PLE 迁 SSD、v2.2 D4 SLOT_READ 修复与并发内核调优手册
├── docs/qfn/                               ← 路线 A：Qwen3.8-Flash-Next IQ3_S（x99-p18-v1.0）
│   ├── 01-部署手册.md                       ← 编译、权重导出、档位选择（tier-d-par2/tier-c-solo）与验收排障
│   └── 02-优化与实测基准线.md                ← Stage 0→13 十三阶段演进、448/448 零漂移门禁与 47 项避坑清单
└── docs/qwen4-35b/                         ← 路线 B：Qwen4-35B-A3B UD-Q4_K_XL（现役 x99-p18-q4lite-v2.2）
    ├── 01-部署手册.md                       ← 编译、4 个权重准备与打包工具、4×512K 启停、7 项验收与互切
    └── 02-优化与实测基准线.md                ← B18 + 1207 MTP、v2.1 并发/PLE 迁 SSD 消融、v2.2 Wave 1–5 内核优化与同温对照
```

直达入口：
- 公共底座（首次装机必读）：[docs/00-公共宿主机与网关底座.md](docs/00-公共宿主机与网关底座.md)
- 多流并发专题手册：[docs/01-多流并发实现完整手册.md](docs/01-多流并发实现完整手册.md)
- 路线 A（Qwen3.8-Flash-Next）：[部署手册](docs/qfn/01-部署手册.md) ｜ [优化与实测基准线](docs/qfn/02-优化与实测基准线.md)
- 路线 B（Qwen4-35B-A3B）：[部署手册](docs/qwen4-35b/01-部署手册.md) ｜ [优化与实测基准线](docs/qwen4-35b/02-优化与实测基准线.md)

---

## 4. 按需编译与双路线切换

两条路线基于同一上游版本 `Niko1221/Strata v0.2.18`（`6e38f588a`），但在补丁、调优表与发行目录上互相隔离：
- 路线 A 使用 `strata/patches/x99-p18-full-v1.0.patch`（37 笔提交），安装至 `$DATA_DIR/releases/x99-p18-v1.0`。
- 路线 B 现役生产版为 `x99-p18-q4lite-v2.2`（二进制 `sha256=9d1db5b918931c11...`，安装至 `$DATA_DIR/releases/x99-p18-q4lite-v2.2`）：
  - `strata/patches/x99-p18-q4lite-v2.2.patch` 是基于 `Niko1221/Strata v0.2.18`（`6e38f588a`）的全量累计补丁，运行 `install-fresh-ubuntu.sh --build --route qwen4-35b` 自动应用；
  - `strata/patches/x99-p18-q4lite-v2.2-delta.patch` 是 `v2.1 → v2.2` 的 20 文件增量补丁（`+4,473 / -284`，净 `+4,189` 行）；历史补丁 `x99-p18-q4lite-v2.0.patch` 与 `x99-p18-q4lite-v2.1-concurrency.patch` 保留在 `strata/patches/` 便于追溯；
  - 默认配置 `strata/profiles/q4lite-par4-512k.env` 与脚本 `strata/scripts/strata-q4lite.sh` 已对齐 `v2.2`（`PROMPT_CACHE=4`、`KV_RESIDENT=9216`、`PLE_IO=direct`、`TEMPERATURE=1.0`、`REASONING_LOOP_RECOVERY=recover`，所有胜出项默认开启，无需附加 `STRATA_V22_*` 环境变量）；旧版 `v2.1`（`4e7292fd5b75b8f3...`）与 `v2.0`（`b22fc880b43652c5...`）目录完整保留，随时一键回滚。详见 [路线 B 优化与实测基准线](docs/qwen4-35b/02-优化与实测基准线.md) 与 [多流并发实现完整手册](docs/01-多流并发实现完整手册.md)。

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
REL_Q4="$HOME/strata-data/releases/x99-p18-q4lite-v2.2" # v2.1 / v2.0 发行目录完整保留用于回滚

# 切到 Qwen4-35B-A3B（4×512K）
"$REL_Q4/scripts/strata-q4lite.sh" switch-to-q4lite q4lite-par4-512k
python3 "$REL_Q4/scripts/switch_newapi_model.py" --to-35b

# 切回 Qwen3.8-Flash-Next（2×256K）
"$REL_Q4/scripts/strata-q4lite.sh" switch-to-qfn tier-d-par2
python3 "$REL_Q4/scripts/switch_newapi_model.py" --to-qfn
```

> **切服同步提醒（`x99-api-tap`）**：如果启用了 `/etc/systemd/system/x99-api-tap.service.d/inference-priority.conf`（设置 `TAP_PRIORITY_IPS`），切模型时必须把 `TAP_INFERENCE_PARALLEL` 与引擎并发对齐并重启 `x99-api-tap`（路线 A QFN 设为 `TAP_INFERENCE_PARALLEL=2`、`MAX_QUEUE=6`；路线 B 35B 设为 `TAP_INFERENCE_PARALLEL=4`、`MAX_QUEUE=12`）。若运行 35B 时仍保留 `2`，入口代理会把 4 路并发截流成 2 并发，实测曾导致最大排队首字达到 `173.38s`（对齐后降至 `18.46s`）。配置方法见 [公共宿主机与网关底座 §5.4](docs/00-公共宿主机与网关底座.md#54-防僵尸代理-x99-api-tap-参数与应急中止)。

---

## 5. 上游版本锁定、热修与 SSD 会话缓存说明

- 锁定 `Niko1221/Strata v0.2.18`（`6e38f588a`）：上游主干虽然继续更新，但从 `v0.2.20` 起引入的 `gfx906` decode 回归 Issue `#6838` 尚未关闭；同时上游已主动停用 AMD HIP GPU 视觉以免视觉显存挤出 MoE 专家，与路线 B 的 AVX2 CPU 视觉设计一致。
- `#871` 流水校验同步修复（`v2.0` 补丁基线）：上游 `v0.2.18` 在并发长上下文切回单槽零门铃图时漏掉了 `pl_prepare` / `capture_all` 对 `ar_off_` / `exec_nr_` 的同步，会在后续短请求报 `verify: layer 21 never rang (graph finished)`。`x99-p18-q4lite-v2.0.patch` 已补齐该同步并通过 192K+2 并发与 52K 复现验证。
- `v2.1` 多流并发微补丁与 PLE 迁 SSD（历史基线，二进制 `4e7292fd5b75b8f3` 保留回滚）：启用 `--ple-io direct --ple-row-cache 1048576` 将 PLE n-gram 表迁至 NVMe 直读，净释放 `10.73 GiB` 锁页内存（`Mlocked=0`）；开启 `SLOT_READ_MAX=1536 + WIDE=1 + AHEAD=1`、`PIPED_READ_PIECE=8192`、`PIPED_DECODE_MAX_MS=1500`、`PARALLEL_STICKY_S=6`、`STRATA_PIPED_LEAD_IN_SKIP_MAX=3072` 与 `server.py` 槽内读取校验 / `BYIELD` 有界重试，将 4 路并发 `read-after-read` 空等降至 `0 ms`。同时将常驻 KV 扩至 `KV_RESIDENT=9216`（配 `VRAM_RESERVE_MIB=448 / VRAM_RESERVE_LATER_MIB=64`，保持 `10,240/10,240` 专家全驻留，302K 冷预填充实测 `0 KV OVERFLOW`）并启用 `TEMPERATURE=1.0` + `REASONING_LOOP_RECOVERY="recover"` 抑制思考复读，详见 [路线 B 部署手册 §6](docs/qwen4-35b/01-部署手册.md#6-生产运行注意事项长上下文防-kv-overflow-与长多轮思考防复读)。
- `v2.2` 五波 `gfx906` 内核优化、`D4 SLOT_READ=1` 修复与 `PROMPT_CACHE=4`（现役生产版 `x99-p18-q4lite-v2.2`，二进制 `9d1db5b918931c11`）：在 `v2.1` 之上合入 20 个源文件（`+4,473 / -284`，净 `+4,189` 行），全部新增核通过 `gfx906` 零溢出门禁（`VSp=0, SSp=0, Priv=0`），所有胜出项默认开启且均留有 `STRATA_V22_*` 运行时熔断开关：
  - **Wave 1（A1/A2/A3 + D4）**：`Q8_0` pair/triple 融合 GDN `qkv+z` 与 QSA `q+k+v`；GDN 双缓冲将每 token 同步从 `5` 次减至 `2` 次，Par4 新增多槽 `QFUSE` 与 GPU1 合并提交。同期修复 `SLOT_READ=1` 路径漏初始化 `sl.hold` 及首 token 漏检 `slot_hold_reached` 的 **D4** 缺陷（消除多轮思考预算截断后的异步 `BSTOP` 过冲与 32K 思考重读卡顿，实测 `238/238` 与 `353/353` 100% 前缀复用），并将 `PROMPT_CACHE` 从 `2` 升至 `4` 防止 `>32K` 对话检查点互相驱逐。
  - **Wave 2（D1.A）**：自动检测 `draft_vocab.bin` 在 `40,525 / 106,299`（`38.1%`）处的唯一单调切分点，按槽独立 EMA + 2 token 滞回切片英文/代码草稿词表（`dhead_` 每步读取 `116.8 → 44.5 MiB`，`0 MiB` 额外权重显存），并清理批槽 20 个未用 step 图，使 `CUDA1` 启动余显存反比 `v2.1` 多出 `+8 MiB`（`203 → 211 MiB`）。
  - **Wave 3（B1a + B2a）**：缓存式 `Q4_K`/`Q5_K` MoE GU 与 `Q5_K` Down 降寄存器提占用（`44–45 VGPR`，`5 w/SIMD`）；Q8_0 共享专家 GU 并入融合（piggyback）进路由专家 `blockIdx.y==0`（`0` 额外 LDS/显存），共享专家 Down 与精确 sigmoid 融进 `combine`（GPU1 `shared+quant` 降 `78%`）。
  - **Wave 4（WP-C5 + HC v2）**：跨步 AoS 持久 `Q6_K` LM Head（`NCOLS=2..8`，`38–44 VGPR`，`nc=2/3` 延迟降 `21%`）与 HC Mixer v2（`T=1` 融合 `norm+down` 降 `19.0%`，`T>=2` 预取去 `ds_bpermute` 降 `6%–14%`）。
  - **Wave 5（D3.A/B + D2）**：预填充主机分组走 `m.copy` 隐藏在 `shared_expert()` 下（`80 → 3 ms`）；修复 `mmq::q8_bytes(1, K)` 尾保护除法缺陷解锁 `R=5120`、`mmq_cache_x_` 复用与 `!HAS_IDS` 直派；Wave64 三趟 `11+11+10` 基数选择 + 无原子 `__ballot` 位图发射 QSA Top-K（`276/276` 比特一致，16K–512K 独立加速 `4.17×–2.55×`）。
  - **参考来源与 MI50 实机淘汰项**：优化思路借鉴了 `G0ldd1/ruby-gfx906`（动态草稿词表切片、常驻 `Q6_K` LM Head、HC 融合与 3 趟基数选择框架）及 `Megla123/Scream-P100`（`q4e` 无原子 `selfast` 位图与思考截断检查点审计），但全部按 MI50 `gfx906` 实测裁决并只保留胜出项。在 MI50 上实测变慢或破坏比特一致性的方案均已撤回或默认关闭，包括非临时访存 `NT=1`（`glc slc` 因 GGUF 块跨 64B 缓存行与共享头字段，MoE/LM Head/HC 普遍慢 `10%–45%`）、129 块全局原子栅栏融合 Router（`STRATA_V22_ROUTER_FUSE=0`，反慢 `+0.09 ms`）、独立 16-WG 共享专家 GU（空转 44/60 CU），以及 MMQ `SWZ=2/4/8` / `G9_MMQ_LD` / `STRATA_PF_RP_KQ>=1`（TCC 分区冲突与重排开销导致回退，4 个 MMQ 核心头文件保持零改动）。
- 会话缓存 SSD 溢写：`Strata v0.2.18` format v2 在 `--layer-split` 下支持 2-stage `O_DIRECT` SSD 溢写。路线 A 默认 `4 GiB RAM + 48 GiB SSD`（`/data/conversation-spill`）；路线 B 在 `v2.0` 为 `6 GiB RAM（12 槽）+ 32 GiB SSD`，`v2.1 / v2.2` 利用 PLE 迁 SSD 省出的内存扩至 `14 GiB RAM（16 槽 / 8 短槽）+ 32 GiB SSD`（`/data/conversation-spill-q4lite`），`v2.2` 再配 `PROMPT_CACHE=4`，41.5K 短层回访首字由 `15.82s` 降至 `0.95s`，冷载可用 DDR3 约 `21 GiB`（高负载稳态 `~6.6–10.7 GiB`），两路目录隔离、互不覆盖。

---

## 6. ¥2,500 整机清单与监控界面

<details>
<summary>展开查看参考整机配置与 x99-monitor 实机界面</summary>

### 参考机配置与成本（总计 ¥2,500）

| 部件 | 实测配置 | 关键注意点 |
| :--- | :--- | :--- |
| 双路显卡 | 2× AMD Instinct MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，频顶 `1,700 MHz`） | **¥1,350**：双卡直连 PCIe 3.0 x16，`pwm1=255`，默认功耗墙 `180W×2` |
| 主机内存 | 64GB DDR3-1600 四通道（4×16GB） | **¥400**：支撑路线 A 混驻（锁页 ~48.4G）或路线 B 全驻留 + 14G 会话池（`v2.1 / v2.2` PLE 迁 SSD） |
| 主板 | 华南 X99-AD3 | **¥250**：BIOS 开 Above 4G / 16GB BAR0，GRUB 加 `intel_iommu=off pcie_aspm=off` |
| 硬盘 | 238.5GB NVMe SSD | **¥200**：256GB 系统盘同时放下双路权重会较紧张，并存双模型建议 ≥ 512GB |
| 电源 | 二手高功率电源（适配双卡 360W / 整机 548W 瞬峰） | **¥150**：预留足够 12V 余量，避免满载预填充掉电 |
| CPU | Intel Xeon E5-2698B v3（16C32T，仅 AVX2，135W） | **¥80**：32 线程支撑 CPU 补集专家 / 28 线程 AVX2 视觉 |
| 散热 | CPU 与导热硅脂/相变片等改造件 | **¥70**：老卡建议更换 PTM7950 并保证涡轮风道畅通 |

![¥2,500 整机配置参考](assets/dual-mi50-config-2500rmb.png)

### 只读监控面板（`x99-monitor :8090`）与运维模式屏蔽

按当前模型自动切换双卡层角色、修正全专家常驻 `100.0%` 命中率、在关联请求表中展示前缀缓存复用率（`复用 XX.X%`），并将 `6m 实时` Decode 曲线拆至独立动态纵轴；支持经宿主机回环 `127.0.0.1:3009/maintenance`（`maint.sh`）开启运维/Debug 模式以 HTTP 503 屏蔽非白名单 IP 访问 `:3000`，同时在 `:8090` 顶部联动展示运维屏蔽横幅与只读 Debug 诊断视图（详见 [公共宿主机与网关底座 §5.4–5.5](docs/00-公共宿主机与网关底座.md#54-防僵尸代理-x99-api-tap-参数与应急中止)）。

![x99-monitor 实机界面](assets/monitor-dashboard.png)

</details>

---

## 7. 安全边界与许可证

- 本仓库仅含脚本、配置模板、源码补丁、纯 Python 打包工具与脱敏调优表，**不含**模型权重、密钥、真实内网/公网 IP 或用户业务数据。
- 自研脚本与文档按 [LICENSE](LICENSE)（MIT）发布；`Strata`、`ROCm`、`New API` 与模型权重遵循各自上游许可证。
