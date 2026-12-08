# Windows 验收清单（R25 内置 OpenSSH）

> 用途：`specs/R25-edge-openssh.md` §11 的可执行版本。逐项勾选，未跑 = 未验收。
> 适用版本：1.4.2.6 起（R25 随版）· 平台：`windows-x86_64` · 最后更新：2026-12-08

## 〇、准备

```powershell
where.exe ssh          # 期望：找不到（验收机不能装 OpenSSH 客户端）
[Environment]::OSVersion.Version
```

- [ ] 验收机是 **未安装 OpenSSH 客户端** 的 Win10 22H2 / Win11 24H2 / Server 2022 之一
- [ ] 有一台可连的目标主机（密钥、密码、agent 三种认证各一个场景）
- [ ] 有一台只支持 `ssh-rsa`/SHA-1 的老设备（用于 §5）

## 一、Linux 预检（不需要 Windows，2026-12-08 已实测）

### 1.1 askpass 交叉编译

```bash
sudo apt-get install -y gcc-mingw-w64-x86-64 binutils-mingw-w64-x86-64
python3 tools/build_askpass.py
objdump -p build/askpass/win64/coglink-askpass.exe | grep -E "Magic|Subsystem|DLL Name"
```

- [x] 产物 15,360 B，`Magic 020b (PE32+)`、`Subsystem 3 (Windows CUI)`
- [x] 只导入 `KERNEL32.dll` + `msvcrt.dll`（无第三方依赖）
- [x] sha256 由脚本打印并留档（构建机不同可能不同，以当次为准）

### 1.2 固定版本取回

```bash
python3 tools/fetch_openssh.py
python3 tools/fetch_openssh.py --check
ls -l build/openssh/win64/
```

- [x] 四个文件大小：`ssh.exe 1,500,960`、`libcrypto.dll 1,801,032`、
      `LICENSE.txt 21,552`、`NOTICE.txt 36,008`
- [x] 资产 sha256 `b67ff8be…d2a7957` 通过；缓存每次重算，`--check` 不联网
- [x] `COGLINK_OPENSSH_MIRROR` 可换前缀；镜像字节不符 → 失败，不静默降级

### 1.3 真 payload 的 Windows v2 包

```bash
cp build/askpass/win64/coglink-askpass.exe build/openssh/win64/
python tools/export_edge_v2.py --center-info C --version V --platform windows-x86_64 \
  --binary <edge.exe> --ssh-dir build/openssh/win64 --out <out> --edge-name site-a
python tools/verify_v2_packages.py --release <subset.yaml> --packages <out>
```

- [x] 包内新增 `ssh/{ssh.exe,libcrypto.dll,coglink-askpass.exe,LICENSE.txt,NOTICE.txt}`
- [x] 权限：`ssh/ssh.exe` 0755、`ssh/coglink-askpass.exe` 0755、`libcrypto.dll`/`*.txt` 0644
- [x] `verify_v2_packages` → `OK 1 package(s)`
- [x] 缺任一文件 → `ExportError`，**不产出半成品包**
- [x] 不给 `--ssh-dir` 时行为与旧版一致（不强制内置）

## 二、CI（`Export center bundles`，platforms 含 windows）

> 前置：`version` 输入必须等于 center 上 `center-info.yaml` 的 version；
> 若 center 仍是 1.4.2.4，先在 center 上
> `ops/docker/center/gen-center-info.sh --verify --refresh-version --version 1.4.2.6`。
> 注意：该工作流的 `publish` 是 `always()`，**派发即发布私有 Release**。

- [ ] `build-askpass` job 成功（ubuntu + MinGW），artifact 上传
- [ ] `windows-export` job 取到 artifact，`fetch_openssh.py` + `--check` 通过
- [ ] 导出结束的"Assert bundled SSH"步骤通过（zip 内含 `ssh/ssh.exe`）
- [ ] 发布产物里 Windows edge zip 含 `ssh/` 五项

## 三、开箱（Windows 真机，未装 OpenSSH）

- [ ] 解压 `CogLink-Edge-<v>-windows-x86_64.zip` → `ssh\ssh.exe` 与 `libcrypto.dll` 同目录
- [ ] 直接跑 `coglink-edge-console.exe doctor --json`：
      `ssh_client.source=bundled`、`version` 解析出 `10.4p1`、`askpass=true`
- [ ] `ssh_exec`（密钥）成功，`details.engine=openssh`、`details.source=bundled`
- [ ] `ssh_exec`（agent 认证）成功
- [ ] 关掉/挪走系统 ssh（`where ssh` 仍为空）后仍然成功

## 四、密码认证（R25 的核心修复）

- [ ] `ssh_exec`（密码）成功
- [ ] 密码 `a&b%PATH%c` 成功（旧 `.bat` 会把它改成 `a`）
- [ ] 密码 `p@ss"word`、结尾空格、中文、>256 B 均成功
- [ ] 密码 >1024 B → `E_INVALID_PARAMS`（不静默截断）
- [ ] `COGLINK_SSH_BIN` 指向系统 7.7 → 密码认证**仍可用**（askpass 独立解析）
- [ ] 进程列表/日志/argv 里看不到密码

## 五、老设备与降级

- [ ] 只支持 `ssh-rsa`/SHA-1 的设备：10.4 首次 `details.failure_kind=handshake_failed`
- [ ] 自动 legacy 重试成功，`details.legacy_fallback=true`，`attempts` 有两条
- [ ] `COGLINK_SSH_LEGACY=off` 时不再降级，错误里给出 `COGLINK_SSH_BIN` 指引
- [ ] 与系统 7.7 的握手结果对比记录在手册

## 六、离线与修复（B 层）

- [ ] 断网 + 删掉 `ssh\` 目录 → `ssh_exec` 返回 `reason=missing` + hint 含 `doctor --fix-ssh`
- [ ] 该失败 **5 秒内返回**（请求路径不联网）
- [ ] 启动时无网：预取失败只记日志，不影响注册与窗口
- [ ] 恢复网络后 `coglink-edge-console.exe doctor --fix-ssh` 成功，输出源/耗时/落点/版本
- [ ] 修复后 `ssh_exec` 立即可用（**不需要重启 edge**）
- [ ] 缓存被清空时，`--fix-ssh` 能把 `coglink-askpass.exe` 一起装回（从包内补）
- [ ] `COGLINK_SSH_MIRROR` 指向自建源时优先从内网取

## 七、安全软件与窗口

- [ ] Defender 全盘扫描后 `ssh\` 仍在
- [ ] 一台企业 EDR 环境：`bin\ssh` 不被拦；被拦时报 `reason=not_executable` 并给出 `COGLINK_SSH_BIN`
- [ ] windowed edge 起 `ssh.exe` **不弹控制台黑窗**（`CREATE_NO_WINDOW`）
- [ ] askpass 调用也不弹窗
- [ ] `coglink-askpass.exe` 未签名：记录 SmartScreen/AV 的实际提示

## 八、边界与回滚

- [ ] 只读/受限目录：缓存不可写 → `reason=download_failed`，不崩溃
- [ ] 升级：覆盖解压后 `state\device.json` 仍在，不重复注册
- [ ] 手工回滚：用 `COGLINK_SSH_BIN` 指回系统 ssh，确认可用
- [ ] 删除 `bin\ssh\` 后行为回到"未内置"（A 可单独回退）

## 九、已知限制（记录，不是缺陷）

| 限制 | 说明 |
|---|---|
| 仅 Windows 内置 | Linux/macOS 用系统 ssh，macOS 包不带 `ssh/` |
| `coglink-askpass.exe` 未签名 | 我方产物无 Authenticode；SmartScreen/EDR 可能提示 |
| 不做 plink | 极老设备两条路都不通时，只能 `COGLINK_SSH_BIN` 指系统 ssh |
| 不用 `.bat` askpass | Windows 上 ssh 不保证能拉起脚本，已改为 `.exe` |
| 无配置开关 | 关闭手段是环境变量：`COGLINK_SSH_BIN` / `COGLINK_SSH_PREFETCH=off` / `COGLINK_SSH_LEGACY=off` / `COGLINK_SSH_MIRROR` |

## 十、结论模板

```text
版本：<version>   平台：windows-x86_64   验收机：<Win 版本/构建号>
Linux 预检：通过（2026-12-08：askpass 编译 + 真 payload 包 + 校验）
CI：通过 / 未跑（原因）
开箱：<n>/<m>   密码认证：<n>/<m>   老设备：<通过/失败>
离线修复：<通过/失败>   安全软件：<提示原文>
结论：可发布 / 阻塞（<原因>）
```
