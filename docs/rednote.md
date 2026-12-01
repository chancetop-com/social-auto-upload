# Rednote（第一版）

Rednote 使用独立的 `sau rednote` 命令，默认访问 [Rednote 创作中心](https://creator.rednote.com/publish/publish)。2026-11-16 已从 [Rednote 官网](https://www.rednote.com/) 的 Post 链接核实此入口，并在登录态下观察到视频和图文上传页。

本版按小红书上传器初始化独立模块；上传、标题/正文/话题、封面、声明、定时及 ARM / FIRE / OBSERVE 提交机制沿用小红书基线。保留独立实现是为了继续根据 Rednote 实际页面调整，不改变现有小红书行为。**这不代表所有小红书功能已经通过 Rednote 真账号验收。**

## 登录与检查

```bash
sau rednote login --account creator --headed
sau rednote check --account creator
```

有头登录保留网页默认的短信入口，用户也可以切到扫码；等待命令显示登录成功后再关闭窗口。无头登录 `--headless` 输出二维码。CLI 的测试浏览器和日常 Chrome 是不同会话，日常 Chrome 已登录不代表 CLI 已登录。

本地身份只保存在 `browser_profiles/<chrome|chromium>/rednote/<原始别名>` 的专用持久化 Profile，与日常浏览器、小红书及另一浏览器种类隔离。默认系统 Chrome、有头、自然窗口尺寸；`--local-browser chromium` 选择项目 Patchright 配套的完整 Chromium，`LOCAL_CHROME_PATH`（在 `.env` 中设置）覆盖选择。显式 `--headed` / `--headless` 优先于 `.env` 的 `LOCAL_CHROME_HEADLESS`，未配置时为有头；保留已有配置。登录、检查、内部预检和发布采用同一来源与 Profile。仅需安装实际选择的浏览器，安装见 [运行环境](./install.md#4-按所选浏览器准备运行环境)。

普通命令不读取、导入、导出或删除旧 Cookie JSON。只有 `login` 引导登录；缺少 Profile、明确未登录或人机验证退出 `10`，网络、页面结构或浏览器故障退出 `1`。登录有效性由发布页上传入口确认；目录存在不代表已登录。账号别名可以重新登录其他真实账号，两种浏览器也可以使用不同账号。

同一本地 Profile 从启动、预检、业务到关闭全程独占；占用立即失败，不抢占手动浏览器。显式重建 `sau rednote reset-profile --account creator --browser-kind chrome` 只清空该种类资料，无需浏览器安装，保留另一种类和历史结果；之后需重新 login，不自动续跑发布。

## 浏览器与页面语言

本地沿用浏览器/Profile 的语言和窗口，不添加 stealth、UA、请求头、locale 或定位权限，不修改页面语言。2026-11-16 旧英文 context 的实测仍返回中文后台；现有结构定位和已经观察的中文声明/封面文案继续使用。遇到不支持的页面布局应按步骤取证；不猜译文或自动切换语言。

## 发布前验证

```bash
sau rednote upload-video --account creator \
  --file videos/demo.mp4 --title "Hello rednote" \
  --desc "Video description #travel #life" --location "人民公园" --no-publish

sau rednote upload-note --account creator \
  --images videos/demo1.png videos/demo2.png --title "Hello rednote" \
  --note "Photo description #travel #life" --location "人民公园" --no-publish
```

`--no-publish` 仍会向 Rednote 上传素材并填写内容，到发布按钮就绪后停止，不点击发布。去掉它才会实际提交。本地和托管模式成功时 CLI 均输出 `素材已上传，发布前检查已通过；已停止，未点击发布按钮。`。

第一版参数与小红书一致：视频 `--thumbnail`、原创/内容类型声明、`--schedule`（UTC、精确到分钟）、`--not-before`（UTC、可精确到秒）等。完整参数以 `sau rednote upload-video --help` / `upload-note --help` 为准。显式封面和声明必须设置、回读成功，否则停止在发布前；不静默换用首帧或省略声明。内容类型声明点选后先确认下拉菜单已收起，再回读 `[lass="declaration-wrapper"]` 内的 `.d-select-description`；找不到入口、终值为空或显示其他标签都会在发布前退出 `1`，终端报告请求值、终值和原因，发布按钮点击零次。不传 `--content-type` 时完全不操作该控件，页面原本已选的 AI 声明保持不动；同一命令重复传入不同内容类型在解析阶段退出 `2`。来源声明还要核对确认后显示的媒体名称或拍摄日期/地点，不能只检查类型名称。`--shoot-location` 使用候选中的完整地点名称；只匹配名称，不把地址或名称前缀的包含关系当成匹配，重名时停止。定时在填写后及发布前检查开关和分钟值。标题长度、正文长度及定时窗口仍沿用小红书限制；正文里的内联话题不经过旧的 10 个标签截断路径。配文话题见下节。

帖子地点用 `--location "地点名"` 单独请求，和自主拍摄声明里的 `--shoot-location` 是两个独立控件。`--location` 按候选行的完整名称匹配（去掉首尾空白、合并连续空白、忽略大小写），取页面顺序第一个同名行；「房山人民公园」这类近似名会跳过。选中后须同时满足列表已收起、地点控件回读所选名称，终端报告请求、所点行及其可见地址和终值，再保留原成功摘要。省略 `--location` 时不读取也不点击地点控件，页面原值保持不动；显式空串或纯空白在上传前退出 `2`。无同名候选、入口缺失、页面明确提示资格限制、列表未收起、终值为空或不符都在发布前退出 `1`，发布按钮点击零次；只有页面明确提示资格限制时才写「账号不可用」。

## 配文话题

`upload-video` 从 `--desc`、`upload-note` 从 `--note` 读取最终公开配文里的 `#话题`。正文文件输入（若使用）与直接传值走同一套规则。旧 `--tags` 已从所有发布命令移除；继续传该参数会在参数解析阶段退出 `2`，不会启动浏览器或上传素材。迁移示例：旧 `--note '今天喝了咖啡，配上栗子蛋糕。' --tags 咖啡,栗子蛋糕` 改为 `--note '今天喝了 #咖啡，配上 #栗子蛋糕。'`。有同名候选并读到同名锚点时记「已关联」；只有近似候选时原位保留文字并记「保留文字，无同名候选」。

- 按出现顺序逐处输入，保留重复词、换行、紧邻标点、作者自己的空格和链接。网址里的 `#片段` 不触发话题，链接原样保留。
- 每个词输入后点选同名候选行，包括标为「新建话题」的行（本次已移除 Rednote 候选扫描对 `.newTopic` 的排除）。点选后从正文 `a[data-topic]` 读回名称，与原词一致才记「已关联」。
- 平台追加的自动空格 U+00A0 在原稿没有对应字符时退格移除，并再次确认话题锚点仍在原位；原稿自己写了 U+00A0 时保留一个。作者原有的空格、标点和关联保持在原位。
- 正文输入完成并追加换行后，按文档顺序回读整段配文：`a[data-topic]` 读作 `#` + `name`，其余文字逐字保留。只有全文与预期逐字一致才继续发布；错词、吞字、错位、重复追加或全文不一致退出 `1`，发布点击零次。
- 无同名候选时原位保留文字，终端记「保留文字，无同名候选」。可关联上限为 10；第 11 个及以后原位保留文字，记「保留文字，已达可关联上限 10」，正文完整可读。全文一致时允许部分话题只保留文字。
- 每个出现位置输出一行，保留顺序和重复，例如 `Rednote 配文话题 1/2：#咖啡 已关联`；它与原成功摘要可分别识别。配文为空或没有话题时不进入该流程，也不增加终端行。
- `--no-publish` 在话题回读后继续到 ARM 就绪，不点击发布。正文触发整帖长度硬限制时退出 `1`，发布点击零次。
- 证据：Rednote 视频与图文的普通同名行、同名「新建话题」均有中文界面发布前网页记录（账号 `rednote`，账号类型未核验），见 `.scratch/publish-metadata-support/research/inline-topics-2026-11-20/` 与 `created-topic-2026-11-20/`。CLI 只有离线/受控页面验收，**CLI 实机样本未实测**。

## 托管浏览器模式

设置 `MLX_API_TOKEN` 后，`check` 和两种上传命令使用 `--folder-id <folder> --profile-id <profile>`。设置 `ADSPOWER_API_KEY` 后只需 `--profile-id <profile>`。两种凭据不能同时设置。

同一托管 Profile 可同时运行 Rednote 与大陆版小红书。两条 Rednote 托管命令互斥。最后一条已加入的命令离开时关闭整个 Profile，包括从桌面打开的原标签页。详见[共享托管 Profile](./CLI.md#共享托管-profile)。

托管模式沿用 Profile 自身语言和登录态，不覆盖指纹、不读写本地 cookie；请在 Profile 中使用英文环境登录 Rednote 后运行。`login` 命令仅用于本地模式。托管仅采用上述 headless 优先级，忽略本地浏览器选择和路径，不访问本地 Profile。

## 域名与退出码

调试时可用 `SAU_REDNOTE_CREATOR_BASE_URL` 覆盖创作中心地址，作用于登录、检查、视频和图文路径。`SAU_XHS_CREATOR_BASE_URL` 不影响 Rednote；不要用它切换 Rednote 账号。

退出码沿用项目契约：`0` 成功或干跑准备完成，`1` 普通故障，`2` 参数错误，`9` 发布结果未知，`10` 需登录或人机验证，`11` 托管服务限流。`9` 或 `publish_attempted=true` 时先人工核对帖子，禁止自动重发。

## 验收进度

2026-11-17 持久化 Profile 接入已完成离线 CLI/session 回归；自然 viewport 的合成页面交互另有浏览器测试。新的真实账号 login/check/no-publish 验收属于最终收口票 20，本票没有操作真实账号。下面的实际账号记录来自 2026-11-16 旧 Cookie/context 路径，不代表新 Profile 已登录。

- 已核实官方域名、登录后视频/图文入口及 `input.upload-input` 结构。
- 离线测试覆盖配置优先级、Profile/域名隔离、托管会话、干跑不派发发布、发布结果的创作域检查及清理保护。
- 已完成真实账号的本地有头登录，并在新的无头英文 context 中执行 `check` 返回 `valid`。
- 两张中性测试图片已完成真实 `upload-note --no-publish`：逐张上传、英文标题/正文、发布按钮就绪，退出 `0`，没有点击发布。
- 3 秒中性测试视频已完成真实 `upload-video --no-publish`：上传处理、英文标题/正文、发布按钮就绪，退出 `0`，没有点击发布。
- 真实视频干跑已通过自定义封面、AI 声明、`--no-original` 和定时回读；图文干跑已通过话题 `travel`、AI 声明、`--no-original` 和定时回读。均为 `en-US` context 下的实际中文界面，未发布。
- 无头二维码提取、用户扫码、保存会话及新浏览器 `probe_session=valid` 已通过。自主拍摄（地点、日期、确认后明细）、转载（媒体名称及确认后明细）、虚构和营销声明也已通过真实页面干跑。图文及 12 秒视频均已开启原创并回读成功。3 秒视频禁用是时长限制，不能据此判断账号无原创能力；当前官方组件在视频不足 10 秒或来源转载时禁用原创。
- 纯英文服务端界面、真实托管 Profile 和最终提交仍未验收；用户当前选择先完成本地账号验收。详见 [验收记录](../.scratch/rednote-support/acceptance.md) 和 [接入地图](../.scratch/rednote-support/map.md)。
