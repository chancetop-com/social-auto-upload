# 07 双网关与桌面升级验收

## 本机复跑

在 macOS 上从仓库根运行，需有 Python 3.11、Git、OpenSSL 和系统的 Perl、curl、osacompile、codesign。使用安装好 Gateway、Worker 测试依赖的临时 Python 环境。数据库和 Redis 均指向可清空的本地测试实例，清空继承环境，给每次试验分配临时 HOME、临时目录和独立的库。不要启用 `SAU_TEST_SOURCE_ROLLOUT` 或实际原生登录。

```sh
# 本次实验使用的临时隔离器。每次分配新 PostgreSQL 库和独立 Redis DB。
/private/tmp/sau-v3-lab/run -m pytest -q -s --durations=16 gateway/tests/test_installed_rollout.py
```

换机可按下例直接使用 pytest。先准备空的本机测试库和 Redis。示例端口及库名仅供隔离实例使用。

```sh
work=$(mktemp -d)
env -i HOME="$work" TMPDIR="$work" PATH="/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin" \
  PYTHONPATH="$PWD/gateway:$PWD/gateway/tests:$PWD/cli-service:$PWD" \
  GATEWAY_TEST_DATABASE_URL=postgresql://127.0.0.1:56671/rollout_test \
  GATEWAY_TEST_REDIS_URL=redis://127.0.0.1:56673/1 \
  "$VIRTUAL_ENV/bin/python" -B -m pytest -p no:cacheprovider -q -s --durations=16 gateway/tests/test_installed_rollout.py
```

两端共用本次生成的回环 TLS 凭据、临时 PostgreSQL schema、随机 Redis 通道与命名空间。每台设备有独立临时 HOME、安装目录、机器 ID 与浏览器别名。测试替身代管登录项、发布授权、浏览器和 CLI。Git 仅允许本机 file 协议。两次合成提交使用同一配对版本 `0.1.0`，以真实提交 SHA 和 CLI 记录中的版本标签区分。

`desktop/bootstrap.sh`、本地 Git 拉取、构建流程、分阶段探测、`release-host.sh` 重命名与回滚、Supervisor 和 Worker 均实际执行。离线 uv 替身用测试解释器和现有依赖创建独立运行环境，再复制指定提交的 Worker 和合成 CLI。此处不验证 uv 依赖求解、外部托管平台、真实浏览器、系统登录或 Windows 原生程序。跨平台场景以签名报告核对网关调度。

## 安装版结果

2026-12-18 安装版 16 项合跑全部通过，耗时 161.01 秒。生产代码基线为 `18f5aac`。本次环境为 macOS arm64、CPython 3.11.11、PostgreSQL 17、Redis 7。桌面进程始终通过签名 HTTPS 调用公开端口，模拟管理员通过独立 HTTPS 端口登记。测试观察器只保存路径、时间、阶段、会话与批次等标识和应答标记。安装目录同级的 `calls` 逐行记录版本标签、动作、所在程序目录和进程号，`installs` 逐行记录已安装的标签。同时核对程序目录、运行中的 Worker 会话、领取资格和 Gateway 的确认结果。

一次双桌面试验从发起注册到已挂起的领取返回提示用了 44 毫秒，首台 ready 应答到下一台发出 draining 请求用了 499 毫秒，从注册到两台重新可领取共 5,122 毫秒，包含人为阻塞与放行。此处满载设备的心跳缩短为 1 秒。时间为单次本地观察，不能外推为默认心跳下的时延。

| 试验入口中的关键词 | 可复查的外部结果 |
| --- | --- |
| first_install | 无 Worker 的启动发现不携带版本和会话。指派 v1 后安装一次、浏览器检查一次，留下检查工作流，onlineReady 为真。随后 5.5 秒独立版本发现增量为零。 |
| idle_desktop、inflight_lookup | v1 先获得授权的发布执行一次并由原会话提交成功回执。空闲设备先升级，非目标满载设备未收到提示。新会话检查通过后，满载设备从心跳取得下一批。两台均只安装 v1、v2 各一次，v2 各检查一次。另将领取阻塞在预下载查询内，先提交指派再提交帖子，旧请求只得到批次提示。新版获得一次授权，执行一次。 |
| probe_failure | v2 预检通过，移入 program 后探测失败一次。恢复 v1 后新会话可领取，只有一个 defect 批次，另一台保持原会话且仅安装 v1。 |
| atomic_handoff、during_drain | 暂停 Supervisor 后，Worker 留下包含原会话与批次的完整提示。此时无正式升级文件，只有一次领取。重启后完成原批次。单独终止排空中的 Supervisor 时，原任务保留一个占用，重启后仍由原会话提交结果，只获一次授权、执行一次。 |
| host_restart | 分别阻塞在构建新环境、已重命名但激活探测未完成、新 Worker 正在验证的时刻，终止自有进程组。重启后均以新会话完成同一批次。v1、v2 各安装一次，v2 检查一次。 |
| lost_gateway、ready_commit | 发送网关是独立进程。登记提交、指派提交、Redis 发布完成及 ready 提交后分别触发 SIGKILL，并断言退出信号。前两例先观察到旧摘要未提示，再只推进摘要时钟 10 秒。登记中断由轻量心跳恢复，指派中断另删除单个临时会话校验记录，经 409 后的完整报告找回。通知发出后中断由心跳找回。ready 提交后中断由同伴继续下一台，首台改连同伴并重启核实。所有恢复均无再次登记或管理查询推动，无重复安装或发布。 |
| disconnected_supervisor | 断联期限缩到 4 秒。暂停 Supervisor，保留 Worker 的完整报告和心跳。显式匹配批次可续期，无批次和错误批次不可续期。旧定时器不误替换，最新期限到达仅产生一个 Windows 目标替代批次。原批次迟到成功未获确认，迟到缺陷暂停替代批次。恢复 Supervisor 后旧提示清除，v1 领取并发布一次。 |
| offline_return、no_worker_remains | 异常退出触发发现并产生新会话。用 3 秒在线窗口验证离线期间没有误报就绪，另一台先验证通过，原设备回补时无检查目标，明确标记 checkSkipped。另在 v2 已激活且无 Worker 时关停本机，原批次到期仅产生一个替代批次。重启后退回 v1，不报告版本缺陷。 |

## 复用的边界试验

另跑 Gateway 48 项、Worker 6 项、原生桌面 15 项，均通过。另 3 项 PowerShell 专属重命名检查在本机跳过。以下回归单独核对时间边界、重放与异常，不计入安装版实测次数。部分沿用原有受控时钟、HTTP 客户端或协议模拟器。双实例签名 HTTPS 贯通结果另列。

```sh
/private/tmp/sau-v3-lab/run -m pytest -q gateway/tests/test_release_schedule.py \
  gateway/tests/test_release_notifications.py gateway/tests/test_release_presence.py gateway/tests/test_releases.py
/private/tmp/sau-v3-lab/run -m pytest -q cli-service/tests/test_worker_presence.py \
  -k 'interrupted_hint or bad_claim_notice or replay_after_supervisor_rejection'
/private/tmp/sau-v3-lab/run -m pytest -q desktop/tests/test_lifecycle.py desktop/tests/test_rollout.py \
  -k 'supervisor or interrupted or login_host or busy_drain or crash_discovery or expired_validation or validation_never'
```

| 入口 | 可复查证据 |
| --- | --- |
| test_release_notifications | 先指派时发布和预下载均被挡住。用 PostgreSQL 锁将指派插入预下载查询中。等待中的无关请求保持挂起。订阅恢复后补发，重放及逆序事件不能恢复废弃批次。 |
| test_release_notifications | 五台满载设备跨过摘要 10 秒期限，同时发出心跳仅触发一次读取。刷新失败、刷新期间更新及跨实例静默漏发都有独立断言。 |
| test_release_presence | 上线提交与索引发布的间隙保留待办。换代失败和索引恢复时守住指派、准入和在线证据。 |
| test_release_schedule 和 test_releases | 并发注册、双平台、迟到缺陷、旧成功、无 Worker 到期、旧定时器、正确与错误续期。逐一拒绝 CLI 未配对、缺少能力、无效目标等证据。 |
| test_worker_presence | 提示原子替换首次失败仍能补交。错误批次或旧会话提示不安装，Supervisor 驳回后恢复领取。 |
| test_lifecycle 和 test_rollout | Worker 连续崩溃期间按错峰窗口探测，恢复健康后停查。确认迟到的发现响应不误删下一条提示。跨重命名中断恢复，失效版本退回原程序。 |
