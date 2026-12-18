# 09 本地恢复与回退演练

从仓库根目录执行。主链路使用隔离的 PostgreSQL、Redis 和签名回环 HTTPS。沿用的部分接口回归使用本机 HTTP 或受控时钟。使用随机 schema、频道、认证前缀、在线命名空间和一次性 TLS，Postiz 回调、CLI、浏览器提供方和版本来源均为测试替身。无需真实账户或现有桌面安装。

## 复跑

Python 3.11、Gateway 和 Worker 的测试依赖、OpenSSL、Git，以及本地提交 `143a4c8bac1ccc753daf1ac5cb0b4643b6e8d1e8`。指定专用的 `GATEWAY_TEST_DATABASE_URL` 和 `GATEWAY_TEST_REDIS_URL`，主机均为回环地址。以干净的临时 HOME 执行，`PYTHONPATH` 依次加入仓库的 `gateway`、`gateway/tests`、`cli-service` 和仓库根目录。不要共用实际服务的 Redis 或 PostgreSQL。多次试验应分别使用空数据库，避免与容量采样并行。

```sh
python -m pytest -q -s gateway/tests/dispatch_deadlines.py -k guarded
python -m pytest -q gateway/tests/dispatch_cutover.py gateway/tests/dispatch_return.py
python -m pytest -q gateway/tests/test_dispatch_capacity.py gateway/tests/test_dependency_recovery.py \
  gateway/tests/test_session_dispatch.py
python -m pytest -q gateway/tests/test_dispatch_deadlines.py gateway/tests/test_recovery.py \
  gateway/tests/test_profile_leases.py gateway/tests/test_dispatch_drain.py \
  gateway/tests/test_worker_profile_takeover.py gateway/tests/test_publish_api.py
python -m pytest -q gateway/tests/test_redis_dispatch.py gateway/tests/test_presence.py \
  gateway/tests/test_release_presence.py gateway/tests/test_release_notifications.py \
  gateway/tests/test_client_authentication.py gateway/tests/test_migrations.py
python -m pytest -q cli-service/tests/test_worker_presence.py cli-service/tests/test_session_recovery.py \
  cli-service/tests/test_claim_retry.py cli-service/tests/test_lease_renewal.py cli-service/tests/test_polling.py
```

## 限时派发

`18f5aac`、Python 3.11.11、PostgreSQL 17、Redis 7，本机独立运行 `dispatch_deadlines.py -k guarded` 两项均通过。两个 Gateway 跨进程通信，使用签名 Worker 长领取，故意丢弃通知或在通知发送前退出。短样本 5 组截止时间均为 12 秒，成功领取 5 组。宽样本截止时间 60 秒，续接后也成功。各任务均核对 workflowId、领取时间或预下载类型，原租约的任务仍归原会话。

| 场景 | 长领取秒数 | 入队至领取毫秒 | 续接领取 |
| --- | ---: | ---: | --- |
| 发布通知静默丢失 | 25 | 4,972 | 否 |
| 预下载通知静默丢失 | 26 | 4,958 | 否 |
| 窗口已恢复，路由未更新 | 27 | 4,983 | 否 |
| 占用者的租约自然到期 | 28 | 3,948 | 否 |
| 提交后发送进程退出 | 29 | 4,941 | 否 |
| 宽期限，通知静默丢失 | 30 | 29,942 | 是 |

同轮 10 台空闲桌面挂起约 27 秒，入口 60 条 SQL、30 个事务、0 写行，挂起期共 5 次共享只读查询。结束时等待者和借出连接均为 0。此处主动调用完整报告以独立核对领取成本。健康模式有等待者时约每 5 秒先检查未来 35 秒期限，无等待者停查。升级摘要按请求触发，独立使用 10 秒有效期。续租后不早于新期限转交、丢失领取响应后不重复执行、平台互斥及槽位归还等 7 项补充回归也已通过。单轮演练不代表容量上限。

## 原批次与原授权往返

`dispatch_cutover.py` 通过本地 Git 归档读取旧 Gateway 和 Worker 的 Python 源码，旧 Gateway 单独启动。完整回退在修复前复现了实际故障，旧端读取的会话时间停留在 02:29:33.734528 UTC，而降级前最后确认的完整报告为 02:29:36.548344 UTC。修复后该演练和两项旧迁移回归全部通过。

1. 从 `0004_live_session_commands` 开始，由旧 Gateway 接收签名请求，完成第一版的 ready，领取一条发布并取得 Profile 租约，再使第二版进入 draining。保留原期限及历史证据。
2. 停旧端，迁移至 `0006_presence_epoch` 后启动两个 V3 Gateway。仅缩短索引观察窗口至 2 秒。预热中 `presenceStatus=rebuilding`、`onlineReady=false`。原始两批记录和期限逐项一致。完整报告找回同一批次，另一实例不再派发任务。原期任务仍只获一次开始授权，模拟 Postiz 的新配文生效，开始后到达的撤销未覆盖原期状态，续租有效且结果期限不变。
3. 经过一个完整窗口再次签名上报。核对索引 ready、安装和 Worker 在线、整批未完成。轻量心跳仍提示同一批次。再登记并撤销另一设备，令原 Worker 在回退前确认最新完整报告。
4. 停两个 V3 实例，用新版迁移工具降至 `0004_live_session_commands`。旧 Gateway 的设备、窗口和会话读取与有效完整报告相符，撤销会话未复活。原设备用旧版发现请求恢复同一批次，原租约可再次续期，重复开始返回 409。原会话的退出码 9 回执记为 unknown，归还租约后重复投递仍保留原结果。

这次迁移试验按两版请求契约签名，未在演练中的桌面运行实际发布。旧端的发现请求不接受显式 `batchId`。回退前先完成新版验证，或排空后恢复匹配的 Supervisor。若两端无法接续同一批次应停止回退。详见 [Gateway 回退步骤及暂停规则](../../gateway/README.md#local-v3-cutover-and-rollback)。

## 离线旧桌面回归

本机为 macOS arm64，所需工具和隔离运行方式同 [07 安装版演练](rollout.md)。`dispatch_return.py` 的 v1 来自旧提交 `143a4c8` 的 Worker 与 Supervisor 源码，v2 来自当前工作树。两次本地合成提交均配对 CLI 替身。Git 仅允许 file 协议，uv 使用离线测试替身。没有验证外部包下载、Windows 主机切换或真实发布。

1. 启动两台 V3 Gateway，在临时目录安装并运行 v1。确认可领取，停止桌面。仅把在线窗口临时缩为 1 秒，等待离线后再登记 v2。两类在线状态均为假，未指派，未宣告全部就绪。
2. 恢复默认时序后重新启动同一安装。首条获得指派的发现请求来自 v1，指派的提交恰为 v2。真实发布宿主完成切换，新 Worker 会话通过一次指定检查。安装记录为 v1、v2 各一次，只有一个 ready 批次。
3. 空闲后等待下一次真实轻量心跳，再观察 5.5 秒，发现次数不再增加。会话联系时间前进、完整报告时间不变。另在 `test_dispatch_capacity.py` 统计同一安装的强制完整报告只影响一行会话，缓存命中的稳定心跳零事务，空领取零写行。

## 故障隔离和恢复

| 试验 | 可观察结果 |
| --- | --- |
| `test_dependency_recovery.py` 单独切断数据库链路 | 仅切断第二实例的本地 PostgreSQL TCP 转发，含已有连接。Redis 仍确认签名心跳。修复前可见连接中断，修复后领取、请求开始、续租、发现及登记均返回 503 和 Retry-After，未发出 Postiz 回调。超过测试租期 3 秒后恢复链路，原续租和开始均为 409，未调用 CLI。 |
| 同文件联合故障 | 仅断开测试订阅、清除本次认证缓存，再在客户端边界阻断 Redis 同步命令。用数据库行锁同时保持 8 个完整报告在途，第 9 个收到 503 和 1 秒重试提示。同期已授权任务续租和回执成功，另一台的 25 秒在途领取经降级复查在 12 秒期限内领到正确任务。8 个完整报告均可提交但暂停轻量确认，索引未知时无新指派。解除故障后仅靠重报和心跳确认恢复。 |
| `test_release_presence.py`、`test_presence.py` | 重建中再次丢键，经过原观察窗口仍不信任新索引。模拟驱逐水位和旧数据、失效绑定、换代和重放，覆盖窗口排序、快照顺序、撤销与迟到回执。索引和认证分别恢复。 |
| `test_migrations.py` 重复升级 | 特意保留降级前 Redis，以同一命名空间重升。修复前直接显示 ready。现在调度行重建时用 PostgreSQL 事务号隔离之前的代次，结果为 rebuilding，旧心跳 409，无新指派。仅改动已有代次更新语句。跨集群恢复须换用全新命名空间。 |
| `test_dispatch_capacity.py` 历史容量 | 关闭 Gateway 后再降至 0003，混合旧式到期命令、现代活动租约和历史回执，迁回最新结构再开 Gateway。旧式命令继续占位，归还一个名额后两个竞争请求仅一个命中，租约自然失效才允许下一条。 |
| `test_recovery.py`、`test_worker_profile_takeover.py`、`test_dispatch_drain.py` | 签名 HTTPS 领取响应在提交后丢失，重启后原期结果期限和领取人不变。模拟提供方占用、等待最早发布时间、租约刷新与到期、跨桌面接手及合法迟到回执。原命令可能已提交时保留 unknown，不自动重发。 |
| `test_session_dispatch.py` | 第二台 Gateway 订阅确认迟到时，后台恢复查询可能与测量起点重叠。用 120 毫秒慢查询重现。仅在同伴启动时等待订阅、健康探测和连接归还，保留全部零借出断言。 |

## 本轮核对记录

2026-12-18 在本地临时隔离器中运行上述 pytest 入口。迁移、在线与容量 51 项通过。故障、派发和任务相关 92 项首次运行有 90 项通过，另两项正确恢复了连接故障的 503，但测试仍期望原 500。更新为检查 503、Retry-After 与原批次后，合入 `4b56db3` 的安装夹具，重新运行 `test_release_notifications.py`、`dispatch_return.py`、`dispatch_cutover.py`、`test_recovery.py` 和 `test_session_dispatch.py`，36 项均通过。Worker 心跳、轮询、认证和租约退避 154 项通过。Profile 接手沿用 `18f5aac` 的整组回归结果。上述组别有重叠，不合计为独立样本数。

## 值班核对

按 [Gateway 监控表](../../gateway/README.md#when-to-pause-the-drill) 逐项核对。如出现健康空闲桌面周期发现、心跳转完整报告持续升高、两类在线差异无法解释、调度超出正常恢复窗口、活动批次超时或重复、连接池持续排队、Redis 驱逐与反复重建、合格的短期限任务超时，应暂停扩大切换。先按请求路径、原期和批次复核，区分拒绝、提交未获确认和真正未提交。连接失败的 503 也可能出现在提交之后，应先查原记录，不能据此再次发布。
