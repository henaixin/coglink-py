# 串口控制台（`serial_exec`）

> 适用版本：v1.1.0（R12）｜ 一次性语义，不是交互式终端

## 什么时候用

- 设备只能通过串口看/配（交换机、工业网关、老摄像头）
- 要执行一条命令、看回什么：`show version`、`ls /dev`、`AT`、`reboot`
- **不要**用它做长时间交互会话——它发完就关

## 调用形状

```
ljb_call(action="serial_exec", args={
  "op": "exec",
  "port": "/dev/ttyUSB0",        // Windows 用 "COM3"
  "baudrate": 115200,
  "target": "edge",              // 必填：串口只存在于某一台机器
  "write": "show version\\r",     // 可选；非空时必须 confirmed=true
  "encoding": "text",            // text 按纯文本，hex 按 "01 03 00 00"
  "expect": "Version",           // 可选：正则，命中即返回
  "read_timeout_ms": 3000,
  "confirmed": true              // 写了才需要
})
```

只看有哪些口：

```
ljb_call(action="serial_exec", args={"op":"list","target":"edge"})
→ {"op":"list","ports":[{device,description}], "allow_configured": true}
```

## 三条硬规则

1. **白名单默认拒绝**：设备上必须配 `serial.allow`（`/dev/ttyUSB*`、`COM[0-9]*` 这类通配）。没配 → 任何端口都拒；`["*"]` 视为非法配置。
2. **写必须确认**：`write` 非空时必须带 `confirmed=true`——往串口写字等于改设备。
3. **一次调用即关闭**：没有"保持连接"。要连续交互就多次调用，每次重新打开。

## 结果怎么读

| 字段 | 含义 |
|---|---|
| `matched` | 给了 `expect` 时：是否匹配到 |
| `rx_hex` / `rx_text` | 收到的原始字节 / 单行化文本（≤2 KiB） |
| `bytes_written` | 写出去多少字节 |
| `elapsed_ms` | 本次耗时（命中 `expect` 会提前返回） |
| `truncated` | 是否读到上限被截断 |

## 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| `E_INVALID_PARAMS` +「未配置串口白名单」 | 设备没配 `serial.allow` | 让现场在 edge 配置里加白名单 |
| `E_INVALID_PARAMS` +「不在白名单」 | 端口不在允许列表 | 确认端口名；不要改成 `["*"]` |
| `E_INVALID_PARAMS` +「需要确认」 | 写了内容但没带 `confirmed=true` | 加确认 |
| `E_TASK_FAILED` + `reason="permission"` | 用户没串口权限 | 加 `dialout` 组（Linux） |
| `E_TASK_FAILED` + `reason="busy"` | 端口被别的程序占用 | 关掉占用程序（如 putty）再试 |
| `E_TASK_FAILED` + `reason="not_found"` | 端口不存在 | `op=list` 看真实端口 |
| `E_TASK_NOT_STARTED` +「未安装 pyserial」 | 目标机没装 pyserial | 在目标机装 `pyserial` |
| `matched=false` | 超时没等到期望 | 调大 `read_timeout_ms`，或确认波特率正确 |

## 典型用法

```text
读设备信息：
  op=exec, port=/dev/ttyUSB0, baudrate=115200, write="show version\r",
  encoding=text, expect="Version", confirmed=true

只看输出（不写）：
  op=exec, port=/dev/ttyUSB0, baudrate=9600, read_timeout_ms=2000
```

波特率不对是最常见的"没反应"——逐档试 `9600 / 19200 / 38400 / 115200`。
