# macOS 桌面发布节点

使用平时打开浏览器的 macOS 普通用户安装。桌面节点通过出站 HTTPS 连接 Gateway，登录桌面后才能接单。准备可写目录、可访问的开发环境 Gateway 和共享的客户端 ID、签名密钥。默认引导按本机芯片取得 Gateway 批准的 Git 提交（Apple 芯片为 `macos-arm64`，Intel 为 `macos-x86_64`），在本机用 `uv` 建立隔离 Python 环境并安装 worker 和配套 CLI，因此需预先安装 `git` 与 `uv`，见下节。

## 准备 git 与 uv

操作人只需安装 `git` 和 `uv` 两件工具。Python 不用预装：引导脚本执行 `uv venv --python "${SAU_PYTHON_VERSION:-3.11}"`，`uv` 在找不到对应解释器时会下载一个独立的 CPython 放进自己的目录，既不读取也不修改系统 Python 或 Homebrew 的 Python。两个项目都声明 `requires-python = ">=3.10,<3.13"`。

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

`uv` 必须在执行 `bootstrap.sh` 之前就可用：引导过程要调用它两次，一次加载 `state/.env`（`uv run --no-project --script bootstrap_env.py`），一次创建运行时虚拟环境。首次安装还需要联网，解释器从 GitHub 下载，依赖从 PyPI 取得（内网镜像用 `SAU_PIP_INDEX_URL` 指定，引导脚本会把它当作 `--default-index`）。想提前把解释器准备好，可以先执行 `uv python install 3.11`。

## 准备浏览器、窗口和安装包

1. 用该用户安装比特浏览器或 AdsPower，打开 Local API 和 Token 鉴权。比特浏览器使用“复制 ID”取得窗口 ID，AdsPower 使用 Profile 的用户 ID。打开目标窗口，登录平台，核对头像、账号标识及商家归属，再关闭窗口。平台可选 `rednote`、`xiaohongshu`、`tiktok`、`instagram`。
2. 从发布负责人取得引导脚本所属的完整 Git SHA（下面的 `REVISION`）。通过有读取权限的账号获取仓库脚本，例如 `git clone git@github.com:chancetop-com/social-auto-upload.git`，在该仓库执行 `git checkout --detach "$REVISION"`。也可以取得负责人分发的同一提交的 `desktop` 目录。
3. 在浏览器用户的终端设置安装参数。以下示例使用 zsh；替换示例值。省略安装根目录参数时默认使用 `~/Library/Application Support/social-auto-upload`。

```zsh
REVISION='替换为40位提交SHA'
INSTALL_ROOT="$HOME/Library/Application Support/social-auto-upload"
export SAU_PROVIDERS=bitbrowser
export SAU_CLIENT_ID='替换为共享客户端小写 UUID'
read -rs 'SAU_CLIENT_SECRET?共享 Base64 签名密钥：'; echo
export SAU_CLIENT_SECRET
# 同时使用两个浏览器时设置 SAU_PROVIDERS=bitbrowser,adspower
export SAU_RELEASE_CHECK_PROVIDER=bitbrowser SAU_RELEASE_CHECK_PLATFORM=tiktok
export SAU_RELEASE_CHECK_PROFILE='复制的窗口ID'
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
```

首次安装前请向负责人取得共享的 `SAU_CLIENT_ID` 和 Base64 签名密钥，开启系统自动校时。每台机器会自动持久化唯一 `state/machine-id` 和后端签发的 `state/session-token`。密钥轮换时由负责人更新登记，在本机导出新的 `SAU_CLIENT_SECRET` 后执行 `"$INSTALL_ROOT/cli-service" restart`。若本机此前安装过无 `x-session-token` 的旧版本，保留 `state` 目录重跑 `./desktop/bootstrap.sh --approved "$INSTALL_ROOT"`（或显式加 `--migrate`）即可排空旧 worker 并迁移。

省略全部命令行参数使用默认目录从 Gateway 安装（需预先安装 `git` 与 `uv`，并配置只读 GitHub 凭据 `SAU_GIT_SSH_KEY` 或 `SAU_GITHUB_TOKEN`；仅配置 `SAU_GITHUB_TOKEN` 时自动使用 HTTPS 地址拉取）。发布负责人核验指定提交时，可执行 `./desktop/bootstrap.sh "$REVISION" "$INSTALL_ROOT"`。

缺少选定提供方的 API Key 时，安装器在终端隐式输入。可预先导出 `BITBROWSER_API_KEY` 或 `ADSPOWER_API_KEY`。默认 Gateway 为 `https://publish-task-gateway-web-api.connexup-dev.net`；需要覆盖时在安装或重启前导出 `SAU_GATEWAY_URL`。两个 Local API 默认分别为本机 54345、50325 端口，可用 `BITBROWSER_API_BASE`、`ADSPOWER_API_BASE` 指定回环地址。容量默认 1，按机器实际能力设置 `WORKER_MAX_CONCURRENCY`。应用位于非标准位置时，把 `BITBROWSER_APP_PATH` 或 `ADSPOWER_APP_PATH` 设置为对应的绝对 `.app` 路径。

## 启动、状态和不发布自检

安装命令验证提交并打印根目录和监督进程 PID。相同提交重复安装沿用同一服务。启动项位于 `~/Library/LaunchAgents/net.connexup.social-auto-upload.*.plist`，绑定当前图形登录会话。锁屏后节点继续工作；睡眠期间暂停，唤醒、联网后重新枚举窗口、上报容量，进程持续运行时沿用原会话。某个提供方晚启动时，其他已就绪的提供方可以先接单。

```zsh
ctl="$INSTALL_ROOT/cli-service"
"$ctl" status
"$ctl" check --provider bitbrowser --profile-id '复制的窗口ID' --platform tiktok
```

`status` 输出 `release`、`revision`、`running`、`claimReady`、`activeCount`、`capacity`、`sessionId`、`lastExit` 和 `nextAttempt`。时间为 Unix 秒。自检调用配套 CLI 检查现有登录态，无素材和发布步骤。回执中确认 `cloudConnected=true`、`profileVisible=true`、`cliInvoked=true`、`platformLogin="valid"`。更换 AdsPower 时使用 `--provider adspower`。若 Local API 不可用，检查客户端、回环端口和 Key；若窗口不可见，核对所复制的 ID；若为 `verification-required`，打开目标窗口完成平台验证。`login-or-verification-required` 表示需按平台提示登录或完成验证，完成后重新自检。

## 维护、升级和异常恢复

```zsh
"$ctl" stop           # 排空并退出；下次图形登录自动启动
"$ctl" start          # 在本次已登录会话启动
"$ctl" restart        # 排空，保存本次配置，开启新会话
"$ctl" disable        # 排空，持续禁用登录启动
"$ctl" enable         # 恢复登录启动并立即启动
"$ctl" restart --force
"$ctl" uninstall
```

这些是分别使用的维护命令。正常停止、重启和卸载会停止领取，等待当前 CLI 结束并尝试上报结果。上传时间较长时等待命令返回。强制重启会终止本安装的 worker 和受管 CLI；随后按原云端截止时间核对未确认的发布。请勿手工重跑该发布。

空闲 worker 意外退出后，监督进程第一次立即重启，连续退出依次等待 10、20、40、80、160 秒，随后每次 300 秒；运行满 10 分钟重置。忙时崩溃留下的可识别 CLI 继续占用容量，结束后才释放。新会话只领取新的工作。可查看 `state/worker.log` 及 `status` 的最后退出原因和下次时间。网络或浏览器暂时不可用时，worker 原地重试。

安装根目录中的 `program` 存放配套运行时和版本清单，`cli-service` 是稳定入口；`state` 存放用户私有配置、日志和 `cli` 数据。更换版本走发布负责人的分批升级流程，等待排空、切换、无发布自检及 Gateway 确认。非迁移安装拒绝覆盖另一提交；从旧 ZIP 版本升级时加 `--migrate`。卸载删除本安装的程序、入口及登录项，保留 `state` 以便保管浏览器资料和配置。用户单独安装的 CLI 可继续使用。

### 安装在可移动卷

在浏览器用户的图形桌面运行安装器。新装 QA 时，将安装根目录设置为外盘上的固定绝对路径：

```zsh
INSTALL_ROOT="/Volumes/disk/social-media-auto-upload/qa/social-auto-upload"
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" status
```

当名为 SAU Worker 的应用请求访问可移动宗卷时，点按“允许”。每个安装目录使用独立的启动应用。启动应用本身更新后，如果 macOS 再次弹出授权请求，请为新版本确认。登录任务、启动应用和启动日志位于用户资料库，配套 CLI、运行时和 worker 状态仍在外盘。启动应用先核对安装的设备标识，再启动服务。外盘晚于登录挂载时会重试；请保持卷名与安装目录一致。正常使用和重新登录后均无需保留终端窗口。

在目标 Mac 上退出并重新登录，挂载外盘后检查 `status` 中的 `running` 和 `claimReady`，然后用本手册的 `check` 验证接单和回执。若拒绝过授权，在系统设置中为对应的 SAU Worker 应用打开可移动宗卷权限，再执行 `"$INSTALL_ROOT/cli-service" start`。启动失败时可在 `~/Library/Application Support/social-auto-upload-launchers/<LaunchAgents 中该安装的 plist 文件名去掉 .plist>/` 查看 `result` 与 `launcher.log`；进入 worker 后仍使用安装目录里的 `state/worker.log`。

安装目录可访问时，执行 `stop` 会取消本次登录中等待重试或等待授权的启动，并排空已经领取的任务。若外盘尚未挂载，盘上的控制命令要等到挂载后才能执行。执行 `start` 可以立即恢复，下次登录也会自动启动。旧版前台 worker 通过托管升级切换到新版本时会自动交给登录任务。对仍在前台运行的已更新安装，执行 `start` 也会排空前台进程并交接。看到 `permissions:` 和 `errno 13` 时，请按错误里的具体路径检查文件及父目录的所有权、读写权限和 ACL，修复后执行 `start`。

旧版外盘安装遇到 `xpcproxy ... file-write-create ... worker.log` 时，先确认 Gateway 已批准含本修复的桌面提交，再从该版本的源码目录执行 `./desktop/bootstrap.sh --migrate --approved "$INSTALL_ROOT"`。原安装已停用时，用 `"$INSTALL_ROOT/cli-service" enable` 恢复。若曾把同一安装的设备身份迁移到内置盘，切换回外盘前先停用内置盘副本。

### 从 Gateway 首装和滚动升级

在首次安装前选定一个已登录、允许运维自检的窗口。以下变量与 Gateway 地址、本机签名凭据和提供方 Key 一起由安装器保存。也可在已装节点成功运行上面的 `check` 命令，记住本次自检目标。

```zsh
export SAU_RELEASE_CHECK_PROVIDER=bitbrowser SAU_RELEASE_CHECK_PLATFORM=tiktok
export SAU_RELEASE_CHECK_PROFILE='复制的窗口ID'
./desktop/bootstrap.sh --approved "$INSTALL_ROOT"
"$INSTALL_ROOT/cli-service" status
```

首次安装直接从 GitHub 拉取所连 Gateway 已批准的 commit 并在本地 `uv` 虚拟环境中安装。全新环境首台可取得验证批次。根目录的 `state/machine-id` 与 `state/session-token` 保存本机自动生成的设备标识和后端签发的长期 `x-session-token`，关机返场、重启和升级沿用同一标识。不要把这两个文件复制到另一台桌面。以后每次登录或网络恢复会重新查询；收到批次后停止领新工作，等子进程退出并尝试原会话回执，然后核验提交、切换安装目录。新的 worker 会话与单独的检查会话均上报实际安装的提交，Gateway 收到该窗口的成功回执后继续下一台。

发布负责人在有内网 Gateway 访问权的终端运行以下命令。使用有权限的 Kubernetes 账号将网关内部端口 8081 转发到本机，再设置 `SAU_RELEASE_GATEWAY_URL=http://127.0.0.1:18081`（本地转发端口示例），直接向网关登记 Git 提交：

```zsh
python3 desktop/release.py worker --env dev --ref main --watch
python3 desktop/release.py status --env dev --release-id "$RELEASE_ID" --watch
```

把第一条输出的 `releaseId` 保存为 `RELEASE_ID`。关闭终端后第二条仍能查到目标 `revision`、各节点实际 SHA、`batches[].phase`、`validationDeadline` 和 `replacementFor`。失联超过期限后，即使只剩一台忙机，也先排空再接替。迟到回执进入原批次。包内 CLI 不能运行时，查看 `pauseReason`，修复并发布新的提交。`onlineReady=true` 表示当前在线节点全部通过。

下载断网时保留现有程序并重试。切换遇断电，恢复后用原用户登录，稳定登录脚本会根据 `.versions` 中的提交记录启动完整镜像；已切换镜像不能启动时，恢复上一套并报告失败。等 `status` 的 `revision` 与目标一致、`upgrade` 为空并核对 Gateway 回执；确认后会删除 `.versions` 和旧程序。切换中请保留这些文件。若窗口登录失效，先在选定窗口恢复账号，若无回执请按既有工作流核对原发布结果。
