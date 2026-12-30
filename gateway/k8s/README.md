# 发布网关的 DEV 和 UAT 发版

网关 `publish-task-gateway-web-api` 单独构建、迁移和更新。Jenkins 不发布 Postiz Web，不调用桌面登记接口，不安装 `sau` 或 `social-media-worker`。桌面版本仍取决于已登记的源提交和 `releaseId`。仅在使用同一业务 Redis 的日常升级中，协议兼容时可以先发网关，Web 无需等待网关滚动结束。

## 选择任务和提交

| 环境 | Jenkins 任务 | Kubernetes 目标 | 镜像仓库 |
| --- | --- | --- | --- |
| DEV | `publish-task-gateway-web-api-dev` | `--context FBRDevAKSCluster --namespace dev` | `fbrdevacr.azurecr.io/app/publish-task-gateway-web-api` |
| UAT | `publish-task-gateway-web-api-uat` | `--context FBRDevAKSCluster --namespace uat` | `fbrdevacr.azurecr.io/uat/app/publish-task-gateway-web-api` |

在 FBR 环境仓库按 `azure/dev/build/gateway-jobs.md` 登记。两套模板分别为 `azure/dev/build/job-templates/publish-task-gateway-web-api.groovy` 和 `azure/uat/build/job-templates/publish-task-gateway-web-api.groovy`。任务名固定环境。运行前确认执行节点、上下文和命名空间对应上表。

在 `social-auto-upload` 工作树中核对 `git rev-parse HEAD`。将已审阅、可由 Jenkins 检出的 40 位小写完整提交号填入 `SOURCE_SHA`。每次运行都构建所选版本，不按短标签复用旧镜像。

| MODE | 成功时的结果 |
| --- | --- |
| `BUILD_ONLY`（默认） | 只构建候选镜像。无数据库凭据和数据库连接，不访问集群 |
| `DATABASE_ONLY` | 构建镜像并完成迁移，交给有完整模板权限的操作人。不会创建或更新 Deployment |
| `DEPLOY` | 构建、迁移，随后更新已有 Deployment 的主容器。仅适用于完成首次模板切换后的日常发版 |

任务在专用工作区检出指定提交，运行 `git rev-parse --short=7 HEAD`。Git 遇到歧义时会延长短号。一次 ACR 任务根据冻结的 `gateway/` 源码构建镜像，写入完整提交标签 `org.opencontainers.image.revision`，从本次任务结果读取摘要。记录 Jenkins 运行号、完整提交、`<仓库>:<短提交号>@sha256:<摘要>`、配置版本和 Alembic 版本。重新构建同一提交时以这次运行的实际摘要为准。

## 迁移前的准备

1. 先记录当前线上已核实的镜像、配置、数据库版本、桌面登记和活动批次。对已有数据核实可恢复备份和恢复步骤，按当前版本到候选版本逐项审查[迁移差异](../sau_gateway/alembic/versions/)。例行升级要兼容仍可能服务的多个版本，包括桌面会话、租约、启动许可、批次和原任务回执。不兼容时停止，单独安排维护和恢复方案。此审查在发布前完成，流水线不弹出确认。
2. 检查执行节点的 Python 3.11、venv、pip 和包源。构建使用[固定基础镜像](Dockerfile)。迁移阶段从相同提交的 [pyproject.toml](../pyproject.toml) 和[依赖约束](../requirements.lock) 安装网关到新建的独立环境，执行 `pip check`。不得复用桌面虚拟环境或要求节点运行 Docker。
3. 确认只有本环境的 `gateway_app` 登录角色可执行这次迁移。DEV 指向 `postiz-postgres.dev.svc.cluster.local:5432`，UAT 指向 `postiz-postgres.uat.svc.cluster.local:5432`，数据库均为 `gateway`。只在 `db-migration` 绑定对应的 `GATEWAY_DATABASE_URL`。引用名分别为 `gateway-dev-database-url`、`gateway-uat-database-url`。不要在命令行、参数、截图或日志中记录连接串。
4. 通过有权限的数据库会话核对以下只读查询。预期库主、登录身份和当前角色均为 `gateway_app`。已有表时记录唯一 Alembic 版本，必须属于本次提交包含的迁移链。仅 UAT 首装核实空卷初始化和库归属后，才可用 `MODE=DATABASE_ONLY` 在迁移前接收空库。没有表但留有类型、视图、序列或函数的库也要停止。迁移前后都按库中记录的版本核对表、列和必需的唯一约束，0005 起还要求 `desktop_release_schedule` 有唯一初始化行。迁移后必须到达候选版本。DEV 或 UAT 日常 `DEPLOY` 若为空库，先停止并核实卷、备份、历史回执和桌面登记，禁止用迁移重建空表代替恢复。缺角色、缺库、权限过大、归属不符、已有表却无已知版本或恢复能力不明时停止。

```sql
SELECT current_database(), session_user, current_user, pg_get_userbyid(datdba)
FROM pg_database WHERE datname = current_database();
SELECT to_regclass('public.alembic_version');
-- 仅在上条查询返回版本表时执行
SELECT version_num FROM public.alembic_version;
```

## 首次切换和首装

两个环境的网关都显式设置 `GATEWAY_REDIS_URL=redis://redis:6379/0`，启动等待 `redis 6379`，频道为 `postiz:publish-task-gateway-web-api:publish-task`。与 Web 共用本命名空间的 FBR 业务 Redis。DEV 是 `redis.dev.svc.cluster.local`，UAT 是独立的 `redis.uat.svc.cluster.local`。目标不符、无就绪端点或后端混用时停止。

**DEV 维护窗口**。已用 Jenkins 但仍连 `postiz-redis` 时也按 Home 仓库 `.scratch/postiz-sau-gateway/dev-apply.md` 切换。用 `BUILD_ONLY` 准备两个候选，选空闲时段暂停派发和桌面升级，排空并按原 `workflowId` 核清回执。停用旧 Web 和网关并防止重启。同名锁无法跨实例互斥，禁止滚动切换。

两个任务各自完成 `DATABASE_ONLY` 后，在零副本下换完整模板。网关使用 FBR 的 `azure/dev/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml`，移除旧建库容器及管理员绑定。两份模板的连接、等待和频道均核实后才启动。保留原 PostgreSQL、卷、任务、回执和桌面登记。核实实际连接、无发帖自检和新鲜上报后分批恢复。保持旧 Redis 运行，不搬键、不双写、不清库。验证和观察后另按该清单第 9 节确认回收。

**UAT 首装**。空卷上的 `postiz-postgres` 初次启动时先创建 `postiz` 库，初始化钩子再创建受限角色 `gateway_app` 和它拥有的 `gateway` 库。只有 PostgreSQL 使用 `publish-task-gateway-secret/GATEWAY_DATABASE_PASSWORD`，与本环境应用连接使用的口令一致。已有卷或启动中断后先核实两个库、角色和归属。保留卷及初始化记录，不能依赖重启补建，不能删卷重试或授权 Jenkins 建库。UAT 任务 `DATABASE_ONLY` 成功后，操作人按 `azure/uat/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml` 使用该次候选创建资源，替换清单中的镜像占位值。首装失败没有上一版可退。

两套清单中的 `REPLACE_WITH_VERIFIED_TAG_AND_DIGEST` 是占位符。创建或替换模板前，用本次成功的 `DATABASE_ONLY` 构建记录中的完整镜像引用覆盖整个 `image` 值。两种操作使用同一个数据库阶段，无首装开关、管理员绑定或 Kubernetes 迁移 Job。应用 Pod 只保留 PostgreSQL 和 Redis 就绪检查。主容器 `serve` 启动和重启都不建库、不迁移。

## 日常升级

1. DEV 选择 `publish-task-gateway-web-api-dev`，UAT 选择 `publish-task-gateway-web-api-uat`。填写本次 `SOURCE_SHA`，使用 `DEPLOY`。核对任务描述中的提交和镜像。
2. [数据库检查](verify-database.py)验证目标、连通性、库主、受限登录、公共 schema 权限及当前版本。Jenkins 运行 `publish-task-gateway-web-api migrate`，即使表结构已最新也要运行。迁移后重新连库核对唯一的候选 Alembic 版本及必要表列。数据库阶段超过 10 分钟、命令失败或结果不明都会停止发布。
3. 迁移成功后，[更新脚本](deploy-gateway.sh)检查已有 Deployment 内的主容器，再执行 `kubectl set image`。其他容器、服务和桌面登记不变。资源缺失时停止，不补建。命令退出码为零只代表更新已被接受。Jenkins 此时结束，不等待滚动或端点就绪。

### 连续发布两个网关提交

以 UAT 已有 Deployment 为例。把最后实际验证过的网关版本记为 V，保留它的提交、镜像标签、摘要、配置和 Alembic 版本。先确认 V、两个候选版本及已登记的桌面版本能在升级期间协同工作。

1. 用 `publish-task-gateway-web-api-uat` 运行 `MODE=DEPLOY`，`SOURCE_SHA` 填 `social-auto-upload` 提交 A 的完整提交号。在 A 运行期间，用提交 B 的完整提交号再次触发同一任务。B 排队，A 不会被取消。DEV 网关和两套 Web 任务仍能独立运行。
2. A 的 Alembic 迁移检查通过，`kubectl set image` 返回 0，Jenkins 随即结束 A，B 即可开始。正常滚动期间无需人工确认，也不等待端点就绪。
3. B 从自己的提交构建镜像和迁移环境，以 `gateway_app` 再执行 `publish-task-gateway-web-api migrate` 并核对迁移结果。失败、超时或结果不明就停止，不换镜像。迁移通过后才更新主容器。更新命令返回非零时 B 失败，先核对实际服务版本是否兼容迁移后的库。

B 更新成功时 Kubernetes 可以直接从 V 转向 B。A 可能从未接到请求，不能凭 Jenkins 成功记录把恢复候选从 V 改成 A。DEV 在 `publish-task-gateway-web-api-dev` 上按同样方法运行两次，使用 DEV 自己的验证记录。两轮都不改变任何桌面 `releaseId`。

## 发布后检查

检查独立于下一轮发布。分别选用下面对应环境的只读命令。对照已记录的镜像引用、实际 Pod 的 `imageID`、配置版本、就绪副本、旧实例退出和服务端点。正常滚动无需另设等待时限。

```sh
# DEV
kubectl --context FBRDevAKSCluster --namespace dev get deployment/publish-task-gateway-web-api -o wide
kubectl --context FBRDevAKSCluster --namespace dev get pods -l app.kubernetes.io/name=publish-task-gateway-web-api -o 'custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[*].ready,IMAGE:.status.containerStatuses[*].image,ID:.status.containerStatuses[*].imageID'
kubectl --context FBRDevAKSCluster --namespace dev get endpointslices -l kubernetes.io/service-name=publish-task-gateway-web-api

# UAT
kubectl --context FBRDevAKSCluster --namespace uat get deployment/publish-task-gateway-web-api -o wide
kubectl --context FBRDevAKSCluster --namespace uat get pods -l app.kubernetes.io/name=publish-task-gateway-web-api -o 'custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[*].ready,IMAGE:.status.containerStatuses[*].image,ID:.status.containerStatuses[*].imageID'
kubectl --context FBRDevAKSCluster --namespace uat get endpointslices -l kubernetes.io/service-name=publish-task-gateway-web-api
```

从授权位置确认两个端口 8080、8081 的 `/health-check` 均成功，内部端口不走公网。检查新 Pod 连续就绪 10 秒后旧实例退出，退出宽限为 45 秒。按[重连和回执验证](worker-recovery.md)检查长轮询、租约续期、既有会话和原任务回执。按[桌面版本指南](../README.md#managed-desktop-releases)对照原有 `releaseId`、版本、协议和连接目标，使用空闲测试节点完成无发帖自检。任何结果不明的任务保持待核对，不重复发帖。

## 暂停和人工恢复

- 发现启动或就绪故障、队列停止消费、续租异常或回执不明时，暂停受影响的升级和派发，只保留连接同一业务 Redis 且兼容的在服 Pod。检查事件、迁移记录和脱敏日志，按原 `workflowId` 核对在途任务和延迟回执，未知结果保持待核对，禁止重发。
- 数据库阶段失败、超时、连接中断或结果不明时，保留原 Deployment 和数据，核对实际版本、已提交变更及在途任务，再判断能否重试。
- 数据库成功但换镜像失败时，首先核对实际服务中的版本能否读写新表、续租和接收旧回执。不能确认时暂停相关发布和派发。
- 只有确实服务过、兼容当前 Alembic 版本和桌面协议、启动不改表的版本才可用于人工恢复。使用核实过的镜像和兼容配置，保持本环境 FBR 业务 Redis、键及频道命名不变。DEV 禁止重新连接旧专用实例或恢复其临时状态。不要恢复 `provision` 或管理员凭据，不自动降级数据库，不清空共享数据。无法验证兼容性时停止回退，制定专项修复方案。

经核实后，在本地变量 `DEV_VERIFIED_IMAGE` 或 `UAT_VERIFIED_IMAGE` 填入本环境带短提交号和摘要的目标引用，先运行对应的预览。实际恢复由授权操作人单独去掉 `--dry-run`，按上述步骤复核实际版本、就绪、连接和回执，另记恢复结果。

```sh
bash gateway/k8s/deploy-gateway.sh --context FBRDevAKSCluster --namespace dev --image "$DEV_VERIFIED_IMAGE" --dry-run
bash gateway/k8s/deploy-gateway.sh --context FBRDevAKSCluster --namespace uat --image "$UAT_VERIFIED_IMAGE" --dry-run
```

## 本地检查与工具

旧 `publish-and-deploy.sh --deploy` 已停用，日常发版走上述任务。`build-gateway.sh` 和 `publish-and-deploy.sh` 只发布镜像，均要求显式环境。源码发布从 Git 快照构建，`--local` 检查本地候选的来源标签。单独构建的镜像不作为已通过数据库检查的版本。`build-local.sh` 只使用本地 Docker，依赖缓存按 Python 基础镜像、构建配方、平台和依赖清单区分。

在仓库根目录运行以下离线检查。Jenkins 测试命令见 FBR 登记说明。数据库专项使用独立的本机 PostgreSQL 空实例和合成口令，将 `GATEWAY_RELEASE_TEST_DATABASE_URL` 指向其回环地址的 `postgres` 库。测试会临时创建和清理 `gateway` 与 `gateway_app`，绝不能指向已有业务实例。

```sh
bash gateway/k8s/tests/cache-layers.test.sh
bash gateway/k8s/tests/pipeline.test.sh
bash gateway/k8s/tests/runtime-contract.test.sh
python3.11 -m pytest -q -rs gateway/tests/test_release_database.py
```

线上任务注册、实际授权、构建、部署和验收尚未执行。发布人分别记录两套环境的已核实版本、异常和尚未验证的操作。
