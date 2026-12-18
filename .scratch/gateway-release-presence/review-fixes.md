# V3 评审修复与验证

本轮基于 `07a6790`，仅使用临时安装目录、合成签名身份、本机回环 HTTPS、隔离 PostgreSQL 和 Redis。浏览器、CLI、Git 来源和桌面登录服务均由本地夹具替代。真实进程切换覆盖 macOS，Windows 原生切换未在本机执行。

## 缺陷与回归

| 评审项 | 复现与修复 | 主要验证 |
|---|---|---|
| 规格 1，切换中断 | 写入 `switch` 后、落盘 `validating` 前崩溃，宿主已激活新程序，旧逻辑仍按 staging 清理并删除 previous。现按已发生的切换核实本机授权，丢弃不可能属于此次验证的旧回执。缺少授权和本机验证证据时，即使另一台机器已批准同版本也恢复旧程序。 | `desktop/tests/test_rollout.py` 在两次写前后恢复，覆盖同平台已有批准。真实临时安装在切换标记写入前后、验证期间被中断，核对实际版本、原批次、新会话及唯一的 ready 证据。见 `gateway/tests/test_installed_rollout.py`。 |
| 规格 2，撤销和换代 | PostgreSQL 提交后断连，旧 Worker 在重试撤销后仍能确认心跳。迁移 0007 将失效标记和绑定变更放进同一事务。重试、启动和同伴共享摘要发现未同步记录时，用旧会话不可回拨的报告时间在 Redis 失效，成功后清理标记。新绑定不会被旧重试覆盖。 | `test_presence.py` 覆盖丢失提交回包、有无重试、双 Gateway、重启、旧任务合法回执及新会话恢复。专门验证重建窗口刚满时回放撤销不会重入调度锁。 |
| 规格 3，空流量到期 | 发送方退出后，其他进程原先只通知领取等待者。接收新批次的同伴现在读取 PostgreSQL 的真实期限并维护本机定时器，跨实例事件不直接授权。 | `test_release_notifications.py` 在两台无 Worker 安装收到首批指派后停掉发送方，期间没有领取、心跳或管理请求。到期后仅一个替代批次生效。 |
| 规格 4，重新上线 | 会话可由领取恢复，而安装仍离线。完整报告分别核对两个时钟。Redis 在实际确认时原子检查有无过期，覆盖从读到写之间跨过到期边界的情况。只有首次恢复且报告事务未登记时才补调度。 | `test_release_presence.py` 在过期后先领取再注册版本，又在报告提交与发布之间跨过在线窗口并由另一台 Gateway 注册版本。两种情况都会安排正确设备。 |
| 规格 5，撤销后误派 | 无 Worker 的旧安装可能仍有新鲜安装时间。撤销标志在候选筛选和锁内复核中均生效。旧会话发现不能清除此标志。接受新的配对 Worker 或无旧会话的签名 Supervisor 发现后才重新取得资格。 | `test_release_presence.py` 检查撤销后的离线状态、无指派、旧会话拒绝、有效发现恢复。 |
| 规格 6，发现重试 | 限流后本地提示曾立即绕过等待。Supervisor 对发现和进度共用一个串行签名客户端。429、503 遵守 Retry-After，临时错误按上限全抖动退避，401 只重新交换一次，持续认证或参数错误暂停到修正后重启。 | `desktop/tests/test_rollout.py` 验证新提示到来不会提前再次请求，确认交换前后使用对应令牌，第二次 401 不循环。Worker 领取与报告的独立重试继续由原套件覆盖。 |
| 规格 7，持续对照 | 五秒回放之外增加 31 秒预热及至少两个完整 90 秒窗口。长领取使用默认等待，周期更新分散发送，旧安装发现按每次响应后再等五秒。 | 见[持续对照与复跑](duration.md)。 |

## 规范评审

| 评审项 | 修复 |
|---|---|
| 数据库回退 | 0006 下迁到 0005 时，Redis 和纯 PostgreSQL 模式均将被替换或撤销的 Worker 联系时间置为过期。纯数据库模式保留当前会话的原联系时钟。覆盖降到 0004、再经 0006 升到 0007、旧版恢复原授权及回执。 |
| 桌面文档 | [桌面时序说明](../../desktop/README.md)补足轻量心跳启用条件、409 重报及 Supervisor 重试规则。 |
| 联系时间入口 | 领取、租约完成和归还名额的结果通过 `Store.record_contact` 更新联系时间。纯 PostgreSQL 模式归还名额后再次核对当前归属，拒绝重复请求，不修改快照确认时间。 |
| 通知字段 | 调度器和共享摘要都传递 `Summary`，统一在通信层构造通知。 |
| Supervisor 职责 | `ReleaseMonitor.after_drain` 判断准备失败并主动唤醒，Supervisor 无需解析升级状态记录。 |
| 测量代码 | 长轮询测量复用同一取消、等待退出和检查资源归还的流程。 |

## 运行边界和证据

- `218835b` 引入 0007、回退修复、恢复调度、同伴定时器和本地联系时钟。`c4a7f65`、`a1988b7` 补齐桌面恢复、签名重试和进程中断验证。`c83ec47` 处理撤销重入和跨窗口发布。`8a35832` 增加持续测量和结果检查。`cdb01ff`、`7552576` 增加测量端的连接池分组、心跳抵达间隔、中断计数和结束状态留存。`d82dbce` 补测 Redis 命令异常和本地垃圾回收长暂停。`ad75607` 增加真实 Worker 恢复验证。
- 0007 升级时标记旧会话积压的失效操作，并保守地要求曾有 Worker 的空绑定重新联系。共享摘要在原 SQL 中用部分索引检查待同步标志。只有未完成的撤销或换代才另行读取并批量清理。Redis 往返在事务外进行。正常轻量心跳仅访问本设备的校验和两个时钟，单进程约每十秒按需读取一次共享摘要。默认连接池仍为 5＋10。
- 与初次复现相同的五个独立用例已全部重跑通过。仓库中另保留覆盖这些缺陷的正式测试。首次修复后，迁移、在线状态和真实 0004 旧版回退共 41 项通过，通知、升级在线状态与调度共 38 项通过，桌面和 Worker 的切换、认证与重试选测 78 项通过。新增交错用例后，Gateway 在线状态、升级在线状态和通知 46 项通过，桌面过期与迟到验证 8 项通过。最后两项真实 Worker 签名测试也通过。分别删除绑定、注入一次 Redis 超时，核对 409 后同会话提交最新快照并恢复轻量心跳。各次选测有重叠，不合并计数。
- 复跑命令沿用[恢复演练](recovery.md)的隔离环境和[真实安装演练](rollout.md)的本地包装器。仅在本机合成测试环境中运行。

```sh
/private/tmp/sau-v3-lab/run -m pytest -q gateway/tests/test_migrations.py gateway/tests/dispatch_cutover.py
/private/tmp/sau-v3-lab/run -m pytest -q gateway/tests/test_presence.py gateway/tests/test_release_presence.py gateway/tests/test_release_notifications.py gateway/tests/test_release_schedule.py
/private/tmp/sau-v3-lab/run -m pytest -q gateway/tests/test_worker_session_recovery.py -k worker_rebuilds_after_rejected_heartbeat
/private/tmp/sau-v3-lab/run -m pytest -q gateway/tests/test_installed_rollout.py desktop/tests/test_rollout.py cli-service/tests/test_claim_retry.py cli-service/tests/test_session_recovery.py
```
