# 全新 Ubuntu 24.04 双路 MI50 部署 Qwen4-35B-A3B 手把手手册（v2.0.0）

这份手册面向全新安装 Ubuntu 24.04 LTS 的双卡 AMD Radeon Instinct MI50（16GB HBM2，`gfx906`）服务器，配合本仓库 `qwen4-35b-a3b` 分支（Release `v2.0.0` / 引擎发布 `x99-p18-q4lite-v2.0`），完成 **`Qwen4-35B-A3B UD-Q4_K_XL`**（`4×512K` 并发 + 官方 2026-12-07 MTP + 零显存 Own-Tower AVX2 CPU 视觉塔）从零部署到 7/7 线上验收。

参考硬件为华南 X99-AD3 主板、Xeon E5-2698B v3（16C32T，仅 AVX2）、64GB DDR3-1600 四通道、两张 AMD MI50 16GB HBM2（刷 Radeon Pro VII VBIOS `113-D1640600-104`，频顶 `1,700 MHz`）与 238.5GB NVMe SSD。其他双路 `gfx906` 16GB 主机满足显存、内存与磁盘底线后，均可按本文顺序部署。

---

## 0. 动手前必读：版本锁死与物理执行顺序

1. **四重版本与路径锁死（不要单独升级任意一环）**：
   - 上游引擎锁定 `Niko1221/Strata` `v0.2.18`（`6e38f588a`，避开 `v0.2.20+` 的 gfx906 回归 `#6838`）；
   - 构建与运行容器锁定 `mixa3607/rocm-gfx906:7.14-complete`（内置 Clang 23.0.0 与 `rocBLAS 5.5.0`）；主引擎按 `gfx906:sramecc+:xnack-` 编译（无 ECC 的消费级 Radeon VII 改传 `HIP_ARCH=gfx906:sramecc-:xnack-`），视觉二进制保持 `-DSTRATA_VISION_HIP_ARCHS=gfx906`；
   - 35B 专属 rocBLAS 调优表为 `q4lite-gfx906-rocblas-5.5.0.cd957402309.txt`，与 QFN 调优表物理隔离存放于 `$HOME/strata-data/tuning/`；
   - 视觉塔必须锁定 **Own-Tower AVX2 CPU 模式（`gpu: false, threads: 28, max_tokens: 1024`）**，占用 `0 MiB` 显存，保住 `10,240/10,240` 全专家 HBM2 驻留。
2. **唯一正确执行顺序**：
   - 先装 Docker、zstd、Node.js 22 LTS（§2），再跑 `--preflight`；
   - 先改 GRUB、停用 `sddm`、跑 `sudo --host` 并重启一次（§3），再以普通用户（不要加 `sudo`）依次跑 `--container`（§4）与 `--build`（§5）；
   - 等 §5 拉好源码并编译打包后，再在 §6 下载权重、切分 `trunk40`、打包 `pack-trunk40/` 与官方 1207 `mtp-rt-1207/`；
   - 模型齐备后在 §7 启动 `:8080` 引擎，最后在 §8–§9 装 Tailscale、`new-api`、`--services`、切换模型并跑 7/7 验收。
3. **与上一代 QFN（`main` 分支 `v1.5.0`）零干扰共存**：
   - `x99-p18-q4lite-v2.0` 独立发布在 `$HOME/strata-data/releases/x99-p18-q4lite-v2.0/`，**不会修改** `$HOME/strata-data/current`（QFN）与 `current-profile`；同一台机器可同时保留两套权重，用 `strata-q4lite.sh switch-to-q4lite` / `switch-to-qfn` 与 `switch_newapi_model.py` 一键互切。

---

## 1. 硬件核对与 BIOS 设置

### 1.1 最低硬件规格与核查命令

| 项目 | 建议规格 | 核查命令与注意点 |
| --- | --- | --- |
| GPU | 2 × AMD MI50 16GB HBM2（PCI ID `1002:66a1`，60 CU） | 实际显存以 `cat /sys/class/drm/card*/device/mem_info_vram_total` 为准（16GB 为 `17163091968` 字节） |
| PCIe 与 BAR0 | 两卡直连 PCIe 3.0 x16，开启 Above 4G Decoding 与 16GB BAR0 | 先查 `<BDF>`：`lspci -nn \| grep -i vega`；再执行 `sudo lspci -vv -s <BDF> \| grep -E 'LnkSta:\|Region 0'` 确认 `Speed 8GT/s, Width x16` 与 `Region 0 ... [size=16G]` |
| 主机内存 | ≥64GB 四通道（可用约 62 GiB） | 35B 线上运行（含 4 GiB 会话缓存 + 1.07 GiB CPU 视觉塔）仍余约 `10.4 GiB`（`MemAvailable`） |
| 磁盘空间 | 仅跑 35B 需可用 **≥80 GiB**；与 QFN 共存需 **≥150 GiB** | 35B 全量模型（`trunk40` 23G + Shard2 11G + 1207 MTP 2G + `mmproj` 0.9G）共约 `37 GiB`，加 ROCm 镜像 `~8 GiB` 与临时切分/编译空间。Ubuntu Server 默认 LVM 封顶 100G 时先扩满：`sudo lvextend -l +100%FREE /dev/ubuntu-vg/ubuntu-lv && sudo resize2fs /dev/ubuntu-vg/ubuntu-lv` |
| CPU | ≥16 核 32 线程（E5-2698B v3 仅 AVX2） | 视觉塔默认 `VISION_THREADS=28`（32 线程机器留 4 线程给宿主机；若你的 CPU 核心数不同，在 `q4lite-par4-512k.env` 中改为 `nproc - 4`） |

### 1.2 BIOS 与 X99 平台确认项

- 开启 **Above 4G Decoding / Re-Size BAR**，关闭 **PCIe ASPM**。
- 若曾出现 ECC 坏页，在 `/etc/default/grub` 的双引号内使用三反斜杠写法 `memmap=64K\\\$0x<64K对齐地址>`（详见 `host/grub-dual-mi50.example`），更新后用 `grep memmap /boot/grub/grub.cfg` 核对字面。

---

## 2. 安装宿主机基础软件与复现包预检

### 2.1 安装基础包、Docker 与 Node.js 22 LTS

```bash
sudo apt-get update
sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 pciutils \
  python3 python3-venv python3-pip python3-numpy docker.io
sudo usermod -aG docker,video,render "$USER"

# 安装 Node.js 22 LTS（>=22.5，供 x99-api-tap 内置 node:sqlite 使用；勿用 nvm）
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
/usr/bin/node --version
```

执行完后**重新登录一次终端**，让 `docker`/`video`/`render` 组权限生效。

### 2.2 获取本分支、校验 SHA256 与运行预检

```bash
git clone -b qwen4-35b-a3b https://github.com/LianHe-BI/dual-mi50-strata-x99.git ~/dual-mi50-strata-x99
cd ~/dual-mi50-strata-x99
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight
```

---

## 3. 宿主机内核参数、无头化与双卡温控护栏

1. **编辑 GRUB**：打开 `/etc/default/grub`，在 `GRUB_CMDLINE_LINUX_DEFAULT` 中加入 `intel_iommu=off pcie_aspm=off`，然后执行：
   ```bash
   sudo update-grub
   ```
2. **禁用桌面显示管理器释放显存**（桌面版 Ubuntu 必做，不要加 `--now` 以免中断当前图形终端）：
   ```bash
   sudo systemctl set-default multi-user.target
   sudo systemctl disable sddm.service gdm.service cups.service avahi-daemon.service bluetooth.service 2>/dev/null || true
   sudo systemctl mask sddm.service 2>/dev/null || true
   ```
3. **安装宿主机 sysctl、journald 与 MI50 60 秒温控功耗守护**（默认双卡 `180W/180W` + `pwm1=255`，老卡硅脂老化需单独限 `170W` 时按 `unique_id` 修改 `/etc/mi50-guard.conf`）：
   ```bash
   cd ~/dual-mi50-strata-x99
   sudo bash ./install-fresh-ubuntu.sh --host
   sudo reboot
   ```

重启重新登录后，检查双卡空载显存应约 `10–25 MiB`、`pwm1=255`、`power1_cap=180000000`。

---

## 4. 初始化 ROCm 7.14 容器与运行目录（普通用户执行，勿加 sudo）

```bash
cd ~/dual-mi50-strata-x99
bash ./install-fresh-ubuntu.sh --container
```

该步骤会拉取固定镜像 `mixa3607/rocm-gfx906:7.14-complete`、创建持久容器 `strata-run`（挂载 `$HOME/strata-data -> /data`、`--ulimit memlock=-1`），并安装容器内 `/data/pylibs` Python 依赖。

---

## 5. 编译并打包 `x99-p18-q4lite-v2.0`（普通用户执行，勿加 sudo）

```bash
cd ~/dual-mi50-strata-x99
bash ./install-fresh-ubuntu.sh --build
```

该步骤自动完成：
1. 克隆 `Niko1221/Strata` 并切到固定提交 `6e38f588a`（`v0.2.18`）；
2. 应用 `strata/patches/x99-p18-q4lite-v2.0.patch`（含全量 B1–B18 `gfx906` 内核、`Q6_K Down v2`、1M 上下文告警修复与 Qwen4 tokenizer/chat-template 兼容）；
3. 在隔离构建容器内分别编译 `strata-x99-q4lite`（`gfx906:sramecc+:xnack-`）与 `strata-vision-x99-hip`（`gfx906`）；
4. 打包至 `$HOME/strata-data/releases/x99-p18-q4lite-v2.0/`、复制 `q4lite-gfx906-rocblas-5.5.0.cd957402309.txt` 至 `$HOME/strata-data/tuning/` 并验证发布目录 `SHA256SUMS`。

*(若你的显卡是无 ECC 的消费级 Radeon VII，执行前加 `HIP_ARCH=gfx906:sramecc-:xnack-`；若内存紧张可加 `JOBS=2`。)*

---

## 6. 下载 Qwen4-35B-A3B 权重、校验 SHA-256 并打包运行件

创建模型目录并把仓库附带的专家热力分布文件复制进去：

```bash
MODEL_DIR="$HOME/strata-data/models/qwen4-35b-a3b"
mkdir -p "$MODEL_DIR"
cp ~/dual-mi50-strata-x99/strata/tuning/expert-profile-q4lite.bin "$MODEL_DIR/"
```

### 6.1 下载 4 个外部权重文件（均来自 Hugging Face `unsloth/Qwen4-35B-A3B-GGUF`）

国内网络可加 `HF_ENDPOINT=https://hf-mirror.com`。目标文件全部放在 `$MODEL_DIR/`：

| 本地文件名 | 上游路径 | 大小 | 核验 SHA-256（前/全段） |
| --- | --- | ---: | --- |
| `Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf` | `UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00001-of-00002.gguf` | `~23 GiB` | 用于切出 `trunk40`（切完后原分片 1 可删） |
| `Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf` | `UD-Q4_K_XL/Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf` | `~11 GiB` | PLE 分片，线上运行需保留 |
| `mtp-Qwen4-35B-A3B-Q8_0-1207.gguf` | `mtp-Qwen4-35B-A3B-Q8_0.gguf`（**2026-12-07 官方更新版**，Unsloth Discussion #66） | `2,006,805,984 B` | `09ee7bbed8eb6e8108c4d5eadbfb34f24e899a74ebae65a6675e7b0d660d7cf6` |
| `mmproj-BF16.gguf` | `mmproj-BF16.gguf` | `902,822,144 B` | `db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e` |

下载完成后务必校验 `mtp-Qwen4-35B-A3B-Q8_0-1207.gguf` 与 `mmproj-BF16.gguf` 的 SHA-256（旧版 12-06 MTP 的 SHA 是 `397b01d2...`，接收率显著偏低，**不要误用旧版**）：

```bash
sha256sum "$MODEL_DIR/mtp-Qwen4-35B-A3B-Q8_0-1207.gguf" "$MODEL_DIR/mmproj-BF16.gguf"
```

### 6.2 准备 `trunk40`、`pack-trunk40/` 与 `mtp-rt-1207/`

1. **生成 `qwen4-35b-a3b-ud-q4_k_xl-trunk40.gguf` 与 `pack-trunk40/`**：
   使用 `$HOME/strata-0218-q4lite/terminal/tools/` 下的 Strata 工具链：
   - 若直接下载到的分片 1 已含 40 层主干（且分片 2 为 PLE），可将分片 1 直接命名为 `qwen4-35b-a3b-ud-q4_k_xl-trunk40.gguf`（或按上游 `split_trunk` 工具切出纯 40 层主干），并用 `iq_pack.py` 生成轻量目录 `pack-trunk40/`（含 `conversions.json`、`dense.bin`、`index.txt`、`native_experts.txt`、`tokenizer/`，无需冗余 `experts.bin`）。
2. **打包官方 2026-12-07 MTP 至 `mtp-rt-1207/`**：
   ```bash
   # 使用装有 numpy 的 Python 环境（如系统 python3-numpy 或专用 venv）
   python3 "$HOME/strata-0218-q4lite/terminal/tools/mtp_qwen4_rt.py" \
     "$MODEL_DIR/mtp-Qwen4-35B-A3B-Q8_0-1207.gguf" \
     "$MODEL_DIR/mtp-rt-1207"
   # 拷贝 draft_vocab.bin（来自 Strata terminal/data/draft_vocab.bin）
   cp "$HOME/strata-0218-q4lite/terminal/data/draft_vocab.bin" "$MODEL_DIR/mtp-rt-1207/draft_vocab.bin"
   ```
   打包后校验权重摘要：
   - `mtp-rt-1207/dense.bin`（`1,148,401,664 B`）：`876a6291a2c18b5e6c4bfc6183ca01be55c865714ad838b856aa366612ece9fa`
   - `mtp-rt-1207/experts.bin`（`855,638,016 B`）：`ce12b1ecc17ca63297eaa2c10a1a64da1393767c07b9e0d59899ddf6638ed512`

---

## 7. 启动 35B 推理引擎（`:8080`，4×512K + AVX2 CPU 视觉）

先确认 `strata-q4lite.sh` 所在位置并拉起引擎：

```bash
REL="$HOME/strata-data/releases/x99-p18-q4lite-v2.0"
"$REL/scripts/strata-q4lite.sh" switch-to-q4lite q4lite-par4-512k
```

确认 `/health` 与关键日志全部正常：

```bash
curl -sS http://127.0.0.1:8080/health
# 期望返回：
# {"status": "ok", "max_context": 524288, "model": "qwen4-35b-a3b", "images": true, "loaded": true, "service": "strata"}

"$REL/scripts/strata-q4lite.sh" status
```

核查 `$HOME/strata-data/strata-q4lite-par4-512k.log` 末尾本次启动记录：
- `10240 resident experts`（100% 全驻留）
- `CUDA0 keeps its own prompt buffers ...: no loan`
- `247 MiB` / `355 MiB` VRAM free
- `trained context of 262144` 出现 **0 次**

> 说明：如本机两张卡的 PCIe 槽位风道不同，可在 `$REL/profiles/q4lite-par4-512k.env` 中调整 `GPU_A` / `GPU_B`（默认 `0` / `1`）及 `VISION_THREADS`（默认 `28`，建议 `nproc - 4`）。

---

## 8. 安装网关、防僵尸代理、只读监控与防火墙收口

### 8.1 安装 Tailscale 与 `new-api` 二进制

1. 按官方文档安装并登录 Tailscale，获取本机虚拟内网地址 `tailscale ip -4`（下文记为 `<TAILSCALE_IP>`）。
2. 从 [QuantumNous/new-api](https://github.com/QuantumNous/new-api/releases/tag/v1.0.0-rc.51) 下载 `new-api` Linux amd64 二进制（SHA-256 `a42f4559790021ffec8a609182cf142b430f822cf420270105422c800c519157`），放到 `$HOME/services/new-api/new-api` 并 `chmod +x`。

### 8.2 部署常驻服务并配置防火墙

```bash
cd ~/dual-mi50-strata-x99
sudo MONITOR_BIND="$(tailscale ip -4)" bash ./install-fresh-ubuntu.sh --services

# 防火墙收口：禁止公网直连 :3000 / :3001 / :8090，仅放行 Tailscale 虚拟网卡 tailscale0
sudo ufw allow in on tailscale0 to any port 3000 proto tcp
sudo ufw allow in on tailscale0 to any port 8090 proto tcp
sudo ufw deny 3000/tcp
sudo ufw deny 3001/tcp
sudo ufw deny 8090/tcp
```

### 8.3 配置 New API Channel #1（或从 QFN 平滑切换）

- **全新安装**：通过 Tailscale 访问 `http://<TAILSCALE_IP>:3000` 完成 New API 初始化后，添加一个 OpenAI 兼容渠道（Channel #1）：
  - 名称：`x99-Strata-Qwen4-35B-A3B`
  - Base URL：`http://127.0.0.1:8080`
  - 模型：`qwen4-35b-a3b`
  - 在系统设置中将 `qwen4-35b-a3b` 定价设为 `0`（避免消耗用户额度）。
- **已有 QFN 渠道一键切换（同步改 `channels` + `abilities` + `ModelPrice` + `SystemName`）**：
  ```bash
  python3 "$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/switch_newapi_model.py" --to-35b
  ```
  > 踩坑提醒：不要不停服直接改活 SQLite，更不要只改 `channels.models` 漏改 `abilities` 表（New API 实际按 `abilities` 路由，漏改会直接 503）。`switch_newapi_model.py` 会自动停服、备份 `one-api.db` 至 `$HOME/strata-data/backups/`、原子更新三张表再重启。

---

## 9. 7/7 全链路强断言验收与双模型一键回滚

### 9.1 运行 7/7 线上验收

```bash
# 不带参数校验 :8080 / 视觉 / :3000 /api/status / :8090 / 护栏；传入一枚有效 sk-... 令牌可额外验证 :3000 鉴权转发
python3 "$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/verify_q4lite_v2_prod.py" [可选_API_KEY]
```

全部通过会输出 `ALL_CHECKS_PASSED`，逐项断言：
1. `:8080/health` 返回 `model=qwen4-35b-a3b, max_context=524288, images=true, loaded=true`；
2. `:8080` 直连短文本对话正常；
3. `64×64` 红色 PNG 识图返回 `red`；
4. `800×480` 实图（如 `$HOME/strata-data/vision-test-800.png` 存在）中文识图正常；
5. `:3000`（`x99-api-tap → new-api → Strata`）状态与鉴权对话正常；
6. `:8090/api/snapshot`（自动识别 Tailscale 绑定地址）在线且模型一致；
7. 视觉调用前后双卡显存增量 `<= 16 MiB`（实测 `0 MiB`），引擎本次启动日志满足 `10240` 全驻留、`no loan`、`0× 262144 warning`、`0 KV OVERFLOW`、`0 nonfinite`；若主机同时装有 QFN，自动验证 QFN 回滚链完好。

### 9.2 双模型一键回滚（仅适用于与 QFN `v1.5.0` 共存主机）

```bash
# 1. 引擎回切 QFN (tier-d-par2)
"$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/strata-q4lite.sh" switch-to-qfn tier-d-par2
# 2. New API 渠道与路由表回切 qwen3.8-flash-next
python3 "$HOME/strata-data/releases/x99-p18-q4lite-v2.0/scripts/switch_newapi_model.py" --to-qfn
```
