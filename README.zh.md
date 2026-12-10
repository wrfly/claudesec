# Claude Secretary

[English](README.md) | 中文

运行在 tmux 里的 Claude 秘书。你只跟主窗口说话；它把活派给 subagent 或独立 tmux 窗口里的 worker，
收汇报、做总结、只在需要你时打断你，并记住一切以便一个月后还能追溯。设计见 [DESIGN.md](DESIGN.md)。

## 安装（新机器从零）

需要：tmux、python3（3.8+）、Claude Code（`claude` 在 PATH 上，已经登录过一次）。

    git clone git@github.com:wrfly/claudesec.git && cd claudesec
    ./install.sh          # 软链 bin/claudesec 到 ~/.local/bin（确认它在 PATH 里）；不改任何 Claude Code 配置
    claudesec                  # 第一次运行建 ~/.claudesec/（config.json、queue.md），起 tmux session "claudesec"，里面是秘书

要英文界面的话，起之前先设语言（见[语言](#语言)）：

    mkdir -p ~/.claudesec && echo '{"language": "en"}' > ~/.claudesec/config.json

第一次在新目录里起 worker 时，Claude Code 可能先问「信任这个目录吗」，到那个窗口里答一次就好。

### 配置 `~/.claudesec/config.json`

第一次运行时用默认值生成，没写的字段用默认值；改完 `claudesec --restart` 生效。

| 字段 | 默认 | 说明 |
|---|---|---|
| `secretary_model` | `null` | 秘书用的模型；`null` 跟 Claude Code 的默认走。**建议写死**（如 `"claude-opus-5-5"`）：默认模型变成要额外额度的那种时，秘书启动会卡在确认框上 |
| `worker_model` | `"claude-sonnet-5-5"` | 普通 Claude Code worker 的默认模型（派活分法里的兜底：比如 ttadk 没 token 时），`claudesec spawn --model` 可单独指定。不是 Claude 的模型里，网关（`ANTHROPIC_BASE_URL`）直供的（`gemini-4-argon`、`gpt-5.6-sol`、`grok-4.7`、`kimi-k3`，以及以 `[1m]` 结尾的）普通 Claude Code 就能跑；只有 ttadk 才有的（`deepseek-v4-pro-0813`、`glm-5.3`……）用 `--agent ttadk`；`claude-gpt-6-2-sol` 这类（`ferry models`）走 Ferry |
| `worker_permission_mode` | `"auto"` | worker 的 `--permission-mode` |
| `claude_args` | `["--dangerously-skip-permissions", "--allow-dangerously-skip-permissions"]` | 每个 Claude Code 会话（秘书和 Claude Code worker，含直连 / ttadk / ARK / Ferry）额外带的参数；设为空数组 `[]` 则不带 |
| `cursor_worker_model` | `"gemini-4-neon[context=1m,reasoning_effort=high]"`（Gemini 4 Neon 1M High） | `spawn --agent cursor` 的默认模型（Cursor 的 `agent` CLI）：派活分法把独立、可验证的活交给 Cursor + Gemini。第一次开 Cursor worker 时会往 `~/.cursor/hooks.json` 加三条 hook（先备份），只在 claudesec 的 Cursor worker 里生效。带参数的写法要把参数写全、按 CLI 的顺序（`[context=1m,reasoning_effort=high]`，不是 `effort`）；agent 不认的模型在 spawn / wake / model 时直接报错并给最接近的 ID，不再起起来跑兜底模型。本机要在 `~/.cursor/cli-config.json` 开 `"network": {"useHttp1ForAgent": true}`，否则 agent 走 HTTP/2 会卡住 |
| `codex_worker_model` | `null`（codex 自己的默认） | `spawn --agent codex` 的默认模型（OpenAI 的 codex CLI，用它自己的登录：ChatGPT、`OPENAI_API_KEY`，或 `~/.codex/config.toml` 里的 `model_provider`）。第一次开 Codex worker（直接跑或经 ttadk）时会往 `~/.codex/hooks.json` 加三条 hook（先备份），只在 claudesec 的 Codex worker 里生效。之后 codex 会在那个 worker 窗口里问一次要不要信任它们：选「2. Trust all and continue」（这一条 claudesec 不替你答；信任目录那一问它会自动答） |
| `ttadk_worker_model` | `"deepseek-v4.1-flash"` | `spawn --agent ttadk` 的默认模型：经字节的 ttadk 启动 agent CLI，走 ttadk 的端点（不用别的登录）。模型决定跑哪个：`gpt-*`、`o<N>-*`、`codex-*` 跑 Codex（`ttadk codex --mode ttadk-only`），其他（`deepseek-v4-pro-0813`、`glm-5.3`、`kimi-k3`……，`ttadk models` 列出全部）跑 Claude Code（`ttadk claude`，跟普通 Claude Code worker 一样）。worker 一直用它开始时那个 |
| `ttadk_pool` | `"auto"` | 通过本机多账号自动切号代理 `bin/ttadk-pool`（`TTADK_LLMBOX_URL`）承载所有 `ttadk` worker（同时覆盖 Claude Code 与 Codex）。`"auto"`：检测到 `127.0.0.1:18791`（`TTADK_POOL_PORT`）上的 `ttadk-pool` 在跑就自动走代理；`true`（或端口号）：强制要求代理在跑；`false`：直连 `ttadk`。`ttadk-pool import-current` 导入当前登录态，`ttadk-pool login` 在隔离环境中打印 SSO 授权链接（可发给同事或无痕打开），`ttadk-pool start` 启动代理，遇 `403 quota exceeded` 时原地无感切下一个账号并按 `Resets at` 自动冷却 |
| `ark_worker_model` | `null` | `spawn --agent ark` 的默认模型：普通的 Claude Code worker，跑在 BytePlus / 火山 ARK 的端点（国际站）上。模型写端点 ID（`ep-…`），ARK 不放行直接写模型名。`bin/claude-ark-deepseek` 起一个本地代理，把 Anthropic Messages 翻成 ARK 的 Chat Completions（流式、tool 调用都翻），worker 的 hook、token 统计照常。它给 claude 设 `CLAUDE_CODE_AUTO_MODE_SERVER=0`：auto 模式的服务端检查过不了翻译代理，改用 Claude Code 自带的分类器请求，由端点上的模型来判 —— 形状跟 ttadk worker 一样。key 从 `ARK_API_KEY` 或 `~/.config/claude-ark-deepseek.json`（`{"api_key", "model", "base_url", "context_tokens"}`）读；`claude-ark-deepseek` 也可以直接在终端开一个会话 |
| `ferry_worker_model` | `"claude-deepseek-v4-1-flash"` | `spawn --agent ferry` 的默认模型：普通的 Claude Code worker，模型走本机的 Ferry 网关（TRAE 的内场模型，GPT-6.2、DeepSeek、GLM、豆包……，Anthropic Messages 协议）。模型写 Claude Code 的 ID（`claude-gpt-6-2-sol`、`claude-deepseek-v4-1-flash`、`…-max[1m]`，`ferry models` 列出全部）。`bin/claude-ferry` 只给那个进程设好网关地址，不改本地的 `~/.claude/settings.json`，并按网关报的窗口设 `CLAUDE_CODE_MAX_CONTEXT_TOKENS`。只有 Ferry 有的 `--model`（不是 Claude 自己名字的 `claude-…`）不带 `--agent` 也会走 Ferry；`claudesec model NAME ferry` 把已有的 Claude Code worker 换过去。需要 `ferry start`（登录跟 bytedcli 共用） |
| `codex_args` | `["--dangerously-bypass-approvals-and-sandbox"]` | 除模型外 codex（直接跑或经 ttadk）带的参数：默认不沙箱、从不询问（窗口没人看着）。要沙箱又能汇报，可以写 `["-s", "workspace-write", "-a", "never", "--add-dir", "~/.claudesec"]` |
| `delegate_agent` | `["cursor", "ttadk", "codex"]` | worker 的 `claudesec delegate` 没带 `--agent` 时开哪种：这台机器上可用的第一个（写一个名字也行；写 `"claude"`，或者 ttadk 配上不是 Codex 的模型，则开用命令向委托人汇报的 Claude Code worker）。Cursor 排第一、跑 Gemini：派活分法把独立、可验证的活交给它 |
| `delegate_model` | `null` | `claudesec delegate`，以及 `claudesec spawn --agent A`（`A` 列在 `delegate_agent` 里）没带 `--model` 时的默认模型；`null` 用所选 agent 自己的默认模型（比如配 `"delegate_agent": "claude", "delegate_model": "gpt-5.6-sol"` 让委托的小活用 Claude Code 跑网关上的其他模型；配 `"ttadk"` / `"deepseek-v4.1-flash"` 则经 ttadk 跑 Claude Code） |
| `stale_days` | `7` | 巡检把放了这么多天的待问、待答、待办挑出来提示秘书（每再过这么多天再提一次）；`0` 不按天数查 |
| `review_every_days` | `3` | 距上次 `claudesec review` 满这么多天后，用户当天第一次发消息时提示秘书复盘；`1` 每个上班日一次；`0` 不提示 |
| `idle_ask_minutes` | `[5, 15, 30]` | 秘书闲置这么多分钟、还有待问 / 待答 / 待办时叫醒它去问用户；每次多等到下一个数，用完就不叫，用户一说话重新算；`[]` 关掉 |
| `ask_overdue_minutes` | `30` | 「待问」里一件放了这么多分钟还没问，下一轮（用户的话或 worker 汇报）以「[漏问]」点名给秘书，没问就每隔这么久再提一次；面板上标黄；`0` 关掉 |
| `runaway_pool_share` / `runaway_usd` / `runaway_quiet_minutes` | `0.3` / `20` / `60` | 没设额度的 worker 花得太多时告警：超过预算窗口上限的这个比例，或者上次汇报超过 M 分钟后又花了超过 $N |
| `cursor_max_running` | CPU 核数的一半 | 同时在干活的本地 Cursor worker 最多几个（停在提示符上空闲的不算；不配：本机核数的一半，至少 1；配了数字就按数字；`0` 不限）；超了 `spawn --agent cursor`、`wake`、`delegate` 会拒绝并说明是谁在跑。`0` 不限 |
| `cursor_nice` | `10` | Cursor agent 用 `nice -n` 这个值运行，CPU 让给别的程序；`0` 正常优先级 |
| `secretary_name` | `"secretary"` | 秘书的会话名，worker 用它发汇报 |
| `tmux_session` | `"claudesec"` | 秘书和 worker 所在的 tmux session |
| `cursor` | `"auto"` | Cursor worker（`spawn --agent cursor`、worker 的 `claudesec delegate`）能不能用。`"auto"`：机器上有 `agent` 命令就能用；`false` 关掉；`true` 要用（没装 `agent` 仍不可用）。不可用时这两个命令拒绝并说明原因，秘书和 worker 的规则里也不出现交给 Cursor 的内容。`claudesec status` 末尾显示当前状态。改完 `claudesec --restart`，worker 下次启动或唤醒时生效 |
| `codex` / `ttadk` / `ark` | `"auto"` | 直接跑的 Codex、经 ttadk 的 worker、经 ARK 的 worker 能不能用，跟上面的 `cursor` 一样。`codex` 的 `"auto"`：装了 `codex` 且登录了；`ttadk` 的 `"auto"`：装了 `ttadk`（它的 Codex worker 还要 `codex`）；`ark` 的 `"auto"`：装了 `claude-ark-deepseek`（key 在 worker 启动时才检查）。`agents/*.py` 里每个 agent 都有这样一个同名开关；加新 agent 见 `agents/README.md` |
| `dashboard` | `true` | 秘书窗口右侧的四块面板，从上到下：待办事项（`claudesec notice` 登记的、要用户去做的事）、决策队列（待问、待答在上，搁置、记录分节在后，每条各占一行）、任务进展（worker 的状态、距今、token 用量和今天的花费，搁置的；最后一行是秘书和全部今天的花费）、定时任务（`claudesec remind` 登记、还没到点的），3 秒刷新。`dashboard_side: "left"` 把这一列放到秘书左边。每条默认折叠成一行，点一条展开看全文，点标题栏全部展开 / 收起；任务进展里展开的 worker，点它的内容行跳到它的窗口（最后一行上写着）；各自用鼠标滚轮上下滚（焦点在面板上时也可以用 ↑↓ / PgUp PgDn / g G）。窗口宽 ≥110 列显示，更窄不显示；终端尺寸变了自动重排。`claudesec dashboard on|off` 切换 |
| `language` | 不设 | `"zh"` 或 `"en"`，见[语言](#语言) |
| `claude_config_dir` | 自动 | Claude Code 的配置目录。如果 `CLAUDE_CONFIG_DIR` 只在 claude 的启动脚本里设，从 tmux 起的 claudesec 进程看不到它；hook 第一次运行时会自动记到这里。想一开始就对，手动写上（比如 `"/home/me/.claude-alt"`）|

### 语言

面板、`claudesec status`、`claudesec queue`，以及告警、hook 注入，都有中文和英文两套。秘书和 worker 的提示词（`prompts/`）只有中文：模型不挑语言，照样照做。
在 `~/.claudesec/config.json` 里写 `"language": "en"`（或 `"zh"`），然后 `claudesec --restart`；新开或唤醒的 worker 自动跟着换。
不写时跟 Claude Code 自己 settings.json 里的 `language` 走：是英语就用英文，否则中文。不看系统 locale。

### 用 tmux-resurrect / continuum 的话

claudesec 的 session 不能被 resurrect 存下来，否则重启后它会被恢复成一堆裸的 `claude --resume`，没有 claudesec 的 prompt 和 hook，
还可能把秘书刚起的窗口顶掉。claudesec 给自己的 session 设了 `@resurrect-skip on`，保存钩子要据此把它从存档里去掉。
`contrib/resurrect-agent-commands.py` 就是这样一个钩子，同时会把其他 pane 里的 claude / codex / cursor agent
存成「恢复原来那段对话」的命令。tmux 配置里加：

    set -g @resurrect-processes 'claude agent codex cursor-agent'
    set -g @resurrect-hook-post-save-layout 'python3 /path/to/claudesec/contrib/resurrect-agent-commands.py'

已经有自己的保存钩子的，在里面跳过 `tmux list-sessions -F '#{session_name} #{@resurrect-skip}'` 里标了 `on` 的
session（它的 `pane`、`window` 行）即可。确认：`python3 contrib/resurrect-agent-commands.py --check`，
claudesec 的 pane 显示 `(not saved: @resurrect-skip)`。

### Shift+Enter 换行

`claudesec` 启动时会打开 tmux 的 `extended-keys`（并给 `xterm*` 终端加 `extkeys`），Shift+Enter 才能穿过 tmux 到达 Claude Code；
第一次启动后要断开 tmux 再接回来一次。外面跑 tmux 的终端还得能把 Shift+Enter 和 Enter 分开发：Ghostty、foot 不用配置就行
（WezTerm 用的是自家键盘协议，tmux 3.4 不转，要另配按键映射）；GNOME Terminal 等 VTE 系的终端不行，tmux 怎么设都没用，
在那里用 Alt+Enter 或 Ctrl+J 换行。

kitty 不支持 modifyOtherKeys，要穿过 tmux 只能在 `kitty.conf` 里加一行（加完重载配置或重开 kitty）：

    map shift+enter send_text all \x1b[13;2u

副作用：Shift+Enter 从此总是发这串字节，tmux 外的 shell 里按 Shift+Enter 可能出乱码。

## 使用

    claudesec                  # 切到 tmux session "claudesec"（不存在就创建，恢复上次的秘书）
    claudesec --new            # 秘书从头开始（新会话）
    claudesec --restart        # 重新加载秘书的 prompt 和 hook，对话和 worker 都不受影响
    claudesec -d               # 只在后台起好，不切过去
    claudesec budget --until 20:00 --usd 100   # 给所有 worker 设一个花费窗口：剩 15% 提示收尾，到点冻结
    claudesec budget --add 50 | --until 23:00 | --from 09:00 --until 18:00 | --off   # 追加、预约下一个窗口、关掉
    claudesec cost --today      # 今天各 worker、各模型花了多少（按官方单价折算；claudesec cost 名字 --since 3h）
    claudesec dashboard off    # 关掉秘书右侧的待办 / 队列 / 进展 / 定时任务面板（on 打开）
    claudesec notice add --from W "去 W 窗口说 push"   # 要用户去做的事；notice done N 标完成
    claudesec show 46          # 决策队列或待办事项 #46 的全文（面板里点一下那条也会展开）
    claudesec stale            # 看起来过期的待问、待答、待办（worker 已关闭、MR 已合、放太久）
    claudesec leftovers [W] [--kill]   # worker 留下还在跑的进程 / 容器（headless 浏览器、nohup、docker）；--kill 只杀确定是它的
    claudesec queue list --older 7   # 等了一周以上的未定条目
    claudesec queue doctor     # 检查 queue.md（行号前缀、重复分区、编号重复）；--fix 修
    claudesec model W M        # 把 worker W 换成模型 M（重开，对话保留）；Claude Code worker 的 M 写 ark，
                               # 就把原 session 原地挪到 ark_worker_model；Cursor、Codex worker 换模型也用它
    claudesec plugin           # 插件：加载了的（挂载点、命令）、没加载上的、repo 里有但还没链接的

队列面板上每条有个编号，直接回秘书「12 A」「15 不用了」就是在答那一条。

然后就在 secretary 窗口里说话。worker 会以同一个 session 里的 window 出现，名字就是任务名；
想看就切过去，不想看就不用管。原来的 tmux session 不受影响，随时切回去。

你偶尔需要做的：
- 秘书开窗口时会给一行收据，不对就说不要
- 它转错了，说「不是给 A 的，是给 B」
- 它一次只问你一件事；没空答的它会攒着
- 距上次复盘满三天后，你当天第一次找它时，它复盘一次（`claudesec review`）：整理它的记忆，把攒下的教训提成工作手册 diff，作为一件事问你，你点头或摇头；想马上复盘就说「复盘」

退出秘书（`/exit`，或者直接关窗口）时，claudesec 会自动收起所有 worker，不留进程；下次 `claudesec` 会把它们恢复回来，
历史都在。重启电脑后也是跑一次 `claudesec`。想暂时不管某件事，跟秘书说「先放一边」，它会搁置起来；「接着弄 X」再唤醒。

已经在跑的 Claude 会话也能交给秘书：跟它说「接管 blog」或「等 blog 停了接管它」。
接管会在原窗口重启那个会话，对话历史保留。

## 带到别的机器

repo 里的是对谁都适用的部分：`prompts/secretary.md`（秘书工作手册，含复盘后定下的约定）、`prompts/worker.md`。
`~/.claudesec/` 是这台机器的状态（注册表、历史、教训、决策队列），秘书的 Claude Code memory 是这台机器上的偏好，都不在 repo 里；
只有这台机器要的东西（别的启动脚本的参数、它带来的对话框）做成插件 `~/.claudesec/plugins/<名字>/plugin.py`，也不在 repo 里：
插件可以给 claudesec 起的 Claude Code 会话加参数、往系统提示末尾加话、加自己的命令（`claudesec plugin <名字> …`）、在它们屏幕上回答自己的对话框，
接口见 `bin/claudesec` 里 `load_plugins` 上面的注释；没有插件目录就什么都不变。
谁都可能用得上的可选插件放在 repo 的 `plugins/` 里，链接进 `~/.claudesec/plugins/` 才生效（`claudesec plugin` 列出加载了哪些、哪些还没启用）：
[`plugins/telegram`](plugins/telegram/README.md) 把你让秘书「发给我」的东西（文件、截图、文字）通过 Telegram bot 发到一个群里，配置步骤见它的 README。
[`plugins/rc`](plugins/rc/README.md) 让会话带 --rc 起来（连到 Claude 网页），并自动点它开头的 development channels 确认框——只在唯一的 channel 是 server:remote 时。
要连历史一起搬，复制 `~/.claudesec/history/` 即可（任务文件里的 session id 只在原机器上能 `--resume`）。

## 改 claudesec 本身

后台检查状态用 `claudesec watchdog`；若检查进程停了，`claudesec watchdog --repair` 只恢复定时/巡检进程，
不重启秘书或 worker。秘书每次会话开始、每次新消息也会自检并恢复，异常或心跳过期会直接提示秘书。
磁盘满等写入失败会重试，未完成投递的提醒保存在 outbox；磁盘恢复后补送故障/恢复通知。

agy 秘书（`secretary_agent: "agy"`）没有 asyncRewake hook，唤醒方式不同：每条告警和 worker 汇报都记成
`~/.claudesec/events/` 里的一个事件，秘书用后台命令挂 `claudesec watch`。它阻塞到有一条未读事件，打印那一条
就退出，agy 拿这个后台命令的输出唤醒秘书；秘书确认已读，并在这一轮结束时再挂一次。开头写明是 worker 汇报
（`[claudesec 通知]` / `[claudesec notice]`）还是真异常（`[claudesec 异常]` / `[claudesec error]`），
和 Claude Code 秘书那一批用的是同一套前缀。不再往 agy 窗口里贴任何东西；已读的不会重复给，
因 API 错误中断的那一轮会把事件退回未读、退避一小段再给，未读事件在重启、切回 `claude` 后都不丢。

agy **worker** 也是这么唤醒的，所以 `claudesec send` 不再往它的窗口里粘贴：消息记成那个 worker 自己的队列
（在它的 `workers/<名字>/` 目录里，名字被关掉重用时一并挪走）里的一条事件，worker 按规则每一轮都在后台挂
`claudesec watch`。turn 还没结束时到达的消息既不会丢，也不会插进模型正在打的字里：它等到下一轮，由那一轮的
`PreInvocation` hook 把「没有 watch 在等」的事件放进这一轮。其他 agent 照旧粘贴；Claude Code 秘书完全不变；
`config.json` 里 `"agy_worker_events": false` 可退回粘贴（规则比这套机制旧的 worker 本来也只会收到粘贴，
那些规则里没有挂 watch 这一步）。worker 万一结束一轮时忘了重挂，后台检查两分钟后会发现那条没人送的消息，
起一轮把它送进去。

`install.sh` 把 `~/.local/bin/claudesec` 软链到这份 checkout 的 `bin/claudesec`，秘书、每个 worker 的 hook、面板跑的都是这个文件此刻的内容：
改到一半、rebase 停在冲突上，它们会一起挂掉。改代码、rebase、合并都在单独的 worktree 里做（`git worktree add ../claudesec-dev`），
在那边跑完测试（`python3 -m unittest discover -s tests`），全部做完确认能用后，再一次性快进更新这份 checkout（`git merge --ff-only`）。
