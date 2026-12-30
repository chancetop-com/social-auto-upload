# macOS 桌面发布节点

使用平时打开浏览器的 macOS 普通用户安装。桌面节点通过出站 HTTPS 连接 Gateway，登录桌面后才能接单。准备可写目录、可访问的目标环境 Gateway 和共享的客户端 ID、签名密钥。默认引导按本机芯片取得 Gateway 批准的 Git 提交（Apple 芯片为 `macos-arm64`，Intel 为 `macos-x86_64`），在本机用 `uv` 建立隔离 Python 环境并安装 worker 和配套 CLI，因此需预先安装 `git` 与 `uv`，见下节。

## 准备 git 与 uv

操作人只需安装 `git` 和 `uv` 两件工具。安装器用 uv 管理的 CPython 创建 worker 环境，默认把解释器装进本安装的 `state/uv-python`。两个项目都声明 `requires-python = ">=3.10,<3.13"`。

1. 确认 `git` 可用。缺少时执行 `xcode-select --install`，或 `brew install git`。
2. 安装 `uv`：

```zsh
curl -LsSf https://astral.sh/uv/install.sh | sh
# 或：brew install uv
```

官方脚本装到 `~/.local/bin/uv`，不需要手动改 PATH：`bootstrap.sh` 依次查找 `SAU_UV_BIN`、`PATH`、`~/.local/bin/uv`、`/opt/homebrew/bin/uv`、`/usr/local/bin/uv`。装在其它位置时，用 `SAU_UV_BIN` 指向绝对路径。

3. 核对：

```zsh
git --version
uv --version
```

安装器先用 macOS 自带的 Perl 加载本安装的配置，再调用 uv 创建运行时。首次安装还需要联网，解释器从 GitHub 下载，依赖从 PyPI 取得（内网镜像用 `SAU_PIP_INDEX_URL` 指定，引导脚本会把它当作 `--default-index`）。需要离线预装时，在选定安装路径后执行 `UV_PYTHON_INSTALL_DIR="$INSTALL_ROOT/state/uv-python" uv python install --no-bin 3.11`。

本次在 macOS 上使用隔离目录和本地网关演练，真实桌面与平台登录待现场核对。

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

## 准备浏览器、窗口和安装包

1. 用该用户安装比特浏览器或 AdsPower，打开 Local API 和 Token 鉴权。比特浏览器使用“复制 ID”取得窗口 ID，AdsPower 使用 Profile 的用户 ID。打开目标窗口，登录平台，核对头像、账号标识及商家归属，再关闭窗口。平台可选 `rednote`、`xiaohongshu`、`tiktok`、`instagram`。
2. 从发布负责人取得引导脚本所属的完整 Git SHA（下面的 `REVISION`）。通过有读取权限的账号获取仓库脚本，例如 `git clone git@github.com:chancetop-com/social-auto-upload.git`，在该仓库执行 `git checkout --detach "$REVISION"`。也可以取得负责人分发的同一提交的 `desktop` 目录。
3. 下列示例用于新装。已有安装沿用原根目录。每个环境单独准备安装目录、设备身份、测试账号和窗口，禁止复制另一套的 `state`。先在对应安装目录的 `state/.env` 私下配置同一个 `SAU_GATEWAY_URL`、本环境 `SAU_CLIENT_ID` 与 `SAU_CLIENT_SECRET`、只读 Git 访问（`SAU_GIT_SSH_KEY` 或 `SAU_GITHUB_TOKEN`）、浏览器设置与自检目标。限制文件仅当前用户可读写，开启自动校时。终端覆盖配置文件，但登录任务不会继承全部终端变量。安装器只读取配置，缺少必填项会报错，安装和重启均不保存设置。
4. 示例使用 `SAU_PROVIDERS=bitbrowser` 和 `BITBROWSER_API_KEY`。设 `SAU_RELEASE_CHECK_PROVIDER=bitbrowser`、`SAU_RELEASE_CHECK_PLATFORM=tiktok` 和对应窗口的 `SAU_RELEASE_CHECK_PROFILE`。使用 AdsPower 时相应改为 `adspower`、`ADSPOWER_API_KEY` 和其用户 ID。回环地址可用 `BITBROWSER_API_BASE` 或 `ADSPOWER_API_BASE` 指定。容量默认 1，可用 `WORKER_MAX_CONCURRENCY` 调整。
5. 在仓库根目录选择下列一组。先设置该环境的窗口 ID 变量。省略网关可能默认连 DEV，两边都要显式设置。运行自检前按下节核对状态。

### 安装 DEV

```zsh
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-dev"
export SAU_GATEWAY_URL='https://publish-task-gateway-web-api.connexup-dev.net'
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
ctl="$INSTALL_ROOT/cli-service"
"$ctl" status
"$ctl" check --provider bitbrowser --profile-id "${DEV_WINDOW_ID:?}" --platform tiktok
```

### 安装 UAT

```zsh
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload-uat"
export SAU_GATEWAY_URL='https://publish-task-gateway-web-api.connexup-uat.net'
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
ctl="$INSTALL_ROOT/cli-service"
"$ctl" status
"$ctl" check --provider bitbrowser --profile-id "${UAT_WINDOW_ID:?}" --platform tiktok
```

每个安装自动维护独立设备和会话标识。全新隔离目录验证指定提交时用 `./desktop/bootstrap.sh "$REVISION" "$INSTALL_ROOT"`，`REVISION` 必须为 40 位小写十六进制提交号。旧安装确需迁移时先保留状态，再用 `./desktop/bootstrap.sh --migrate --approved "$INSTALL_ROOT"`。日常升级使用托管批次。

每次领取任务时，worker 默认从 25–30 秒中随机选取一个整秒数作为等待上限，也可固定为 1–30 秒。心跳间隔默认 30 秒（可设 1–59 秒），各浏览器独立刷新窗口清单，默认间隔 60 秒。可按[轮询与重试配置](README.md#worker-polling)在安装目录的 `state/.env` 中调整，重启 worker 后生效。执行 `restart` 时由终端传入的六项时间参数只覆盖本次启动，不写入配置文件。

## 启动、状态和不发布自检

安装命令验证提交并打印根目录和监督进程 PID。相同提交重复安装沿用同一服务。启动项位于 `~/Library/LaunchAgents/net.connexup.social-auto-upload.*.plist`，绑定当前图形登录会话。锁屏后节点继续工作；睡眠期间暂停，唤醒、联网后重新枚举窗口、上报容量，进程持续运行时沿用原会话。某个提供方晚启动时，其他已就绪的提供方可以先接单。

### 核对实际连接和回执

1. 在启动后和下次图形登录后各运行一次 `status`。比对 `gatewayOrigin` 与本环境完整 HTTPS 地址，该值来自正在运行的 worker。确认 `running=true`，空闲时 `claimReady=true`，`revision` 与登记的完整 SHA 一致，`release` 和 `cliRelease` 均为目标版本。目标或版本为空时先检查启动状态。旧版没有这些字段时通过网关报告核实。
2. 请发布人通过选定环境的私网查询 `GET /internal/sessions/{sessionId}`。确认是该进程的 `mode=worker`、`online=true`、`preparedStarts=true`，比对安装目标、提交号、两项版本、更新时间及 `providers` 中可见的提供方与窗口 ID。到同环境 Postiz 核对商户工作区、绑定和平台，另一环境不能绑定同一窗口。两个网关不共享窗口租约。若两个安装能看到同一批窗口，请隔离浏览器用户或提供方配置后再开通。
3. 只在允许自检的窗口运行 `check`。它使用独立会话，返回原 `workflowId` 和 `receipt`，不上传、不发帖。核对 `state=succeeded`、`cloudConnected=true`、`profileVisible=true`、`cliInvoked=true`、`platformLogin="valid"`。窗口不可见时核对 Local API、提供方及 ID，登录失效或需验证时先恢复该账号。回执不明时查原工作流，不能用发帖测试连通性。证据不得包含凭据、窗口详情或账号资料。

## 维护、升级和异常恢复

```zsh
"$ctl" stop           # 排空并退出；下次图形登录自动启动
"$ctl" start          # 在本次已登录会话启动
"$ctl" restart        # 排空，重新读取配置，开启新会话
"$ctl" disable        # 排空，持续禁用登录启动
"$ctl" enable         # 恢复登录启动并立即启动
"$ctl" restart --force
"$ctl" uninstall
```

这些是分别使用的维护命令。正常停止、重启和卸载会停止领取，等待当前 CLI 结束并尝试上报结果。上传时间较长时等待命令返回。强制重启会终止本安装的 worker 和受管 CLI；随后按原云端截止时间核对未确认的发布。请勿手工重跑该发布。

空闲 worker 意外退出后，监督进程第一次立即重启，连续退出依次等待 10、20、40、80、160 秒，随后每次 300 秒；运行满 10 分钟重置。忙时崩溃留下的可识别 CLI 继续占用容量，结束后才释放。新会话只领取新的工作。可查看 `state/worker.log` 及 `status` 的最后退出原因和下次时间。网络或浏览器暂时不可用时，worker 原地重试。

安装根目录中的 `program` 存放配套运行时和版本清单，`cli-service` 是稳定入口；`state` 存放用户私有配置、日志和 `cli` 数据。更换版本走发布负责人的分批升级流程，等待排空、切换及 Gateway 确认。非迁移安装拒绝覆盖另一提交；从旧 ZIP 版本升级时加 `--migrate`。卸载删除本安装的程序、入口及登录项，保留 `state` 以便保管浏览器资料和配置。用户单独安装的 CLI 可继续使用。

### macOS 启动应用与可移动卷

在浏览器用户的图形桌面运行安装器。新装 UAT 且已准备独立配置时，将安装根目录设置为外盘上的固定绝对路径：

```zsh
INSTALL_ROOT="/Volumes/disk/social-media-auto-upload/uat/social-auto-upload"
export SAU_GATEWAY_URL=https://publish-task-gateway-web-api.connexup-uat.net
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" status
```

内置盘和外置盘均从安装目录里的 `launcher/` 启动签名的 SAU Worker 应用。配套 CLI、运行时、程序和 `state/` 都在所选目录。引导和升级默认将 uv 缓存与下载的 Python 分别放在 `state/uv-cache`、`state/uv-python`；自定义 uv 路径请使用绝对路径。终端显式设置优先于本安装配置文件，两者均优先于默认值。用户资料库中的 `~/Library/LaunchAgents/` 只保存 macOS 登录登记。共享浏览器客户端及其 Profile 和用户级互斥锁沿用各自的位置。

第一次访问可移动宗卷时，请为 SAU Worker 点“允许”。外盘晚于登录挂载时会重试。若已拒绝，启动应用会在本次图形登录首次遇到拒绝时显示恢复说明。在“系统设置 → 隐私与安全性 → 文件与文件夹”中为该应用开启“可移动宗卷”，再运行 `"$INSTALL_ROOT/cli-service" start`。若启动时没有出现授权提示，也可以从 Finder 打开该安装 `launcher/` 中当前版本的 `SAU Worker … .app` 检查访问权限。手动打开应用只检查权限。请保持卷名和安装路径一致。

卷可写后，在所选安装目录查看 `state/launcher-result`、`state/launcher.log` 和 `state/worker.log`。无法写盘时，权限诊断通过当前登录会话传给 `start` 和 `status`，其中 `launcherError` 会提示恢复方式。状态不可读取时，运行状态和任务数显示为 `null`。外盘以只读模式挂载时，请重新以可写模式挂载，登录项会重试。在目标 Mac 上退出并重新登录后检查 `running`、`claimReady`，再用本手册的 `check` 确认回执。

安装目录可访问时，执行 `stop` 会取消本次登录中等待重试或等待授权的启动，并排空已经领取的任务。若外盘尚未挂载，盘上的控制命令要等到挂载后才能执行。执行 `start` 可以立即恢复，下次登录也会自动启动。由旧版本构建的升级镜像如果仍引用系统 Python，首次切换会在接单前重建并核验配套运行时，期间保留上一版以便回滚。旧版前台 worker 通过托管升级切换到新版本时会自动交给登录任务。对仍在前台运行的已更新安装，执行 `start` 也会排空前台进程并交接。看到 `Permission denied` 时，请按错误里的具体路径检查文件及父目录的所有权、读写权限和 ACL，修复后执行 `start`。

旧版外盘安装遇到 `xpcproxy ... file-write-create ... worker.log` 时，先确认 Gateway 已批准含本修复的桌面提交，再从该版本的源码目录执行 `./desktop/bootstrap.sh --migrate --approved "$INSTALL_ROOT"`。原安装已停用时，用 `"$INSTALL_ROOT/cli-service" enable` 恢复。若曾把同一安装的设备身份迁移到内置盘，切换回外盘前先停用内置盘副本。

### 分批升级、暂停和恢复

- **首批**。全新目标可由首台参与验证。已有安装按网关指派逐台执行 `assigned → draining → staging → switched → ready`。先停止领取，等已有命令退出并尝试提交原回执，再校验配套程序、切换并开启新会话。目标完整时要求该窗口的自检回执。若缺少设置，worker 会尝试使用上次自检目标。`checkSkipped=true`、`checkWorkflowId=null` 表示未验证浏览器，需另跑自检。
- **放行**。批次自动推进。要人工控制范围，在登记前先排空并停用后续组。放行前确认 `presenceStatus=ready`、本机 `online=true`、`workerOnline=true`、`workerConfirmed=true`（新报告或已确认的心跳）、`lastContactAt` 和 `workerLastContactAt` 新鲜，核对新会话、实际版本和 `checkWorkflowId` 对应的成功回执。最终核对 `onlineReady=true` 和 `upgrade` 为空，离线机返场后单独复核。
- **暂停**。在线状态未知或重建中、worker 心跳超过在线窗口（默认 90 秒）、环境不符、检查失败或 `pauseReason` 非空时，暂停后续登记、启用和相关派单。撤销后须由新 Worker 会话完整上报，监督进程单独重连不足以放行。已就绪批次在重启后仍须具备配套版本、启动准备状态和同平台的自检、视频及图文能力。等新的完整报告和可靠索引恢复后再核对。检查 `validationDeadline`、`replacementFor` 和 `superseded`。切换中断时保留 `.versions` 与 `state`，原用户重新登录后查看 `status` 和 worker 日志。确认缺陷后网关暂停该版本，启动探测失败时启动器可恢复仍保留的上一套程序。
- **已完成批次的人工恢复**。确认旧版兼容当前网关协议、任务和本地状态，先按原 `workflowId` 对账。已确认切换会清理旧副本。由发布人把上一版已验证的桌面源码、项目清单和依赖锁恢复为经审核的新提交，确认可拉取后按本页同一环境重新登记。记录原版、故障版、恢复版各自的完整 SHA 与 `releaseId`。直接重登旧 SHA 只返回已被取代的记录，无法激活旧版。按原批次方法验证恢复后的网关地址、两个版本、新会话、绑定和自检回执。首装无旧版或兼容性不明时保留现场并停止回退。不要覆盖安装目录、改网关、降库或重发结果未知的任务。

控制后续机器时，先执行 `"$ctl" disable`。确认没有在途任务且已离线后再登记。轮到该组时执行 `"$ctl" enable`，复查 `"$ctl" status` 和本环境的 `check`。
