# 安装 Edge 与轮换登记令牌

每个 Edge ZIP 解压后只有一个可执行文件。程序默认使用构建期内嵌的站点地址、CA 与登记令牌，
现场在可执行文件目录保留 `state/` 和 `logs/`。需要替换配置时可重新出包或用 `--config` 指定完整配置。
具体优先级见[交付与部署手册](../deployment/交付与部署手册.md#442-edge-单文件的构建与配置)。

## 安装

1. 从私有 Release 下载对应平台的 ZIP 和 Release 的 `SHA256SUMS`，核对后解压。
2. Linux 运行 `./coglink-edge run`。Windows 双击 `coglink-edge.exe`，或在终端运行
   `coglink-edge-console.exe run`。
3. 需要单独执行首次登记时，运行 `./coglink-edge enroll`。用 `./coglink-edge status` 查询登记状态。
   Windows 终端使用 `coglink-edge-console.exe` 执行同样的子命令。

## 轮换或换站点

1. 在目标站点签发新的登记令牌，并更新 GitHub Environment 的 `EDGE_ENROLL`。
   默认环境为 `site-b`。站点地址或 CA 有变化时，同步更新 `CONFIG` 和 `CA_CRT`。
2. 按发布手册派发对应平台的 Edge 工作流，再用新可执行文件替换旧文件。
3. 升级已有设备时保留程序目录中的 `state/`。首次登记才会使用新令牌。

`--version` 在 stdout 打印版本，在 stderr 打印内嵌配置指纹。详见 [Per-center v2 出包 CI/CD](../deployment/CI-CD-per-center.md) 。
