# 发布网关的 DEV 和 UAT 发版

网关、Postiz Web 和桌面版本分别发布。网关流水线只更新本环境的 `publish-task-gateway-web-api`，不会登记、安装或升级桌面版本。原有 `releaseId`、批次、会话和任务回执保留在各自的 PostgreSQL 中。

## 选择任务

| 环境 | Jenkins 任务 | 应用分支 | 命名空间 | 镜像仓库 |
| --- | --- | --- | --- | --- |
| DEV | `postiz-publish-task-gateway-web-api-dev` | `main` | `dev` | `fbrdevacr.azurecr.io/app/publish-task-gateway-web-api` |
| UAT | `postiz-publish-task-gateway-web-api-uat` | `master` | `uat` | `fbrdevacr.azurecr.io/uat/app/publish-task-gateway-web-api` |

按 FBR 环境仓库的 `azure/dev/build/gateway-jobs.md` 注册。Pipeline SCM 使用 `build-env` 读取 FBR 的 `main`，脚本路径为 `azure/<环境>/build/job-templates/postiz-publish-task-gateway-web-api.groovy`。任务用独立 SSH 凭据 `build-postiz-gateway` 检出 `social-auto-upload`。发布前确认目标分支已准备好，尤其是 UAT 的 `master`。缺分支时任务失败。

## 发布前

1. 核实目标环境、现用镜像及实际 Pod 的 `imageID`、配置版本、Alembic 版本、桌面登记及活动批次。对有数据的库核实可恢复备份。审查[迁移差异](../sau_gateway/alembic/versions/)，确保滚动期间各版本都能处理现有任务、续租和回执。兼容性不明时暂停升级。
2. 两环境都要先建好由受限登录角色 `gateway_app` 拥有的 `gateway` 数据库。分别在本环境的 Jenkins 凭据作用域配置 Secret Text `postiz-gateway-database-url`，指向 `postiz-postgres.<命名空间>.svc.cluster.local:5432`。应用使用同一个库。不要把连接串放进参数、操作记录或日志。
3. 同一环境的网关和 Web 使用本命名空间的 FBR Redis DB 0。网关配置 `GATEWAY_REDIS_URL=redis://redis:6379/0` 和 `GATEWAY_REDIS_CHANNEL=postiz:publish-task-gateway-web-api:publish-task`。两环境必须有独立的 Redis 后端，不能只靠频道隔离。

## 首次交付

- **UAT 首装**。准备好依赖、数据库、凭据和配置后，按 FBR 的 `azure/uat/kube/resource/app/postiz/` 清单创建两个应用。网关清单为 `05-publish-task-gateway-web-api.yml`。两者初始各 1 副本，镜像标签为 `latest`，期间可能短暂拉取失败或 Pod 异常。依次运行网关和 Web 的 **Build Now**，再验收就绪、私网访问和业务。空卷初始化失败时保留现场，核实角色、数据库和卷，不依赖应用启动补建。
- **DEV 首次切换**。按 Home 的 `.scratch/postiz-uat-prod/runbook.md` 进入维护窗口。先备份、冻结写入并排空，按原 `workflowId` 核清回执。把旧 Web 和网关都缩至零并确认退出，再保持零副本，更新两份完整模板并切到本命名空间的 FBR Redis。网关清单为 FBR 的 `azure/dev/kube/resource/app/postiz/05-publish-task-gateway-web-api.yml`。依次运行网关和 Web 的 **Build Now**，两项都成功后各恢复 1 副本并核验。保留 PostgreSQL 和原有卷，旧 Redis 留到观察结束后另行人工回收。禁止跨两个 Redis 做滚动切换、双写或搬键。

## 日常升级

点击所选任务的 **Build Now**，无需填写参数。同一任务串行，后一次开始时重新检出分支。记录 Jenkins 构建号、应用提交、镜像标签和实际服务版本。

1. Jenkins 在干净的 `source` 检出目录内运行 `bash gateway/k8s/jenkins/build.sh "$WORKSPACE/image"`。[打包脚本](jenkins/build.sh)将网关及[锁定的运行依赖](../requirements.lock)制成 wheel，在 `$WORKSPACE/gateway-venv` 从这些 wheel 离线安装迁移命令。每次重建的 `image` 只含 [Dockerfile](jenkins/Dockerfile) 和 `wheelhouse/`。
2. Jenkins 对该目录调用 `az acr build`。Azure 容器注册表（ACR）按 Dockerfile 离线安装同一套 wheel，执行一次 `pip check` 并生成运行镜像。每次发布应用短提交号和 `latest` 两个标签。短号来自本次检出的应用提交，使用 `git rev-parse --short=7`。
3. 仅在 `db-migration` 阶段将上述 Secret Text 绑定为 `GATEWAY_DATABASE_URL`，直接运行 `"$WORKSPACE/gateway-venv/bin/publish-task-gateway-web-api" migrate`。DEV、UAT 都可从已建空库开始，也可升级已有表。迁移失败时任务停止，线上镜像保持不变。此时镜像仓库的标签可能已经更新。
4. Jenkins 用现有服务账号执行 `kubectl set image`，只改本命名空间已有 Deployment 的同名主容器，使用短提交号标签。命令成功只说明更新已提交，任务不等待滚动结束。下一轮可以马上开始。中间版本可能从未接到流量，不能直接当作恢复目标。

## 发布后与人工恢复

在有权限的终端核对本次变更。每次只选一个命名空间，先确认上下文。下面以 DEV 为例，UAT 改为 `ns=uat`。

```sh
ns=dev
service=publish-task-gateway-web-api
kubectl --context FBRDevAKSCluster --namespace "$ns" get deployment/"$service" -o wide
kubectl --context FBRDevAKSCluster --namespace "$ns" get pods -l app.kubernetes.io/name="$service" -o 'custom-columns=NAME:.metadata.name,READY:.status.containerStatuses[*].ready,IMAGE:.status.containerStatuses[*].image,ID:.status.containerStatuses[*].imageID'
kubectl --context FBRDevAKSCluster --namespace "$ns" get endpointslices -l kubernetes.io/service-name="$service"
```

滚动期间允许临时增加 1 副本，保持至少 1 个可用副本。Kubernetes 只用 8080 的 `GET /health-check` 判断就绪，初始延迟、周期和超时均为 10 秒。新 Pod 连续就绪 10 秒后旧 Pod 才开始退出。另从授权内网核实 8081 的相同路径，禁止公网访问 8081。对照[重连和回执验证](worker-recovery.md)检查桌面会话、租约、长轮询和原任务回执。Pod 启动时只运行 `serve`，不建库、不迁移。

出现故障时暂停受影响的发布和派发。核对实际服务版本、迁移结果、在途任务及备份。回执未知时按原期核查，禁止重发。仅在确认本环境曾实际服务过的镜像兼容当前数据库、Redis 和桌面协议后，才可由授权发布人手动恢复。

核对本环境仓库的应用短提交号标签仍指向已验证的镜像，并确认兼容配置已就位。标签被覆盖或无法核实时停止恢复，禁止使用 `latest`。在新 Bash 中将 `ns` 设为已核实的 `dev` 或 `uat`，将 `previous_tag` 设为该短提交号。

```bash
set -euo pipefail
case "${ns:?}" in
  dev) repo=app ;;
  uat) repo=uat/app ;;
  *) exit 2 ;;
esac
[[ "${previous_tag:?}" =~ ^[0-9a-f]{7,40}$ ]] || exit 2
kubectl --context FBRDevAKSCluster --namespace "$ns" set image deployment/publish-task-gateway-web-api \
  "publish-task-gateway-web-api=fbrdevacr.azurecr.io/$repo/publish-task-gateway-web-api:$previous_tag"
```

恢复后重新核对版本、端点、就绪和回执。不自动降级数据库，不切回旧 Redis。首次交付没有验证过的恢复版本时保留现场，先制定修复方案。

## 构建环境与本地验证

Jenkins 使用 Linux x86_64、Bash、curl、tar、gzip 和 sha256sum。节点可以没有 pip、编译器、uv 或 Python 3.11。[脚本](jenkins/build.sh)优先使用已安装的 uv 0.11.32 和 Python 3.11。缺少工具时在 `$WORKSPACE/gateway-tools` 校验并解压 [uv 发行包](https://github.com/astral-sh/uv/releases/tag/0.11.32)，再由 uv 安装受管的 Python 3.11.15。首次打包需要访问工具发行源和 Python 包源。构建依赖单列在 [tools.lock](jenkins/tools.lock)，运行依赖以 [pyproject.toml](../pyproject.toml) 为准，更新时在 Linux 构建环境按 [requirements.lock](../requirements.lock) 顶部的命令重新生成并审阅。

在仓库根目录运行 [`./gateway/k8s/build-local.sh`](build-local.sh)，只生成本地候选镜像和 `gateway/k8s/BUILD_PROVENANCE.json`。DEV 和 UAT 统一通过对应 Jenkins 任务的 **Build Now** 发布。任务重新检出应用分支并准备 wheel，不读取本地候选镜像。

以下检查在本机运行，使用模拟的 Docker 命令或直接检查构建配置。

```sh
bash gateway/k8s/tests/cache-layers.test.sh
bash gateway/k8s/tests/pipeline.test.sh
bash gateway/k8s/tests/runtime-contract.test.sh
```

另可在本机 Docker 可用时运行 `bash gateway/k8s/tests/docker-context.test.sh`，验证构建上下文只包含所需文件。

在预装上述版本 uv 和 Python 3.11 的 Linux x86_64 主机上，将 `OFFLINE_WHEELS` 指向包含两份锁文件所列原始 wheel 的绝对目录。数据库测试只使用本机一次性 PostgreSQL。将 `GATEWAY_RELEASE_TEST_DATABASE_URL` 设为其 `127.0.0.1` 的 `postgres` 库连接串，测试会创建和清理临时库及角色。可将 `GATEWAY_RELEASE_TEST_CLI` 指向已打包 CLI 的绝对路径，未设置时测试源码入口。

```sh
bash gateway/k8s/tests/jenkins-build.test.sh "${OFFLINE_WHEELS:?}"
PYTHONPATH="$PWD/gateway:$PWD/cli-service" python3.11 -m pytest -q -rs gateway/tests/test_release_database.py
```

完整迁移、就绪和排空测试还需设置指向临时库的 `GATEWAY_TEST_DATABASE_URL` 与独立的 `GATEWAY_TEST_REDIS_URL`，见[网关测试说明](../README.md)和[重连检查](worker-recovery.md)。
