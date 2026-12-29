# 在 Windows 上构建 edge 与 client

## 一、前置

| 需要 | 版本 | 说明 |
|---|---|---|
| Windows | 10 / 11 / Server 2019+ | x86_64 |
| Python | **3.12** | 安装时勾选 `Add python.exe to PATH` |
| uv | 最新 | 安装命令见下方「安装 uv」 |
| 磁盘 | ≥ 3 GB | 依赖 + Client 及 Edge GUI/console 产物 |

不需要 Visual Studio、不需要编译工具链（PyInstaller 用预编译 wheel）。

**安装 uv**：

```powershell
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## 二、构建

准备含 `plink.exe`、`pscp.exe`、`puttygen.exe`、`LICENSE.txt` 的 PuTTY 构建目录。
`tools/build_putty.py` 的默认 Windows 产物目录为 `build/putty/win64`。启动前在当前进程环境设置
`EDGE_ENROLL`、`CONFIG`（包含站点 `center_id` 和 `server.public_url` 的 YAML）和 `CENTER_ID`。
默认信任模式下省略 `CA_CRT` 和 `CA_SHA256`。如需自定义 CA，将单张 PEM 证书写入 `CA_CRT`，
并可用 `CA_SHA256` 核对该证书的指纹。两种模式均启用 TLS 校验。

```powershell
powershell -ExecutionPolicy Bypass -File ops\windows\build-windows.ps1 `
  -EdgeCenterFromEnv -EdgeCenterVersion $CenterVersion -PuttyDir $PuttyDir
```

环境模式要求 `-EdgeCenterVersion` 指定已部署 Center 版本。省略 `-PuttyDir` 时使用仓库内的默认目录。
默认同时构建旧版 Client 开发包和 v2 Edge 包。只需要 Edge 时加 `-EdgeOnly`。

## 三、预期产物

```text
dist\coglink-client-<legacy-version>-windows-x86_64.zip
dist\CogLink-Edge-<edge-version>-windows-x86_64.zip
dist\CogLink-Edge-<edge-version>-windows-x86_64-console.zip
```

两个 Edge ZIP 分别只含 `coglink-edge.exe` 或 `coglink-edge-console.exe`。脚本会运行控制台版的
`--version` 做冒烟检查。

## 四、大概率会遇到的报错

| 报错 | 原因 | 处理 |
|---|---|---|
| `uv: command not found` | uv 没装或没进 PATH | 重开终端；或 `%USERPROFILE%\.local\bin` 加进 PATH |
| `PyInstaller: command not found` | `uv sync` 没跑到 | 单独跑 `uv sync --frozen --extra client --extra edge` |
| `ModuleNotFoundError: mcp` | 同上，dev 组没装 | `uv sync --frozen --extra client --extra edge` |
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

Edge 解压后可双击 GUI 版运行，或执行 `coglink-edge-console.exe enroll` 完成登记。站点配置随可执行文件交付。
