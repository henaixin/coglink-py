# CRIP 排障：症状 → 判定 → 动作

> 先按"判定"定性，再执行"动作"。**别在没定性前改 body** —— 500 里至少一半是环境问题。

| 症状 | 判定 | 动作 |
|---|---|---|
| 500，错误体只有"服务器错误" | 先环境后参数：常见是无引擎 / 节点不通 | 查 `GET /vam/node/engines`、`nodes_with_engines.engines`；为空就换机器或起引擎，别改 body |
| 200，但数据没变 | `fields` 白名单没列该字段，或走了不生效的端点 | 显式补 `fields`；阈值改走 `caisa_v4/configs`；再回读 |
| `verified=true`，但业务没反应 | 库写了、引擎没读（假成功） | 查 8123 `api/getStatus` 或 `analysis_service_metrics`；报"写入成功但引擎未生效" |
| 404 / 405 | 路由不存在（不是权限） | 先 `crip_scan` 对清单；`/{id}` 的 PUT 是 405 → 换集合级；`stop` 必须走 path |
| 409 / `210032010` | 流地址重复 | 先 R2 `DELETE /usm/camera/deletes` 再 `add`；删前告知不可逆 |
| 回调测试返回 `code:1 not send request`，但接收端有包 | 平台返回码 bug，推送其实已发 | 只认接收端日志；别据此重配或报失败 |
| 解码 fps 只有 0.x | `try_only_decode_idr=true` 在只解 IDR 帧 | 改 `false`，且 `fields` 必须列出该字段，再验 fps |
| 改了参数一点反应都没有 | `fields` 没列 / 端点写库不生效 / 枚举类型错 | 先看请求体有没有 `fields`，再核对枚举是否字符串 |
| 拿不到 `docker logs` | ssh 账号不在 docker 组 | 让现场加组或用 root；退而用 `exec` 看进程/端口 |
| `executed_on=client` 还带 hint | 会话没建，请求在本机发出 | `ljb_connect` 后重试；这次结果不能当客户内网结论 |
| 任务 `state=run` 但一帧不推 | 多半只配了事件回调，没配结果回调 | 查 `/urp/callback/map_job`，按 playbook 场景五补绑 |
| 同机位换算法就有 push、换回就没有 | 算法包与引擎不兼容 | 与阈值/解码/流/回调无关；让现场重装或升级该算法包 |
| `ssh_exec` 返回 exit 255、无输出，命令看着没错 | `pkill -f <模式>` 把承载命令的 `bash -c` 自己也匹配上了，进程自杀 | 别用 `pkill -f` 带宽模式；先 `ls -l /proc/<pid>/cwd` 核实目标再按 **PID** kill，或改用 `kill $(pgrep -f 'python3 server.py')` 这类精确模式 |
| `POST /vam/stream/jobs` 没要确认就执行了 | 该路径曾被误列进"只读 POST 白名单"，判成 R0（1.3.0 已修） | 建任务是 **写**（R1）；升级到 1.3.0+ 确认档位为 R1 |
| 建任务返回 400 `field "name" is not set` | 用了 `job_name`，平台字段是 `name` | 改 `name`；见 `fields.md` 第二章 |
| 相机列表少了大半 | `GET /usm/camera/list` 默认只回 10 条 | 永远带 `current=1&page_size=200` |

## 确认与拒绝

确认类拒绝全部复用 `E_INVALID_PARAMS`，按 message 判读：

| message 含 | 含义 | 怎么办 |
|---|---|---|
| 「R1 需要确认」 | 缺 `confirmed=true` | 加上重试 |
| 「R2 需要确认」 | 缺 `confirm_token` | 先取 plan |
| 「确认无效」 | token 与参数不符 / 签名不符 | 重新取 plan |
| 「确认已过期」 | 超过 5 分钟 | 重新取 plan |
| 「确认已使用」 | 同一 token 用了第二次 | 重新取 plan |
| 「未验证字段」 | 缺 `acknowledge_unverified` | 先说明，再带上重试 |

## 排障顺序（不要跳步）

1. 会话真的在客户内网吗（`executed_on`）
2. 任务在线吗（`state=run`）
3. 引擎有分配吗（`check` / `nodes_with_engines`）
4. 帧进推理了吗（`g_pushToInferenceTotal`）
5. 推理有输出吗（`g_InferenceFinishTotal` / fps）
6. 回调配了、绑了吗（`map_job`）
7. 接收端收到包了吗（接收端日志）

第 4 步为 0 时，**停止调阈值**：算法根本没跑。第 5 步为 0 时查解码参数。
