# 06: Worker 长轮询续接

**What to build:** 有空位的 Worker 持续等待新任务，每轮等待时间分散。正常空结果立即续接，满载或排空时停止新领，旧版 Gateway 和专用自检保持可用。（规格用户故事 12、16、23）

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent
**Resolution:** completed

- [x] 在本机回环 HTTPS 上验证签名 Worker 与 Gateway 的正常任务和空响应格式不变。默认每轮在 25 到 30 整秒之间均匀抽取，HTTP 超时仍为 40 秒。用可控随机源覆盖两端和中间值。
- [x] 保留显式等待配置及其上限。Gateway 继续接受 0–30 秒，包括旧版 15 秒请求。即时领取仍为 0 秒，专用自检仍为 5 秒。
- [x] 正常空响应算成功，有容量即续接，无额外休眠或失败退避。用请求时间线验证同一 Worker 同时最多一个领取请求在途，慢响应及空位变化都不触发并发补领。
- [x] 容量耗尽暂停新领，恢复空位及时续接。停止或升级排空可打断等待，已提交的响应保留原有交接和核对路径，心跳和在途命令不被长轮询阻塞。

## Comments

- 本地 116 项测试通过。`gateway/tests/test_worker_long_poll.py` 通过回环 HTTPS 和隔离 PostgreSQL 验证签名领取、0 秒和 15 秒空响应及 5 秒自检。`cli-service/tests/test_worker.py` 控制抽样得到 25、28、30 秒，核对 40 秒 HTTP 超时及配置上限。
- `cli-service/tests/test_polling.py` 双槽测试中，第 3 秒释放首个空位即续领，第 8 秒再释放空位未并发补领，第 35 秒收到空响应立即续接。停机和升级均可在等待中撤回容量，仍等原请求返回或超时，避免丢弃已提交任务。第 12 秒到达的任务仅执行一次并用原会话回执。
