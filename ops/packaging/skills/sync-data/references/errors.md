# Sync-data 错误处理

> 工具与门禁见 [`tools.md`](tools.md)；入口与硬边界见 [`../SKILL.md`](../SKILL.md)。

## 完整错误表

| 错误码 | 原因 | 动作 |
|---|---|---|
| `E_KB_UNCOMMITTED` | 有未提交增量（或首次同步时工作区非空） | 先 `sync_submit`；或由用户明确决定放弃 |
| `E_KB_SYNC_UNAVAILABLE` | center 不可达 / 下载中断 | 本地仍可用；稍后重试，别删本地状态 |
| `E_KB_VERSION_NOT_FOUND` | 目标版本不存在，或 center 尚无发布 | 看 `details.available`，别自己拼版本号 |
| `E_KB_HASH_MISMATCH` | 声明的 `md5` 与正文不符，或下载包校验失败 | 去掉自报 `md5` 让工具自动算；下载失败重试一次 |
| `E_KB_PATH_MISSING` | `delete` 的路径不在 `base_version` 清单里 | 核对版本；改为 `add`/`modify` 或修正路径 |
| `E_PAYLOAD_TOO_LARGE` | 单文件或请求体超上限 | 拆分文件；二进制先确认大小 |
| `E_INVALID_PARAMS` | `changes` 形状错、重复路径、`action` 非法、`delete` 带正文、`discard_reason` 缺失、传了 `scope` | 按 `details.field` / `hint` 改 |
| `E_NOT_FOUND` / `E_AUTH_FORBIDDEN` | 资源不存在 / 读了别人的提交 | 用 `sync_list_submissions` 找真实 id；不要换 id 试探 |
| `E_AUTH_UNAUTHORIZED` / `E_UNAVAILABLE` | 凭据无效 / center 5xx | 重配凭据；稍后重试，期间不要重复提交 |
| `E_INTERNAL` | 控制端内部异常（索引重建失败不影响镜像切换） | 记 `request_id` 上报；下次下载会修 |

## 重试与停止规则

- `E_KB_UNCOMMITTED`：不要原样重试下载；先提交或由用户明确决定放弃。
- `E_KB_VERSION_NOT_FOUND`：不要重复请求同一版本；先看 `details.available`。
- `E_KB_SYNC_UNAVAILABLE`：本地继续可用，稍后重试；不要删除本地镜像或索引。
- `E_AUTH_FORBIDDEN`：不要换 id 试探别人的提交。
- 提交失败后不要换基线反复重试；先处理冲突或缺失路径。

## 一致性检查（什么时候打扰用户）

```text
sync_status()
├─ blocked_reason = null       → "中心有新版 V1.12，是否拉取？"
├─ uncommitted_changes         → "本地有 3 处改动未提交，是否提交？"
└─ 其余                        → 不提示，用户不问就不提
```

必须停下来问用户的额外情况：版本号或摘要带 `E2E` / 测试 / `test` 标记；本地与中心版本
无法建立对应关系；摘要涉及整批删除；需要放弃本地未提交改动（不可逆）；提交内容含疑似敏感信息。
