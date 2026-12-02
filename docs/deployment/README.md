# CogLink 部署、安装与使用

> 本目录是 center / edge / client 部署、安装与使用文档的单一入口。
> 历史轮次记录、测试流程、包契约与发布命名规范仍保留在
> [`docs/delivery/`](../delivery/)。

## 按任务找文档

1. **中心部署 / 升级**：[交付与部署手册](交付与部署手册.md)（现场操作；§四之六 为 1.4.x v2 包升级，§五之二 为客户端管理/待发布）、[CI-CD-center](CI-CD-center.md)（center Release 流水线）
2. **双站点总 Runbook**：[CI-CD-交付手册](CI-CD-交付手册.md)
3. **per-center 客户端 / Edge 包导出**：[CI-CD-per-center](CI-CD-per-center.md)
4. **Agent 自安装**：[agent-client-install](agent-client-install.md)
5. **一次性登记码**：[client-登记码-使用教程](client-登记码-使用教程.md)
6. **最终用户使用**：[client-使用说明](client-使用说明.md)
7. **可选发送方 kit**：[agent-kit](agent-kit.md)
8. **换中心 / 换令牌 / 知识库迁移**：[换中心与令牌配置指南](换中心与令牌配置指南.md)

## 先看哪个

- 第一次构建并部署 center：先看 1 的 `CI-CD-center`，再按 `交付与部署手册` 现场安装。
- site-a / site-b 双站点发布：直接看 2 的总 Runbook。
- 已有 center、准备导出客户端与 Edge 包：看 3。
- 只处理终端接入：按 4 → 5 → 6 的顺序看。
- 由发送方生成一次性 client kit：看 7。
- 迁移 center、轮换令牌或搬知识库：看 8。

历史 R* 记录、[测试流程](../delivery/测试流程.md)、
[package-contract-v2](../delivery/package-contract-v2.md) 与
[发布命名规范](../delivery/发布命名规范.md) 未移动到本目录，继续从
`docs/delivery/` 查阅。
