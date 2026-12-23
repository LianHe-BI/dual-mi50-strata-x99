# v2.2.3 原始验证证据清点

> 导航：[返回总目录](../../README.md) ｜ [v2.2.3 发布与验收报告](../v2.2.3.md) ｜ [v2.2.1 原始证据](../v2.2.1.md)

本目录归档 `x99-p18-q4lite-v2.2.3` 构建、切服与交叉复核期间在参考机上实际采集的原始日志与单测输出。所有文件均取自真实执行记录，未对任何基准输出做手工拼接或反推重建；对外公开前仅对三类宿主机敏感标识做了机械脱敏（`/home/<SVC_USER>` 替换本地用户名路径、`<MONITOR_BIND_IP>` 替换内网监听地址、`<REDACTED_EUI64>` 替换 NVMe IEEE EUI-64 序列号），数值与日志正文保持原样。

## 1. 逐字原始日志清单（均来自真实命令输出或落盘文件）

| 文件 | 来源与采集时间 | 覆盖的验证结论 | 脱敏处理 |
| :--- | :--- | :--- | :--- |
| [ctest-lasttest.log](ctest-lasttest.log) | 参考机 CTest `LastTest.log`（2026-12-22 05:07 UTC） | `7/7` C++ 会话与溢写测试全部通过，含 `conversation_file_test`（`242 checks passed`，验证 `150 MiB/s / 256 KiB` 限速写回读一致） | 无需脱敏 |
| [python-unittests.log](python-unittests.log) | 参考机容器 `strata-run` 与宿主机新鲜实跑（2026-12-23） | 7 模块回归与护栏套件 `118/118` 通过（含原 `112` 项 + 新增 6 项 `test_answer_loop_and_cap`）；3 模块护栏专项 `27/27`（`1.900s`）通过；宿主机门禁脚本单测 `test_verify_q4lite_scripts.py` `12/12` 通过 | 替换本地路径 |
| [verify-prod-7of7.log](verify-prod-7of7.log) | 参考机空闲期运行修复版 `verify_q4lite_v2_prod.py`（2026-12-23） | `7/7 ALL_CHECKS_PASSED`：`:8080/health`、直连短聊（`0.16s`）、64×64（`0.87s`）与 800×480（`3.28s`）视觉显存增量门禁、`:3000` 网关、`:8090` 监控、`kv_overflow: 0`（修复后正则）与 `QFN_rollback_entry=PRESENT (x99-p18-v1.0)` | 替换本地 IP |
| [engine-boot-and-cap.log](engine-boot-and-cap.log) | 参考机 `strata-q4lite-par4-512k.log` 最新启动段、`serve-q4lite.log` 及 2026-12-23 切服封顶验证原始输出 | `10240 of 10240` 全专家驻留、`CUDA0: no loan`、5 项核心变量生效、`max_tokens=128000` 命中 `[strata] max_tokens 128000 capped to 65536 (max_output_tokens_cap)` | 替换本地路径 |
| [kv-overflow-audit.log](kv-overflow-audit.log) | 修复版 `count_kv_overflow()` 扫描参考机全量 `strata-q4lite-par4-512k.log`（2026-12-23） | 全历史累计 `510` 次（原 `count("KV OVERFLOW")` 误报为 `0`），12-17 至 12-18 对应启动段（segment 24）`117` 次，最新 `v2.2.3` 启动段（segment 36）`0` 次 | 替换本地路径 |
| [pillar-a-ab-v221.json](pillar-a-ab-v221.json) | 参考机 Pillar A 基线实测落盘 JSON（`v2.2.1_baseline`） | 60K 并发冷预填触发 2 次门铃图退化、穿插窗速率 `126.5 rows/s`（`d1 29.235s / d2 35.271s / cold48k 39.756s`）；50.8K 续轮撞 70.5K 冷预填 TTFT `25.089s` | 无需脱敏 |
| [pillar-a-ab-v222-final.json](pillar-a-ab-v222-final.json) | 参考机 Pillar A 候选实测落盘 JSON（`v2.2.2_final`，同码合入 `v2.2.3`） | 门铃图退化 `0` 次、穿插窗速率升至 `240.9 rows/s`（`refill 0 ms, zero-copy` / `157 ms`，`d1 18.218s / d2 23.66s / cold48k 34.181s`）；52.1K 续轮（`+410` 新 tok）撞 72.3K 冷预填 TTFT 降至 `2.79s`（`gives_way` 抢占） | 无需脱敏 |
| [pillar-b-pm961-pre-fstrim.log](pillar-b-pm961-pre-fstrim.log) | 参考机 PM961 `fstrim` 前基准脚本输出（2026-12-22） | 2 GiB 顺序 `O_DIRECT` 写基线 `705.3 MiB/s`（`2.90s`）及无控写争用下 4K 随机读掉至 `72 / 1,192 IOPS` | 替换本地路径 |
| [pillar-b-pm961-fstrim.log](pillar-b-pm961-fstrim.log) | 参考机 `fstrim -v /` 与 `mq-deadline` 对照原始输出（2026-12-22） | `fstrim -v /` 回收 `46 GiB`，NVMe 已分配容量 `217 GB → 172 GB`，2 GiB 顺序写升至 `1,122.1 MiB/s`（`+59%`）；实证切 `mq-deadline` 对满速大块写争用无效 | 替换本地路径与 EUI-64 |
| [pillar-b-pm961-gc-matrix.log](pillar-b-pm961-gc-matrix.log) | 参考机 `io_sched=none` 限速分块矩阵原始输出（2026-12-22） | SLC 写满重度 GC 期 `16 MiB` 不限速并发 16T 4K 读跌至 `903 IOPS`（p99 `46.5 ms`），`256K @ 150 MiB/s` 保持 `75,466 IOPS`、`128K @ 150 MiB/s` 保持 `41,682 IOPS` | 替换本地路径 |
| [pillar-b-pm961-cpp-spill.log](pillar-b-pm961-cpp-spill.log) | 参考机编译态 C++ `session_file_write` + 16T 4K 并发读实测输出（2026-12-22） | `cap=0, 16M` `26,489 IOPS` / avg `599.8 us` / p99 `7,296.0 us`（`7.30 ms`） → `cap=150, 256K` `92,637 IOPS` / avg `169.0 us` / p99 `576.3 us`（`0.58 ms`，降 `12.7×`） | 替换本地路径 |
| [kv-k8v4-ab.log](kv-k8v4-ab.log) | 参考机同二进制 `int8` vs `k8v4` A/B 实测输出（2026-12-22） | `MemAvailable 21.92 → 28.59 GiB`（`+6.67 GiB`）、`CUDA1 211 → 261 MiB`（`+50 MiB`）、单槽 KV 锁页 `5.16 → 3.98 GiB`、28.8K 冷预填 `2,561.9 → 2,294.4 tok/s`（`-10.4%`）、2 路解码 `186.0 → 188.9 tok/s`、双捞针 `KESTREL-7392-OMEGA` 命中 | 替换本地路径 |

## 2. 明确不属本目录逐字输出（来自同期工程台账或历史版本证据）的项目

为避免口径混用，下列文档中引用的指标明确标注其真实来源，不在本目录伪造或重放：

1. **跨版本 `20/20` `T=0` 比特级一致对拍**：来自 `v2.2.0 <-> v2.2.1` 历史实测（[../evidence-v2.2.1/spec-fixed-20of20.log](../evidence-v2.2.1/spec-fixed-20of20.log)）。`v2.2.3` 未改动任何 GPU 计算内核，未在 `v2.2.1 <-> v2.2.3` 间重复执行全量 `20/20` 互切；Pillar A A/B 期间仅在 [pillar-a-ab-v221.json](pillar-a-ab-v221.json) 与 [pillar-a-ab-v222-final.json](pillar-a-ab-v222-final.json) 内核对了 3 题贪心输出一致。
2. **350K 冷预填（`2,677.9 tok/s`）与二轮 SSD 回读（`5.67s`）**：来自 `v2.2.1` 实测（[../evidence-v2.2.1/coldB2.log](../evidence-v2.2.1/coldB2.log)、[../evidence-v2.2.1/spillB2.log](../evidence-v2.2.1/spillB2.log)）。`v2.2.3` 复用计算内核并默认开启 `STRATA_SPILL_WRITE_MBS=150`，后台写盘耗时由不限速的 `9.78s` 变为约 `31s` 级；未在 `v2.2.3` 上重跑整套 350K + 4×215K 破坏性驱逐压测，`verify_q4lite_spill.py` 已将等待逻辑改为按 `STRATA_SPILL_WRITE_MBS` 动态计算并补齐单元测试。
3. **12-18 / 12-19 线上事故取证数字**（4 次非思考正文死循环烧满 `96,313–128,000` tok / `353.8–445.9s`、槽内直读 `701–1,536` 区间 `250.6 tok/s`、单次阻塞 `21.36s`、冗余 `park` `~194 ms / ~800 MB`）：来自宿主机当时线上 `one-api.db` 与引擎生产日志的同期工程取证台账（含用户请求上下文，不随公开复现包分发原始会话数据库）。
4. **切服当刻空载采样与 2026-12-23 首轮切服 `verify_q4lite_v2_prod.py` 数字**（空载 `MemAvailable=22,664,324 kB`、`card0 16114/16368 MiB (28°C)`、`card1 16242/16368 MiB (34°C)`）：来自 2026-12-23 切服记录；本目录提供的是同一现役进程在修复 `verify_q4lite_v2_prod.py` 后重新实跑的逐字输出 [verify-prod-7of7.log](verify-prod-7of7.log)。
