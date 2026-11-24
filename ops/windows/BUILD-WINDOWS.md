# 在 Windows 上构建 edge 与 client

## 一、前置

| 需要 | 版本 | 说明 |
|---|---|---|
| Windows | 10 / 11 / Server 2019+ | x86_64 |
| Python | **3.12** | 安装时勾选 `Add python.exe to PATH` |
| uv | 最新 | 安装命令见下方「安装 uv」 |
| 磁盘 | ≥ 3 GB | 依赖 + 两个 onefile 产物 |

不需要 Visual Studio、不需要编译工具链（PyInstaller 用预编译 wheel）。

**安装 uv**：

```powershell
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## 二、一条命令

```powershell
cd <仓库根目录>
powershell -ExecutionPolicy Bypass -File ops\windows\build-windows.ps1
```

脚本会：检查环境 → `uv sync` → 用 `COGLINK_BUILD_PLATFORM=windows-x86_64` 覆盖
`release-v1.yaml` 声明的平台（**不改文件**）→ `tools/build.py --only client --only edge`
→ 打印产物与 MD5。

## 三、预期产物

```
dist\coglink-client-1.0.0-windows-x86_64.zip
dist\coglink-edge-1.0.0-windows-x86_64.zip
```

冒烟：解压后 `bin\coglink-client.exe --version` 应为 `1.0.0`（脚本已自动跑）。

## 四、大概率会遇到的报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `uv: command not found` | uv 没装或没进 PATH | 重开终端；或 `%USERPROFILE%\.local\bin` 加进 PATH |
| `PyInstaller: command not found` | `uv sync` 没跑到 | 单独跑 `uv sync --all-groups` |
| `ModuleNotFoundError: mcp` | 同上，dev 组没装 | `uv sync --all-groups` |
| 构建成功但 `--version` 报 `Failed to execute script` | 隐藏导入缺失 | 看 `build\coglink-*\warn-*.txt`，把模块名加进 `tools/build.py` 的 `hiddenimports` |
| `PermissionError: dist\...` | 产物被占用 | 关掉正在运行的同名进程后重试 |

## 五、已知的平台缺口（本轮不解决）

Windows 包能**构建**，但以下功能在 Windows 上**没有实现**，属 R7：

| 缺口 | 影响 |
|---|---|
| 进程组终止只做了 POSIX（`killpg`/`setsid`） | 取消长命令时，Windows 上杀不掉子进程树（TASK-010、EDGE-010） |
| 服务安装只有 systemd | Windows 没有计划任务安装（EDGE-005、AGT-005） |
| `install.sh` 是 bash 脚本 | Windows 上不能直接跑；解压后手动放二进制与配置 |

## 六、最省事的部署方式（不装服务）

```powershell
# 解压到任意目录
Expand-Archive dist\coglink-client-1.0.0-windows-x86_64.zip -DestinationPath C:\coglink\client
C:\coglink\client\bin\coglink-client.exe --version
```

edge 同理；注册仍要 `coglink-agent.exe enroll --token ... --center ...`，与 Linux 一致。
