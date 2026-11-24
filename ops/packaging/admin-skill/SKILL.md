---
name: coglink-admin
description: 通过 CogLink center 的 /api/v1/admin 接口做中心端管理：审核知识库提交、维护草稿、发布版本、建节点、查看设备与任务、看审计。只走 HTTP，不含 MCP 工具。
---

# CogLink 中心端管理

本 Skill 只调用 center 的管理 HTTP 接口。连接信息与凭据全部来自包根的
`admin.yaml`；本文件位于 `skills/coglink-admin/`，所以配置路径是
`../../admin.yaml`。不要在 Skill 或脚本里写死任何 center 地址。

## 一、先读配置

打开 `../../admin.yaml`，读取以下字段：

| 字段 | 用途 |
|---|---|
| `center.api_base` | 管理 API 基址，已含 scheme、主机与端口（不含 `/api/...`） |
| `center.api_version` | 管理 API 版本，例如 `v1` |
| `center.ca_pem` | center 自签 CA；TLS 校验必须使用它 |
| `credentials.admin_token` | `Authorization: Bearer` 管理令牌 |

`admin_token` 是秘密：不要打印、不要写入日志、不要提交到仓库。`ca_pem` 是公开
证书，但仍按配置读取，不要改写成跳过校验。

## 二、认证与 TLS

- 每个请求都带 `Authorization: Bearer <credentials.admin_token>`。
- 使用 `center.ca_pem` 做 CA 校验；不要关闭 TLS 校验，也不要把 CA 写进 Skill。
- 不需要用户名/密码登录，也不需要 cookie 或 CSRF 令牌。
- 不要把令牌放进命令行参数（会出现在进程列表和 shell 历史）；优先用脚本从
  `admin.yaml` 读取后直接发请求。

## 三、推荐调用方式

下面的 Python 片段直接读取 `../../admin.yaml`，不会打印令牌或 CA：

```python
import ssl
import urllib.request
from pathlib import Path

import yaml

cfg = yaml.safe_load(Path("../../admin.yaml").read_text(encoding="utf-8"))
base = cfg["center"]["api_base"].rstrip("/")
api_version = cfg["center"]["api_version"]
token = cfg["credentials"]["admin_token"]
context = ssl.create_default_context(cadata=cfg["center"]["ca_pem"])


def call(method: str, path: str, body: bytes | None = None) -> bytes:
    request = urllib.request.Request(
        f"{base}/api/{api_version}{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(request, context=context) as response:
        return response.read()
```

调用示例（路径省略 `/api/<api_version>` 前缀）：

```python
print(call("GET", "/admin/overview").decode())
```

## 四、常用操作

| 想做什么 | 方法与路径 |
|---|---|
| 看概览 | `GET /admin/overview` |
| 看草稿状态 | `GET /admin/kb/draft` |
| 草稿里加/改文件 | `PUT /admin/kb/draft/files/<path>`，body 带 `expected_revision` |
| 发布新版本 | `POST /admin/kb/releases` |
| 列出提交 | `GET /admin/kb/submissions?status=pending` |
| 审核提交 | `POST /admin/kb/submissions/<id>/review` |
| 建知识库节点（拿 client_token） | `POST /admin/kb/nodes` |
| 列被控端 | `GET /admin/edge/devices` |
| 列任务 | `GET /admin/tasks?limit=20` |
| 取消任务 | `POST /admin/tasks/<task_id>/cancel` |
| 看审计 | `GET /admin/audit?limit=50` |

完整接口表见 `reference/api.md`。

## 五、必须遵守的约束

1. **写草稿必须带 `expected_revision`**：先 `GET /admin/kb/draft` 拿当前值，写入后
   响应会返回新的 revision。
2. **版本号由 center 分配**，不要自选 `V1.1` 之类。
3. **已发布版本不能改**，要改就改草稿再发新版。
4. **看不到 `device_secret`**：管理接口只返回 `device_code`，这是设计如此。
5. **不能代替 edge 执行命令**：执行类操作属于控制端 MCP，不在本 Skill 范围。
6. **删除类操作先 dry-run**：`purge` 一定带 `dry_run: true` 先看影响面。
7. **令牌只从 `admin.yaml` 读取**：不得要求用户设置环境变量或把令牌贴到对话里。

## 六、出错怎么读

所有错误都是同一个形状：

```json
{"error": {"code": "E_...", "message": "...", "retryable": false, "source": "center", "hint": "..."}}
```

- `E_AUTH_UNAUTHORIZED`：`admin_token` 失效或被撤销 → 向用户确认新的 `admin.yaml`。
- `E_KB_REVISION_CONFLICT`：草稿被人改过 → 重新 `GET /admin/kb/draft` 再写。
- `E_INVALID_PARAMS`：看 `details.field` 是哪个字段。
- `retryable: true` 才重试，其余直接报给用户。
