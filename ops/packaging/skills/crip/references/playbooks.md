# CRIP 平台操作 playbook（v1.1.0 · M2）

> 配套：`references/fields.md`（接口与字段）、`SKILL.md`（三档确认清单）。
> **本文件不放"一键完成"的写法**：每个场景都写清"先读什么 → 写什么 → 怎么回读"，由 Agent 分步执行。

---

## 通用约定

| 档位 | 判定 | 你必须做的事 |
|---|---|---|
| R0 | GET | 直接读 |
| R1 | 可逆写 | 一次调用里带 `confirmed=true`；结果里的 `before`/`verified` **要念给用户** |
| R2 | 不可逆 | 先调一次拿 `plan`（含 `impact`）→ **把影响面念给用户** → 用户确认后带 `confirm_token` 再调一次 |

三条铁律：

1. **R2 不允许替用户确认**：必须把 `plan.impact` 与 `before` 呈现出来，等用户明确说"确认"。
2. **`verified=false` 必须如实转述**：写成功但回读不符时，action 不回滚，你要告诉用户"写请求已发出，但回读值与预期不一致"。
3. **`待现场确认` 的字段不允许盲写**：要么先读一次看清结构，要么显式带 `acknowledge_unverified=true` 并告知用户这是未验证字段。

---

## 场景一：配置摄像头（R1，可逆）

```
① 读现状        GET  /usm/camera            （列表，看清字段名）
                GET  /usm/camera/group      （分组 ID）
② 写            POST /usm/camera/add         (R1)
                或 PUT /usm/camera/change    (R1)
                带 confirmed=true
③ 回读          GET  /usm/camera            （核对新条目）
```

- 字段名以 ① 的返回体为准；`fields.md` 里标"待现场确认"的字段不要编。
- 删除摄像头走 `DELETE /usm/camera/deletes`，是 **R2**，必须两阶段。

---

## 场景二：建任务 / 启停任务（R2）

```
建（图片任务）
① 读            GET  /vam/image/analyze/jobs
② plan          POST /vam/image/analyze/jobs/addAndRun   （不带 token → 返回 plan）
③ 念影响面      把 plan.impact + plan.body 给用户看，等确认
④ 执行          POST 同上 + confirm_token
⑤ 回读          GET  /vam/image/analyze/jobs
```

```
启停（流任务）
启动：POST /vam/stream/job/run      → R2（命中 `/job/run`）
停止/删除：DELETE /vam/stream/jobs  → R2（DELETE）
```

- 任务与摄像头、算法的关联字段见 `fields.md` 第四节（当前为"待现场确认"）。
- **不要**在一条调用里既建任务又启动；两步分开，各自回读。

---

## 场景三：安装算法包（R2，见 `op=upload`）

```
① 分片+合并     op=upload 的 T1（自动执行 ①②）
② 拿 plan       T1 返回 {plan, confirm_token}
                  plan 含：method/path/body（save 的请求形状）、
                          merge_result（name/version/arch/publish_uuid/bytes/chunks/md5/skipped/merge_status）、
                          before（当前已装版本）、impact
③ 念给用户      "将把 <name> <version> 装到 <arch>；当前已装 <before.version>"
④ 执行          T2：带 confirm_token + 原样回传 merge_result
⑤ 回读          T2 内部执行 ④ 回读已装清单；verified=false 时如实报告
```

- **T2 必须原样回传 `merge_result`**（token 绑了它的 hash），改动任一字段会被判「确认无效」。
- 上传前确认磁盘余量 ≥ 2 GB；包必须在**执行端**可达（`local_path` 指执行那台机器）。

---

## 场景四：调整算法阈值（R1，一次调用内读改写）

阈值**不是固定字段**——先看平台当前这个任务、这个算法有哪些参数，再改。`op=threshold` 已经内置了"读改写"：

```
① 读现状（可选，为了给用户看）
   GET /vam/stream/job/combination/configs?job_id=<id>&page_size=200
   → 找到目标 algorithm_id 那条，解析 threshold_v4

② 改（一次调用 = 读 → 改 → 写 → 回读）
   op=threshold,
   job_id=<id>, algorithm_id=<算法>,
   patches=[{"name":"det_th","vals":[0.5]}],
   target="edge", confirmed=true

③ 把结果念给用户
   before / after / changed / verified
```

**三条注意：**

1. **参数名必须先读**：`det_th`、`iou_th`、`fall_cls_th`…每个算法都不一样。写一个不存在的名字会被直接拒。
2. **一次写回影响该算法下所有摄像头**（平台原生语义），不是只改一台。
3. **`verified=false` 要如实说**：写了但回读不符，action 不回滚。

被拒时：
- `E_INVALID_PARAMS` + 「阈值中不存在参数 XXX」→ 参数名不对，先读一次当前配置
- `E_INVALID_PARAMS` + 「找不到算法 X 的阈值配置」→ 该任务没有这个算法

## 失败怎么处理

| 现象 | 含义 | 你该做什么 |
|---|---|---|
| `E_INVALID_PARAMS` + 「R1 需要确认」 | 少了 `confirmed=true` | 加上再调；不要当参数错误乱改 |
| `E_INVALID_PARAMS` + 「R2 需要确认」 | 没带 `confirm_token` | 先取 plan，念影响面，等用户确认 |
| `E_INVALID_PARAMS` + 「确认无效」 | token 与参数不匹配 / 签名不符 | 重新取 plan（参数可能被改过） |
| `E_INVALID_PARAMS` + 「确认已过期」 | 超过 5 分钟 | 重新取 plan |
| `E_INVALID_PARAMS` + 「确认已使用」 | 同一 token 用了第二次 | 重新取 plan |
| `E_INVALID_PARAMS` + 含「未验证字段」 | 缺 `acknowledge_unverified` | 先向用户说明哪些字段未验证，再带该参数重试 |
| `E_TASK_FAILED` + `details.scope="chunk"` | 分片重试 3 次仍超时 | 检查网络/磁盘；不要盲目整体重传（支持续传，重跑会跳过已传片） |
| 结果 `verified=false` | 写了但回读不一致 | **如实告知用户**，不要当成功 |
