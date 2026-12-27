# v2.2.5 原始实测证据清点（`docs/evidence-v2.2.5/`）

> 导航：[返回总目录](../../README.md) ｜ [v2.2.5 验收报告](../v2.2.5.md) ｜ [v2.2.4 原始证据](../evidence-v2.2.4/README.md) ｜ [v2.2.3 原始证据](../evidence-v2.2.3/README.md)

本目录归档 `v2.2.5` 离线文档路由边车 `x99-doc-router` 在参考机 `x99-ts` 上生成的 **5 份脱敏原始输出日志**（已将本地用户名路径替换为 `/home/<USER>`、去除 ANSI 颜色转义，并隐去作为内部基准的 13 页未公开学术稿件文件名与问答原文，未改动任何数值、耗时、校验和或测试状态），用于支撑 [v2.2.5 发布与验收报告](../v2.2.5.md) 中的全部增量结论。

> 历史继承说明：`v2.2.5` 未改动任何 Strata C++/HIP 引擎源码、二进制与 Python 推理服务端（参考机现役 `x99-p18-q4lite-v2.2.4` 保持 `SHA256SUMS 522/522 OK` 与二进制 `7ef580af5b1cde888a06c7def28523eb0e17c70c023b7acfb186cb0602de7ba1` 未变）。视觉非阻塞与持久 `.sve` 缓存证据保留在 [docs/evidence-v2.2.4/](../evidence-v2.2.4/README.md)；并发借槽回填、PM961 限速与 `k8v4` 对照证据保留在 [docs/evidence-v2.2.3/](../evidence-v2.2.3/README.md)；Wave 1–5 同温基准与 `350K` 回读原始日志保留在 [docs/evidence-v2.2.1/](../evidence-v2.2.1/)。

## 文件清点表

| 文件 | 覆盖范围与核心结论 |
| :--- | :--- |
| [airgapped-20of20-dual-v225.log](airgapped-20of20-dual-v225.log) | 2026-12-27 同步后在 `x99-ts` 实跑的双套 4-API 断网单测逐字输出：默认模式 **`20/20 PASS`** + 零预置文件强制自包含模式 **`20/20 PASS`**，`0` `foreign PdfBitmap` 告警、`0` 外网探测 |
| [license-and-disk-audit-v225.log](license-and-disk-audit-v225.log) | `.venv` 全量 **49 个非强传染协议包**清单（`0` AGPL / `0` GPL / `0` LGPL / `0` Artifex / `0` Qt5 / `0` PyTorch，含 `certifi`/`tqdm` 文件级 MPL-2.0）、7 份 Apache-2.0 ONNX `MANIFEST.json` SHA-256 逐一核验（`182.59 MiB`）、`69/69` `RouterThresholds` 三端键值一致（`pdf_max_pages: null`）、磁盘占用（`455 + 183 = 638 MiB`）、冷启空闲 `/health`（`113.4 MiB`）与脱敏 systemd 安全配置 |
| [permissive-pdf-3way-ablation-v225.log](permissive-pdf-3way-ablation-v225.log) | 卸载 `PyMuPDF` 前在同机录得的三路对照消融（`pymupdf` vs `pdfplumber` vs `pypdfium2`）：13 页学术 PDF 纯解析 `654.9 ms`（`3.31×/3.54×`）、隔离 RSS `+10.9 MiB`（`26.7×`）、三线表 `8/11/10` 行与未截断 `14/14` vs `13/14` 问答得分、中英双栏网格表 `21.0 ms`（`25.0×`）、破损 CMap `gib=0.3547` 回退、4 页扫描渲染/OCR 一致性（MAE `0.003–0.065/255`）及合成 3 页空间 PDF 逐字问答 |
| [live-e2e-and-landscape-10of10-v225.log](live-e2e-and-landscape-10of10-v225.log) | 实机 `:8095` 10 张高分自然风景照零误判（**`10/10 direct_vlm`**，热态 `721.1–827.6 ms`）、`:3000` SSE 实弹（3 页 `1.93 → 0.81 s`，13 页 `37.50 → 5.96 s`），以及 2026-12-27 加固后实测：`/stats` 生效预算、持续压测三引擎热态 RSS `906.9 MiB` / cgroup 峰值 `1,281.0 MiB`（`oom=0`；新鲜进程 `590.7–597.1 MiB`）、4 线程公平锁（3 小包 `≤ 55.6 ms` 全先于 200 页 `316.7 ms`）、505 页稀疏 PDF 截断对话（非流式 `12.23 s` / SSE `0.84 s`，Qwen4 准确指明 501–505 页缺失）、25 图 PDF 保留 `16/25`（`0` 悬空锚点）与 13 页学术 PDF 非回归（热态 `2,940.1 ms` / 缓存 `2.8 ms`） |
| [v224-nonregression-and-edac-v225.log](v224-nonregression-and-edac-v225.log) | `v2.2.4` 零回归证明（`SHA256SUMS 522/522 OK`、二进制 SHA-256、`:8080/health`、`:3009/maintenance` 关闭、5/5 systemd 服务 `active`）、New API Channel 1/2 元数据隔离、参考机硬件 `EDAC` 精确计数（**`4/4 DIMMs 0/0, ce_noinfo=0, UE=0`**）与 **`14/14`** `x99-doc-router` 服务文件三路逐字节 SHA-256 一致证明 |
