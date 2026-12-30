# Windows 桌面发布节点

在使用浏览器的 Windows x64 普通用户会话中运行 PowerShell 5.1 或更新版本。准备可写目录、目标环境 Gateway 的出站 HTTPS、共享的客户端 ID、签名密钥及目标平台的现有登录态。默认引导从 Gateway 取得本机 `windows-x86_64` 已批准的 Git 提交，在本机用 `uv` 建立隔离 Python 环境并安装 worker 和配套 CLI，因此需预先安装 `git` 与 `uv`，见下节。

## 准备 git 与 uv

操作人只需安装 `git` 和 `uv` 两件工具，并确认是 64 位 Windows：`bootstrap.ps1` 对非 `AMD64` 的 CPU 直接报 `Unsupported Windows architecture`。Python 不用预装：引导脚本执行 `uv venv --python 3.11`（可用 `$env:SAU_PYTHON_VERSION` 覆盖），`uv` 在找不到对应解释器时会下载一个独立的 CPython 放进自己的目录，既不读取也不修改系统 Python。两个项目都声明 `requires-python = ">=3.10,<3.13"`。

1. 确认 `git` 可用。缺少时执行：

```powershell
winget install --id Git.Git -e
```

2. 安装 `uv`：

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
# 或：winget install --id=astral-sh.uv -e
```

`uv` 默认装到 `%USERPROFILE%\.local\bin\uv.exe`，不需要手动改 PATH：`bootstrap.ps1` 依次查找 `SAU_UV_BIN`、`PATH`、`%USERPROFILE%\.local\bin\uv.exe`、`%LOCALAPPDATA%\uv\uv.exe`。装在其它位置时，用 `$env:SAU_UV_BIN` 指向绝对路径。新装好的 `uv` 只对**新开的** PowerShell 窗口生效，安装后请关掉当前窗口再重开。

3. 核对：

```powershell
git --version
uv --version
```

`uv` 必须在执行 `bootstrap.ps1` 之前就可用：引导过程要调用它两次，一次加载 `state\.env`（`uv run --no-project --script bootstrap_env.py`），一次创建运行时虚拟环境。首次安装还需要联网，解释器从 GitHub 下载，依赖从 PyPI 取得（内网镜像用 `$env:SAU_PIP_INDEX_URL` 指定，引导脚本会把它当作 `--default-index`）。想提前把解释器准备好，可以先执行 `uv python install 3.11`。

本次只静态核对 Windows 脚本与说明。本机无 Windows 环境，未在 Windows 上运行。

## 发布人登记桌面版本

桌面发版独立于四个 Jenkins 任务。网关换镜像保留本环境的登记记录与已安装版本。以下是发布人在具备 Bash、Git、Python 3、kubectl、lsof、jq、curl 和转发权限的 **macOS 发布终端**执行的操作。桌面用户无需取得集群权限。选定一组，先核实集群别名、凭据和命名空间，再将相应变量设为正式仓库中已审核、桌面可拉取的 40 位完整提交号。两条命令都从当前工具版的 social-auto-upload 根目录运行。

### 登记 DEV

```bash
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace dev --ref "${DEV_SHA:?}" --watch
```

### 登记 UAT

```bash
bash desktop/register-desktop-release.sh --context FBRDevAKSCluster --namespace uat --ref "${UAT_SHA:?}" --close-forward
```

首台安装先用 `--close-forward` 登记，保存回执后再安装并核实自检与批次。没有在线设备时，`--watch` 会持续等待。已有设备升级可用 `--watch`。登记前先查询网关的 Pod 命名空间，登记和观察时再逐次核对。无法确认或目标不符时停止，同名命名空间仍需人工核实所属集群。

记录输出的完整 `revision`、`version` 和 `releaseId`。DEV 记录见 `.release-evidence/registrations.jsonl`，UAT 记录见 `.release-evidence/uat/registrations.jsonl`。分别用回环端口 18081、18082 转发至本环境网关内部 8081。`--watch` 先校验就绪状态和登记连接的进程归属，随后观察批次并在退出时关闭隧道。只登记可改用 `--close-forward`。普通运行或 `--reuse-forward` 依赖操作者自备并核实的转发。遇到端口占用、隧道归属不符或环境不明时停止。Ctrl+C 只结束观察。隧道关闭后按[内网查询步骤](../gateway/README.md#observe-pause-and-recover)重新转发，用原 `releaseId` 查询，勿以变化中的分支名重新登记。

## 准备窗口和安装来源

1. 在该用户下安装比特浏览器或 AdsPower，打开 Local API 和 Token 鉴权。比特浏览器在目标窗口选择“复制 ID”；AdsPower 记录 Profile 的用户 ID。打开该窗口，登录目标平台，核对账号标识、头像及商家归属，再关闭窗口。
2. 向发布负责人取得引导脚本所在版本的完整 Git SHA。如果从私有仓库取脚本，先用有读取权限的 SSH 账号执行 `git clone git@github.com:chancetop-com/social-auto-upload.git`，进入仓库并执行 `git checkout --detach $Revision`。也可以使用该提交分发的完整 `desktop` 目录，保留该目录中的所有脚本。
3. 下列示例用于新装，已有安装沿用原根目录。两个环境分别准备独立目录、设备身份、测试账号和窗口，禁止复制另一套的 `state`。在各安装根目录的 `state\.env` 私下配置与下例一致的 `SAU_GATEWAY_URL`、本环境 `SAU_CLIENT_ID` 和 `SAU_CLIENT_SECRET`、只读 Git 权限（`SAU_GIT_SSH_KEY` 或 `SAU_GITHUB_TOKEN`）、浏览器设置与自检目标。限制为当前用户访问并开启自动校时。终端变量优先，登录任务不会自动继承终端的全部设置。安装器只读取配置，缺少必填项会报错，安装和重启均不保存设置。
4. 示例使用 `SAU_PROVIDERS=bitbrowser` 和 `BITBROWSER_API_KEY`。设 `SAU_RELEASE_CHECK_PROVIDER=bitbrowser`、`SAU_RELEASE_CHECK_PLATFORM=tiktok` 和对应窗口的 `SAU_RELEASE_CHECK_PROFILE`。使用 AdsPower 时相应改用 `adspower`、`ADSPOWER_API_KEY` 和其用户 ID。回环地址可用 `BITBROWSER_API_BASE` 或 `ADSPOWER_API_BASE` 指定。容量默认 1，可用 `WORKER_MAX_CONCURRENCY` 调整。
5. 从仓库根目录选择一组 PowerShell 命令。先将对应窗口 ID 赋给 `$DevWindowId` 或 `$UatWindowId`。省略网关可能默认连 DEV，两边都要显式设置。自检前按下节核对状态。

### 安装 DEV

```powershell
$InstallRoot = Join-Path $env:LOCALAPPDATA 'social-auto-upload-dev'
$env:SAU_GATEWAY_URL = 'https://publish-task-gateway-web-api.connexup-dev.net'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
$Ctl = Join-Path $InstallRoot 'cli-service.cmd'
& $Ctl status
& $Ctl check --provider bitbrowser --profile-id $DevWindowId --platform tiktok
```

### 安装 UAT

```powershell
$InstallRoot = Join-Path $env:LOCALAPPDATA 'social-auto-upload-uat'
$env:SAU_GATEWAY_URL = 'https://publish-task-gateway-web-api.connexup-uat.net'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
$Ctl = Join-Path $InstallRoot 'cli-service.cmd'
& $Ctl status
& $Ctl check --provider bitbrowser --profile-id $UatWindowId --platform tiktok
```

设备和会话标识由各安装独立维护。验证指定提交时用全新隔离根目录执行 `& .\desktop\bootstrap.ps1 -Revision $Revision -InstallRoot $InstallRoot`，`$Revision` 为完整的 40 位小写十六进制提交号。`-Revision` 与 `-Approved` 属于不同参数组。旧版确需迁移时保留状态，再用 `& .\desktop\bootstrap.ps1 -Approved -Migrate -InstallRoot $InstallRoot`。日常升级使用托管批次。

每次领取任务时，worker 默认从 25–30 秒中随机选取一个整秒数作为等待上限，也可固定为 1–30 秒。心跳间隔默认 30 秒（可设 1–59 秒），各浏览器独立刷新窗口清单，默认间隔 60 秒。可按[轮询与重试配置](README.md#worker-polling)在安装目录的 `state\.env` 中调整，重启 worker 后生效。执行 `restart` 时由终端传入的六项时间参数只覆盖本次启动，不写入配置文件。

## 登录、自检和状态

安装器打印根目录和监督进程 PID，注册当前用户的登录触发任务（任务计划程序中名称以 `net.connexup.social-auto-upload.` 开头）。任务使用交互式令牌和普通权限，登录前等待，登录后启动所选客户端并轮询 Local API。锁屏期间继续运行。睡眠期间暂停，唤醒和网络重连后重新盘点窗口与占用，每个已就绪提供方都可独立接单。

### 核对实际连接和回执

1. 在启动后和下次图形登录后各运行一次 `status`。比对 `gatewayOrigin` 与本环境完整 HTTPS 地址，该值来自正在运行的 worker。确认 `running=true`，空闲时 `claimReady=true`，`revision` 与登记的完整 SHA 一致，`release` 和 `cliRelease` 均为目标版本。目标或版本为空时先检查启动状态。旧版没有这些字段时通过网关报告核实。
2. 请发布人通过选定环境的私网查询 `GET /internal/sessions/{sessionId}`。确认是该进程的 `mode=worker`、`online=true`、`preparedStarts=true`，比对安装目标、提交号、两项版本、更新时间及 `providers` 中可见的提供方与窗口 ID。到同环境 Postiz 核对商户工作区、绑定和平台，另一环境不能绑定同一窗口。两个网关不共享窗口租约。若两个安装能看到同一批窗口，请隔离浏览器用户或提供方配置后再开通。
3. 只在允许自检的窗口运行 `check`。它使用独立会话，返回原 `workflowId` 和 `receipt`，不上传、不发帖。核对 `state=succeeded`、`cloudConnected=true`、`profileVisible=true`、`cliInvoked=true`、`platformLogin="valid"`。窗口不可见时核对 Local API、提供方及 ID，登录失效或需验证时先恢复该账号。回执不明时查原工作流，不能用发帖测试连通性。证据不得包含凭据、窗口详情或账号资料。

## 日常维护和恢复

| 命令 | 操作及完成条件 |
| --- | --- |
| `& $Ctl stop` | 停止领取，等待当前命令和结果上报尝试，下一次登录仍会启动。 |
| `& $Ctl start` | 在已登录的当前用户会话启动；禁用状态由 enable 恢复。 |
| `& $Ctl restart` | 排空后读取新的配置，在新会话领取。 |
| `& $Ctl disable` | 排空并注销登录任务；重启系统后仍保持禁用。 |
| `& $Ctl enable` | 恢复注册并立即启动。 |
| `& $Ctl restart --force` | 终止本安装的 worker 和受管 CLI，留下未确认的操作按原云端结果截止时间对账。 |
| `& $Ctl uninstall` | 排空，解除注册，删除本安装的入口和程序，保留独立的 `state` 目录。 |

空闲 worker 崩溃第一次立即重启，连续故障依次退避 10、20、40、80、160 秒，之后每次 300 秒。稳定运行满 10 分钟后重置。忙时崩溃仍在执行的可识别 CLI 继续占用一个名额。新 worker 创建新会话，既不重跑旧发布，也不重发旧回执。云端未确认时，请先到目标平台核对账号和内容。浏览器或网络暂时不可用时，worker 保持运行，恢复后重新上报。

根目录的 `program\runtime` 是配套 Python、worker 及 CLI，`program\release.json` 记录版本，`state\worker.log` 记录运行日志，`state\.env` 存放该用户的私有设置（程序只读取，不改写；旧版 `state\settings.json`需手工移入 `state\.env`，不会自动迁移），`state\cli` 存放工作资料。相同提交可重复安装。跨版本升级由发布负责人分批安排，排空后切换安装目录并等待 Gateway 确认。非迁移安装会拒绝在已占用的目录覆盖其他提交；从旧 ZIP 版本升级时使用 `-Migrate`。单独安装的 CLI 使用自己的路径。

### 分批升级、暂停和恢复

- **首批**。全新目标可由首台参与验证。已有安装按网关指派逐台执行 `assigned → draining → staging → switched → ready`。先停止领取，等已有命令退出并尝试提交原回执，再校验配套程序、切换并开启新会话。目标完整时要求该窗口的自检回执。若缺少设置，worker 会尝试使用上次自检目标。`checkSkipped=true`、`checkWorkflowId=null` 表示未验证浏览器，需另跑自检。
- **放行**。批次自动推进。要人工控制范围，在登记前先排空并停用后续组。放行前确认 `presenceStatus=ready`、本机 `online=true`、`workerOnline=true`、`workerConfirmed=true`（新报告或已确认的心跳）、`lastContactAt` 和 `workerLastContactAt` 新鲜，核对新会话、实际版本和 `checkWorkflowId` 对应的成功回执。最终核对 `onlineReady=true` 和 `upgrade` 为空，离线机返场后单独复核。
- **暂停**。在线状态未知或重建中、worker 心跳超过在线窗口（默认 90 秒）、环境不符、检查失败或 `pauseReason` 非空时，暂停后续登记、启用和相关派单。撤销后须由新 Worker 会话完整上报，监督进程单独重连不足以放行。已就绪批次在重启后仍须具备配套版本、启动准备状态和同平台的自检、视频及图文能力。等新的完整报告和可靠索引恢复后再核对。检查 `validationDeadline`、`replacementFor` 和 `superseded`。切换中断时保留 `.versions` 与 `state`，原用户重新登录后查看 `status` 和 worker 日志。确认缺陷后网关暂停该版本，启动探测失败时启动器可恢复仍保留的上一套程序。
- **已完成批次的人工恢复**。确认旧版兼容当前网关协议、任务和本地状态，先按原 `workflowId` 对账。已确认切换会清理旧副本。由发布人把上一版已验证的桌面源码、项目清单和依赖锁恢复为经审核的新提交，确认可拉取后按本页同一环境重新登记。记录原版、故障版、恢复版各自的完整 SHA 与 `releaseId`。直接重登旧 SHA 只返回已被取代的记录，无法激活旧版。按原批次方法验证恢复后的网关地址、两个版本、新会话、绑定和自检回执。首装无旧版或兼容性不明时保留现场并停止回退。不要覆盖安装目录、改网关、降库或重发结果未知的任务。

在每台后续机器执行 `& $Ctl disable`，确认没有在途任务且已离线后再登记。轮到该组时执行 `& $Ctl enable`，复查 `& $Ctl status` 和本环境的 `check`。切换中断后，登录任务通过根目录的 `release-host.ps1` 恢复完整程序。
