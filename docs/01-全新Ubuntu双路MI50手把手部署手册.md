# 全新 Ubuntu 24.04 双路 MI50 推理服务部署手册

这份手册面向全新安装 Ubuntu 24.04 LTS 的双卡 AMD Radeon Instinct MI50（16GB HBM2，`gfx906`）服务器，配合复现包 `dual-mi50-strata-repro-v1.5.0.tar.zst`（引擎发布 `x99-p18-v1.0`，37 笔补丁，也可直接克隆仓库）。全文按物理依赖顺序编排，依次完成硬件核查、宿主机护栏、ROCm 7.14 容器、源码构建、模型导出、Route C / Route D 启动、多人网关与防火墙、远程组网、只读监控与验收排障。

参考硬件为华南 X99-AD3 主板、Xeon E5-2698B v3（16C32T）、64GB DDR3-1600 四通道内存、两张 AMD Vega 20 16GB HBM2（MI50 刷入 Radeon Pro VII VBIOS `113-D1640600-104` 以启用 miniDP 输出，算力频顶 `1,700 MHz`）和 238.5GB NVMe SSD。其他双路 `gfx906` 16GB 主机只要满足显存、内存和磁盘底线，均可按本文部署。

---

## 0. 动手前必读：版本锁死、执行顺序与历史命名对照

1. **四重版本锁死链（不要单独升级任意一环）**：
   - 上游引擎锁定 `Niko1221/Strata` `v0.2.18`（`6e38f588a`，避开 `v0.2.20`–`v0.2.22` 的 gfx906 回归 `#6838`）；
   - 运行与构建容器锁定 `mixa3607/rocm-gfx906:7.14-complete`（内置 Clang 23.0.0 与 `rocBLAS 5.5.0`）；主引擎按 `rocminfo` 实报 ISA 编译为 `-DCMAKE_HIP_ARCHITECTURES=gfx906:sramecc+:xnack-`（无 ECC 的消费级 Radeon VII 改用 `HIP_ARCH=gfx906:sramecc-:xnack-`），**视觉塔必须保持 `-DSTRATA_VISION_HIP_ARCHS=gfx906`**（`gpu_arch.h` 截断冒号后缀做字面比对，带后缀会导致视觉塔静默回退 CPU）；
   - 调优表 `gfx906-rocblas-5.5.0.cd957402309.txt` 按 rocBLAS 版本号严格匹配，换到 `5.7.0` 等高版本后日志报 `cannot open ...5.7.0...txt` 并静默回退默认核；
   - `STRATA_HIP_PROMPT_F16=1` 必须保持开启：`engine/src/prefill/gemm.cu:475` 仅在 `f16_inplace` 路径加载上述 170 条定制 GEMM 解，关掉 F16 会同时失去 FP16 核与全部调优表。
2. **按章节顺序执行**：
   - 先装 Docker、zstd、Node.js 22 LTS（§2），再跑 `--preflight`；
   - 先改 GRUB、跑 `--host` 并重启一次（§3），再以普通用户（不要加 `sudo`）依次跑 `--container`（§4）和 `--build`（§5）；
   - 等 §5 拉取 `$HOME/strata-0218` 源码仓库后，再在 §6 用仓库自带工具导出 `pack-coder/` 和 `mtp/rt/`；
   - 等模型文件放齐后，再在 §7 启动引擎；走 Route D 时，先装好 Tailscale 与 `new-api` 二进制，再跑 `--services` 与防火墙收口（§8）。
3. **历史 `p12` 命名沿用（不要当成旧版本或擅自改名）**：
   - 发布目录、补丁与 Git 标签已升级为 `releases/x99-p18-v1.0`、`x99-p18-full-v1.0.patch`、`x99-p18-v1.0`；
   - 为兼容打包与 `verify-x99-p12.sh` 日志门禁，主引擎二进制仍叫 `bin/strata-x99-p12-full`，配置与日志仍叫 `strata-coder-x99-p12-{c-solo,d-par2}.{json,log}`（宿主机在 `$HOME/strata-data/`，容器内挂载为 `/data/`），辅助脚本仍叫 `build/package/verify-x99-p12.sh`，实际产物已是 `x99-p18-v1.0`。
4. **修改档位配置的正确位置**：复现包里的 `strata/{scripts,profiles}/` 是补丁生成物的只读镜像，`--build` 实际使用 `$HOME/strata-0218/x99-pack/`。安装完成后如需微调 `GPU_A`/`GPU_B`、将 `P17_SH_STREAM` 从默认 `0` 改为 `1`（偏向双并发短请求批处理），或将 `QSA_DOT2_FAST` 改为 `0`（全 FP32 QSA），直接改 `$HOME/strata-data/current/profiles/tier-{c-solo,d-par2}.env` 并重启引擎。不要手动重新打开 `STRATA_L2_PF=1`、`STRATA_MTP_SHARED_BRANCH=1` 或 `--spec 4`（见 `docs/02` §4.6、§4.7 与 §6.4）。

---

## 1. 硬件核对与 BIOS 设置

### 1.1 最低硬件规格与核查命令

| 项目 | 建议规格 | 核查命令与注意点 |
| --- | --- | --- |
| GPU | 2 × AMD MI50 16GB HBM2（PCI ID `1002:66a1`，60 CU） | `lspci -nn \| grep -i vega` 常把 `1002:66a1` 统一标成 `MI50 32GB`，实际显存以 `cat /sys/class/drm/card*/device/mem_info_vram_total` 为准（16GB 对应 `17163091968` 字节） |
| PCIe 与 BAR0 | 两卡直连 PCIe 3.0 x16，开启 Above 4G Decoding 与全显存 BAR0（PCIe 基址寄存器，未开时仅 256MB 窗口） | 先从 `lspci -nn \| grep -i vega` 第一列读出设备地址 `<BDF>`（如 `05:00.0`），再执行 `sudo lspci -vv -s <BDF> \| grep -E 'LnkSta:\|Region 0'`（必须加 `sudo`，否则普通用户会报 `<access denied>`），确认 `Speed 8GT/s, Width x16` 且 `Region 0` 为 `16G` |
| 主机内存 | ≥64GB 四通道（可用约 62 GiB） | 双并发档位 `tier-d-par2` 常驻锁页约 `47.3–48.4 GiB`；不足 64GB 时仅适合单并发或缩小常驻预算 |
| 系统盘 / NVMe | 根分区或 `$DATA_DIR` 所在分区可用空间 **≥150 GiB** | 模型权重约占 `81 GiB`，另需 `48 GiB` 给 `O_DIRECT`（绕过 OS 页缓存的直写磁盘）溢写层、`~8 GiB` 给 ROCm 镜像及 `~5 GiB` 临时编译空间。**Ubuntu 24.04 Server 默认 LVM 安装器会把 `/` 逻辑卷封顶在 100 GiB**，先执行 `df -h /` 核对，若剩余空间被留在了未分配卷组里，用 `sudo lvextend -l +100%FREE /dev/ubuntu-vg/ubuntu-lv && sudo resize2fs /dev/ubuntu-vg/ubuntu-lv` 扩满 |
| CPU | 16 核及以上纯大核（如 E5-2698B v3 仅支持 AVX2） | Haswell-EP 无 AVX-512，不要直接运行依赖 AVX-512 的第三方预编译程序，否则会触发 `SIGILL` |

### 1.2 BIOS 与 X99 平台确认项

- **开启 Above 4G Decoding / Re-Size BAR**：确保两张卡的 16GB BAR0 完整映射。
- **关闭主动电源管理（ASPM）**：在 BIOS 与内核参数两端关闭 PCIe ASPM，防止双卡满载切换功耗状态时掉卡。
- **UEFI 坏页隔离（仅在出现 ECC 坏页时配置）**：若 `dmesg` 反复报告同一物理页帧软下线（例如 `RAS: Soft-offlining pfn 0x9d0eb6`），UEFI 下不要用 `GRUB_BADRAM`，应在 `/etc/default/grub` 的双引号内使用**三反斜杠**写法 `memmap=64K\\\$0x<64K对齐地址>`（参见 `host/grub-dual-mi50.example`；换算方法：把 4KB 页帧号 `pfn` 左移 12 位再清零低 16 位，如 `0x9d0eb6 << 12 = 0x9d0eb6000` → 对齐得 `0x9d0eb0000`）。执行 `sudo update-grub` 后检查 `grep memmap /boot/grub/grub.cfg` 确认落盘字面为 `memmap=64K\$0x9d0eb0000`（单反斜杠会被剥离导致静默失效）。
- **清理残留刷机文件**：如果曾用 UEFI Shell 刷过 X99 鸡血 BIOS，刷完后把 `/boot/efi/` 根目录下的 `startup.nsh`、`.efi` 和固件移出 ESP 分区，防止误入 Shell 再次触发刷写。

---

## 2. 安装宿主机基础软件与复现包预检

### 2.1 安装基础包、Docker 与 Node.js 22 LTS

```bash
sudo apt-get update
sudo apt-get install -y \
  ca-certificates curl git jq zstd util-linux sqlite3 pciutils \
  python3 python3-venv python3-pip python3-numpy docker.io
sudo usermod -aG docker,video,render "$USER"
```

接着通过 **NodeSource** 安装 **Node.js 22.x LTS（必须 `>= 22.5`）**。Ubuntu 24.04 默认源只有 Node v18.19，缺少 `x99-api-tap` 依赖的内置模块 `node:sqlite`；同时 systemd 服务模板写死了 `/usr/bin/node`，**不要用 `nvm`/`fnm` 安装**，否则预检通过但服务无法启动：

```bash
curl -fsSL https://deb.nodesource.com/setup_22.x | sudo -E bash -
sudo apt-get install -y nodejs
/usr/bin/node --version   # 确认输出 >= v22.5.0
```

> 说明：即使计划只走 Route C（单人独享，跳过 `--services`），提前装好 Node 22 可以让 `--preflight` 一次性全绿通过。

完成后**重新登录一次终端**（使 `docker`/`video`/`render` 组权限在当前会话生效）。

### 2.2 获取复现包、校验完整性并运行预检

方式一（克隆 GitHub 仓库）：

```bash
git clone https://github.com/LianHe-BI/dual-mi50-strata-x99.git ~/dual-mi50-strata-x99
cd ~/dual-mi50-strata-x99
```

方式二（从 Releases 下载归档包解压）：

```bash
mkdir -p ~/repro && cd ~/repro
curl -fLO https://github.com/LianHe-BI/dual-mi50-strata-x99/releases/download/v1.5.0/dual-mi50-strata-repro-v1.5.0.tar.zst
curl -fLO https://github.com/LianHe-BI/dual-mi50-strata-x99/releases/download/v1.5.0/dual-mi50-strata-repro-v1.5.0.tar.zst.sha256
sha256sum -c dual-mi50-strata-repro-v1.5.0.tar.zst.sha256
tar --zstd -xf dual-mi50-strata-repro-v1.5.0.tar.zst
cd dual-mi50-strata-repro-v1.5.0
```

*(下文默认复现包目录为 `~/dual-mi50-strata-x99`；走方式二时把路径换成 `~/repro/dual-mi50-strata-repro-v1.5.0`。)*

校验全量文件并运行只读预检（`install-fresh-ubuntu.sh` 全部阶段均支持加 `--dry-run` 预演）：

```bash
sha256sum -c SHA256SUMS
bash ./install-fresh-ubuntu.sh --preflight
```

> 预检边界说明：`--preflight` 会强制断言 `git`/`zstd`/`docker`（含 daemon 权限）/`python3`/`curl`/`openssl`、`node >= 22.5` 和 `SHA256SUMS`；而 OS 版本、GPU 列表、VRAM、`/dev/kfd`、内存和磁盘空间**仅打印输出，不做退出码拦截**，也不检查 PCIe 16G BAR0，请人工核对输出并按 §1.1 验证 `BAR0` 和可用磁盘 `>= 150 GiB`。

---

## 3. 宿主机内核参数、无头化与双卡温控功耗守护

本节全部改完后统一**重启一次**，使 GRUB、无头化与内核参数一起生效。

### 3.1 编辑 GRUB、关闭桌面自启与检查 Swap

1. **内核启动参数**：编辑 `/etc/default/grub`，在 `GRUB_CMDLINE_LINUX_DEFAULT` 中加入 `intel_iommu=off pcie_aspm=off`（参见 `host/grub-dual-mi50.example`），然后更新引导：
   ```bash
   sudo update-grub
   ```
   `pcie_aspm=off` 用于避免双卡满载切换功耗状态掉卡；`intel_iommu=off` 可避开 Haswell-EP VT-d IOTLB 对 35.8 GiB 补集专家 `userptr` 流式访存的翻译开销（注：参考机早期黑屏经复查实为功耗墙误设过高触发过热断电，并非 VT-d 故障；若未来需开启 VT-d 将 56 TiB 高位 BAR0 重映射进 44-bit DMA 窗口以解锁双卡 PCIe P2P，可在测试窗改试 `intel_iommu=on` 且不加 `iommu=pt`）。
2. **无头化释放显存（桌面版 Ubuntu 必做）**：切为命令行默认目标并禁用桌面显示管理器与无关后台服务（注意**不要加 `--now`**，否则在本地图形终端执行会当场杀掉桌面并中断当前 shell；对于通过 SysV `/etc/rc*.d/` 拉起的 `sddm`，再加一次 `mask` 才能彻底清空 Xorg 显存占用，使双卡冷启空载显存降至 `10 MiB`）：
   ```bash
   sudo systemctl set-default multi-user.target
   sudo systemctl disable sddm.service gdm.service cups.service cups-browsed.service avahi-daemon.service bluetooth.service ModemManager.service 2>/dev/null || true
   sudo systemctl mask sddm.service 2>/dev/null || true
   ```
3. **检查 Swap 与大页**：确认 `vm.nr_hugepages=0`（Strata 用常规 4KB 页与 `mlock`，不消费静态大页）；建议用 `swapon --show` 确认有约 `4 GiB` swapfile 兜底，不必留 12 GiB 以上占盘。

### 3.2 写入 sysctl、journald 与 MI50 功耗风扇守护（`--host`）

MI50 为被动/涡轮风道卡，`amdgpu` 驱动在推理进程退出后会重置功耗墙和风扇转速；满载长预填充结温逼近 `107°C` 会触发固件挂死。`mi50-thermal-guard.sh` 按芯片唯一编号 `unique_id` 限功并每 60 秒锁定满速风扇 `pwm1=255`。

先查看两张卡的 `unique_id`，再运行 `--host`：

```bash
cd ~/dual-mi50-strata-x99
for c in /sys/class/drm/card*/device; do
  [ -r "$c/unique_id" ] && echo "$(basename "$(dirname "$c")"): unique_id=$(cat "$c/unique_id")"
done
sudo bash ./install-fresh-ubuntu.sh --host
```

`--host` 默认将 `/etc/mi50-guard.conf` 设为两卡统一 `DEFAULT_CAP_W=180`。若其中一张老卡硅脂老化、满载结温偏高，在 `/etc/mi50-guard.conf` 取消注释并填上老卡的 `CAP_<unique_id>=170`（模板见 `host/mi50-guard.conf.example`），立即触发一次守护并用动态遍历命令核验（兼容带板载 BMC 或第三张亮机卡的 X99 主板）：

```bash
sudo systemctl start mi50-guard.service
for cdir in /sys/class/drm/card[0-9]*; do
  hw=$(ls -d "$cdir/device/hwmon/hwmon"* 2>/dev/null | head -n 1 || true)
  if [ -n "$hw" ] && [ -r "$hw/power1_cap" ] && [ -r "$hw/pwm1" ]; then
    echo "$(basename "$cdir"): cap=$(($(cat "$hw/power1_cap")/1000000))W pwm1=$(cat "$hw/pwm1") junc=$(($(cat "$hw/temp2_input")/1000))C"
  fi
done
```

预期两张 MI50 均显示 `180W`（或手动限功的 `170W`）与 `pwm1=255`。参考机实证：老卡换 PTM7950 并将双卡调换插槽改善进风后，双卡 `180W/180W` 下 48K+98K 满载峰值结温由 `97°C` 降至 `91°C`，双卡温差由 `11°C` 收敛至 `3°C`（`88/91°C`）。如某张卡的 VBIOS 上限低于 `180W`，可参考 `host/mi50-power.service.example` 配合 `upp`（`pip install upp`）调整 `SocketPowerLimitAc0`。

确认无误后执行重启，让 GRUB 参数生效：

```bash
sudo reboot
```

---

## 4. ROCm 7.14 运行容器与调优表布局（`--container`）

重启重新登录后，先切回仓库目录，以**普通用户（不要加 `sudo`）**运行 `--container`（底层调用 `host/bootstrap-container.sh`，固定镜像 `mixa3607/rocm-gfx906:7.14-complete`，digest `sha256:622c025824d465faa0f5e59eea4f723845032011df273c3b11e25031965fc428`）：

```bash
cd ~/dual-mi50-strata-x99
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
export STRATA_DIR="${STRATA_DIR:-$HOME/strata}"
bash ./install-fresh-ubuntu.sh --container
```

脚本会完成四件事：
1. 创建 `$DATA_DIR/{models/IQ3_S,models/vision,mtp/rt,pack-coder,tuning,pylibs,config,conversation-spill,releases}` 与 `$STRATA_DIR/data`；
2. 复制 196 行 rocBLAS 5.5.0 调优表 `gfx906-rocblas-5.5.0.cd957402309.txt` 到 `$DATA_DIR/tuning/`、`expert-profile.bin`（`192 KiB`）到 `$STRATA_DIR/data/`、`strata_tokenizer.py` 到 `$DATA_DIR/pylibs/`；
3. 拉取 ROCm 7.14 镜像并创建常驻容器 `strata-run`（挂载 `/dev/kfd`、`/dev/dri`、`--group-add video`、`--ulimit memlock=-1:-1`、`--ipc=host`、`--network=host`、`--security-opt label=disable`、`$DATA_DIR:/data`、`$STRATA_DIR:/strata`）；
4. 在容器内将 `pillow==13.0.0`、`regex==2026.9.29`、`jinja2`、`markupsafe` 安装至 `$DATA_DIR/pylibs/`。

> 注意：
> - `--ulimit memlock=-1:-1` 必须保留。若容器缺少该参数，`STRATA_HOST_MLOCK=1` 锁页约 `34.4 GiB` 补集专家时会以 best-effort 模式打印 `errno=12` 警告而不中止启动，随后在运行期静默退化出 KFD（AMD ROCm 内核计算驱动）2–10 秒驱逐卡顿。
> - 若宿主机早已存在同名 `strata-run` 容器，`bootstrap-container.sh` 只会 `docker start` 它而不会校验原有挂载和 ulimit，旧容器升级前请先 `docker rm -f strata-run`。

---

## 5. 从源码应用 37 笔补丁、编译与版本化打包（`--build`）

保持在仓库目录，以普通用户（不要加 `sudo`）执行 `--build`（脚本默认 `JOBS=6`、`HIP_ARCH=gfx906:sramecc+:xnack-`；空闲机可设 `JOBS=8`，内存紧张或旧服务运行中先停引擎或降为 `JOBS=3`；无 ECC 的消费级 Radeon VII 传 `HIP_ARCH=gfx906:sramecc-:xnack-`；若升级旧版且 `$HOME/strata-0218/.git` 已存在，先移走旧目录避免脚本跳过 `git am`）：

```bash
cd ~/dual-mi50-strata-x99
JOBS=6 bash ./install-fresh-ubuntu.sh --build
```

该步骤依次完成：
1. 克隆 `Niko1221/Strata` 到 `$HOME/strata-0218`，切出 `6e38f588a`（分支 `x99-p18-v1.0`），以 `--keep-cr` 应用全部 37 笔补丁 `strata/patches/x99-p18-full-v1.0.patch` 并打标签 `x99-p18-v1.0`；
2. 在独立虚拟环境 `$HOME/strata-build-tools` 安装 `cmake` 与 `ninja`；
3. 启动一次性构建容器执行 `build-x99-p12.sh`（单独手工跑默认 `JOBS=3`）：
   - 以 `-std=c++20 -fsanitize=address,undefined` 编译并运行 5 套单元测试（`conversation_cache_test`、`conversation_file_test`、`conversation_spill_test`、`conversation_memory_test`、`batch_read_test`）；
   - 以 `-DCMAKE_HIP_ARCHITECTURES="$HIP_ARCH"`（默认 `gfx906:sramecc+:xnack-`）编译 Release 版主引擎 `strata-x99-p12-full` 与算子自检程序 `qsa_prompt_attn_parity`，并以裸 `gfx906` 编译 HIP 视觉塔 `strata-vision-x99-hip`；
   - 打印 `ldd` 链接信息供核对 `libamdhip64`/`librocblas`，并在容器退出前修正产物属主、清理临时编译目录（省约 `4 GiB` 空间）；
4. 调用 `package-x99-p12.sh` 生成 `$DATA_DIR/releases/x99-p18-v1.0/`、离线归档 `x99-p18-v1.0-bundle.tar.zst`，并原子更新软链 `$DATA_DIR/current -> releases/x99-p18-v1.0`。

编译打包结束后校验发布目录完整性：

```bash
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
(cd "$DATA_DIR/releases/x99-p18-v1.0" && sha256sum -c SHA256SUMS)
```

---

## 6. 下载模型权重并导出 `pack-coder/` 与 `mtp/rt/`

本复现包不含约 `81 GiB` 的外部权重。完成 §5 后 `$HOME/strata-0218` 源码已就绪，先用 `df -h` 核实剩余磁盘空间 `>= 135 GiB`（建议在 `tmux` 或 `screen` 中下载），最终目录结构如下：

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

### 6.1 下载 GGUF 主权重与视觉投影并校验 SHA-256

权重来自 `ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF`（锁定提交 `ed59f92082b1e93c0e96d60a8b11aab089b52f09`）：

- HuggingFace：`https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/ed59f92082b1e93c0e96d60a8b11aab089b52f09`
- 国内 HF Mirror：`https://hf-mirror.com/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/ed59f92082b1e93c0e96d60a8b11aab089b52f09`
- ModelScope：`https://www.modelscope.cn/models/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/master`

```bash
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
df -h "$DATA_DIR"
BASE_URL="https://huggingface.co/ISTA-DASLab/Qwen3.8-Flash-Next-GSQ-RCO-GGUF/resolve/ed59f92082b1e93c0e96d60a8b11aab089b52f09"
mkdir -p "$DATA_DIR/models/IQ3_S" "$DATA_DIR/models/vision"

curl -fL -C - -o "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf" "$BASE_URL/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf"
curl -fL -C - -o "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf" "$BASE_URL/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf"
curl -fL -C - -o "$DATA_DIR/models/vision/mmproj-Qwen3.8-Flash-Next-BF16.gguf" "$BASE_URL/mmproj-Qwen3.8-Flash-Next-BF16.gguf"

# 校验三个下载文件的 SHA-256（全部显示 OK 方可继续）
sha256sum -c <<EOF
4c1eb2ceb4915e1192f4f386021897bde56a97f40a0bb78bb86465e0f7d2aca3  $DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf
316b46f3a2dbd68c900f43136ab9449f9dcc3725dfd8c794847c204bc161e113  $DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00002-of-00002.gguf
b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0  $DATA_DIR/models/vision/mmproj-Qwen3.8-Flash-Next-BF16.gguf
EOF
```

### 6.2 导出 `pack-coder/` 与 `mtp/rt/`（MTP 多词投机头）

宿主机仅需 §2.1 已装的 `python3-numpy`（无需另装 `gguf`）：

```bash
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
export REPO_DIR="${REPO_DIR:-$HOME/strata-0218}"

# 1) 导出 pack-coder/（约十几秒；不要加 --experts-bin，E1 模式直读 GGUF 省 47 GiB 盘）
python3 "$REPO_DIR/terminal/tools/iq_pack.py" \
  --gguf "$DATA_DIR/models/IQ3_S/Qwen3.8-Flash-Next-GSQ-RCO-IQ3_S-00001-of-00002.gguf" \
  --out "$DATA_DIR/pack-coder"

# 2) 按需抓取 31 个 BF16 mtp.* 张量（~5 GB）并校验 SHA-256
#    国内可加前缀：HF_ENDPOINT=https://hf-mirror.com 或 STRATA_SOURCE=modelscope
python3 "$REPO_DIR/terminal/tools/mtp_fetch.py" fetch --out "$DATA_DIR/mtp"
python3 "$REPO_DIR/terminal/tools/mtp_fetch.py" verify --out "$DATA_DIR/mtp"

# 3) 量化打包并转换为运行时布局 mtp/rt/（~787 MiB）
python3 "$REPO_DIR/terminal/tools/mtp_pack.py" \
  --src "$DATA_DIR/mtp" --experts q2_0 --out "$DATA_DIR/mtp/mtp-q2_0.gguf"
python3 "$REPO_DIR/terminal/tools/mtp_rt.py" \
  --gguf "$DATA_DIR/mtp/mtp-q2_0.gguf" --out "$DATA_DIR/mtp/rt"

# 4) 复制含中日韩词表的默认 draft_vocab.bin（纯英文代码可改用 draft_vocab_en.bin）
cp -p "$REPO_DIR/terminal/data/draft_vocab.bin" "$DATA_DIR/mtp/rt/draft_vocab.bin"
```

确认 `$DATA_DIR/mtp/rt/{dense.bin,dense.txt,draft_vocab.bin,experts.bin}` 齐全后，可删除 `$DATA_DIR/mtp/` 下的中间 BF16 张量与 `mtp-q2_0.gguf`，回收约 `6 GiB` 空间。

---

## 7. GPU 算子自检与 Route C / Route D 路线启动

### 7.1 GPU 算子位级自检（需在引擎未启动时运行）

```bash
docker exec strata-run /data/current/bin/qsa_prompt_attn_parity
```

预期 3 组 shape 全部 `PASS`，末行输出 `FAILURES: 0`（`x99-p18-v1.0` 实测相对 FP64 误差 `1.77e-6` 到 `2.34e-6`，每块加速 `1.71×–2.13×`）。

### 7.2 路线分流决策：Route C vs Route D

同一套二进制与权重支持两条随时无损互切的路线，均默认启用 `--layer-split 24`、`--spec 3 --spec-min-p 0.75`、`P13_R2_EXACT=1`（16 项）+ P14 六核零溢出 + `P17_V1_EXACT=1`（30 项，以 `STRATA_L2_PF=0` 与 `STRATA_MTP_SHARED_BRANCH=0` 覆盖旧 HIP 空核路径）+ `P18_V1_EXACT=1`（6 路 0-ULP FP16 预填充直连核）。P17 115 核与 P18 20 核共 `135` 个 GPU 核均为 `0 B` Scratch，冻结缓存 5 域对拍 `448 / 448` 全 top-5 `max|d_lp| = 0.000000`、`KL = 0.00000000`。档位默认 `P17_SH_STREAM=0`（偏重双并发短请求批处理时可改为 `1`），如需全 FP32 QSA 可将 `QSA_DOT2_FAST` 改为 `0`：

- **Route C（`tier-c-solo` · 单人极速路线）**：仅本人独享（本机调用或 `ssh -L 8080:127.0.0.1:8080 <服务器>` 隧道转发），想要 `10 GiB` RAM 热缓存与最大空闲内存。本节启动后跳过 §8.1–§8.2 与 §9，参考 §8.3 配好客户端，再到 §10.1 跑 Route C 独立 `:8080` `curl` 冒烟即可。
- **Route D（`tier-d-par2` · 双人并发共享路线，日常推荐）**：2 人写代码、小团队共享或单人多 Agent 并发，需要独立令牌、防僵尸代理、Tailscale 远程访问与监控面板。本节启动后顺序完成 §8、§9，并在 §10.1 跑完整验收。

| 维度 | Route C：`tier-c-solo`（单人极速） | Route D：`tier-d-par2`（双人并发共享） |
| --- | --- | --- |
| 并发数 `parallel` | `1` | `2`（`--batch-mtp --batch-groups auto` + `STRATA_PIPED_MTP=1` + `STRATA_PW_WITH_BATCH=1`） |
| 排队上限 / 超时 | `MAX_QUEUE=2` / `QUEUE_TIMEOUT=180s` | `MAX_QUEUE=6` / `QUEUE_TIMEOUT=360s` |
| 长文抢占与短续写 | 关闭（`PIPED_READ_PIECE=0`、`ADMIT_SHORT_FIRST=0`） | `YIELD_ON_DEMAND=1` + `PIECE=32768` + `DECODE_MAX_MS=3500` + `SLOT_READ=1 (MAX=96)`；66.8K 途中短请求在 8K 边界 `BYIELD` 让出完成 `6.85s`，`<=96 tok` 槽内直读 `0.71s` |
| RAM 会话缓存 | `10240 MiB` + `--conversation-cache-min-free-mib 1024` | `4096 MiB` + `--conversation-cache-min-free-mib 1024` |
| NVMe 溢写层 | `49152 MiB`（48 GiB，`O_DIRECT`，`>=48K` 自动落盘 + `#6936` 超预算直通 + `48h TTL`） | 同左（243K 冷盘续聊 `2.65s`，空闲每 60s 自动扫描过期文件） |
| 预填充与投机参数 | `layer-split 24`、`spec 3 / min-p 0.75`、`PREFILL_RING=256` | `layer-split 24`、`spec 3 / min-p 0.75`、`PREFILL_RING=192` |
| 算子优化包 | `P13_R2_EXACT=1`（16）+ P14 六核 + `P17_V1_EXACT=1`（30，`SH=0`）+ `P18_V1_EXACT=1`（6 路 FP16 直连） | 同左（自动覆盖 `L2_PF=0` / `MTP_SHARED_BRANCH=0`，不含非位级 `STRATA_IQ_MT_MIN`） |
| 实测内存占用 | `Mlocked ~38.8 GiB`，稳态 `MemAvailable ~15.1–16.2 GiB` | `Mlocked ~48.4 GiB`，稳态 `MemAvailable ~6.6–9.6 GiB` |
| 实测速度口径 | 完整套用 P17+P18 36 项开关与 `S24 / min-p 0.75` | `x99-p18-v1.0`（无 profile 对称 `A1/B/A2` vs P17）：冷预填充 32K `1,278.5`（`+4.49%`）/ 64K **`1,392.2 tok/s`**（`+4.89%`）；单路解码 64K **`98.0`**（`+6.18%`）、`code 115.3`（`+1.90%`）、`sys 88.4`（`+3.76%`）、`code_t07 97.3`（`+3.29%`）；双并发 `short_c2 117.8 tok/s`（`+2.52%`） |

> 双卡槽位映射说明（`GPU_A=1` / `GPU_B=0`）：参考机换脂换槽后，物理 `card1 [08:00.0]`（新卡 180W）跑逻辑 `CUDA0`（Layers `0–23` + 视觉塔，`5,368` 专家槽），物理 `card0 [05:00.0]`（老卡 PTM7950 180W）跑逻辑 `CUDA1`（Layers `24–47` + MTP + 输出头，`4,626` 专家槽），48K+98K 满载结温 `91°C / 88°C`（温差 `3°C`）。若你的机器满载时两卡温差偏大，可编辑 `$HOME/strata-data/current/profiles/tier-{c-solo,d-par2}.env` 对调 `GPU_A` 和 `GPU_B` 为 `0` 和 `1` 后重启引擎。

### 7.3 启动、无损互切、开机拉起与版本回滚

因开启 `STRATA_POST_LOAD_DROP_CACHE=1`，每次冷启需从 NVMe 读取约 `34.4 GiB` 补集专家，加载耗时 `210–245` 秒（健康等待上限已设 `360s`）：

```bash
export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"

# 启动 Route C（单人极速）
"$DATA_DIR/current/scripts/strata-env.sh" switch tier-c-solo

# 或启动 Route D（双人并发共享）
"$DATA_DIR/current/scripts/strata-env.sh" switch tier-d-par2

# 查看当前发布版本、活跃档位、:8080 健康状态、内存及双卡显存/结温/功耗/风扇
"$DATA_DIR/current/scripts/strata-env.sh" status

# 启停或重启
"$DATA_DIR/current/scripts/strata-env.sh" stop
"$DATA_DIR/current/scripts/strata-env.sh" restart
```

- **宿主机重启后的重要提示**：`strata-run` 容器随系统自启后仅运行 `sleep infinity`，**Strata 引擎本身不会自动拉起**（包括 `99-autoreboot.conf` 触发异常重启后）。每次宿主机重启后需执行一次 `"$HOME/strata-data/current/scripts/strata-env.sh" start`（会自动沿用上次激活档位）。
- **通用版本回滚**：如需回退到上一个 `releases/<旧版本>`，原子切换 `current` 软链并重启即可（`strata-env.sh rollback` 仅用于参考机早期遗留脚本）：
  ```bash
  export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
  ln -sfn "releases/<旧版本目录名>" "$DATA_DIR/.current.new"
  mv -Tf "$DATA_DIR/.current.new" "$DATA_DIR/current"
  "$DATA_DIR/current/scripts/strata-env.sh" restart
  ```

> 说明：无论 Route C 还是 Route D，Strata 引擎都只监听 `127.0.0.1:8080`，不直接暴露到外部网卡。

---

## 8. Route D 多人网关、防火墙与客户端参数

走 **Route D** 时，外部请求统一走 `x99-api-tap (:3000) -> new-api (:3001) -> strata (:8080)` 链路（只走 Route C 可跳过 §8.1–§8.2，直接看 §8.3）：

```text
客户端（Tailscale / 局域网）──► x99-api-tap (:3000) ──► new-api (:3001, SQLite) ──► strata (:8080, loopback)
                                       │
                                       └──► loopback :3009 (/health, /inflight, POST /abort/<id>)
                                                       ▲
x99-monitor-rapl (root, /run/x99-monitor-power/rapl.json) ──► x99-monitor (:8090, 仅读)
```

### 8.1 先装 Tailscale 与 New API 二进制，再装常驻服务并配置防火墙

1. **在推理机安装登录 Tailscale 并获取内网 IP**（若仅限局域网内使用，可改用局域网 IP 代替）：
   ```bash
   curl -fsSL https://tailscale.com/install.sh | sh
   sudo tailscale up
   tailscale ip -4   # 记录输出的 100.x.y.z 地址
   ```
2. **下载官方 `new-api` 静态二进制并校验 SHA-256**（验证版本 `v1.0.0-rc.51`）：
   ```bash
   mkdir -p "$HOME/services/new-api"
   curl -fL -o "$HOME/services/new-api/new-api" \
     https://github.com/QuantumNous/new-api/releases/download/v1.0.0-rc.51/new-api
   echo "a42f4559790021ffec8a609182cf142b430f822cf420270105422c800c519157  $HOME/services/new-api/new-api" | sha256sum -c -
   chmod +x "$HOME/services/new-api/new-api"
   ```
   *(若官方 Release 资产文件名或下载镜像不同，请到 <https://github.com/QuantumNous/new-api/releases/tag/v1.0.0-rc.51> 下载 Linux amd64 静态二进制放到 `$HOME/services/new-api/new-api` 并确认上述 SHA-256。)*
3. **运行 `--services` 渲染安装并启动 4 个 systemd 服务**（会自动生成权限 `0600` 的随机密钥 `$HOME/services/new-api/new-api.env`；修改 `MONITOR_BIND` 重跑 `--services` 会自动重启生效）：
   ```bash
   cd ~/dual-mi50-strata-x99
   sudo MONITOR_BIND="$(tailscale ip -4)" bash ./install-fresh-ubuntu.sh --services
   systemctl status --no-pager new-api x99-api-tap x99-monitor x99-monitor-rapl
   ss -tlnp | grep -E ':(3000|3001|3009|8080|8090)\b'
   ```
4. **收口网络边界（必做！）**：`x99-api-tap` 默认 `TAP_BIND=0.0.0.0:3000`，`new-api` 默认监听 `0.0.0.0:3001`；若宿主机有公网或不可信局域网接口，**必须用防火墙收口**（禁止公网直连 `:3000`、`:3001` 与 `:8090`，且 `:3001` 仅允许本机回环给 `x99-api-tap` 转发）：
   ```bash
   # 示例：仅放行 SSH 与 Tailscale 接口（tailscale0）访问 :3000 和 :8090，阻断外部直连 :3001
   sudo ufw allow 22/tcp
   sudo ufw allow in on tailscale0 to any port 3000 proto tcp
   sudo ufw allow in on tailscale0 to any port 8090 proto tcp
   sudo ufw deny 3001/tcp
   sudo ufw enable
   ```
   *(若不用 `ufw`，也可编辑 `/etc/systemd/system/x99-api-tap.service` 将 `TAP_BIND` 改为 `<Tailscale_IP>`，但仍需防火墙拦截外部访问 `:3001`。)*
5. **初始化 New API 渠道与令牌**：
   - 在已加入同一 Tailnet 的设备上打开 `http://<服务器Tailscale_IP>:3000` 完成首次管理员初始化；
   - 新增一条 OpenAI 兼容渠道：Base URL 填 `http://127.0.0.1:8080`，模型填 `qwen3.8-flash-next`，API Key 填任意非空字符串；
   - 为每台设备/成员签发独立 `sk-...` 令牌，监控面板即可按设备区分归属与用量。

### 8.2 防僵尸透明代理 `x99-api-tap`（`:3000 -> :3001`）

`services/x99-api-tap/tap.mjs` 只做透明转发，不缓存正文，支持从 `Authorization`、`x-api-key`、`x-goog-api-key` 提取密钥并按 SHA-256 查只读 SQLite 做设备归属，内置 4 层防半开僵尸连接保护：

| 环境变量 | 默认值 | 作用 |
| --- | --- | --- |
| `TAP_BIND` / `TAP_PORT` | `0.0.0.0` / `3000` | 对外监听地址与端口（配合 §8.1 防火墙或改为 Tailscale IP） |
| `TAP_CLIENT_KEEPALIVE_MS` | `15000` | 入站连接开启 TCP keepalive，探测死对端 |
| `TAP_BODY_IDLE_S` | `90` | 请求体上传期间连续 90 秒无字节到达，返回 `408 body_idle_timeout` 并释放槽位；持续慢传会不断重置计时 |
| `TAP_UPSTREAM_HEADERS_S` | `900` | 请求体发完后 15 分钟无上游响应头，返回 `504 upstream_headers_timeout` |
| `TAP_STREAM_IDLE_S` | `600` | SSE 流式输出期间连续 10 分钟无数据则断开回收 |
| `TAP_PRIORITY_IPS` / `TAP_INFERENCE_*` | 空 / `2`、`6`、`180s` | 可选高优 IP 排队门控（`TAP_INFERENCE_PARALLEL=2`、`TAP_INFERENCE_MAX_QUEUE=6`、`TAP_INFERENCE_WAIT_S=180`；开启时建议把 `TAP_INFERENCE_WAIT_S` 调到 `360` 与 `tier-d-par2` 的 `QUEUE_TIMEOUT=360` 对齐，参见 `services/x99-api-tap/inference-priority.conf.example`） |

宿主机查询在途请求或人工中止异常长请求（将 `<id>` 替换为 `/inflight` 返回的实际请求 ID，例如 `tap-11`）：

```bash
curl -sS http://127.0.0.1:3009/inflight | jq '.inflight'
curl -sS -X POST http://127.0.0.1:3009/abort/<id>
```

### 8.3 编程 Agent 客户端参数建议（Route C / D 通用）

- **上下文与输出上限**：在 OpenAI 兼容编程 Agent 客户端（如 `dsh`、`pi` 等）中，把 `contextWindow` 标为 `262144`，`maxTokens` 留足 `65536` 给思考与代码输出。
- **自动压缩线**：设为 **`80%–85%`**（约 `205K–220K`），保留尾部 **`10%–15%`**。不要把压缩线压到 `140K`——代码代理压缩后起步常达 `45K–65K`，`140K` 撑不到三轮工具调用就会反复重置前缀缓存。
- **Agent 红线**：关闭 `preserve_thinking`（回灌上一轮思考链易诱发死循环）；`presence_penalty` 保持 `0.0`（避免破坏工具调用 XML/JSON 格式）。

---

## 9. Route D 远程组网进阶与只读监控面板 `x99-monitor`

### 9.1 链路核验与可选国内私有 DERP 中继

在客户端和推理机上用 `tailscale status` 与 `tailscale ping <服务器节点名>` 检查链路。输出 `via <公网IP:端口>` 代表已 P2P 打洞直连。若跨校园网或对称 NAT 长期退回海外官方 DERP（Tailscale 中继服务器，如 `lax`/`tok`）且延迟 `>150 ms` 或丢包，可用一台国内低配云主机（2 vCPU / 2 GiB，较高峰值带宽）自建防白嫖私有 `derper`：

1. **云主机安全组**放行自定义 TLS 端口（如 `TCP 34433`，避开 443 备案限制）与 STUN（NAT 穿透探测）端口 `UDP 3478`。
2. **安装 `derper` 并生成带 IP 备用名（SAN）的自签证书**（云主机需已安装 Go `>= 1.22` 与 `openssl`）：
   ```bash
   go install tailscale.com/cmd/derper@latest
   sudo install -m 755 "$(go env GOPATH)/bin/derper" /usr/local/bin/derper
   sudo mkdir -p /etc/derper /var/lib/tailscale /run/tailscale
   PUB_IP="<云主机公网IP>"
   sudo openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
     -keyout "/etc/derper/${PUB_IP}.key" -out "/etc/derper/${PUB_IP}.crt" \
     -subj "/CN=${PUB_IP}" -addext "subjectAltName=IP:${PUB_IP}"
   ```
3. **用 systemd 常驻运行 userspace `tailscaled`（不改云主机路由表）与带 `-verify-clients` 的 `derper`**（切勿在前台直接阻塞运行）：
   - `/etc/systemd/system/tailscaled-derp.service` 执行：`/usr/sbin/tailscaled --tun=userspace-networking --state=/var/lib/tailscale/tailscaled.state --socket=/run/tailscale/tailscaled.sock`，启动后执行一次 `sudo tailscale --socket=/run/tailscale/tailscaled.sock up --hostname=private-derp` 登录同一 Tailnet；
   - `/etc/systemd/system/derper.service`（`After=tailscaled-derp.service`）执行：
     ```text
     /usr/local/bin/derper -hostname=<云主机公网IP> -a=:34433 -http-port=-1 -stun -stun-port=3478 -certmode=manual -certdir=/etc/derper -verify-clients
     ```
     `-verify-clients` 会通过本机 `tailscaled.sock` 核验接入节点公钥，非本 Tailnet 设备一律拒绝转发。
4. **在 Tailscale 控制台 ACL 加入自定义 `derpMap`**（私有 `RegionID` 取 `900–999`，无 IPv6 务必写 `"IPv6": "none"`，自签 IP 证书设 `"InsecureForTests": true`）：
   ```json
   "derpMap": {
     "OmitDefaultRegions": false,
     "Regions": {
       "901": {
         "RegionID": 901,
         "RegionCode": "cn-private",
         "RegionName": "Private CN DERP",
         "Nodes": [
           {
             "Name": "901a",
             "RegionID": 901,
             "HostName": "<云主机公网IP>",
             "IPv4": "<云主机公网IP>",
             "IPv6": "none",
             "DERPPort": 34433,
             "STUNPort": 3478,
             "InsecureForTests": true
           }
         ]
       }
     }
   }
   ```
5. 两端执行 `tailscale netcheck` 与 `tailscale ping <服务器节点名>`，确认 `cn-private` 成为 Preferred DERP（同区通常 15–50 ms，0% 丢包）。

### 9.2 只读监控面板 `x99-monitor`（`:8090`）

`services/x99-monitor/` 由单文件 Liquid Glass v2.0 前端 `index.html`（110 KB）、纯 Python 标准库后端 `server.py`（85 KB）与 `rapl.py`（2 KB）组成，零前端构建依赖，对 GPU 零额外算力开销。

- **只读与安全边界**：仅暴露 3 个只读 GET 路由（`/api/snapshot`、`/api/power`、`/api/health`），无任何 `POST` 写接口；以 `mode=ro` 只读打开 New API SQLite 且仅查字段白名单，不读 API Key 原文；`x99-monitor-rapl.service` 以最小权限采集 Intel RAPL（CPU/内存硬件功耗计数器）写入 `/run/x99-monitor-power/rapl.json`。
- **8 个展示区块**：顶栏轮询频率与主题切换、三联核心概览（吞吐/MTP/Expert、双卡显存/结温/功耗墙、宿主机内存/缓存/磁盘）、风扇与温度条、实时并发槽位与 `x99-api-tap` 设备归属、`24h/6m` 流量趋势与活跃设备排行、整机墙上估算功耗与可选电费（`1h/1d/7d/30d`）、New API ↔ Strata 融合调用流水、Tailscale 节点延迟与底层规格。
- **跨平台与时区说明**：无 Intel RAPL 的主机自动隐藏整机估算功耗，双卡 `hwmon`、吞吐、并发与调用流水均正常；`server.py` 内置日切与时间展示固定按 `UTC+8`（`CST`）计算。

`server.py` 全部 14 项环境变量（修改 `/etc/systemd/system/x99-monitor.service` 后执行 `sudo systemctl daemon-reload && sudo systemctl restart x99-monitor.service`）：

| 环境变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONITOR_BIND` | `127.0.0.1` | 监听地址；远程查看请设为 Tailscale 或内网 IP（勿绑公网 `0.0.0.0`） |
| `MONITOR_PORT` | `8090` | HTTP 监听端口 |
| `STRATA_BASE` | `http://127.0.0.1:8080` | Strata 回环地址 |
| `NEWAPI_BASE` | `http://127.0.0.1:3000` | New API / Tap 状态探测地址 |
| `TAP_BASE` | `http://127.0.0.1:3009` | `x99-api-tap` 回环归属查询地址 |
| `NEWAPI_DB` | `~/services/new-api/data/one-api.db` | New API SQLite 路径（只读打开） |
| `POLL_INTERVAL_S` | `2.5` | 后台采样周期（秒） |
| `PRICE_PER_KWH` | `0.0` | 电价（元/度）；`0` 隐藏电费，设为如 `0.55` 开启电费估算 |
| `POWER_EXTRA_WATTS` | `30.0` | 主板/风扇/NVMe 杂项估算功耗（瓦） |
| `POWER_PSU_EFFICIENCY` | `0.85` | 电源转换效率（`(0, 1]`），折算墙上交流功耗 |
| `POWER_WHOLE_MACHINE_STATE_PATH` | `<面板目录>/power-machine-state.json` | 跨重启电量累计状态文件 |
| `POWER_SAVE_INTERVAL_S` | `60.0` | 电量累计落盘间隔（秒） |
| `MONITOR_MAX_CONNS_PER_IP` | `2` | 单客户端 IP 最大并发连接数 |
| `MONITOR_SOCKET_TIMEOUT_S` | `20.0` | 单连接空闲超时（秒） |

---

## 10. 端到端验收门禁与排障速查

### 10.1 按路线执行验收门禁

- **Route C（`tier-c-solo`，未安装 `:3000` 网关）**：`verify-x99-p12.sh` 的 `[1]` 项强制探测 `127.0.0.1:3000/api/status`，且 `--byield`/`--oversize`/`--all` 仅适用于 `tier-d-par2`。Route C 直接运行以下 `:8080` 冒烟即可：
  ```bash
  export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
  curl -sS http://127.0.0.1:8080/health
  curl -sS http://127.0.0.1:8080/v1/chat/completions \
    -H "Content-Type: application/json" \
    -d '{"model":"qwen3.8-flash-next","messages":[{"role":"user","content":"Reply with OK"}],"max_tokens":8,"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}'
  "$DATA_DIR/current/scripts/strata-env.sh" status
  ```
- **Route D（`tier-d-par2`，已装完整网关）**：先跑 `verify-x99-p12.sh`（默认 5 项约 15 秒，加 `--all` 跑完整 7 项约 7 分钟），再补一条真正走过 `:3000`（`x99-api-tap -> new-api -> strata`）的带令牌端到端测试和 `:8090` 健康检查（因为 `verify-x99-p12.sh` 的聊天请求直连 `:8080`，不测 New API 渠道配错的问题）：
  ```bash
  export DATA_DIR="${DATA_DIR:-$HOME/strata-data}"
  "$DATA_DIR/current/scripts/verify-x99-p12.sh"
  # 如需验证 BYIELD 短请求插队与 248K 超预算直通 NVMe 溢写，加 --all：
  # "$DATA_DIR/current/scripts/verify-x99-p12.sh" --all

  # 补充验证网关推理全链路（:3000 -> :3001 -> :8080）与监控接口（:8090）
  curl -sS http://127.0.0.1:3000/v1/chat/completions \
    -H "Authorization: Bearer <你在NewAPI签发的sk-...令牌>" \
    -H "Content-Type: application/json" \
    -d '{"model":"qwen3.8-flash-next","messages":[{"role":"user","content":"Reply with E2E_OK"}],"max_tokens":16,"temperature":0,"chat_template_kwargs":{"enable_thinking":false}}'
  curl -sS "http://$(tailscale ip -4):8090/api/health"
  ```

参考机（`x99-p18-v1.0`，`tier-d-par2`，2026-12-04 上线实测）验收项与脚本断言值：

| 门禁项 | 脚本实际断言条件 | 参考实测值与注意点 |
| --- | --- | --- |
| `[1]` 服务健康 | `:8080/health` `loaded: true`；`:3000/api/status` `success: true` | 全过（`:3000` 由 `x99-api-tap` 反代至 `:3001`，验收期间两者均须在线；渠道推理按上方 `curl` 补测） |
| `[2]` 短聊冒烟（直连 `:8080`） | 返回含 `'ok'` | `0.62s` |
| `[3]` 预填充校准（直连 `:8080`） | 80 行标称 `2K prefill`、断言 `prompt_tokens >= 1800`（`Qwen3.8` 分词实际约 `3.6K` tok） | `6.10s` 返回 `'PREFILL_OK'` |
| `[4]` HIP 视觉塔（直连 `:8080`） | 64×64 纯红 PNG 返回含 `'red'` | `1.33s` 返回 `'Red'`（GPU 常驻 `956 MiB`） |
| `[5]` 硬件与内存护栏 | `MemAvailable >= 1500 MiB`、双 MI50 `cap in (170, 180)`、`pwm1 == 255`、结温 `<100°C`、日志 `below 512 == 0` | `MemAvail 9,585 MiB`、`Mlocked 48,448 MiB`、`42/46°C`（`180W/180W`）、`below 512 = 0`（自设非 170/180W 功耗墙需同步调整断言；该项扫描整份当前日志，若旧日志曾有 `below 512` 需先轮转） |
| `[6]` `BYIELD` 短请求插队（仅 `tier-d-par2`） | `dt_s < dt_l * 0.65` 且 `<35s`，日志含 `gives way at` | `2026-12-04` 实测：66.8K 途中短请求在 `8,192 tok` 边界让出（`112.4 ms`），`6.85s` 完成返回，长请求 `55.62s` 续读完成（需在空闲窗跑，另一槽被占满会排队） |
| `[7]` `#6936` 超预算直通 SSD（仅 `tier-d-par2`） | 出现 `direct-spilled`、零拒存、续问 `<25%` 冷算耗时且召回暗语、`fincore == 0 bytes` | 同存储层实测：`243,665 tok`（`4,422 MiB`）`82.3 ms` 停泊、`13.0s` 落盘、`2.65s` 准确召回、`fincore = 0 bytes`（`fincore` 来自 `util-linux`，较慢 SSD 若 3.5s 未刷完盘可在脚本第 199 行 `time.sleep(3.5)` 适当加长等待） |

### 10.2 常见故障速查

| 现象 | 根因 | 处理办法 |
| --- | --- | --- |
| 40K prefill 跌回 `~760–820` 或日志报 `cannot open ...5.7.0...txt` | 脱离 `ROCm 7.14` 容器（内含 `rocBLAS 5.5.0`），或关掉了 `STRATA_HIP_PROMPT_F16=1` | 使用 `mixa3607/rocm-gfx906:7.14-complete` 与 `STRATA_HIP_PROMPT_F16=1`，核实引擎日志双卡均打印 `rocBLAS tuning enabled (196 rows, 170 with a solution ...)` |
| 视觉请求突然慢到几十秒（退回 CPU 编码） | 编译 `strata-vision` 时误把 `STRATA_VISION_HIP_ARCHS` 设为 `gfx906:sramecc+:xnack-`；`gpu_arch.h` 仅按裸 `gfx906` 匹配 | 引擎保持 `HIP_ARCH=gfx906:sramecc+:xnack-`，视觉塔保持 `-DSTRATA_VISION_HIP_ARCHS=gfx906` 重编，并确认日志出现 `loaded ... on the GPU` |
| 找不到 `strata-x99-p18-full` 二进制 | `x99-p18-v1.0` 为兼容打包与验收脚本保留了 `strata-x99-p12-full` 文件名 | 核对 `readlink -f "$HOME/strata-data/current"` 指向 `releases/x99-p18-v1.0` 且 `manifest.json` 为 `x99-p18-v1.0` 即可，勿改名 |
| `tier-d-par2` 长上下文反比旧版慢 `+1–2 ms/w` 或预填充跌 `-7%` | 在 `P17_V1_EXACT=1` 之外手动打开了 `STRATA_L2_PF=1` / `STRATA_MTP_SHARED_BRANCH=1`（HIP 下发射 48 空核 + 48 屏障），或关掉 `STRATA_P17_HOST_PIPE=1` 同时开 `STRATA_AUX_CPUS=auto`（把 7 个预填充线程压在单核 `CPU 16` 上） | 保持档位默认 `P17_V1_EXACT=1`（由 `strata-env.sh` 排在 `$SCHED_ENV` 之后注入 `L2_PF=0`、`MTP_SHARED_BRANCH=0`、`P17_HOST_PIPE=1`），检查 `/proc/<pid>/environ` 确认未覆写 |
| 重启服务器后 `:3000` 全部报 `502` | `strata-run` 容器仅运行 `sleep infinity`，Strata 引擎不随系统自启 | 执行 `"$HOME/strata-data/current/scripts/strata-env.sh" start` 重新拉起引擎 |
| `--preflight` 报缺 `node:sqlite` 或 `x99-api-tap` 启动失败 | Ubuntu 24.04 默认 apt 是 Node v18.19，或用 `nvm` 安装而 systemd 写死 `/usr/bin/node` | 按 §2.1 通过 NodeSource 装系统级 Node 22 LTS（确保 `/usr/bin/node --version >= v22.5`） |
| 推理中途偶发 2–10 秒卡顿 | `kcompactd0` 迁移页触发 KFD `evict_userptr`，常见于容器漏加 `--ulimit memlock=-1:-1` 导致 `mlock` 打印 `errno=12` 退化 | 确认容器带 `--ulimit memlock=-1:-1`（查 `docker inspect strata-run`）且已开 `STRATA_HOST_MLOCK=1` 与 `STRATA_POST_LOAD_DROP_CACHE=1` |
| 宿主机配了静态 HugePages 后可用内存暴跌、频繁 major fault | Strata 使用常规 4KB 页 + `mlock`，不消费静态 2 MiB 大页 | 保持 `vm.nr_hugepages=0` 并 `sudo sysctl --system` |
| 调高 `--pcie-frac` 后吞吐反降 | DDR3-1600 带宽先于 CPU 算力打满（实测 `0.50` 掉 `-4.8% / -6.2%`） | 保持 `--pcie-frac 0` 全 GPU 执行 |
| 200K+ 会话切换后日志报 `skip parking` | 未设 `--conversation-cache-min-free-mib 1024`（默认 `2560`），或未用含 `#6936` 补丁的引擎 | 确认运行 `/data/current/bin/strata-x99-p12-full` 且配置含 `--conversation-cache-min-free-mib 1024` |
| 面板显示 `0/2 槽` 但请求卡在网关数分钟 | 跨网慢速上传 400–500 KB 请求体，或半开 TCP 占槽 | 查 `curl -s http://127.0.0.1:3009/inflight`；90s 无字节由 `tap.mjs` 自动回收，或 `POST /abort/<id>` 立刻中止；频繁跨网丢包按 §9.1 建私有 DERP |
| 浏览器打不开 `http://<IP>:8090` | `--services` 默认 `MONITOR_BIND=127.0.0.1`，或被 `ufw` 拦截 | 传入 `MONITOR_BIND=<Tailscale或内网IP>` 重跑 `--services`（脚本会自动重启服务），并核实 `ufw` 已放行 `tailscale0` 的 `8090/tcp` |
| 引擎冷启动超 3 分钟触发超时 | `POST_LOAD_DROP_CACHE=1` 下每次冷启从 NVMe 读约 `34.4 GiB` 需 `210–245s` | 保持健康检查超时 `>= 360s`（`strata-env.sh` 默认 `360s`） |
| 退出引擎后风扇变慢、满载过热 | `amdgpu` 进程退出时会重置 hwmon 风扇与功耗墙 | 核实 `systemctl is-active mi50-guard.timer` 为 `active` |
| `dmesg` 反复报告同一 `pfn` 的 ECC 软下线 | 单条内存出现可纠正坏页 | 按 §1.2 在 `/etc/default/grub` 加**三反斜杠** `memmap=64K\\\$0x<对齐地址>` 并 `update-grub`，核查 `/boot/grub/grub.cfg` 中保留字面 `\$` |
