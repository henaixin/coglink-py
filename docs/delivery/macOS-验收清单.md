# macOS arm64 验收清单（R26）

> 用途：`specs/R26-macos-arm64.md` §7 的可执行版本。逐项勾选，未跑 = 未验收。
> 适用版本：1.4.2.6 起（macOS 首发）· 平台：`macos-arm64` · 最低系统：macOS 13.0
> 最后更新：2026-12-08

## 〇、准备

```bash
uname -m && sw_vers          # 期望 arm64；ProductVersion ≥ 13.0
xcode-select -p              # 期望有 CommandLineTools（codesign / plutil / lipo）
```

- [ ] 构建机/验收机是 **Apple Silicon**（Intel 不在支持范围，D6）
- [ ] 系统 ≥ **13.0**（D4）
- [ ] 有一个可用的 center（`center-info.yaml`）与一台可连的被控端

## 一、Linux 预检（不需要 Mac，已跑过一轮）

这一段验证"导出/校验链"，用假 Mach-O 即可；任何一项失败都不用上真机。

```bash
# 1) 假二进制（Mach-O 64 位小端头）与最小 center-info
printf '\xcf\xfa\xed\xfe' > /tmp/edge.bin && head -c 4096 /dev/zero >> /tmp/edge.bin
openssl req -x509 -newkey rsa:2048 -nodes -keyout /tmp/k.pem -out /tmp/ca.pem -days 1 -subj "/CN=Smoke CA"

# 2) 导出两个包（--platform macos-arm64）
python tools/export_edge_v2.py --center-info C --version V --platform macos-arm64 \
  --binary /tmp/edge.bin --out /tmp/out --edge-name site-a
python tools/export_client_mcp_v2.py --center-info C --version V --platform macos-arm64 \
  --binary /tmp/edge.bin --out /tmp/out --enrollment-template

# 3) 子集 release.yaml 校验
python tools/verify_v2_packages.py --release /tmp/release-subset.yaml --packages /tmp/out \
  --expect-center-id <CENTER_ID>
```

- [x] 2026-12-08 实测：两个 pack `OK`、`2 package(s)`（`C`/`V` 用 9.9.9 假数据）
- [x] edge zip 树 = `coglink-edge`、`CogLink Edge.app/Contents/Info.plist`、`.../MacOS/launch`、`manifest.json`、`SHA256SUMS`
- [x] 权限：`launch` 0755、`Info.plist` 0644、`coglink-edge` 0755
- [x] client zip 权限：`bin/coglink-client` 0755、`config/client.yaml` 0600、CA 0644
- [x] 非 Mach-O 二进制被拒，退出码 1
- [x] 解压后直接跑 `Contents/MacOS/launch run --no-gui`，参数原样到达包根二进制

## 二、构建（macos-14 runner 或本机 Mac）

- [ ] `uv sync --frozen --all-extras` 成功，`python -c "import PySide6"` 成功
- [ ] `MACOSX_DEPLOYMENT_TARGET=13.0` 已设置（CI 里在 build 之前导出）
- [ ] `uv run python tools/build.py --only client` →
      `file dist/coglink-client` = `Mach-O 64-bit executable arm64`
- [ ] `otool -l dist/coglink-client | grep -A3 LC_BUILD_VERSION` → `minos 13.0`
- [ ] `codesign -dv --verbose=4 dist/coglink-edge` → `Signature=adhoc`
- [ ] `./dist/coglink-edge --version` 正常（含内嵌配置摘要）
- [ ] `./dist/coglink-client --version` 正常

## 三、导出与校验（CI `macos-export` job）

- [ ] `platforms: macos` 时只跑 macOS job（linux/windows job 被 `if` 排除）
- [ ] `lipo -archs` 两个二进制都是 `arm64`
- [ ] `plutil -lint "CogLink Edge.app/Contents/Info.plist"` 通过
- [ ] `sh -n "CogLink Edge.app/Contents/MacOS/launch"` 通过
- [ ] `plutil -extract CFBundleExecutable raw ...` = `launch`
- [ ] `macos-release.yaml` 子集校验 `OK 2 package(s)`
- [ ] 产物 SHA256SUMS 自校验通过（`shasum -a 256 -c`）
- [ ] 未配置证书时，Developer ID/公证 step 被跳过（不报错）

## 四、交付包（Mac，按现场方式取包）

```bash
gh release download <site>-clients-v<version>-<center_id> -p '*macos-arm64*'
unzip -q CogLink-Edge-<version>-macos-arm64.zip
xattr -l CogLink-Edge-<version>-macos-arm64      # 期望：无输出（gh 下载不带隔离属性）
```

- [ ] 解压后 `coglink-edge` 与 `launch` 都有执行位
- [ ] `./coglink-edge --version` 正常，`./coglink-edge doctor --json` 能出结果
- [ ] `doctor --json` 的 `state`/`logs` 落在 `~/Library/Application Support/CogLink/edge/`
- [ ] **Finder 双击 `CogLink Edge.app`**：窗口出现、Dock 有图标、菜单栏显示 CogLink Edge
- [ ] 窗口显示设备码；关闭终端/退出后设备离线（`status` 变 degraded）
- [ ] 关闭窗口后进程退出（不残留后台进程）

## 五、功能（真机，逐条对应 `ssh_exec` 等动作）

- [ ] `exec`：`uname -a` 退出码 0，stdout 正常
- [ ] `tcp_probe` / `http_request` 正常
- [ ] `ssh_exec`（用系统 `/usr/bin/ssh`）：密钥认证成功；密码认证走 askpass 分支需单独确认（R25 的 POSIX 路径）
- [ ] `serial_exec`：`op=list` 能看到 `/dev/cu.*`；白名单命中后能开关串口
- [ ] 只读目录场景：把包放到不可写目录，`doctor` 不崩，报可读原因

## 六、客户端（MCP）

- [ ] `bin/coglink-client doctor --config config/client.yaml` 通过
- [ ] `init --enrollment-code-file` 兑换成功，`node_id` / `client_token` 写入
- [ ] MCP host（Claude Desktop / 其它）能加载 `mcp/coglink.mcp.json`，工具列表是 17 个
- [ ] `token_store: keyring` 首次写入与重启后读取都成功
- [ ] 改成 `token_store: file` 也能工作（钥匙串受限时的退路）

## 七、Gatekeeper 与签名

- [ ] `codesign -dv --verbose=4 coglink-edge` 有 ad-hoc 签名；`codesign --verify --strict` 通过
- [ ] **浏览器下载**的包（带 quarantine）双击 `.app`：记录实际提示，按 README 用
      `xattr -dr com.apple.quarantine .` 后能启动
- [ ] `spctl -a -vv "CogLink Edge.app"` 的结论记录在案（预期 rejected：未公证）
- [ ] 未签名的 `.app` 外壳不触发"已损坏"（外壳只有脚本与 plist，无 Mach-O）

## 八、升级与回滚

- [ ] 旧包解压在新目录 → 覆盖为同一目录，`~/Library/Application Support/CogLink/edge/state/device.json` 不被覆盖
- [ ] 升级后不重复注册（`status` 仍是同一设备码）
- [ ] 删除 `CogLink Edge.app` 后 `./coglink-edge` 仍能终端启动（D1 回滚路径）
- [ ] 回滚到裸二进制：README 的四步说明可执行

## 九、已知限制（记录，不是缺陷）

| 限制 | 说明 |
|---|---|
| 仅 arm64 | Intel Mac 不支持（D6） |
| 最低 macOS 13.0 | 12.x 不在范围（D4） |
| `.app` 外壳不签名 | 外壳是 `sh` 启动器，`codesign` 要求 Mach-O 主可执行；二进制本身 ad-hoc 签名 |
| 无 launchd | 没有系统服务，关终端即离线（D7） |
| 未公证 | 浏览器转发的包会被 Gatekeeper 拦；`gh release download` 不受影响（D2） |
| 无 shell 安装器 | 解压即用，没有 `install.sh`（D7） |

## 十、结论模板

```text
版本：<version>   平台：macos-arm64   验收机：<机型>/<macOS 版本>
Linux 预检：通过（2026-12-08）
构建：通过 / 未跑
导出与校验：通过 / 未跑
交付包解压：通过 / 未跑
功能：<n>/<m>   失败项：<列表>
Gatekeeper：<提示原文>   处置：<xattr / 无>
结论：可发布 / 阻塞（<原因>）
```
