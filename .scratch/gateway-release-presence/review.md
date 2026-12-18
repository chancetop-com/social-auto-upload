# Gateway 发布与在线状态代码评审

评审范围为 `143a4c8..07a6790`，评审时工作树干净，无未跟踪文件。下文保留当时的评审结论，后续处理另见[评审修复与验证](review-fixes.md)。

## Standards

**文档契约差异（2 项）**

1. `gateway/sau_gateway/alembic/versions/0006_presence_epoch.py:21–41` 仅在 `presence_epoch` 非零时清除已撤销、被替换会话的联系时间。纯 PostgreSQL 模式下，刚撤销就降到 0004，旧版窗口查询仍能按新鲜的 `last_contact_at` 列出该会话。与 `gateway/README.md:203` 要求旧 Worker 保持离线冲突。两种模式都应清除失效绑定的时间，保留纯数据库模式当前会话的原时钟。
2. `cli-service/sau_worker/worker.py:375–391,425–426` 对获准且未变化的快照发送 `/session/heartbeat`。`desktop/README.md:96` 仍称空闲时发送完整报告。应同步说明启用条件和 409 后重发完整报告的行为。

**可能的代码异味（4 项，均为判断）**

- **Repeated Switches**　`gateway/sau_gateway/database.py:311,384,475,487` 多处判断 `self.presence.redis is None`。`leases.py:176–188` 删去时钟更新后，`app.py:237,294` 的 `store.presence.touch_session` 在 `presence.py:239–246` 无 Redis 时直接跳过，导致本地归还槽位不再刷新联系时间。建议统一两种模式的联系记录入口，补无 Redis 回归。
- **Data Clumps**　`gateway/sau_gateway/releases.py:573`、`release_hints.py:72` 和 `wakeups.py:201` 重复传递 `machine_id, session_id, batch_id, sequence`。可传已有的 `Summary`，统一构造通知。
- **Feature Envy**　`cli-service/sau_worker/supervisor.py:184–185` 直接 `read(release.pending).get("defect")` 再 `monitor.wake.set()`。让升级模块负责判断和唤醒，可避免 Supervisor 依赖文件格式。
- **Duplicated Code**　`gateway/tests/presence_scenarios.py:153–156,216–219` 两次执行 `p.cancel()`、`gather(*polls, return_exceptions=True)`、`await released(m)`，可共用清理函数。

## Spec

前五项已在隔离环境复现。未发现明确越界改动。

**实现错误**

1. **P1** L139「恢复后只能接续有效批次」。`rollout.py:537,686–691,788–790` 先写 switch 再写 validating。两次写入间崩溃且批次失效后，`release-host.sh:13–17` 先换新版，Supervisor 按 staging 清理，删除 previous 和升级记录，保留未批准新版。
2. **P1** L65「撤销和换代同时使旧绑定失效」。`database.py:450–456` 撤销提交后连接中断，重试因绑定已空直接返回，Redis 未失效。实测重试 200、旧领取 409，摘要刷新后旧心跳仍 200 并续时。
3. **P1** L104「没有在线 Worker 也要保留活动批次的定时器」。`wakeups.py:170–171` 同伴收到通知只更新 Registry。两个 Gateway、两台首次安装，发送方退出后超过期限仍只有 assigned，未替换。
4. **P1** L92「首次有效心跳恢复该登记时触发一次」。`database.py:348,420–430`、`releases.py:100–105` 仅按会话判断恢复。离线后先领取再注册版本，完整报告恢复安装在线时未触发调度，摘要刷新和心跳后批次仍为空。
5. **P2** L91「无 Worker 的首次安装按认证安装记录复核」。`releases.py:179–180,207` 将所有空绑定视为候选。已有安装撤销后，无 Supervisor 联系也凭旧安装时间获指派，占用唯一名额。

**要求未完整覆盖**

6. **P2** L108「遵守限流及服务不可用响应中的 Retry-After」。`rollout.py:609–612,855–858` 发现失败统一等 5 秒，忽略 429/503 指示，401 也未执行一次重认证。
7. **P2** L151「预热后覆盖多个完整在线窗口」。`capacity.md:6–12,46` 三组对照均为 5 秒零等待回放，event 沿用旧版去掉发现流量，只有 100 台 V3 持续 181 秒。其余档位缺持续负载证据。

Standards 共 6 项（2 项文档契约差异、4 项启发式判断），最严重的是纯 PostgreSQL 模式降级后失效绑定重新可见。Spec 共 7 项，最严重的是崩溃后启用未经批准的新版本。
