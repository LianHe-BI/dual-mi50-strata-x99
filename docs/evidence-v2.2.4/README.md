# v2.2.4 原始实测证据清点（`docs/evidence-v2.2.4/`）

> 导航：[返回总目录](../../README.md) ｜ [v2.2.4 验收报告](../v2.2.4.md) ｜ [v2.2.3 原始证据](../evidence-v2.2.3/README.md) ｜ [v2.2.1 历史复验](../v2.2.1.md)

本目录归档 `x99-p18-q4lite-v2.2.4` 在参考机上生成的 **5 份脱敏逐字原始输出日志**（仅将宿主机本地用户名路径与 Tailscale 私网 IP 替换为占位符 `<USER>` / `<TAILSCALE_IP>`，未改动任何数值、状态码或校验摘要），用于支撑 [v2.2.4 验收报告](../v2.2.4.md) 中的全部增量结论。

> 采集口径与硬件状态说明：（1）[vision-live-proofs-v224.log](vision-live-proofs-v224.log) 中的 Proofs A–C 是在 `v2.2.4` 补丁先在参考机 `x99-p18-q4lite-v2.2.3` 目录热部署（`522/522 OK`）验证后即刻录得的，随后立即切出独立发行目录 `x99-p18-q4lite-v2.2.4`（`522/522 OK`）并从备份完整还原纯净 `x99-p18-q4lite-v2.2.3`（`521/521 OK`），再在独立 `v2.2.4` 目录完成 [verify-prod-7of7-v224.log](verify-prod-7of7-v224.log)、[cross-restart-proof.log](cross-restart-proof.log)（Proof D）与 [python-unittests-v224.log](python-unittests-v224.log) 全量复验；（2）全程硬件 `EDAC` 4/4 DIMMs 保持 `0/0` 且 `UE=0`（`mc1.mc_ce_ue="3/0"` 历史计数在 Proofs A–D 间无增量）。
>
> 历史继承说明：`v2.2.4` 未改动任何 C++/HIP 引擎源码与 GPU 计算内核（二进制 SHA-256 `7ef580af5b1cde888a06c7def28523eb0e17c70c023b7acfb186cb0602de7ba1` 与 `v2.2.3` 完全一致）。并发借槽回填、净新增调度、PM961 限速压测、`7/7` CTest 与 `k8v4` 对照的原始证据保留在 [docs/evidence-v2.2.3/](../evidence-v2.2.3/README.md)；Wave 1–5 同温基准与 `v2.2.0 ↔ v2.2.1` `20/20` 位精确对拍及 `350K` 回读原始日志保留在 [docs/evidence-v2.2.1/](../evidence-v2.2.1/)。

## 文件清点表

| 文件 | 覆盖范围与核心结论 |
| :--- | :--- |
| [patch-tree-and-parity-v224.log](patch-tree-and-parity-v224.log) | 三路 `git apply` + `git write-tree` 等价核验（`11bb5850a8158274ba2b0d297c876b62154645fd`）、全量/增量补丁摘要与 9 个核心文件同参考机现役目录逐字节一致证明 |
| [python-unittests-v224.log](python-unittests-v224.log) | 容器内 `105/105` Python 回归与视觉专项单测（含新增 `test_vision_nonblocking_preflight.py` 7 项）+ 宿主机 `test_verify_q4lite_scripts.py` `12/12` 全过逐字输出 |
| [verify-prod-7of7-v224.log](verify-prod-7of7-v224.log) | 切入独立发行目录 `x99-p18-q4lite-v2.2.4` 后运行 `verify_q4lite_v2_prod.py` 的 **`7/7 ALL_CHECKS_PASSED`** 完整输出（`MemAvail=22230 MiB`、`kv_overflow=0`、`nonfinite=0`、`800×480` 缓存命中 `0.95s`） |
| [vision-live-proofs-v224.log](vision-live-proofs-v224.log) | 三项实弹专项完整输出：**Proof A**（`800×480` 冷编 `3.037s → 0.072s` `42.4×`）、**Proof B**（`607,527` tok 超限+未缓存新图 `0.400s` HTTP 400 且新增 `.sve=0`）、**Proof C**（双 `1280×960` CPU 编图 `17.633s` 期间并发纯文本 `0.203s`、已缓存图 `0.992s` 零阻塞抢先完成）及 `:3009` Debug 门禁启闭实录 |
| [cross-restart-proof.log](cross-restart-proof.log) | **Proof D** 跨重启持久缓存与三发行目录完整性核验：重启切入 `v2.2.4` 自动加载 `9/256 cached`、重启前 `800×480` 图片 `0.815s` 命中且新增 `.sve=0`、`SHA256SUMS` `v2.2.4=522/522` / `v2.2.3=521/521` / `v2.2.1=593/593`、`EDAC` 4/4 DIMMs `0/0 UE=0` |
