---
name: coglink-admin
description: 通过 CogLink center 的 /api/v1/admin 接口审核知识库提交、维护草稿、发布版本、查看分发与被控端设备。只走 HTTP，不提供 MCP。
---

# CogLink 中心端管理

本 Skill 与 center 管理页面共用同一套 `/api/v1/admin/*` 语义：页面怎么操作，这里就怎么调用。

## 能做

- 列出 / 查看知识库提交，并给出审核结论
- 维护草稿、撤销草稿变更（必须带 `expected_revision`）
- 发布新版本（版本号由 center 在事务里分配，不自选）
- 查看节点分发与应用情况
- 按「最久未连」查看被控端、重置身份、按天数批量清理（先 `dry_run`）
- 查询审计日志

## 不能做

- 直接修改已发布版本的文件
- 绕过 `expected_revision` 并发写
- 读取任何 `device_secret`（所有输出只有 `device_code`）
- 向 edge 下发任务或执行命令（那是控制端 `ljb_*` 的范围）
- 删除审计

## 连接方式

读 `connect/coglink-admin.json`：

- `api_base`：center 对外地址
- `auth.token_ref`：管理员令牌在系统钥匙串里的条目名
- `openapi`：接口快照路径

凭据只从钥匙串读取，不写进本 Skill 或任何随包分发的文件。
