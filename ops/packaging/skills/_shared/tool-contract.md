# 客户端工具契约（唯一权威）

本文件是 client Skill 的工具名、`ljb_call` action 与跨域边界的唯一权威清单；
各 `SKILL.md` 只引用，不另立第二份数量口径。
请求应由哪个 Skill 接管、单域与跨域如何取舍、越界后升级到哪里，见
[`routing.md`](routing.md)。

## 17 个工具（冻结）

`kb_` 7 个：`kb_search` `kb_outline` `kb_read` `kb_backlinks` `kb_status` `kb_extract` `kb_reindex`
`ljb_` 5 个：`ljb_devices` `ljb_connect` `ljb_call` `ljb_session` `ljb_disconnect`
`sync_` 5 个：`sync_status` `sync_submit` `sync_download` `sync_list_submissions` `sync_get_submission`

## 7 个 `ljb_call` action（冻结）

- 通用远程 4：`tcp_probe` `exec` `ssh_exec` `http_request`
- CRIP 2：`crip_scan` `crip_call`
- 串口 1：`serial_exec`

## Skill 路由与边界

| Skill | 允许 | 禁止 |
|---|---|---|
| `coglink` | 唯一可跨 `kb_*` / `ljb_*` / `sync_*` 编排 | 绕过四步流程 |
| `ask` | 仅 `kb_*`，且全部只读 | `ljb_*`、`sync_*` |
| `remote` | 仅 `ljb_*` | `kb_*`、`sync_*` |
| `sync-data` | 仅 `sync_*` | `ljb_*`、`kb_*` |
| `crip` | 经 `ljb_*` 使用 `crip_scan` / `crip_call` 与宿主通道 action | 绕过登录态直打平台业务接口 |

宿主机 `web_search` / `web_fetch` **不是** CogLink MCP 工具，只有用户明确允许网络核验时
才可用于 `/ask`，并必须标注来源与日期；不得用网络绕过知识库，也不得借机调用 `ljb_*` / `sync_*`。

## `sync_download` 内部重建索引

`sync_download` 成功后在客户端内部调用索引重建（与 `kb_reindex` 同一实现），
调用方不要再执行额外的 `kb_reindex`，只需重试同一查询一次。
