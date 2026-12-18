# Windows 桌面发布节点

在使用浏览器的 Windows x64 普通用户会话中运行 PowerShell 5.1 或更新版本。准备可写目录、开发环境 Gateway 的出站 HTTPS、共享的客户端 ID、签名密钥及目标平台的现有登录态。默认引导从 Gateway 取得本机 `windows-x86_64` 已批准的 Git 提交，在本机用 `uv` 建立隔离 Python 环境并安装 worker 和配套 CLI，因此需预先安装 `git` 与 `uv`，见下节。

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

## 准备窗口和安装来源

1. 在该用户下安装比特浏览器或 AdsPower，打开 Local API 和 Token 鉴权。比特浏览器在目标窗口选择“复制 ID”；AdsPower 记录 Profile 的用户 ID。打开该窗口，登录目标平台，核对账号标识、头像及商家归属，再关闭窗口。
2. 向发布负责人取得引导脚本所在版本的完整 Git SHA。如果从私有仓库取脚本，先用有读取权限的 SSH 账号执行 `git clone git@github.com:chancetop-com/social-auto-upload.git`，进入仓库并执行 `git checkout --detach $Revision`。也可以使用该提交分发的完整 `desktop` 目录，保留该目录中的所有脚本。
3. 从仓库根目录运行以下 PowerShell 命令，替换占位值。省略 `-InstallRoot` 时默认使用 `%LOCALAPPDATA%\social-auto-upload`。

```powershell
$Revision = '替换为40位提交SHA'
$InstallRoot = Join-Path $env:LOCALAPPDATA 'social-auto-upload'
$env:SAU_PROVIDERS = 'bitbrowser'
$env:SAU_CLIENT_ID = '替换为共享客户端小写 UUID'
$key = Read-Host '共享 Base64 签名密钥' -AsSecureString
$env:SAU_CLIENT_SECRET = ([pscredential]::new('desktop', $key)).GetNetworkCredential().Password
$env:SAU_RELEASE_CHECK_PROVIDER = 'bitbrowser'
$env:SAU_RELEASE_CHECK_PLATFORM = 'tiktok'
$env:SAU_RELEASE_CHECK_PROFILE = '复制的窗口ID'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
```

首次安装前请向负责人取得共享的 `SAU_CLIENT_ID` 和 Base64 签名密钥，开启系统自动校时。每台机器会自动持久化唯一 `state\machine-id` 和后端签发的 `state\session-token`。密钥轮换时由负责人更新登记，在本机设置新的 `SAU_CLIENT_SECRET` 后执行 `& (Join-Path $InstallRoot 'cli-service.cmd') restart`。若本机此前安装过无 `x-session-token` 的旧版本，保留 `state` 目录重跑 `& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot`（或显式加 `-Migrate`）即可排空旧 worker 并迁移。

省略全部命令行参数使用默认目录从 Gateway 安装（需预先安装 `git` 与 `uv`，并配置只读 GitHub 凭据 `SAU_GIT_SSH_KEY` 或 `SAU_GITHUB_TOKEN`；仅配置 `SAU_GITHUB_TOKEN` 时自动使用 HTTPS 地址拉取）。发布负责人核验指定提交时，可执行 `& .\desktop\bootstrap.ps1 -Revision $Revision -InstallRoot $InstallRoot`。

也可选择 `adspower` 或 `bitbrowser,adspower`。需要时设置 `BITBROWSER_API_KEY`、`ADSPOWER_API_KEY`；缺少已选提供方的 Key 时安装器会在本机提示输入。Local API 默认使用回环地址上的 54345（比特浏览器）和 50325（AdsPower）端口，覆盖变量分别为 `BITBROWSER_API_BASE`、`ADSPOWER_API_BASE`。若客户端安装在自定义路径，设置 `BITBROWSER_APP_PATH` 或 `ADSPOWER_APP_PATH` 为实际 EXE 的完整路径，例如 `$env:BITBROWSER_APP_PATH = 'D:\Apps\BitBrowser\BitBrowser.exe'`。默认 Gateway 是 `https://publish-task-gateway-web-api.connexup-dev.net`，通过 `SAU_GATEWAY_URL` 覆盖；默认容量 1，通过 `WORKER_MAX_CONCURRENCY` 调整。安装及重启保存本用户设置。

每次领取任务时，worker 默认从 25–30 秒中随机选取一个整秒数作为等待上限，也可固定为 1–30 秒。心跳间隔默认 30 秒（可设 1–59 秒），各浏览器独立刷新窗口清单，默认间隔 60 秒。可按[轮询与重试配置](README.md#worker-polling)在安装目录的 `state\.env` 中调整，重启 worker 后生效。执行 `restart` 时由终端传入的六项时间参数只覆盖本次启动，不写入配置文件。

## 登录、自检和状态

安装器打印根目录和监督进程 PID，注册当前用户的登录触发任务（任务计划程序中名称以 `net.connexup.social-auto-upload.` 开头）。任务使用交互式令牌和普通权限，登录前等待，登录后启动所选客户端并轮询 Local API。锁屏期间继续运行。睡眠期间暂停，唤醒和网络重连后重新盘点窗口与占用，每个已就绪提供方都可独立接单。

```powershell
$Ctl = Join-Path $InstallRoot 'cli-service.cmd'
& $Ctl status
& $Ctl check --provider bitbrowser --profile-id '复制的窗口ID' --platform tiktok
```

`status` 返回版本和提交（`release`、`revision`）、`running`、`claimReady`、`activeCount`、`capacity`、`sessionId`、`lastExit`、`nextAttempt`。时间是 Unix 秒。自检只检查登录态，不上传、不发布。确认回执中的 `cloudConnected=true`、`profileVisible=true`、`cliInvoked=true`、`platformLogin="valid"`。可换用 `--provider adspower`，或将平台换为 `rednote`、`xiaohongshu`、`instagram`。未连云端时检查 Gateway 地址、签名凭据和系统时间；窗口不可见时核对 Local API、密钥及窗口 ID；`verification-required` 时打开该窗口完成平台验证。`login-or-verification-required` 表示需按平台提示登录或完成验证，完成后重新自检。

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

### 从 Gateway 安装、升级和处理断电

升级时的浏览器登录态检查可选。worker 会用上次成功执行 `check` 保存的目标补全未设置的提供方、窗口 ID 和平台。能确定完整目标时，Gateway 要求该窗口的成功回执。如果仍缺少任一项，worker 会跳过浏览器检查，Gateway 仍会核实新会话、目标提交、配套 CLI 版本和发布能力。此时发布进度显示 `phase=ready`、`checkSkipped=true`、`checkWorkflowId=null`。

如需在升级时确认登录态，首次安装前可按下例指定一个已登录、允许运维自检的窗口。

```powershell
$env:SAU_RELEASE_CHECK_PROVIDER = 'bitbrowser'
$env:SAU_RELEASE_CHECK_PLATFORM = 'tiktok'
$env:SAU_RELEASE_CHECK_PROFILE = '复制的窗口ID'
& .\desktop\bootstrap.ps1 -Approved -InstallRoot $InstallRoot
& (Join-Path $InstallRoot 'cli-service.cmd') status
```

引导程序从配置的 Gateway 查询已批准的 Windows x64 版本，直接从 GitHub 拉取对应 commit 并在本地 `uv` 虚拟环境中安装。全新环境可以由首台参加验证。`state\machine-id` 与 `state\session-token` 保存本机自动生成的设备标识和后端签发的长期 `x-session-token`，重启和更新沿用；每台桌面独立首装。离线机器重新登录后查询当前批次。收到更新时先停止领取，等现有 CLI 退出并尝试原任务回执；任务计划程序从运行时目录外执行切换，随后开新会话，上报实际版本和能力。

发布负责人使用有权限的 Kubernetes 账号将网关内部端口 8081 转发到本机，再设置 `$env:SAU_RELEASE_GATEWAY_URL = 'http://127.0.0.1:18081'`（本地转发端口示例），直接向网关登记 Git 提交。`release.py` 本身不会开隧道，上面的转发必须由发布人自己打开并维护：

```powershell
py -3 .\desktop\release.py worker --ref main --watch
$ReleaseId = '第一条输出中的 releaseId'
py -3 .\desktop\release.py status --release-id $ReleaseId --watch
```

若在 Git Bash 中且 `kubectl`、`curl`、`jq`、`python3` 齐备，可用仓库脚本一步完成（自动开回环隧道、登记并盯进度，结束或 Ctrl+C 后自动关隧道）：

```sh
bash desktop/register-desktop-release.sh --ref main --watch
```

该脚本默认不自动开隧道：不带 `--watch`/`--close-forward` 时要求 `18081` 已有发布人自己打开的转发；带 `--watch` 时才自动开关并看完整发布过程，带 `--close-forward` 时只登记后自动关。脚本会把 `RELEASE_ID` 保存到 `.release-evidence/release.env`。

可关闭原发布终端，事后重新转发并用上面的 `release.py status` 命令续查（若用 Git Bash 脚本，先 `source .release-evidence/release.env` 再以 `--ref "$SAU_SHA" --watch` 复查原提交，避免 `main` 推进后重跑 `--ref main` 误发新版本）。输出包括 `revision`、每台机器实际 SHA、`batches[].phase`、`validationDeadline` 和 `replacementFor`。失联超时后由下一台排空接替，迟到回执记在原批次。确认包本身损坏时，`pauseReason` 说明原因，修复后发布新的提交。`onlineReady=true` 表示当前在线节点全部通过。

下载断网时节点重试。切换中断电后用原用户重新登录；任务计划程序运行固定的 PowerShell 启动脚本，读 `.versions` 的提交记录恢复完整镜像。已激活程序不能启动时回到上一套并报告失败。保留安装根目录，查看 `status`、`state\worker.log` 和发布进度。目标批次获 Gateway 确认后，`upgrade` 为空，旧程序和 `.versions` 均会清除。若自检提示登录失效，先人工恢复选定账号。对原发布按原工作流核对，避免重复发送。
