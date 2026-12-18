# 首次 1,000 台持续试验

均为 2026-12-18，上海时间。驱动 `8a35832`，一台主机的单个 HTTPX 连接池，1,048 个总连接上限。每轮首个异常即停止并清理。以下摘录不包含临时目录、端口及身份。

| 策略 | 服务及 Worker | 结果 |
|---|---|---|
| v3 | `07a6790` | 11:23:04 启动，11:25:17 左右遇到心跳 409，未完成 181 秒取样。 |
| event | `143a4c8` | 11:25:40 左右启动，11:29 取样后校验至少一台离线或未就绪，随后服务退出校验也失败。 |
| installed | `143a4c8` | 连续两组遇到问题后暂缓，先加仪表和连接池对照。 |

```text
v3
httpx.HTTPStatusError: Client error '409 Conflict' for url 'https://127.0.0.1:<port>/session/heartbeat'
starlette.requests.ClientDisconnect

event
assert all(node["ready"] and node["online"] for node in status["nodes"])
AssertionError
assert not thread.is_alive()
AssertionError
starlette.requests.ClientDisconnect
```

两个进程均在输出 JSON 前异常退出，无法恢复首轮具体请求次数、失败率、心跳间隔或最终缺失的设备数。各轮都记录了一条 ClientDisconnect。后续另取样复现，保留独立证据。
