# 08 补测 · 预热后的连续在线窗口

2026-12-18，本机 macOS arm64，CPython 3.11.11，独立 PostgreSQL 17.12、Redis 7.4.12 逻辑库，单 Gateway 的数据库池维持 5＋10。每档每组完成一轮 181 秒持续采样，先预热约 31 秒。**1,000 台 V3 在评审修复版完成一轮，初版首次尝试和两次诊断均中断。** 旧版在 300 及 1,000 台出现明显排队。三轮五秒固定到达试验和原 100 个真实 Worker 稳态的版本、时长与原始数值保留在[原始测量](capacity.md)。

## 版本与流量

100、300 台持续样本使用 `8a35832` 的 `measure_presence.py` 及 `presence_scenarios.py`。1,000 台首次尝试使用同一脚本，两次诊断使用增加分池与错误计数的 `7552576`。1,000 台三组对照使用 `d82dbce`，增加 V3 的同步 Redis 命令异常计数及本地垃圾回收暂停时间观测。每个文件的 `version` 记录实际运行的服务和 Worker 来源提交。每台临时安装完成真实签名和首次快照。以相同构造的历史 ready 记录预热，管理接口在测量前后核对所有安装在线且就绪。

| 组别 | 实际代码 | 请求 |
|---|---|---|
| installed | `143a4c8` | 每台维持一次默认 25～30 秒的签名长领取，空响应立即续接。每 30 秒一次错峰完整报告，发现响应完成 5 秒后再发起独立发现。 |
| event | `143a4c8` | 保留同一实现、长领取和完整报告，取消独立周期发现，隔离减少发现流量的收益。 |
| v3 | 100 和 300 台 `07a6790`，1,000 台 `d82dbce` | 保留同样的长领取和 30 秒错峰确认，确认改用轻量心跳，无独立周期发现。 |
| scheduler | `933180e` | 补测 100 台仅实现升级调度、尚未合入在线迁移的 Gateway。流量同 event。 |

这些是签名回环 HTTPS 请求，使用真实服务和协议，持续测量驱动使用同一总连接上限（设备数加 48）与原 40 秒 HTTP 超时设置。100 和 300 台各用一个 TLS 客户端。1,000 台分组对照用同一事件循环内的 24 个客户端，每个按设备数加 2 分配连接额度。由驱动按各组策略模拟定时请求，不为每台设备启动原生 Supervisor。独立的原生程序切换、旧任务回执及回滚见[安装版演练](rollout.md)和[评审修复](review-fixes.md)。不同样本使用独立数据库和通知频道，随机长领取等待时长使各组实际请求数略有差异。

## 实测读数

领取、确认、发现列为完成次数，确认包括该组的完整报告或心跳。分路径 HTTP 发起及完成速率、分位数、事务、实际写入行、锁等待、池阻塞、Redis 命令和发送批次见各行的原始 JSON。起点为 UTC，秒以下精度见原始记录。

| 台数 | 组别 | UTC 起点 | 领取/确认/发现 | HTTP 发起/完成每秒 | SQL | 事务 | 写行 | 池峰值 | 累计排队秒 | 全局锁累计采样等待秒 |
|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 100 | [installed](capacity/duration/installed-100.json) | 03:08:38 | 665/603/3,594 | 26.86/26.86 | 39,449 | 6,228 | 5,465 | 9 | 0.00 | 22.21 |
| 100 | [event](capacity/duration/event-100.json) | 03:05:00 | 663/603/0 | 6.99/6.99 | 7,089 | 2,628 | 1,869 | 4 | 0.00 | 0.00 |
| 100 | [v3](capacity/duration/v3-100.json) | 03:01:21 | 661/603/0 | 6.98/6.98 | 4,019 | 2,036 | 0 | 4 | 0.00 | 0.00 |
| 100 | [scheduler](capacity/duration/scheduler-100.json) | 03:30:30 | 661/603/0 | 6.98/6.98 | 6,472 | 2,622 | 1,867 | 5 | 0.00 | 0.00 |
| 300 | [installed](capacity/duration/installed-300.json) | 03:19:51 | 1,869/1,831/8,770 | 68.11/68.89 | 99,444 | 16,299 | 14,314 | 15 | 21.40 | 50.39 |
| 300 | [event](capacity/duration/event-300.json) | 03:16:08 | 1,983/1,810/0 | 20.96/20.96 | 21,157 | 7,795 | 5,603 | 5 | 0.00 | 0.16 |
| 300 | [v3](capacity/duration/v3-300.json) | 03:12:24 | 1,996/1,810/0 | 21.03/21.03 | 12,030 | 6,042 | 0 | 5 | 0.00 | 0.00 |
| 1,000 | [installed](capacity/duration/installed-1000.json) | 03:49:25 | 5,190/6,009/14,419 | 141.67/141.29 | 190,276 | 35,985 | 31,659 | 15 | 2539.14 | 1768.81 |
| 1,000 | [event](capacity/duration/event-1000.json) | 03:45:28 | 6,642/6,034/0 | 70.03/70.03 | 70,658 | 25,994 | 18,709 | 12 | 0.00 | 1.35 |
| 1,000 | [v3](capacity/duration/v3-1000.json) | 03:41:29 | 6,600/6,033/0 | 69.80/69.80 | 39,654 | 19,854 | 0 | 11 | 0.00 | 0.00 |

| 台数 | 组别 | 确认 P50/P95/P99 毫秒 | Redis 发送批数 | Redis 总 MiB | CPU 秒 | RSS 峰值 MiB | 描述符/套接字/等待峰值 | 起止等待数 |
|---:|---|---|---:|---:|---:|---:|---:|---:|
| 100 | installed | 22.83/45.45/95.39 | 4,862 | 2.38 | 56.80 | 125.7 | 274/267/100 | 100/100 |
| 100 | event | 25.74/37.75/91.87 | 1,266 | 2.23 | 25.19 | 112.8 | 248/243/100 | 100/100 |
| 100 | v3 | 9.36/19.53/41.08 | 2,534 | 2.35 | 18.59 | 123.1 | 241/236/100 | 100/100 |
| 100 | scheduler | 25.04/34.87/54.49 | 1,264 | 2.35 | 27.21 | 120.8 | 245/240/100 | 100/100 |
| 300 | installed | 426.27/6443.32/11479.54 | 12,483 | 2.42 | 141.62 | 191.1 | 754/745/300 | 279/300 |
| 300 | event | 18.54/36.17/75.93 | 3,793 | 2.52 | 48.41 | 147.3 | 646/641/300 | 300/300 |
| 300 | v3 | 8.91/20.76/34.02 | 7,618 | 2.73 | 39.61 | 182.4 | 646/641/300 | 300/298 |
| 1,000 | installed | 5066.34/19607.71/29103.78 | 25,572 | 2.70 | 193.85 | 323.0 | 2,151/2,146/872 | 826/788 |
| 1,000 | event | 11.70/30.44/85.45 | 12,675 | 2.65 | 97.65 | 288.7 | 2,104/2,095/1,000 | 1,000/1,000 |
| 1,000 | v3 | 7.168/26.965/82.328 | 25,272 | 3.91 | 88.13 | 250.1 | 2,100/2,095/1,000 | 1,000/1,000 |

## 读取这些结果

- 在 100 台取消周期发现后，每次报告仍保留四条 SQL 和两行写入。中间调度器 `933180e` 在 603 次报告中用了 1,809 条 SQL、1,206 行写入、零次发布全局锁。该组总计 6,472 条 SQL。完整 V3 后 603 次轻量心跳累计 12 条 SQL、零行写入。
- 300 台原安装版已用满 15 个数据库连接，完整报告 P95 达 6,443.32 毫秒，累计池排队 21.40 秒。区间开始及结束分别有 279、300 个挂起领取，末端还有一个连接未归还，取消后均归零。对照 event 的完整报告 P95 为 36.17 毫秒、V3 轻量心跳为 20.76 毫秒。
- 100 和 300 台 V3 分别完成 661、1,996 次实际领取检查，每次使用六条 SQL、三笔事务。共享摘要由领取和心跳按需合计触发 17、18 次。任务共享检查各 36 次。两轮总 SQL 均能逐项核对，分别为 6 × 661 ＋ 17 ＋ 36 和 6 × 1,996 ＋ 18 ＋ 36。挂起且未借用数据库连接时分别见到 100、300 个等待者。
- 1,000 台 V3 在 `d82dbce` 运行 181.001 秒，1,000 台结束时全部在线且就绪。最大心跳抵达间隔 33.873 秒，6,033 次心跳 P95 为 26.965 毫秒。6,600 次领取检查和 6,033 次心跳的共享摘要分别为 6、12 次，另有 36 次任务共享检查。总计 39,654 条 SQL、19,854 笔事务、零业务写行。没有额外的逐设备 SQL 或事务。未借用数据库连接时观测到 1,000 个挂起领取。迁移 0007 增加的失效检查并入共享摘要。[同版本五秒复查](capacity/duration/fixed-1000.json)中，182 次领取用了 1,092 条 SQL、546 笔事务，167 次心跳用零条 SQL，零业务写行，池峰值 2、无排队。
- 1,000 台原安装版在 181.309 秒内完成 25,618 次响应，没有 HTTP 错误或驱动超时，结束仍可核对全部设备。**数据库已饱和**，采样起止各占用 15 个连接，累计排队 2,539.14 秒。完整报告 P95 为 19.61 秒，发现 P95 为 19.89 秒，领取 P95 为 46.36 秒。发现按响应后五秒计时，慢响应明显降低了实际发起频率。此时锁采样仅得到 249 次，累计锁等待为粗略估算。取消在途请求后记录 16 条服务端 ClientDisconnect，等待者与连接最终均归零。
- 1,000 台 event 的区间起止各占用一个连接，发起完整报告 6,033 次、完成 6,034 次。已完成领取 6,642 次，实际区间内领取检查 6,641 次。跨界造成不同计数口径，不能用已完成 HTTP 数量反推每路径全部 SQL。

## 1,000 台单池故障与分池对照

[首次尝试](capacity/duration/observations/first-attempt.md)的 V3 出现一次心跳 409，event 在退出时至少一台安装未同时满足在线与就绪条件。两次都没有生成完整计数。

- 在相同 `07a6790` 上[加仪表复现](capacity/duration/observations/trace-v3-1000.json)，单个 1,048 连接池，采样至 104.870 秒中断。2,183 个已完成心跳中一次 409（0.046%），另有 866 个心跳已发起而未完成。领取和心跳 P95 为 44.81 秒和 34.85 秒。该心跳较计划晚发起 0.280 秒，HTTP 调用历时 63.073 秒。服务端同会话前一次成功应答至本次请求进入相隔 **90.368 秒**，已越过 90 秒绑定有效期，按协议返回要求完整报告的 409。HTTPX 的 40 秒超时按阶段配置，未给整体请求设置墙钟上限。
- 复现时数据库池峰值 12、累计排队为零，Redis 驱逐数为零。取消后数据库连接与等待者均已归零，在线设备 930 台。服务器线程未在十秒内通过退出校验。该轮单列失败，未计入 181 秒的对照。压力驱动遇到 409 即停止并记录，真实 Worker 收到同样答复会重发完整报告。
- 相同 `07a6790`、相同总连接数的[24 池对照](capacity/duration/observations/split-v3-1000.json)在 121.594 秒也中断。此时心跳抵达间隔最大 30.529 秒，P95 为 87.992 毫秒。第一个 409 前间隔仅 30.010 秒。已收到的 4,048 个心跳响应中一个 409（0.025%），另有两个请求已在服务端返回 409，客户端中止时尚未收齐。心跳路径发生一次 `desktop_release_schedule` 写入，Redis 连接重新初始化，驱逐为零，结束时确认在线数为零，所有等待和数据库连接已归还。该次是 Redis 校验失败后更新在线代次的保护路径，与第一轮超过在线期限不同。记录无法还原当时底层异常类型。不能断言 Redis 服务停机、驱动停顿或特定提交修正了该故障。
- 最新版增加观测后，连续窗口内没有 Redis 命令异常或服务端心跳失败。含 31 秒预热在内，垃圾回收暂停超过 50 毫秒共 21 次，最长 351 毫秒。即使暂停时间超过 Redis 客户端单次读写超时的 250 毫秒，也不足以判定某条命令会超时。两次诊断均保留为降级结果，不把失败样本合并到健康试验。[真实 Worker 测试](../../gateway/tests/test_worker_session_recovery.py)单独注入一次 Redis 命令超时或删除绑定，验证相同签名会话初次报告版本 1、心跳返回 409、重报版本 2、随后轻量心跳返回 200。此项验证单设备恢复，未测 1,000 台同时重报。

## 测量限制

吞吐按采样区间的发起和完成分别计数。累计 SQL 与事务包含 background 共享查询。跨界长请求可以在区间前发起或在区间末仍在等待。样本结束后主动取消在途请求，待等待对象和在用数据库连接归零，再复核管理接口。清理期间可能发生服务端 ClientDisconnect，例如 300 台 event 的一次断开。锁和连接排队按并发等待累计，可超过墙钟。Redis 总内存取服务整体的区间末读数，含其他逻辑库。客户端、Gateway 线程和仪表共计进程 CPU、RSS、描述符及套接字，排除 Docker。报告分位数为最近秩。

100 和 300 台样本与小型功能回归存在重叠，包括 300 台 v3 尾段和 event 开始时的 CLI 与桌面回归。不同库隔离业务数据，宿主 CPU 和 Redis 总内存仍可能相互影响。所有持续测量彼此串行。1,000 台三组采样期间暂停其余实验室回归。各档持续压力只采一轮，不能据此承诺生产容量。

## 校验与复跑

从仓库根检查保存的完整样本和五秒复查。检查器核对请求、状态与资源归还，并对 V3 核对共享查询和业务写入预算。旧版已饱和的样本仍可通过数据检查。包括两个中断样本的 `observations/` 单列，传给同一检查器会被拒绝。

```sh
python3 -B gateway/tests/check_presence.py .scratch/gateway-release-presence/capacity/duration/*.json
```

复用[容量实验室说明](capacity.md#观测边界与复跑)的独立回环容器和 Python 依赖。在仓库根运行，以下片段按原示例使用 58671、58673 和一次性新容器。每次完整复跑使用全新容器或清空的独立测试环境。实验室临时包装器为每轮创建并释放新库，功能等同下方手动分配。脚本中的两条诊断命令默认注释，启用后请单独运行以保留中断证据。

```sh
set -eu
root=$PWD
lab=$(mktemp -d)
python_bin=$(command -v python3)
driver=$(git rev-parse 8a35832)
trace=$(git rev-parse 7552576)
old=$(git rev-parse 143a4c8)
new=$(git rev-parse 07a6790)
scheduler=$(git rev-parse 933180e)
fixed=$(git rev-parse d82dbce)
for rev in "$old" "$new" "$scheduler" "$fixed"
do
    mkdir -p "$lab/$rev"
    git archive "$rev" gateway/sau_gateway gateway/tests cli-service/sau_worker | tar -x -C "$lab/$rev"
    git archive "$driver" gateway/tests/measure_presence.py gateway/tests/presence_scenarios.py | tar -x -C "$lab/$rev"
done
slot=0
measure_trial() {
    label=$1
    n=$2
    rev=$3
    shift 3
    slot=$((slot+1))
    src=$lab/$rev
    work=$lab/run-$slot
    mkdir -p "$work"
    db=run_$(uuidgen | tr -d '-' | tr 'A-F' 'a-f')
    docker exec sau-capacity-pg createdb -U postgres "$db"
    file=$lab/$label-$n.json
    env -i PATH="$PATH" HOME="$work" TMPDIR="$work" LANG=en_US.UTF-8 \
      PYTHONPATH="$src/gateway:$src/gateway/tests:$src/cli-service" \
      GATEWAY_TEST_DATABASE_URL="postgresql://postgres:synthetic@127.0.0.1:58671/$db" \
      GATEWAY_TEST_REDIS_URL="redis://127.0.0.1:58673/$slot" \
      "$python_bin" -BPs "$src/gateway/tests/measure_presence.py" "$n" 1 --version "$rev" "$@" > "$file"
    "$python_bin" -B "$root/gateway/tests/check_presence.py" "$file"
}
for n in 100 300
do
    measure_trial v3 "$n" "$new" --mode v3 --duration 181
    measure_trial event "$n" "$old" --mode event --duration 181
    measure_trial installed "$n" "$old" --mode installed --duration 181
done
measure_trial scheduler 100 "$scheduler" --mode event --duration 181
git archive "$trace" gateway/tests/measure_presence.py gateway/tests/presence_scenarios.py | tar -x -C "$lab/$new"
# 单池中断的复现单独运行，失败时保留文件并预期检查器拒绝。
# measure_trial trace-v3 1000 "$new" --mode v3 --duration 181
# measure_trial split-v3 1000 "$new" --mode v3 --duration 181 --client-pools 24
for rev in "$old" "$fixed"
do
    git archive "$fixed" gateway/tests/measure_presence.py gateway/tests/presence_scenarios.py | tar -x -C "$lab/$rev"
done
measure_trial v3 1000 "$fixed" --mode v3 --duration 181 --client-pools 24
measure_trial event 1000 "$old" --mode event --duration 181 --client-pools 24
measure_trial installed 1000 "$old" --mode installed --duration 181 --client-pools 24
measure_trial fixed 1000 "$fixed" --mode v3
echo "$lab"
```

测量完成后按原示例停止这两个一次性容器。
