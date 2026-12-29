# 网关更新后核对桌面重连与回执

适用于 DEV 和 UAT 的兼容滚动升级和人工恢复。先对照[网关发版说明](README.md)确认环境、实际镜像摘要、配置版本、Alembic 版本和桌面协议。两版网关必须能读写当前表结构和已有任务，使用同一环境的 PostgreSQL、Redis 实例及相同键名和频道。兼容性不明时暂停升级或回退。DEV 首次换模板需先排空旧消费者。

以下是发布后的观察项。Jenkins 按换镜像命令的退出码结束，正常滚动期间下一轮可开始，无需等待签字。不要另设滚动或端点就绪时限。发布不重启数据服务。

## 确认旧实例退出和原会话恢复

1. 查看目标环境 Deployment、Pod 事件和服务端点。常驻 1 个副本，允许临时增加 1 个，不允许可用副本降至 0。在各自允许的网络范围内核对新 Pod 的 8080 和 8081 均对 `GET /health-check` 返回 200。任一检查失败都会中断就绪，恢复后重新计算连续 10 秒。新 Pod 满足条件后旧 Pod 才开始退出。8081 仅在授权内网核对，禁止对公网开放。
2. 在脱敏请求记录中按 Pod 区分流量。旧网关收到 SIGTERM 后，尚能接到的 `POST /publish-task/claim` 和 `POST /publish-task/start` 返回 503，已受理的响应继续送完。等待中的空轮询分批返回 `{"task":null}`，最多 50 批，批间约 100 毫秒，仍受原请求期限约束。Pod 退出宽限 45 秒，其中 HTTP 关闭预算 20 秒。若旧实例被强制终止或持续发新授权，暂停受影响的升级并核对在途任务。
3. 对照新实例收到的轮询和上报，从内网查询 `GET /internal/sessions/{sessionId}`。同一进程换连接保留 `sessionId`，进程重启才使用新会话。核对 `mode=worker`、`online`、`lastContactAt`、`reportedAt`、版本、能力及空闲槽位。确认空闲节点继续长轮询。只有新鲜上报和可靠的在线索引才能作为下一批桌面升级的依据。不要把旧时间戳当作当前在线证明。
4. 对已有在途任务从内网查询 `GET /internal/occurrences/{workflowId}`，核对原期、会话、provider、profile、`leaseGrantId`、`claimedAt` 和 `resultDeadlineAt`。在已有请求中核对 `POST /publish-task/profile-lease/renew` 仍使用原会话、原期和原租约，返回 200 且 `expiresAt` 前移。领取时的 `leaseExpiresAt` 仅代表初始窗口。默认每 300 秒续期，有效期 900 秒。没有在途任务时记录该项未观察到，不为验证创建发布任务。
5. 若旧节点续期收到 409 或失去已确认的租约，停止其命令并核对原期。占用释放或到期后，其他合格会话只能按正常规则领取下一期。不得替原期重新领单或申请开始授权。

## 按原期核对不确定结果

发生回报中断、跨环境、会话或 profile 不符时，暂停受影响的操作和后续升级。固定原 `workflowId`，通过上述内网查询核对 `state`、`receipt`、`receiptHistory` 和 `overdueAt`。不要手工重放领取、开始或回报请求。保留原库、工作流、租约和执行记录。证据仅留脱敏标识、时间与结果，去掉请求头、正文、凭据、媒体地址和签名链接。

| 现场情况 | 处置 |
| --- | --- |
| 领取或开始授权的响应丢失 | 查原期。领取已提交时保留原领取人和结果期限。未拿到明确开始授权的桌面不得执行发布。 |
| 普通回报断网，原期仍为 `claimed` 或 `started` | 桌面结束这次回报，重连不补发。按原期限核对，`processing` 仍在处理中。没有确定结果且达到期限时，查询会返回 `unknown`。 |
| 已收到明确的不确定回执，或原期显示 `unknown` | Postiz 保持「待核对」。暂停相关工作，不重发同一期。打开原期核对入口再查一次，仍无结论时由有权限的人员核对平台并登记。 |
| 网关已保存回执但确认丢失，或确定回执迟到 | 按原期读取已存结果。原领取会话的迟到回执可结算已开始的原期。重复送达相同回执只结算一次。若已有人工结论，保留人工结论和原期执行证据。 |

## 用独立自检恢复验证

选择本环境的隔离测试节点和已授权的空闲窗口，核实没有在途工作。先按[桌面指南](../../desktop/README.md#bootstrap-and-check)确认安装目录。以下为 macOS 默认示例，已有安装沿用原目录。Windows 在对应安装根目录使用 `cli-service.cmd`，见 [Windows 指南](../../desktop/windows.zh-CN.md)。提前将 `DEV_WINDOW_ID` 或 `UAT_WINDOW_ID` 指向本环境独有的窗口。只执行所选环境的示例，先看 `status` 的 `gatewayOrigin`、会话和两端版本，任一不符立即停止，再单独运行 `check`。自检仅调用版本检查和登录检查，可能打开并关闭测试窗口。

**DEV**

```sh
export SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-dev.net
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-dev"
"$INSTALL_ROOT/cli-service" status
# 核实环境和会话后再执行
"$INSTALL_ROOT/cli-service" check --provider bitbrowser --profile-id "${DEV_WINDOW_ID:?}" --platform tiktok
```

**UAT**

```sh
export SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-uat.net
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-uat"
"$INSTALL_ROOT/cli-service" status
# 核实环境和会话后再执行
"$INSTALL_ROOT/cli-service" check --provider bitbrowser --profile-id "${UAT_WINDOW_ID:?}" --platform tiktok
```

在自检专用会话和内网原期查询中交叉核对 `workflowId`、目标、`action=check`、`state=succeeded`、`receipt.platformLogin=valid`。自检失败、目标不符或回执未确认时暂停，核实会话与配对版本，不运行上传命令。正常自检只证明该次检查成功。另行确认原工作会话恢复轮询、租约正常、未决结果已妥善处理后再恢复受影响的业务。

可在本地隔离环境重放[双网关与自检测试](../tests/test_gateway_replacement.py)和[排空测试](../tests/test_dispatch_drain.py)。仅将 `GATEWAY_TEST_DATABASE_URL` 和 `GATEWAY_TEST_REDIS_URL` 指向一次性本机实例。在装有网关、worker 和测试依赖的 macOS 工作树根目录运行以下命令，并检查跳过项。

```sh
python -m pytest -q -rs gateway/tests/test_gateway_replacement.py gateway/tests/test_dispatch_drain.py
```
