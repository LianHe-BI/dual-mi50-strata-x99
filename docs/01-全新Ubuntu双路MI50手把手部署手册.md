# 全新 Ubuntu 24.04 双路 MI50 推理服务部署手册

这份手册面向一台刚装好 Ubuntu 24.04 LTS 的双卡 AMD Radeon Instinct MI50（16GB HBM2，gfx906）服务器，配合复现包 `dual-mi50-strata-repro-v1.0.1.tar.zst`（或直接克隆仓库），从宿主机初始化、功耗散热护栏、ROCm 容器、Strata 引擎源码构建、双档位运维切换到网关、防僵尸代理与只读监控面板，给出完整可执行的部署步骤和验收标准。

参考硬件环境为华南 X99-AD3 主板、Xeon E5-2698B v3（16C32T）、64GB DDR3-1600 四通道内存、两张 AMD Vega 20 16GB HBM2（MI50 / Radeon Pro VII，VBIOS `113-D1640600-104`）和 238GB NVMe SSD。其他双路 gfx906 16GB 平台只要满足显存、内存与磁盘底线，可按同样步骤部署。

---

## 1. 硬件核对与 BIOS 设置

在装完系统后、动手部署前，先逐项核实以下条件。

### 1.1 最低硬件规格与识别注意点

| 项目 | 建议规格 | 核查命令与注意点 |
| --- | --- | --- |
| GPU | 2 × AMD MI50 16GB HBM2（PCI ID `1002:66a1`，60 CU） | `lspci -nn \| grep -i vega` 常把 `1002:66a1` 统一标成 `MI50 32GB`，实际显存以 `cat /sys/class/drm/card*/device/mem_info_vram_total` 为准（16GB 对应 `17163091968` 字节） |
| PCIe 与 BAR | 两卡均直连 PCIe 3.0 x16，开启 Above 4G Decoding 与全显存 BAR | `lspci -vv -s <BDF> \| grep -E 'LnkSta:|Region 0'`，确认 `Speed 8GT/s, Width x16` 且 `Region 0` 大小为 `16G` |
| 主机内存 | ≥64GB 四通道（可用约 62 GiB） | 双并发档位 `tier-d-par2` 常驻锁页内存约 `47.3 GiB`；内存小于 64GB 时仅适合单并发或更小常驻预算 |
| 系统盘 / NVMe | 空闲空间 ≥150 GiB | `Qwen3.8-Flash-Next IQ3_S` 含视觉塔与 MTP 约占 `81 GiB`，另需预留 `24 GiB` 给 `O_DIRECT` 会话溢写层、`~8 GiB` 给 ROCm 镜像及 `~5 GiB` 临时编译空间 |
| CPU | 16 核及以上纯大核（如 E5-2698B v3 仅支持 AVX2） | 不要在 Haswell-EP 平台直接运行依赖 AVX-512 的第三方预编译程序，否则会触发 `SIGILL` |

### 1.2 BIOS 与 X99 平台确认项

- **开启 Above 4G Decoding / Re-Size BAR**：确保双卡 16GB BAR0 完整映射。
- **关闭主动电源管理（ASPM）**：在 BIOS 与内核参数两端关闭 PCIe ASPM，防止双卡满载切换功耗状态时链路掉线。
- **UEFI 引导与坏页隔离**：如后续 `dmesg` 反复报告同一物理页帧的 ECC 软下线（例如 `RAS: Soft-offlining pfn 0x9d0eb6`），在 UEFI 模式下不要依赖 `GRUB_BADRAM`，应改用内核参数 `memmap=64K\$0x<对齐地址>` 隔离坏页。
- **避免残留自动刷机文件**：如果曾用 UEFI Shell 刷过 X99 鸡血 BIOS，刷完后把 `/boot/efi/` 根目录下的 `startup.nsh`、`.efi` 和固件文件移出 ESP 分区，防止误入 Shell 重新触发刷写。

---

## 2. 解压复现包与预检

将复现包复制到目标服务器并校验完整性：

```bash
mkdir -p ~/repro && cd ~/repro
tar --zstd -xf dual-mi50-strata-repro-v1.0.tar.zst
cd dual-mi50-strata-repro-v1.0
sha256sum -c SHA256SUMS
```

复现包内提供分阶段脚本 `install-fresh-ubuntu.sh`，所有步骤均支持先加 `--dry-run` 预演，也支持按需逐段执行。先跑一次硬件和系统预检：

```bash
bash ./install-fresh-ubuntu.sh --preflight
```

该步骤只读检查系统版本、双卡 PCIe/VRAM、`/dev/kfd`、内存总量、根分区余量、Docker、Node.js 与 Python 3 版本，不做任何修改。

---

## 3. Ubuntu 24.04 宿主机初始化

### 3.1 基础软件与权限

安装构建和运行所需的宿主机软件（Docker、Python 3 + venv + numpy、zstd、util-linux 等）：

```bash
sudo apt-get update
sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 \
  python3 python3-venv python3-pip python3-numpy docker.io
sudo usermod -aG docker,video,render "$USER"
```

安装 **Node.js 22.x LTS（必须 `>= 22.5`）**：Ubuntu 24.04 官方源 `apt install nodejs` 默认只有 `v18.19`，不包含 `x99-api-tap` 所依赖的内置模块 `node:sqlite`，启动代理会直接报错退出。推荐通过 NodeSource 安装 Node 22：

```bash
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
node --version   # 确认输出 >= v22.5.0
```

完成后重新登录一次终端，使 `docker`/`video`/`render` 组权限生效。

### 3.2 内核启动参数、内存与日志配置

1. **内核启动参数**：在 `/etc/default/grub` 的 `GRUB_CMDLINE_LINUX_DEFAULT` 中加入 `intel_iommu=off pcie_aspm=off`（参见 `host/grub-dual-mi50.example`），然后执行：

   ```bash
   sudo update-grub
   ```

   参考机在开启 VT-d 与 ASPM 时出现过 40k 长预填充黑屏挂死，关闭这两项并配合功耗/风扇护栏后不再复现。修改 GRUB 后需要重启一次生效。

2. **无头化释放显存与后台精简**：如果安装了桌面版 Ubuntu（含 `sddm`/`gdm`/`Xorg`），推理服务器应切为命令行启动，避免桌面进程占用 `120+ MiB` 显存与 DRM 句柄：

   ```bash
   sudo systemctl set-default multi-user.target
   sudo systemctl disable --now sddm.service gdm.service cups.service cups-browsed.service avahi-daemon.service bluetooth.service ModemManager.service 2>/dev/null || true
   ```

3. **虚拟机内存倾向、异常自恢复与日志限容**（也可直接运行 `sudo bash ./install-fresh-ubuntu.sh --host` 自动写入）：

   ```bash
   sudo install -m 644 host/99-mi50-vm.conf /etc/sysctl.d/99-mi50-vm.conf
   sudo install -m 644 host/99-autoreboot.conf /etc/sysctl.d/99-autoreboot.conf
   sudo sysctl --system

   sudo mkdir -p /etc/systemd/journald.conf.d
   sudo install -m 644 host/99-journald-size.conf /etc/systemd/journald.conf.d/99-journald-size.conf
   sudo systemctl restart systemd-journald
   ```

   `99-mi50-vm.conf` 将 `vm.swappiness` 从默认的 `60` 降到 `10`，减少 64GB 宿主机把常驻权重换出到 NVMe 的概率。同时建议配置 `4 GiB` swapfile 作为兜底，不必开到 12 GiB 以上浪费系统盘。

---

## 4. 双卡 MI50 功耗墙与风扇守护（必须先配）

MI50 为服务器涡轮/被动风道卡，且 `amdgpu` 驱动在推理进程退出或 Xorg 释放句柄时会把功耗墙和风扇转速重置回默认值。一旦满载长预填充时结温逼近 `107°C`，会直接触发固件挂死黑屏。

复现包中的 `host/mi50-thermal-guard.sh` 按芯片唯一编号 `unique_id` 绑定功耗上限，不受 PCIe 槽位互换或 `card0`/`card1` 编号漂移影响，同时锁定 `pwm1_enable=1` 和 `pwm1=255` 满速风扇，由 `mi50-guard.timer` 每 60 秒重申一次。

### 4.1 查看本机两张卡的 `unique_id`

```bash
for c in /sys/class/drm/card*/device; do
  [ -r "$c/unique_id" ] && echo "$(basename "$(dirname "$c")"): unique_id=$(cat "$c/unique_id")"
done
```

### 4.2 安装并配置守护服务

```bash
sudo install -m 755 host/mi50-thermal-guard.sh /usr/local/sbin/mi50-thermal-guard.sh
sudo install -m 644 host/mi50-guard.conf.example /etc/mi50-guard.conf
# 如两张卡散热条件不同（例如老卡硅脂老化），编辑 /etc/mi50-guard.conf 为对应 unique_id 设 170W，另一张保持默认 180W
sudo install -m 644 host/mi50-guard.service /etc/systemd/system/mi50-guard.service
sudo install -m 644 host/mi50-guard.timer /etc/systemd/system/mi50-guard.timer
sudo systemctl daemon-reload
sudo systemctl enable --now mi50-guard.timer
sudo systemctl start mi50-guard.service
```

验证两张卡的功耗上限与风扇读数：

```bash
for c in card0 card1; do
  hw=$(ls -d /sys/class/drm/$c/device/hwmon/hwmon* | head -n 1)
  echo "$c cap=$(($(cat $hw/power1_cap)/1000000))W pwm1=$(cat $hw/pwm1) junc=$(($(cat $hw/temp2_input)/1000))C"
done
```

预期每张卡显示设定的功耗上限（`170W` 或 `180W`）和 `pwm1=255`。如某张 MI50 的 VBIOS 上限低于 `180W`，可参考 `host/mi50-power.service.example` 配合 `upp` 调整 `SocketPowerLimitAc0`。

---

## 5. ROCm 运行容器、调优表与模型文件布局

推理引擎与视觉塔运行在独立的 Docker 容器 `strata-run` 内，避免宿主机装散装 ROCm 库造成版本冲突。

### 5.1 拉取固定 ROCm 镜像并初始化容器与数据目录

固定使用已验证的 gfx906 镜像 `mixa3607/rocm-gfx906:7.14-complete`（digest `sha256:622c025824d465faa0f5e59eea4f723845032011df273c3b11e25031965fc428`，内置 Clang 23.0.0 与 rocBLAS 5.5.0；不要随意升到更高大版本，否则会破坏 `gfx906-rocblas-5.5.0` 调优表兼容性）。

一键执行容器与数据目录初始化（默认数据目录为 `$HOME/strata-data`，可通过 `DATA_DIR` 覆盖）：

```bash
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
export STRATA_DIR="${STRATA_DIR:-$HOME/strata}"
bash ./host/bootstrap-container.sh
```

脚本会自动完成以下工作：
1. 拉取 `mixa3607/rocm-gfx906:7.14-complete`；
2. 创建常驻容器 `strata-run`（挂载 `/dev/kfd`、`/dev/dri`、`--group-add video`、`--ulimit memlock=-1:-1`、`--ipc=host`、`--network=host`、`--security-opt label=disable`、`$DATA_DIR:/data`、`$STRATA_DIR:/strata`）；
3. 复制复现包自带的 196 行 rocBLAS 调优表 `gfx906-rocblas-5.5.0.cd957402309.txt` 至 `$DATA_DIR/tuning/`、复制 `expert-profile.bin`（193 KiB）至 `$STRATA_DIR/data/`、复制 `strata_tokenizer.py` 至 `$DATA_DIR/pylibs/`；
4. 在容器内通过 pip 将 `pillow`、`regex`、`jinja2`、`markupsafe` 安装到 `$DATA_DIR/pylibs/`。

> 注意：`--ulimit memlock=-1:-1` 是必选项，否则引擎开启 `STRATA_HOST_MLOCK=1` 锁页 `~34 GiB` 权重时会失败。

### 5.2 下载模型权重并导出 `pack-coder/` 与 `mtp/rt/`（复现包不含大模型权重）

本复现包不包含约 `81 GiB` 的外部模型文件。最终需在 `$DATA_DIR` 下准备好以下目录结构：

```text
$DATA_DIR/
├── models/
│   ├── IQ3_S/
│   │   ├── Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf   # 54,817,524,224 B (~51.1 GiB)
│   │   └── Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf   # 28,800,138,432 B (~26.8 GiB)
│   └── vision/
│       └── mmproj-Qwen3.8-Flash-Next-BF16.gguf                    # 907,543,008 B (~866 MiB)
├── mtp/
│   └── rt/
│       ├── dense.bin (~111 MiB), dense.txt, draft_vocab.bin (~415 KiB), experts.bin (~675 MiB)
└── pack-coder/
    ├── conversions.json, dense.bin (~1.43 GiB), index.txt, native_experts.txt
    └── tokenizer/
```

#### 第一步：下载 GGUF 主权重与视觉投影权重

主模型分片与视觉投影均来自 `ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF`（Strata `v0.2.18` 锁定提交 `ed59f92082b1e93c0e96d60a8b11aab089b52f09`）：

- HuggingFace：<https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF>
- 国内镜像（HF Mirror）：<https://hf-mirror.com/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF>
- ModelScope（魔搭，同名同路径）：<https://www.modelscope.cn/models/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF>

三个文件的官方大小与 SHA-256 校验值（源自 Strata `v0.2.18` `terminal/setup.py`）：

| 文件 | 目标路径 | 字节数 | SHA-256 |
| --- | --- | ---: | --- |
| `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf` | `$DATA_DIR/models/IQ3_S/` | `54,817,524,224` | `4c1eb2ceb4915e1192f4f386021897bde56a97f40a0bb78bb86465e0f7d2aca3` |
| `Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf` | `$DATA_DIR/models/IQ3_S/` | `28,800,138,432` | `316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113` |
| `mmproj-Qwen3.8-Flash-Next-BF16.gguf` | `$DATA_DIR/models/vision/` | `907,543,008` | `b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0` |

下载示例（可按网络情况将 `BASE_URL` 替换为 `https://hf-mirror.com/...` 或 `https://www.modelscope.cn/models/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/master`）：

```bash
BASE_URL="https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/ed59f92082b1e93c0e96d60a8b11aab089b52f09"
mkdir -p "$DATA_DIR/models/IQ3_S" "$DATA_DIR/models/vision"
curl -fL -C - -o "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf" "$BASE_URL/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf"
curl -fL -C - -o "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf" "$BASE_URL/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf"
curl -fL -C - -o "$DATA_DIR/models/vision/mmproj-Qwen3.8-Flash-Next-BF16.gguf" "$BASE_URL/mmproj-Qwen3.8-Flash-Next-BF16.gguf"
```

#### 第二步：用 Strata 自带工具导出 `$DATA_DIR/pack-coder/` 与 `$DATA_DIR/mtp/rt/`

`pack-coder/` 和 `mtp/rt/` **不是**从模型站直接下载的同名文件夹，而是由 Strata `v0.2.18` 仓库自带的 Python 工具生成的（先完成 §6.1 拉取 `$REPO_DIR`；宿主机仅需 §3.1 已装的 `python3-numpy`，工具自带 `strata_gguf.py`，无需另装 `gguf` 包）：

1. **生成 `$DATA_DIR/pack-coder/`（约十几秒，不加 `--experts-bin`）**：

   ```bash
   python3 "$REPO_DIR/terminal/tools/iq_pack.py" \
     --gguf "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf" \
     --out "$DATA_DIR/pack-coder"
   ```

   该命令导出 `conversions.json`、`dense.bin`（~1.43 GiB）、`index.txt`、`native_experts.txt` 与 `tokenizer/`。**不要**加 `--experts-bin`，引擎在 E1（`--mmap-experts` + `--resident-budget-gib 40`）模式下直接映射 `IQ3_S` GGUF 分片，可省下约 `47 GiB` 磁盘空间。

2. **按需抓取并打包 `$DATA_DIR/mtp/rt/`（仅拉 ~5 GB MTP 张量，无需下载 360 GB 完整 BF16 权重）**：

   GSQ-RCO GGUF 不含 MTP 投机解码头，Strata 自带的 `mtp_fetch.py` 通过 HTTP Range 从官方 `Qwen/Qwen3.8-Flash-Next`（固定提交 `de4b8e4d43b917e7706784d8bb445c9af86a3540`）仅抓取 31 个 `mtp.*` 张量并逐个校验 SHA-256。国内网络可在命令前加 `HF_ENDPOINT=https://hf-mirror.com` 或 `STRATA_SOURCE=modelscope`：

   ```bash
   # 1) 抓取 31 个 BF16 mtp.* 张量（~5 GB）并校验 SHA-256
   #    国内可选前缀：HF_ENDPOINT=https://hf-mirror.com 或 STRATA_SOURCE=modelscope
   python3 "$REPO_DIR/terminal/tools/mtp_fetch.py" fetch --out "$DATA_DIR/mtp"
   python3 "$REPO_DIR/terminal/tools/mtp_fetch.py" verify --out "$DATA_DIR/mtp"

   # 2) 将 MTP 专家量化打包为 mtp-q2_0.gguf（~889 MiB）
   python3 "$REPO_DIR/terminal/tools/mtp_pack.py" \
     --src "$DATA_DIR/mtp" --experts q2_0 --out "$DATA_DIR/mtp/mtp-q2_0.gguf"

   # 3) 转换为引擎运行时布局 mtp/rt/{dense.bin, dense.txt, experts.bin}（~787 MiB）
   python3 "$REPO_DIR/terminal/tools/mtp_rt.py" \
     --gguf "$DATA_DIR/mtp/mtp-q2_0.gguf" --out "$DATA_DIR/mtp/rt"

   # 4) 复制含中日韩词表的默认 draft_vocab.bin（Strata 仓库自带；仅英文代码可改用 draft_vocab_en.bin）
   cp -p "$REPO_DIR/terminal/data/draft_vocab.bin" "$DATA_DIR/mtp/rt/draft_vocab.bin"
   ```

   确认 `$DATA_DIR/mtp/rt/{dense.bin,dense.txt,draft_vocab.bin,experts.bin}` 齐全后，可按需删除 `$DATA_DIR/mtp/` 下的中间 BF16 裸张量文件与 `mtp-q2_0.gguf`，回收约 `6 GiB` 磁盘空间。

---

## 6. 从源码复现编译与版本化打包

复现包内已归档完整的 18 个提交补丁 `strata/patches/x99-p12-full-v1.0.patch`，基线锁定 Strata 上游 `v0.2.18`（commit `6e38f588a`，避开后续版本 `v0.2.20`–`v0.2.22` 的 gfx906 回归 `#6838`）。

### 6.1 拉取基线源码并应用全量补丁

```bash
export REPO_DIR="$HOME/strata-0218"
git clone https://github.com/Niko1221/Strata.git "$REPO_DIR"
git -C "$REPO_DIR" checkout -b x99-p12-full 6e38f588a
git -C "$REPO_DIR" -c user.name=repro -c user.email=repro@localhost am --keep-cr "$(pwd)/strata/patches/x99-p12-full-v1.0.patch"
git -C "$REPO_DIR" -c user.name=repro -c user.email=repro@localhost tag -fa x99-p12-v1.0 -m "x99 P12 Full v1.0"
```

> 说明：显式传入 `-c user.name=repro -c user.email=repro@localhost`，确保全新 Ubuntu 在未配置 `~/.gitconfig` 时不会因缺少 committer/tagger 身份而中止；`--keep-cr` 用于保留上游 `native_bf16.cu` 中既有的 1 处 CRLF 行尾，防止 `git am` 默认剥离 `\r` 导致补丁上下文失配。

如果本地已有 `strata` 镜像仓库，替换上面的 clone URL 即可。校验应用后的提交树：

```bash
git -C "$REPO_DIR" log --oneline -n 5
```

顶端两笔提交应为 `#6936` 超预算直通 NVMe 溢写补丁和 `x99-pack` 脚本入仓提交。

### 6.2 准备独立构建工具并编译全套产物

编译在一次性构建容器内执行，不污染生产容器 `strata-run`。先在宿主机使用系统 Python（优先 `/usr/bin/python3`，避免 conda/uv 环境引发解释器耦合；同时构建脚本内部已自动通配 `python*/site-packages/{cmake,ninja}/data/bin`）准备独立的 `cmake` 和 `ninja` 虚拟环境：

```bash
export BUILD_TOOLS="$HOME/strata-build-tools"
HOST_PY="/usr/bin/python3"; [ -x "$HOST_PY" ] || HOST_PY="python3"
"$HOST_PY" -m venv "$BUILD_TOOLS"
"$BUILD_TOOLS/bin/pip" install --upgrade cmake ninja
```

随后运行仓库内的构建脚本（空闲机器可用 `JOBS=8`，如果推理引擎已在运行、可用内存紧张则降为 `JOBS=3`）：

```bash
JOBS=8 RUN_ASAN_TESTS=1 CLEAN_BUILD=1 \
  BUILD_TOOLS="$BUILD_TOOLS" \
  bash "$REPO_DIR/x99-pack/scripts/build-x99-p12.sh"
```

构建脚本会按顺序执行 4 步：
1. 以 `-std=c++20 -fsanitize=address,undefined` 编译并运行 4 套会话缓存单元测试（参考实测 `13,980 / 13,980` 项检查通过，0 泄漏、0 错误）；
2. 编译 gfx906 Release 版主引擎 `strata-x99-p12-full` 与位级校验程序 `qsa_prompt_attn_parity`；
3. 编译 gfx906 Release 版 HIP 视觉塔 `strata-vision-x99-hip`；
4. 检查 `ldd` 确认均已链接 `libamdhip64` 和 `librocblas`，随后清理 `build-906-full` 等临时编译目录，释放约 4 GiB 磁盘空间。

### 6.3 打包版本化发布目录并建立原子软链

```bash
DATA_DIR="$DATA_DIR" bash "$REPO_DIR/x99-pack/scripts/package-x99-p12.sh"
cd "$DATA_DIR/releases/x99-p12-v1.0" && sha256sum -c SHA256SUMS
```

该步骤生成 `$DATA_DIR/releases/x99-p12-v1.0/`（含 `bin/`、`serve/`、`profiles/`、`scripts/`、`pylibs-lock.txt`、`manifest.json`、`SHA256SUMS`）、约 11 MiB 的离线归档包 `x99-p12-v1.0-bundle.tar.zst`，并原子更新软链 `$DATA_DIR/current -> releases/x99-p12-v1.0`。

---

## 7. MI50 实机自检、双档位选型与启动

### 7.1 GPU 算子位级自检（需在引擎未启动时运行）

```bash
docker exec strata-run /data/current/bin/qsa_prompt_attn_parity
```

预期 3 组 shape 全部 `PASS`，末行输出 `FAILURES: 0`（相对 FP64 误差在 `1.77e-6` 到 `2.34e-6` 之间）。

### 7.2 双档位参数对照

| 维度 | `tier-d-par2`（双并发日常推荐） | `tier-c-solo`（单人高吞吐） |
| --- | --- | --- |
| 并发数 `parallel` | `2`（`--batch-mtp --batch-groups auto` + `STRATA_PIPED_MTP=1` + `STRATA_PW_WITH_BATCH=1`） | `1` |
| 排队上限 / 超时 | `MAX_QUEUE=6` / `QUEUE_TIMEOUT=360s` | `MAX_QUEUE=2` / `QUEUE_TIMEOUT=180s` |
| 短请求插队 | `STRATA_PIPED_READ_PIECE=16384` + `STRATA_ADMIT_SHORT_FIRST=8192` | 关闭（`0`） |
| RAM 会话缓存 | `4096 MiB` + `--conversation-cache-min-free-mib 1024` | `10240 MiB` + `--conversation-cache-min-free-mib 1024` |
| NVMe 溢写层 | `24576 MiB`（`O_DIRECT`，>=80K 长会话自动溢写，超 RAM 预算直通落盘 `#6936`） | 同左 |
| 预填充环形缓冲 | `STRATA_PREFILL_RING=192` | `STRATA_PREFILL_RING=256` |
| 实测内存占用 | `Mlocked ~47.3 GiB`，稳态 `MemAvailable ~4.4–7.5 GiB` | `Mlocked ~38.8 GiB`，稳态 `MemAvailable ~15.1–16.2 GiB` |
| 实测解码速度 | 单客 `~66–68 tok/s`，双客聚合 `~75–81.5 tok/s` | 单客中位 `~71.4 tok/s`（峰值 `84–89 tok/s`） |

### 7.3 启动、切换与日常运维命令

```bash
# 启动默认日常双并发档位（因开启 POST_LOAD_DROP_CACHE=1，冷加载约 210–245 秒）
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/strata-env.sh" switch tier-d-par2

# 查看当前版本、活跃档位、:8080 健康状态、内存及双卡显存/温度/功耗/风扇
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/strata-env.sh" status

# 切换至单人高吞吐档位
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/strata-env.sh" switch tier-c-solo

# 仅启停或重启
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/strata-env.sh" stop
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/strata-env.sh" restart
```

> 说明：Strata 服务仅绑定 `127.0.0.1:8080`，不直接对外暴露；对外访问统一经过下节的 `x99-api-tap (:3000) -> new-api (:3001) -> strata (:8080)` 链路。

---

## 8. 网关、防僵尸代理、只读监控与客户端配置

整套服务栈的端口关系如下：

```text
客户端 ──► x99-api-tap (:3000) ──► new-api (:3001, SQLite) ──► strata (:8080, loopback)
                  │
                  └──► loopback :3009 (/health, /inflight, POST /abort/<id>)
                                  ▲
x99-monitor-rapl (root, /run/x99-monitor-power/rapl.json) ──► x99-monitor (:8090, 仅读)
```

### 8.1 部署 New API（`:3001`，本地 SQLite）

1. 下载官方静态 Linux amd64 二进制（参考验证版本 `v1.0.0-rc.51`，SHA256 `a42f4559790021ffec8a609182cf142b430f822cf420270105422c800c519157`）至 `$HOME/services/new-api/new-api` 并赋可执行权限。
2. 生成随机密钥写入 `$HOME/services/new-api/new-api.env`（权限 `0600`，模板见 `services/new-api/new-api.env.example`）：

   ```bash
   mkdir -p "$HOME/services/new-api/data" "$HOME/services/new-api/logs"
   cat > "$HOME/services/new-api/new-api.env" <<EOF
   PORT=3001
   SQLITE_PATH=$HOME/services/new-api/data/one-api.db
   TZ=Asia/Shanghai
   SESSION_SECRET=$(openssl rand -hex 32)
   CRYPTO_SECRET=$(openssl rand -hex 32)
   EOF
   chmod 600 "$HOME/services/new-api/new-api.env"
   ```

3. 安装 systemd 单元（或直接运行 `sudo bash ./install-fresh-ubuntu.sh --services` 一并渲染安装 `new-api`、`x99-api-tap`、`x99-monitor` 与 `x99-monitor-rapl`）。
4. 首次打开 `http://<服务器IP>:3000` 完成初始化后，在后台新增一条 OpenAI 兼容渠道：
   - Base URL：`http://127.0.0.1:8080`
   - 模型：`qwen3.8-flash-next`
   - API Key：任意非空字符串（Strata 本地回环未启鉴权）

### 8.2 防僵尸透明代理 `x99-api-tap`（`:3000 -> :3001`）

`services/x99-api-tap/tap.mjs` 只做透明转发，不缓存、不窥视请求正文，仅按 `Authorization` 的 SHA-256 哈希查只读 SQLite 做请求归属，并内置 4 层防半开僵尸连接保护：

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `TAP_CLIENT_KEEPALIVE_MS` | `15000` | 对入站连接开启 TCP keepalive，探测死对端 |
| `TAP_BODY_IDLE_S` | `90` | 请求体上传期间若连续 90 秒无字节到达，返回 `408 body_idle_timeout` 并释放并发槽；慢速但持续上传的链路每次收包都会重置计时器，不误杀 |
| `TAP_UPSTREAM_HEADERS_S` | `900` | 请求体发完后若 15 分钟仍无上游响应头，返回 `504 upstream_headers_timeout` 并释放槽位 |
| `TAP_STREAM_IDLE_S` | `600` | SSE 流式输出期间连续 10 分钟无数据则断开回收 |
| `TAP_PRIORITY_IPS` | 空 | 可选 drop-in 配置高优客户端 IP（见 `inference-priority.conf.example`） |

遇到人工需要立刻中止某个异常长请求时，直接在宿主机调用回环接口，无需重启服务：

```bash
curl -sS http://127.0.0.1:3009/inflight | jq '.inflight'
curl -sS -X POST http://127.0.0.1:3009/abort/tap-11
```

### 8.3 只读监控面板 `x99-monitor`（`:8090`）

`x99-monitor` 直接读 Linux `sysfs`、`/proc`、`strata :8080/metrics`、`tap :3009/inflight` 和 `one-api.db`（只读 URI 模式 + 字段白名单，不读任何密钥），对 GPU 零额外开销；配套的 `x99-monitor-rapl.service` 以最小权限定时把 CPU/DRAM 功耗写到 `/run/x99-monitor-power/rapl.json`。

建议将 `MONITOR_BIND` 绑定到内网或 Tailscale IP（不要暴露在公网 `0.0.0.0`）。

### 8.4 客户端 `dsh` / Agent 接入建议

- **模型上下文窗口**：客户端配置中将 `contextWindow` 明确标为 `262144`。
- **自动压缩阈值**：若使用 `@deepseek-ai/dsh-compaction-basic`，建议 `thresholdRatio` 设为 **`0.80–0.85`**（约 `205K–220K`），`retainRatio` 设为 **`0.10–0.15`**。不建议把压缩线压到 `140K`——代码代理场景压缩后起步即 `45K–65K`，`140K` 往往撑不到三轮工具调用，频繁压缩会反复清空 Prefix Cache（每次冷算约 50K 耗时 55–65 秒）。在 `x99-p12-v1.0` 已支持 `243K` 直通 NVMe 溢写的前提下，放到 `205K–220K` 既能吃满热缓存，也给思考输出和压缩摘要保留 `40K–55K` 余量。
- **Agent 通用红线**：不要开启 `preserve_thinking`（把上一轮思考链回灌历史容易诱发死循环）；`presence_penalty` 保持 `0.0`（避免破坏工具调用 XML/JSON 格式）；`max_tokens` 留足 `65536` 给思考和代码输出。

---

## 9. 端到端验收门禁与排障速查

### 9.1 跑通全套自动化验收门禁

```bash
# 基础 5 项冒烟（约 15 秒）：健康检查、New API、短聊、3.6K 预填充、HIP 视觉 64×64 红块、内存/温控/below-512 护栏
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/verify-x99-p12.sh"

# 完整 7 项门禁（约 7 分钟）：追加 [6] BYIELD 68K 短请求插队 + [7] #6936 243K+ 超预算直通 NVMe 溢写与冷盘回读
DATA_DIR="$DATA_DIR" "$DATA_DIR/current/scripts/verify-x99-p12.sh" --all
```

参考机器（`x99-p12-v1.0`，`tier-d-par2`）实测通过标准：

| 门禁项 | 通过标准 | 参考实测值 |
| --- | --- | --- |
| `[1]` 服务健康 | `:8080/health` `loaded: true`；`:3000/api/status` `success: true` | 全绿 |
| `[2]` 短聊冒烟 | 返回 `'OK'` | `0.30–0.33s` |
| `[3]` 3.6K 预填充 | 返回 `'PREFILL_OK'` | `6.39–6.40s` |
| `[4]` HIP 视觉塔 | 64×64 纯红 PNG 返回 `'Red'` | `1.28–1.32s` |
| `[5]` 硬件与内存护栏 | `MemAvailable >= 1.5 GiB`、结温 `<100°C`、`pwm1=255`、`below 512 = 0` | `MemAvail 4.4–7.5 GiB`、`50–93°C`、`below 512 = 0` |
| `[6]` `BYIELD` 短请求插队 | 日志出现 `gives way at 16384`，短请求 `<35s` | 短请求 `13.96s` 返回 `'SHORT_OK'`，66.8K 长请求 `76.46s` 完成 |
| `[7]` `#6936` 超预算直通 SSD | 出现 `direct-spilled`、零预算/内存拒存、续问 `<25%` 冷算耗时且准确召回暗语、`fincore` 页缓存 `0 bytes` | `243,665 tok`（`4,422 MiB`）`82.3 ms` 停泊、`13.0s` 落盘、`2.65s` 准确召回暗语、`fincore = 0 bytes` |

### 9.2 常见故障速查

| 现象 | 根因 | 处理办法 |
| --- | --- | --- |
| 推理中途偶发 2–10 秒整机/双卡卡顿 | `kcompactd0` 迁移页触发 KFD `evict_userptr` | 确认已开启 `STRATA_HOST_MLOCK=1` 与 `STRATA_POST_LOAD_DROP_CACHE=1`，且容器带 `--ulimit memlock=-1:-1` |
| 200K+ 会话切换后日志报 `skip parking` | 未设 `--conversation-cache-min-free-mib 1024`（默认 `2560`），或未使用含 `#6936` 补丁的引擎 | 确认运行 `/data/current/bin/strata-x99-p12-full` 且配置中显式传入 `--conversation-cache-min-free-mib 1024` |
| 面板显示 `0/2 槽`，但请求卡在 `网关转发` 数分钟 | 客户端经高延迟/丢包链路慢速上传 400–500 KB 请求体，或半开 TCP 占住网关配额 | 查 `curl -s http://127.0.0.1:3009/inflight` 看 `streamed_req_bytes` 与 `body_done`；僵尸连接由 `tap.mjs` 90 秒自动回收，也可 `POST /abort/<id>` 立刻清除 |
| 引擎冷启动超过 3 分钟触发脚本报错 | 开启 `STRATA_POST_LOAD_DROP_CACHE=1` 后冷启需从 NVMe 读 34 GiB，耗时约 `210–245s` | 保持健康检查等待超时 `>= 360s`（`strata-env.sh` 默认已设 `360s`） |
| 退出引擎后双卡风扇变慢、满载过热 | `amdgpu` 进程退出时会重置 hwmon 风扇与功耗墙 | 确认 `systemctl is-active mi50-guard.timer` 为 `active` |
| `dmesg` 反复出现单一页帧 `RAS: Soft-offlining pfn ...` | 对应内存条单页出现可纠正 ECC 坏页 | 在 UEFI GRUB 加入 `memmap=64K\$0x<页对齐物理地址>` 并 `update-grub`，下次重启屏蔽该页 |
