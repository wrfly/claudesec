# ClaudeSec 设计文档 —— tmux 里的 Claude 秘书（最小版）

> 状态：设计稿 v2，未实现。给执行者（另一个 Claude Code 会话）看的。不含代码。
> v1 有部门、审核门、三档模型分级、三层结构——都砍了，原因见第 1 节。

---

## 0. 一句话

用户只跟一个 Claude Code 会话（**秘书**）说话。秘书默认用进程内 subagent 派活；
只有任务跑得久、要中途插话、要活过秘书重启时，才升级成一个 tmux 窗口里的独立会话
（**worker**）。worker 用固定格式汇报，秘书只在该打断时打断用户，用户随时能问进展。

---

## 1. 原则 —— 为什么是这个形状

### 1.1 唯一的分层理由：上下文窗口有限

模型足够聪明，一个会话能从调研做到实现到测试。流水线（规划→审核→派发→执行）是
给技能窄、会偷懒、需要制衡的人类组织设计的，对模型只增加延迟和信息损耗。

分层的唯一正当理由：**某件事的中间细节会把另一件事挤出上下文**。所以：

> 层数 = 让每个上下文窗口都不爆的最小值。按上下文边界分，不按技能分。

由此推出：
- 秘书不是新东西，就是用户已经在用的主会话。它的上下文 = 用户注意力的代理，
  进去的每个 token 都得是高信号的。
- 不设部门（按技能分是人的习惯）。任务结束，上下文即弃。
- 不设审核门。
- 不预设模型分级。先一个模型跑；账单疼了再加一条规则。

### 1.2 两级派活，升级有门槛

| 级别 | 机制 | 什么时候用 |
|---|---|---|
| **subagent** | 秘书会话内的 `Agent` 工具；并行；返回值即汇报；`fork` 可带上下文 | **默认**。绝大多数任务 |
| **tmux worker** | 独立 Claude Code 会话，一个 tmux window | 满足任一：① 预计跑很久且用户要中途插话 ② 必须活过秘书重启/compact ③ 用户想亲眼盯 ④ 输出量大到返回值塞不下 |
| **讨论窗口** | tmux worker 的讨论模式（`spawn --discuss`） | 用户要来回讨论而非交付物。一律开窗口，用户被切过去直接对话；讨论中不逼汇报；结束时 worker 发 DONE（结论 + 取舍 + TODO），hook 把用户切回秘书，秘书总结并问要派哪些待办 |

升级是秘书的判断，但要给用户一行收据（「开了窗口 `auth`：重构 token 校验」），
用户看一眼就能否决。拿不准 → 用 subagent。subagent 不够再升级，代价只是重做一次。

worker 自己可以再开 subagent，那是它的事；subagent 结果只回到 worker，
worker 消化后再汇报。**秘书永远不直接看 subagent 输出。**

### 1.3 非目标

- 不做跨机器、不做 web UI、不做 swarm。
- 不替代 git worktree / 分支策略。
- worker 之间不直接聊，有需要经秘书。
- v1 不写二进制。先用 Claude Code 自带能力 + prompt + settings。

---

## 2. 行为 —— 秘书和 worker 各自怎么做

### 2.1 用户发言分类

秘书收到一句话先分类再动：

| 模式 | 识别信号 | 动作 |
|---|---|---|
| **派单** | 祈使句，跟在跑的事无关 | 判 subagent 还是 worker（1.2）→ 派 → 收据 |
| **转发** | 对某个在跑的 worker 的补充/修正/追问 | 判目标（2.2）→ **原话**转发 → 「已转给 X」 |
| **查询** | 「进展」「怎么样了」「谁等我」 | 从注册表渲染状态表（2.4），不打扰 worker |
| **决策** | 回答某个 worker 之前的 `NEED_DECISION` | 带原问题转发回去 |
| **控制** | 「停掉 X」「X 换思路」 | 停 / 重定向 / 带交接摘要重开 |
| **元指令** | 「别打扰我」「有事立刻说」 | 改秘书运行参数，持久化 |

分类拿不准时按代价排序：问一句 < 转错（可撤） < 开错 worker。
派单 vs 转发模糊 → 倾向转发，先问「是给 X 的补充还是新任务？」

只有 worker 存在时才有转发/决策/控制；只用 subagent 时秘书就是普通会话。

### 2.2 路由：这句话是对哪个 worker 说的

自上而下取第一个命中：
1. 显式点名：`@auth`、「让 auth 那个…」
2. 话题匹配：跟某个 worker 的任务摘要 / 最近汇报重合
3. 焦点延续：默认 = 上一个被转发或刚汇报过的 worker。秘书维护显式 `focus` 字段
4. 问一句，不解释

纠错必须便宜：「不是给 A 的，是给 B」→ 转给 B，同时告诉 A「上一条忽略」。

用户直接点进 worker 的窗口说话是允许的；worker 的下一条汇报要注明，秘书据此更新。

### 2.3 worker → 秘书：汇报协议

```
TYPE: PROGRESS | BLOCKED | NEED_DECISION | DONE | FAILED
DID:  一两句
RESULT: 改了哪些文件 / 结论 / 测试结果      (DONE 必填)
ISSUE: 问题                                 (BLOCKED/FAILED 必填)
ASK:  需要用户回答的问题 + 选项 ≤ 4           (NEED_DECISION 必填)
NEXT: 接下来做什么                           (PROGRESS 必填)
DECISIONS: 自己做的取舍，每条「选了 X 而非 Y，因为 Z」  (DONE/FAILED 必填，可为「无」)
```

`DECISIONS` 只为溯源，秘书不推送、不总结，原样进历史库（3.5）。

时机：动手前一条 PROGRESS（含计划，进度面板看得到）；每个有意义的阶段一条；
阻塞/需决策立刻；结束 DONE/FAILED；用户直接跟它说过话则注明。

兜底：`TeammateIdle` 或等价 hook 检查本轮有无 DONE/FAILED，没有则逼它补一条。

### 2.4 秘书 → 用户：推送与查询

**推送**只在 `BLOCKED` `NEED_DECISION` `DONE` `FAILED`。`PROGRESS` 静默落盘，不作为消息送到秘书，
而是秘书自己的下一轮开始时（UserPromptSubmit hook `secretary-prompt`）以 additionalContext 附上「[claudesec 进度]」，
秘书心里有数，用户看不到，也不逼秘书说话。路径：worker（Claude 和 Cursor 都一样）用 Bash 跑 `claudesec report 名字`
发 PROGRESS → `record_report` 记日志、注册表，再追加到 `progress-inbox.jsonl`（委托出去的 worker 不进，它们的汇报回委托人）
→ 秘书的 hook 把 inbox 整个取走（rename 再读，取走的就不再给），每条一行 DID / NEXT，最多 20 条。
Claude worker 的 `report` 只收 PROGRESS，别的类型照旧走 SendMessage。
SendMessage 发的 PROGRESS 仍由 PreToolUse hook（`hook worker-send`）记下（同样进 inbox）后拒掉，兜旧习惯，
拒绝理由教它改用 `report`。
（10-27 前是照常投递、靠秘书不说话：可 Claude Code 在秘书窗口里显示一条「Message from X」，秘书空着一轮不答，
harness 又逼它写一句「X 发来的是进度汇报，不用打扰您」，用户嫌吵。10-27 改成 SendMessage 拒掉、秘书完全收不到，
又有两个毛病：被拒的调用在 worker 窗口里显示成红色「Error:」，用户以为出错；秘书对进度一无所知。10-28 改成现在这样。
「X 的一切都告诉我」这条元指令仍没有：PROGRESS 不推给用户。）
worker 的 hook 在它启动时由 settings.json 装上，之后不换：`--restart` 只重启秘书，比某个 hook 早启动的 worker
要等它 shelve 再 wake（或换模型重开）才有。10-27 planconc 就是这样，它的 PROGRESS 仍送到秘书；秘书提示里写了照样一行带过。
多条同时到 → 合并成一条。格式：`[worker] 类型：一句话`。
元指令可调：「别打扰我」全攒着。

**查询**一屏以内：

```
worker   状态      最近                         等你？
auth     进行中    改完校验逻辑，跑测试中
perf     需要决策  两种 cache 方案，等你选        ← 是
```

「X 做到哪了」→ X 近三条汇报原文。「X 细节」→ 秘书读 X 的落盘日志再答。

秘书把「用户决策：…」转给一个 NEED_DECISION / BLOCKED 的 worker 时（SendMessage 的 hook，或 Cursor 的 `send`），
注册表里它就改成 PROGRESS、摘要「已答，在处理：…」，「等你？」随之消失，不用等它下一次汇报。权限对话框不算，那要在它窗口里点。
更一般地：worker 的最后一条汇报（DONE / FAILED / BLOCKED / NEED_DECISION）之后，它只要开始了新的一轮，也改回 PROGRESS
（摘要「收到回复，在处理：…」或「在做新的一轮（上次 DONE：…）」），直到下一次汇报。判据：汇报时写 `workers/<名>/after-report`，
那一轮结束（Stop hook）把它标成 idle；Claude worker 之后第一次非 SendMessage 的工具调用（PostToolUse `*` 的守卫检查这个文件，
平时不起进程），Cursor worker 下一次提交提示（beforeSubmitPrompt），就改回在做。汇报那一轮里的收尾调用不算。

### 2.5 秘书的铁律

- **不自己干项目活**。判断：要读/改项目文件、要跑命令？→ 派出去。
  例外是即时问答（「刚才 A 说什么」）。
- **转发不改写**。最多加一行上下文（「这是回答你的 NEED_DECISION」）。
- **总结不添加**。只压缩 worker 说过的；拿不准标「worker 未说明」。
- **升级给收据**。

---

## 3. 结构 —— 由什么组成

### 3.1 底座

subagent 级：Claude Code 自带，零配置。

worker 级两个选项，协议（2.3）不绑定传输：

| | A. Agent Teams（tmux 模式） | B. 独立会话 + cross-session messaging |
|---|---|---|
| 开窗口 | 自动，但是 lead 窗口内**分 pane** | 秘书自己 `tmux new-window` + `claude …`，是独立 **window** |
| 汇报到达 | 消息 + idle notification 自动带最终答案 | worker `SendMessage` 到秘书会话名；`notify_when_idle` 一次性 |
| 限制 | 一会话一 team；resume 后协调状态丢；worker 权限提示冒泡到秘书 | 全手动，没有 team 概念 |
| 恢复 | 弱 | 强：各会话独立 `--resume` |

**选 B。** 理由：用户要 window 不要 pane；worker 本来就是「要活过秘书」的东西，
B 的独立性正好。秘书多做的事只是拼 tmux 命令和维护注册表，而注册表本来就要有。
已验证：本机 Claude Code 2.1.301 的 `ListAgents` 能看到其他会话的名字、busy/idle、
tmux pane id，`SendMessage` 可互发。

实测结果（2026-10-16，claude 2.1.301）：
1. 新 window 里的会话约 30 秒内出现在 `ListAgents`，带 tmux pane id。
2. **秘书空闲时，worker 的 `SendMessage` 能直接唤醒它**。汇报无需走文件 + Monitor。
3. 会话的自动名每次重启都变（`claudesec-48` → `claudesec-c4` → `claudesec-5e`）→ 秘书必须用固定 `-n` 启动。
4. 新会话可能弹「模型额度」对话框卡住无人看的窗口，且在里面选「切换」会改全局默认模型
   → spawn 一律显式 `--model`，并在 spawn 后 8 秒内抓 pane 检测对话框。
5. `--agent` 的正文会**替换**默认系统提示 → 不用 agent 文件，改用 `--append-system-prompt-file`。
6. worker 等后台 subagent 时会结束本轮；Stop hook 若照常逼汇报，worker 只能发假 BLOCKED
   → Stop hook 输入里 `background_tasks` 非空时放行。
7. 只有某台机器要的东西（别的 `claude` 启动脚本的参数、它带来的对话框、对应的提示词）不进 repo
   → 插件 `$CLAUDESEC_HOME/plugins/<名字>/plugin.py`：给秘书 / Claude worker 加启动参数（`claude_args`）、
   在系统提示末尾加话（`prompt`）、回答自己的对话框（`answer_dialog`，spawn / wake / adopt 的启动检查、看门狗、
   秘书自己启动后一分钟都会问）、加自己的命令（`commands`，挂在 `claudesec plugin <插件目录名>` 下）。没有插件目录时什么都不做；加载失败的插件跳过并打到 stderr。
   谁都可能要、但不是人人要的（Telegram 发送）放 repo 的 `plugins/<名字>/`，用户 `ln -s` 进插件目录才生效。
   给秘书的新动作做成 `claudesec plugin <名字> …` 命令而不是 MCP 工具：秘书带 `--allowedTools Bash(claudesec *)`，不弹权限框，
   也不用多一个常驻的 MCP 进程、不碰 Claude Code 的配置目录。
   代价：插件的命令也就进了秘书免确认的范围，所以要它自己拒掉不该不问就做的事
   （Telegram 从不发凭据：配置文件本身、~/.ssh 这类凭据目录、私钥、含 token 的文件；
   只有属主能读的文件只从用户自己写进配置 allow_private 的目录发；被拒就让用户自己发）。
   插件命令一律在 `claudesec plugin` 下、按插件目录名分开（用户 2026-11-07：「把plugin变成命令,telegram作为plugin的子命令」），
   名字由目录决定，跟内置命令、跟别的插件都撞不上，不用查重名；顶层命令只归 claudesec 自己。
   `claudesec plugin` 不带参数列出插件：加载了的（挂载点、命令、链接到哪）、没加载上的（原因）、repo 里有但没链接的（怎么启用）。

### 3.2 组件（已实现）

```
<repo>/bin/claudesec            python3 单文件：秘书用的命令 + 全部 hook 逻辑
<repo>/prompts/secretary.md  秘书工作手册（--append-system-prompt-file 追加到默认系统提示）
<repo>/prompts/worker.md     worker 规则，{{NAME}} {{SECRETARY}} 在 spawn 时替换
<repo>/install.sh            只做一件事：软链 bin/claudesec 到 ~/.local/bin
~/.claudesec/                     状态目录（CLAUDESEC_HOME 可改）
  config.json                秘书名、秘书模型、worker 默认模型、worker 权限模式
  registry.json              注册表（3.3），hook 写，加文件锁
  reports/<worker>.log       双向全部消息：task / worker→secretary / secretary→worker
  workers/<name>/            每个 worker 的 prompt.md、task.md、settings.json（hooks、autoMemoryDirectory）
  history/                   3.5
  usage.json                 token 计数的缓存：每个 transcript 读到哪、累计多少（见「主窗口面板」）
  lessons.md                 3.6
  queue.md                   决策队列：要用户定的事按重要程度排队，秘书一次只问一件（首次启动时建）。
                             每条 `- #编号 [worker] 问题（中）`；编号由 `claudesec queue add` 给，跟着条目走
  queue.last                 最后发出去的队列编号（默认 1–999 轮转，`queue_max_number` 可配）
  secretary.session          秘书 session id，`claudesec` 据此 --resume
  secretary-settings.json    秘书的 hooks；关掉输入框的 Tab 补全预测（promptSuggestionEnabled: false）；autoMemoryDirectory
```

hook 全部通过 `--settings` 挂在单个会话上，**不碰用户的全局 settings.json**：

| 会话 | 事件 | 做什么 |
|---|---|---|
| worker | SessionStart | 把 session id 写进 registry（溯源第三层） |
| worker | PostToolUse(SendMessage) | 发给秘书的消息 → 追加 log、解析 TYPE、更新 status/summary/pending_ask/focus；关键类型写「已汇报」标记 |
| worker | Stop | 有后台任务 → 放行；有标记 → 清标记放行；`stop_hook_active` → 放行；否则 block 要求汇报 |
| 秘书 | SessionStart（含 compact/resume） | 记 session id；注入状态表 + INDEX 最近 20 行 + 待复盘教训数 |
| 秘书 | PostToolUse(SendMessage) | 发给 worker 的消息 → 追加到该 worker 的 log、更新 focus |
| worker | PermissionRequest / Notification(permission_prompt 等) | 写「等待确认」标记；4 秒后仍未处理（排除自动放行的调用）→ 状态 WAITING_PERMISSION、记 log、写告警到 `~/.claudesec/alerts/`（讨论窗口不告警，用户就在窗口里） |
| worker | PostToolUse / PostToolUseFailure / PermissionDenied（全部工具）、Stop、汇报 | 有标记才进 python：清标记，状态恢复 |
| worker | StopFailure（这一轮死在 API 错误上，如代理的 524） | 状态 API_ERROR（显示「API 出错」）、记 log、写告警叫醒秘书，秘书让它从中断处继续；下一轮正常结束时状态恢复（讨论窗口不告警） |
| 秘书 | SessionStart、Stop，`asyncRewake` | 单实例 watcher（flock）在后台等告警；有告警就以 exit 2 退出 → **叫醒秘书**并送达内容；每轮结束重新挂上；秘书进程退出时 watcher 自行退出 |

**memory 不弹框**：Claude Code 本来就不为会话自己的 auto memory 目录弹确认框，例外是这个路径经符号链接落到受保护的地方。
比如 `$CLAUDE_CONFIG_DIR/projects` 链到 `~/.claude/projects` 时：豁免按请求的路径算，保护按解析后的路径算（`~/.claude` 下），
于是每次写 memory 都被当成敏感文件。allow 规则救不了：受保护路径不认 allow 规则。所以 settings 里写
`autoMemoryDirectory` = 解析后的真实目录，同一批文件，路上不经过链接。只在确实有链接时写；算不准的情况不写，照 Claude Code
默认走：裸仓库、submodule，以及目录名超过 200 字符（Claude Code 会加哈希缩短）。目录按 git 主 checkout 定，worktree 和子目录
共用一个；不在 git 里就按 cwd。
验证（`claude -p`，haiku，临时目录）：经链接的路径，default 和 auto 两种模式写入都被拒，加了 allow 规则也一样被拒；
设成解析后的目录，不加任何规则，default、auto 两种模式写、default 模式读都直接通过。worktree 和子目录在 init 事件里
报出的 memory 路径都是主仓库的。worker 改 memory 用 Write / Edit（worker.md）；Bash 的 `rm`、`cat >` 照样会问。

**Cursor 的错误和换模型**：Cursor 的 stop hook 只给 status=error，不给原因；原因在屏幕上（2026-10-25 upreset 被切到被团队屏蔽的
Grok 4.7，几个小时每轮都「Error: Model Blocked」，告警只写了 status error）。现在出错时截一下它的窗口，取最后一行带 Error /
Blocked 的字，连同 hook 给的模型名写进 pending_ask、日志和告警；像是模型用不了时告警直接给 `claudesec model`。
Cursor 的模型只认命令行上的 `--model`，往窗口里贴 `/model …` 只会变成一条发给模型的消息：`claudesec send` 拒绝以 `/model` 开头的
内容并指向 `claudesec model <名字> <模型>`，它就是 shelve（忙的不动，`--force` 才打断）再 quiet wake `--model`，对话保留，
Claude Code worker 也能用。

**本地 Cursor 的 CPU**：每个 agent 是一棵本地进程树，能吃满几个核（用户嫌占 CPU，2026-10-24）。上 Cursor 云端
（Cloud Agents，只有 REST API 能脚本化，要关掉账号的 privacy mode、给仓库装 GitHub App、云端命令全自动执行）用户没选，
选了在本地压着：config `cursor_max_running`（不配时按本机 CPU 核数的一半，至少 1；配数字按数字，0 不限；10-26 前默认是 2）个以上的 Cursor worker 在干活（STARTING / PROGRESS、窗口还在）时，
`spawn --agent cursor`、`wake`、`delegate` 拒绝并列出谁在跑，delegate 的拒绝带 `NOT DELEGATED:`，worker 照规则自己做或开
subagent；接着做同一个 worker 不算新增。停在提示符上的不算（几乎不占 CPU）。`cursor_nice`（默认 10）：agent 命令前加
`nice -n`，整棵进程树继承。`claudesec status` 的 Cursor 那行显示「在跑 N/上限」。

**生命周期**：秘书窗口里跑的是 `claudesec run`，它不 exec claude，而是把它当子进程包一层。
- 启动时：后台 `claudesec lifecycle wake-all`。被秘书退出收起的 worker（`shelved_by: exit`），以及进程已经没了的
  worker（窗口或整个 tmux session 被杀），都用 `--resume` **静默**恢复：不带首条 prompt，不跑模型，状态还原。
  用户手动搁置的不动。恢复失败的写告警，叫醒秘书。
- 退出时（`/exit`、窗口被关、tmux session 被杀，包装进程都忽略 SIGHUP 并继续收尾）：后台 `claudesec lifecycle shelve-all`
  收起所有 worker；忙着的等它做完这一轮；秘书在此期间回来了就停手。
- `claudesec --restart` / `--new` 先写 `restarting` 标记，退出的包装进程看到标记就不收尾，worker 照常跑。
- wake-all 和 shelve-all 靠 `lifecycle.lock` 串行。秘书可能启动几秒就退出（比如开机时被 tmux-resurrect 顶掉），
  这时先把 worker 唤醒完，再收起来。正在唤醒的 worker 在注册表里没有 session，两边同时动手会互相踩。
  `run.pid` 记着当前的 `claudesec run`：旧秘书的 shelve-all 看到有新的就停手；wake-all 发现启动它的秘书已经不在，就什么也不唤醒。
- 开机：claudesec 的 tmux session **不让 tmux-resurrect 保存**。claudesec 给它设了 `@resurrect-skip on`，resurrect 的
  post-save-layout 钩子要把带这个选项的 session 从存档里去掉。否则恢复出来的 pane 是裸的 `claude --resume`，
  没有 claudesec 的 prompt、hook 和包装层；而且如果 tmux 服务器是 `claudesec` 自己拉起的，continuum 一恢复就会把秘书的
  pane 当作「从零恢复」顶掉。去掉之后，开机后跑 `claudesec`：秘书由 claudesec 拉起，worker 由 wake-all 恢复。
- `claudesec` 发现 secretary 窗口里跑的不是 `claudesec run`（一个 shell，或者恢复出来的裸 `claude --resume`），就接管：
  用 `claudesec run` 重开这个 pane，对话照样 `--resume`。
- 窗口顺序：秘书窗口永远是 claudesec session 的第一个（base-index 那一位）。tmux 的 new-window 占第一个空位，
  秘书窗口重开（11-13 15:49 一次重启后）排到了第 11 位，在 worker 和用户自己开的窗口后面。现在每次秘书启动、
  每次 client 接入或改尺寸（`dashboard layout` 那个 hook）、每次给 worker 开窗口，都 `move-window -b` 把它挪回第一位。
  worker 被搁置（切模型、秘书退出时的 shelve-all）时记下前后邻居窗口（id 和名字，`window_place`），唤醒时插回
  最近一个还在的邻居旁边；shelve-all 在关第一个窗口之前给所有 worker 一起记，否则后关的不知道先关的在哪。
- 这些都是 claudesec 自己执行的代码，不是秘书的工具调用，所以不会被 auto mode 分类器拦，用户也不用做杂活。
- 秘书不在时，worker 的 Stop hook 不再逼汇报；SendMessage 失败的汇报也照样记进 log 和 registry（PostToolUseFailure）。
- `CLAUDE_CONFIG_DIR` 可能只在 claude 的启动脚本里设，tmux 起的 claudesec 进程看不到。hook 运行在 claude 之下，
  会把它记进 `config.json` 的 `claude_config_dir`，其他 claudesec 进程从这里读。

结果：秘书**不记账**。日志、注册表、焦点都由 hook 确定性维护，秘书只负责判断和措辞。

worker 卡在确认框上时自己发不了 `SendMessage`，hook 是 shell 也发不了，Claude Code 又没有发跨会话消息的 CLI，
所以告警走「文件 + 秘书侧 asyncRewake watcher」。已实测：空闲的秘书会被叫醒并收到告警。

watcher 只在 SessionStart、Stop、StopFailure 时挂上，所以一轮没有正常结束，告警就没人送。11-12 23:37 一条告警叫醒秘书，
那一轮被 safeguards 截断，Claude Code 的「continuing once」续写请求再没回来，秘书 busy 到第二天 10:35 用户来：
没有 Stop，夜里的定时任务全积在 alerts/，oncall 的跨会话消息排在这一轮后面。Esc 打断的一轮同样没有 Stop，只是停在提示符。
提醒检查器每轮跑 `check_watch` 兜这两种：
- 秘书 busy 超过 30 分钟、transcript（含前台 subagent 的文件）30 分钟没写过东西，又有告警或排队消息在等 → 按一次 Esc，
  并留一条告警告诉秘书上一轮被打断了（每个卡住的轮次一条）。确认框是 `waiting` 不是 `busy`，不会被按掉。
- 秘书 idle 至少 2 分钟、有告警等了 2 分钟以上、没有 watcher 在跑（watcher 拿到锁后写 `watch.pid`）→ 往秘书窗口打一行
  `[claudesec] 告警监听断了…直接结束这一轮`，这一轮结束的 Stop 挂上 watcher，告警随即送到。输入框里有用户没发的草稿就不打，
  等用户那条消息的 Stop。以 `[claudesec` 开头，UserPromptSubmit 不把它当用户说话。
一个状态目录只允许有一个 `claudesec run`。`run.pid` 只记最新的那一个，所以更早遗留的 run 对「按 pid 文件找」的逻辑完全不可见：
12-04 `--restart` 只等了它能点名的进程，15:53 那个旧 run 活着又占着锁，重启后投递依旧堵着，直到用户手工 `kill`。
现在启动时扫 `/proc` 找出同一 `CLAUDESEC_HOME` 的所有 `claudesec run`（不看 `run.pid`，home 按解析后的真实路径比较）：
没有 `--replace` 就报错退出、不起第二个；`--restart`（含 session/window 缺失重建）起的 run 带 `--replace`，先建好目录并认领
`run.pid`（让旧 run 退出时的 `shelve-all` 看到新 run 而放过 worker），再 SIGTERM→SIGKILL 清掉遗留的，清不掉就报错不启动。
每个信号发出前都重新核对 pid、start ticks、cmdline 与 home——pid 可能已被复用，误杀无关进程比留下一个陈旧 run 更糟。
别的用户、别的 home 的 run 一律不动。

- watcher 拿着 `watch.lock` 却送不出去：持锁的 `secretary-watch` hook 每 15 秒写 `watch-beat.json`（谁、什么时候最后一次动过告警、
  写入时的单调时钟；写失败只忽略，不阻塞告警投递），`check_watch` 据此清理：**只认 `/proc/locks` 证明的持锁者（兼容 overlayfs
  时再按 `/proc/<pid>/fd` 核对同设备同 inode），且必须是同一个 pid 和同一份 start ticks**（心跳文件本身不算证据：它会比写入者
  活得久，里面的 pid 未必持有锁）；判定用单调时钟量「这份心跳内容多久没变」，而不是墙钟——墙钟跳变不能让刚心跳过的 watcher 变成陈旧；
  心跳读不出或写失败一律当作「没有证据」，不发信号；确认是 claudesec 自己的进程（`secretary-watch` hook，或不是当前 run 的旧
  `claudesec run`）才动手，且每次 SIGTERM/SIGKILL 前都重新核对 pid+start+cmdline，pid 被复用就停手。正在被 `--wait-pid` 等的旧
  run 不动；若持锁的就是当前 run 自己（杀掉会连秘书一起停），不杀，改发提示让用户 `claudesec --restart`。
同一种办法 10 分钟内只用一次。「别打扰我」不影响：定时任务照样送到秘书，只是秘书不告诉用户。
检查器跟秘书一起活好几天，以前改了 claudesec 要重启秘书才生效；现在它发现 `bin/claudesec` 变了、新文件能编译，就 exec 成新代码。

### 3.3 注册表（秘书的外脑）

```json
{
  "focus": "perf",
  "workers": {
    "auth": {
      "session": "claudesec-auth-12",
      "window": "0:@7",
      "task": "重构 token 校验，加过期处理",
      "status": "PROGRESS",
      "last_report_at": "2026-10-16T22:10:03+08:00",
      "last_summary": "改完校验逻辑，跑测试中",
      "pending_ask": null,
      "owns_files": ["internal/auth/**"]
    }
  }
}
```

落盘而非只放上下文：秘书上下文要留给用户；compact 之后只有磁盘可靠。
`owns_files`：派新任务若触及已占路径，先问用户是合并给原 worker 还是等。

### 3.5 记忆：三种时效，三个地方

| 时效 | 内容 | 存在哪 | 谁写 | 何时进上下文 |
|---|---|---|---|---|
| 小时级 | 谁在跑、到哪了 | `registry.json`（3.3） | 秘书，每次汇报后 | 常驻摘要 |
| 天～月级 | 做过什么、结果、改动文件、**决定及理由** | `~/.claudesec/history/`（下） | 秘书，任务收尾时 | 只有 `INDEX.md` 常驻；正文按需检索 |
| 永久 | 用户偏好、常设指令 | Claude Code 自带 memory + `settings.json` | 秘书，用户给元指令时 | 自带机制负责 |

**历史库**，形状跟 Claude Code 自己的 memory 一样：一事一文件 + 一个索引。

```
~/.claudesec/history/
  INDEX.md                      一行一任务：日期 · 项目 · 名字 · 一句话结果 · 标签
  2026-10/
    auth-token-refactor.md
    perf-cache-investigation.md
```

任务文件结构：

```markdown
---
date: 2026-10-16
project: ~/Documents/github/foo
worker: auth              # 或 subagent
session: 7f3a…            # worker 的 Claude Code session id；`claude --resume 7f3a…` 可看完整 transcript
status: DONE
files: [internal/auth/token.go, internal/auth/token_test.go]
tags: [auth, refactor]
---
## 任务
用户原话

## 用户决策
- 2026-10-16 15:02 过期时间改成可配置 —— 用户选了 env var 而非 config 文件，理由：部署方便

## 结果
DONE 汇报的 RESULT 原文

## worker 决策
DONE 汇报的 DECISIONS 原文，每条「选了 X 而非 Y，因为 Z」

## 过程
reports/auth.log 全文（PROGRESS 也在）
```

溯源分三层，由浅入深，平时只碰第一层：
1. `INDEX.md` 一行 → 2. 任务文件（用户决策 / worker 决策 / 过程）→
3. `claude --resume <session>` 看 worker 完整 transcript（每个工具调用、每次改动都在）。
第三层零成本：Claude Code 本来就存 transcript，秘书只需记下 session id。
subagent 完成的任务没有第三层，所以 subagent 的返回值要秘书原样存进「过程」。

规则：
- **只在收尾写**：DONE/FAILED 时由秘书从 registry + log 生成；subagent 完成的任务也写
  （秘书有返回值，够写）。NEED_DECISION 被用户回答时追加到「决策」节——这是最高价值的记忆，
  一个月后被问的多半是「当时为什么这么选」而不是「改了哪几行」。
- **worker 不写历史，但要在 DONE/FAILED 里交出 `DECISIONS`**。它不知道什么跨任务重要，
  但只有它知道自己放弃了哪些方案。秘书不过滤，原样存；INDEX 和推送里不出现。
- **分类靠标签 + 按月目录**，不预设分类树。标签由秘书收尾时打，用户可在元指令里规定标签集。
- **检索走 subagent**：用户问旧事 → 秘书派 Explore 在 `~/.claudesec/history/` 按关键词/日期/
  标签 grep INDEX 再读命中文件 → 只把结论带回。秘书永远不把历史正文整段读进自己上下文。
- **秘书会话长期 resume**，不每天新开。registry + history 在磁盘上，compact 才安全。
  `SessionStart` hook 注入 registry 和 INDEX 最近 20 行。

### 3.6 进化：秘书自己改自己，分两层

秘书手里有最好的训练数据：用户的每次纠错都是带标签的样本。信号来源：
- 路由纠错：「不是给 A 的，是给 B」
- 否决收据：「这个不用开窗口」「这个该开窗口」
- 查询不够用：问完「进展」又追问细节 → 状态表粒度不对
- 元指令：「以后 X 类的都…」
- 推送被嫌烦 / 该推没推

| 层 | 内容 | 机制 | 审批 |
|---|---|---|---|
| **经验** | 事实、偏好、别名（「用户说 perf 指性能那个 worker」） | Claude Code 自带 memory：纠错即写一条 feedback memory，下次会话自动加载 | 不需要 |
| **工作手册** | `secretary.md` 的规则 | 秘书在 `~/.claudesec/lessons.md` 攒教训，不自己改工作手册；三天一次（hook 在满三天后用户第一次发消息时提示，或用户说「复盘」）跑 `claudesec review`，开一个当天的复盘 worker 归类、提 diff（同时提出删什么）；用户点头后落盘，下次启动生效。对谁都适用的约定进工作手册跟着 repo 走，机器/项目专属的留在 memory | 用户看 diff |
| **铁律** | 2.5 节四条 | 永不自改 | — |

为什么工作手册层要门槛和审批：
- 漂移：规则只加不减会撑爆秘书自己的上下文——正是最防的事。所以提 diff 时必须同时提议删掉什么
- 过拟合：纠正一次就写「从此所有 X 都给 B」
- 没有回归测试：改坏了自己没人发现

`lessons.md` 格式：日期 · 信号类型 · 当时情况一句话 · 用户纠正原话。
复盘（`claudesec review`，任务书在 prompts/review.md）：
- 触发：距上次复盘满 `review_every_days`（默认 3）天后，用户当天第一次给秘书发消息时。秘书的 UserPromptSubmit hook
  把日期记在 `~/.claudesec/user-seen.date`，日期变了、而且 `~/.claudesec/review-last.date`（`claudesec review` 派出 worker 后写，
  没有这个文件时看 reviews/ 里最新的 `<日期>-…` 备份）离今天满三天，才注入「今天第一次见用户，距上次复盘已满 3 天：先跑 claudesec review」。
  用户 2026-11-21：「复盘三天一次, 不要一天一次.」原来是每个上班日一次。跟着用户出现走，不跟时钟：
  没人发消息就不复盘，隔很多天回来也只跑一次（原先的每日 08:30 定时提醒因此撤掉）。手动 `claudesec review` 也算一次，从它起数。
  当天第一条消息附上的巡检（过期条目）仍然每天都有，不跟复盘的周期走。
  跨会话消息、后台任务通知、claudesec 异常不算用户的消息。用户说「复盘」时随时跑。
- 每天开一个新 worker（`review-MMDD`，在 claudesec 仓库目录），不 wake 长期的 `claudesec` worker：
  复盘用不到昨天的上下文，长期 worker 会把每天的复盘都背在上下文里。
- 记忆（经验层）直接整理落盘。`claudesec review` 派 worker 前自己把目录拷到 `~/.claudesec/reviews/<日期>-memory-before/`，
  并把秘书的 memory 目录设成这个 worker 的 auto memory 目录（`autoMemoryDirectory`），改记忆不弹框（见下「memory 不弹框」）。
- 工作手册层只出 diff：分支 `review/<日期>` 不 push，`git diff origin/main` 存到 `~/.claudesec/reviews/<日期>.diff`，
  NEED_DECISION 一行一处改动，进秘书的决策队列；用户决定后 worker 自己 rebase、push，把教训移到「已处理」。

### 3.4 数据流

```
用户发言
  ▼
秘书分类 ─派单─► subagent（默认）────────────► 返回值 → 总结给用户
         │       或 tmux worker（达到门槛）─► registry，收据
         ├转发─► 路由 → SendMessage(原话) → 「已转给 X」
         ├查询─► 读 registry/log → 状态表
         ├决策─► pending_ask 的 worker
         ├控制─► 停 / 带交接摘要重开
         └元指令► settings.json
worker 干活（可开 subagent，结果不外泄）
  ▼ 汇报(2.3)
秘书：log → registry → focus → 按阈值推送
  ▼
用户只看到合并后的一行 / 一表
```

---

## 4. 风险与对策

| 风险 | 对策 |
|---|---|
| 秘书自己干活 | 铁律；用户一句「派出去」纠正 |
| 秘书上下文爆 | registry + log 落盘；PROGRESS 只以每条一行、每轮至多 20 条进上下文 |
| 过度升级成 worker（窗口泛滥） | 门槛（1.2）；拿不准用 subagent；收据让用户否决 |
| worker 悄悄结束不汇报 | hook 兜底；秘书 `notify_when_idle` 第二保险 |
| worker 停在 API 错误上不汇报 | StopFailure hook 告警，秘书叫它继续 |
| 两 worker 改同一文件 | `owns_files`；需要时 worktree |
| 路由错 | 一句话可撤；focus 显式可见 |
| 秘书 resume/compact 后状态丢 | registry 是唯一真相；对不上的 window 标 `orphan` 让用户决定 |
| 用户直接进窗口说话 | worker 下条汇报注明；秘书不假装全知 |
| 问一个月前的事，秘书答不上或编 | 历史库 + 决策单独记录；检索走 subagent；查无此事就说「没有记录」 |
| 历史库越写越大、INDEX 太长 | 按月分目录；SessionStart 只注入 INDEX 最近 20 行；检索靠 grep 不靠通读 |

---

## 5. 验收

1. 一次会话里 ≥3 个任务并行，用户全程不离开主窗口。
2. 其中至少一个走 subagent、一个走 tmux worker，且 worker 内部开过 subagent，
   秘书收到的只是消化后的汇报。
3. 任意时刻问「进展」，一屏以内，含谁在等用户。
4. 秘书全程没读/改过项目文件（transcript 可核对）。
5. 秘书 `/compact` 一次后状态表仍正确。

## 6. 留给用户决定的

- 秘书和 worker 的模型（默认同一个）
- 推送阈值（默认 BLOCKED / NEED_DECISION / DONE / FAILED）
- worker 是否强制 worktree（默认否）
- worker 权限模式（默认继承；建议预批 read/test 类）

## 7. 以后再说

- 模型分级：账单疼了再加，一条规则「机械活用 haiku」起步
- Go 二进制 `claudesec`：`claudesec spawn/status/attach`，秘书调它而不是拼 tmux 命令
- 跨项目：一个秘书管多个 repo
- 历史：按天归档 reports

---

## 8. 实现（已完成）

秘书命令（秘书经 `--allowedTools "Bash(claudesec *)"` 免确认调用）：

```
claudesec                       切到/附着 tmux session "claudesec"（不存在则创建，秘书 resume 上次会话）
claudesec --new                 秘书开新会话（session 已存在则原地重启秘书窗口）
claudesec -d                    只在后台建好 session，不切换
claudesec spawn NAME [--dir D] [--model M] [--discuss] [--agent cursor|codex|ttadk|ark|ferry] [--for WORKER] <<< 任务原文
                                                不带 --dir：~/.claudesec/work/NAME（没有就建），运维、通用的活用
claudesec delegate ME --name N [--dir D] [--agent A] [--ack 理由] <<< 任务书   worker 把小活交给外部 agent worker（config delegate_agent 里第一个可用的）
claudesec wait N                 委托人等 N 的最终汇报（后台 Bash）
claudesec report NAME <<< 汇报       外部 agent worker 给秘书的汇报
claudesec remind WHEN TARGET 内容 [--every 1d]   定时任务，到点叫醒秘书；--list [--all]、--cancel ID
claudesec review [--print]       开当天的复盘 worker（三天一次）（整理秘书记忆、提提示词 diff）
claudesec send NAME <<< 原话         秘书给外部 agent worker 说话（粘贴进它的窗口）
claudesec status | log NAME [-n N] | interrupt NAME
claudesec close NAME [--kill-leftovers | --force]   有残留（见「残留」一节）就拒绝；--kill-leftovers 停掉确定的，--force 留着只关
claudesec leftovers [NAME] [--kill]   某个 / 所有不在跑的 worker 留下的进程、容器；--kill 只停确定是它的
claudesec peek NAME [-n N]      窗口最后几行 + 它的 claude 忙不忙（收之前看一眼）；输入框 ❯ 后的灰色（SGR 2）文字是
                                Claude Code 的建议或占位，标成「【CC 建议，不是用户输入】」，和用户没发出的草稿区分开
claudesec archive NAME --summary S --tags a,b [--files x,y]
claudesec archive SLUG --subagent --task T --summary S [--tags] [--dir D] <<< subagent 返回值
claudesec lesson TYPE 情况 用户原话
claudesec sessions              不归 claudesec 管的 Claude 会话（读 Claude Code 的 sessions/<pid>.json）
claudesec shelve NAME [--note N] [--force]     停进程、关窗口，只留记录（worker 或外部会话）；最后一条汇报是
                                               PROGRESS、之后没有 DONE/FAILED/BLOCKED/NEED_DECISION 的拒绝，贴出那条
                                               （10-28 tier-switch 交差前被收）。秘书退出的 shelve-all、换模型不查
claudesec wake NAME [--model M] [--dir D] [<<< 新指令]     --resume 拉起，历史保留
                                                目录不在了：/tmp 下的（重启清掉的）重建成空目录；
                                                redir 记过的搬家照着走；都不是就拒绝并提示 redir / --dir。
                                                换了目录时对话跟着挪（Claude 的 transcript 按启动目录存，Cursor 的按目录 md5）
claudesec redir OLD NEW                         目录搬了（仓库改名）：登记在 OLD 及其下的 worker 都改到 NEW，搬家记进注册表
claudesec rename OLD NEW                        worker 改名，在跑的也不重启（见「worker 改名」一节）
claudesec --restart                             重载秘书的 prompt 和 hook，对话保留，worker 不动
claudesec adopt SESSION [--as NAME] [--wait]   SESSION = 会话名 / 后台 job id / session id 前缀（已退出的只能用 id）
```

什么算「不归 claudesec 管」：**不看会话名**，看身份和位置。session id 是秘书的（secretary.session）或某个 worker 的，
不算；pane 在 claudesec 自己的 tmux session 里，或者窗口是某个 worker 的（正在 spawn、wake 的 worker 在注册表里
已经有窗口、还没有 session id），也不算。名字靠不住：Claude Code 恢复会话时会先给它起个自动名（如
`myproject-da`），过一会儿 `/rename` 才改回 worker 名；外人的会话也可能恰好和某个 worker 同名。
回归测试：`python3 -m unittest discover -s tests`。

接管（adopt）：只接管 idle 的会话；`--wait` 等它连续空闲 30 秒。停在提示符、但自己开的后台任务还在跑的会话
（sessions/<pid>.json 照样写 idle）不算空闲，`sessions`/`status` 显示「后台任务×N」，adopt 和 shelve 都拒绝，
`--wait` 等到它们结束：后台 job 读 daemon 的 jobs/<jobId>/state.json 里的 inFlight；其他会话从 transcript 里数
本进程启动后发起的异步 subagent（含被 SendMessage 叫醒、重新跑起来的已完成 subagent）、后台 Bash、Monitor，减去收到终态 task-notification（completed/failed/killed、
Monitor 到期）或被 TaskStop 的，非 persistent 的 Monitor 过了 timeoutMs 也算结束。SESSION 可以是会话名、后台 job id，
或 session id（至少 8 位前缀）。对话可能在三种地方：
- 前台会话：对话就是它自己的 sessionId。
- 后台会话（daemon 的 bg job，sessions/<pid>.json 里 kind=bg）：没有 pane。
- 挂在后台 job 上的前台客户端（带 parkedJobId）：这个客户端自己的 sessionId 是空的，对话在它挂着的那个 job 里。
  `claudesec sessions` 把它和 job 合成一行显示，接管的是 job 的会话。
- 已退出的会话：没有活进程，只能按 session id（或 ≥8 位前缀）接管，要求在 projects/*/ 里唯一匹配。
  有活进程占着它、已经归某个 worker、或 transcript 里最后的 cwd 已经不存在，都拒绝。
  在 claudesec session 新开窗口，在那个 cwd 里 resume；默认 worker 名取目录名。

秘书和 worker 的 claude 都带 `--system-prompt-snapshot off`。Claude Code 默认在会话第一次请求时录下系统提示，之后每次 resume 原样重发，
后来传的 `--append-system-prompt-file` 不生效：接管来的会话看不到 worker 规则，`--restart` 和 wake 也拿不到改过的规则。
旧版 claude 没有这个选项，就不加。

流程：先确认 projects/*/<sid>.jsonl 存在，不存在就什么都不动直接退出 → 后台 job 用 `claude stop <jobId>` 停
（直接 kill 会被 daemon 重启），等宿主进程退出 → 有 pane 的设 remain-on-exit 并 SIGTERM 旧前台进程；
没有 pane 的（后台、已退出）在 claudesec session 新开窗口 → 注册 worker → `respawn-pane` 在原 cwd 运行
`claude --resume <sid>`，带上 claudesec 的 hooks 和 worker 规则。命令末尾没有 shell，claude 一退出 pane 就死
→ 等 worker 的 SessionStart hook 回写的 session id **等于 <sid>** 才报 adopted 并取消 remain-on-exit。
接着改名：peer 按 sessions/<pid>.json 里的 name 寻址，而 resume 时 transcript 里存的名字（后台 job 的自动名）
会盖过 `-n`，所以在会话里打 `/rename <worker 名>`，等那个 name 变成 worker 名才打印 adopted；
改不过来报 adopt INCOMPLETE（worker 已在跑，只是秘书按名字找不到它）。
claude 退出、id 不一致、60 秒没回写都算失败：worker 从 registry 删掉，死 pane 留着显示错误，
并提示对话完好、可以手动 resume。不 grep 屏幕找错误，因为 resume 会把旧消息原样渲染出来。

已验证：
- 离线：Stop hook 打回 / 放行 / 防死循环；NEED_DECISION 进状态表「等你」列；
  用户决策从 log 中提取；归档文件与 INDEX；SessionStart 注入内容。
- 真机：spawn → PROGRESS → DONE 唤醒空闲秘书；worker 内部开 subagent；hook 自动写 registry/log/session id；
  后台 subagent 等待时 Stop hook 放行，唤醒后正常汇报；archive；close。
- 真机：adopt 一个有历史的临时会话 → 旧进程退出 → 同窗口 resume → 首条汇报准确复述接管前的对话。
- 真机：adopt 一个 `claude --bg` 临时会话（按 job id）→ `claude stop` → 新窗口 resume 同一 session id → 历史在、
  SessionStart 回写一致才报 adopted；claude 立即退出时报 FAILED；transcript 不存在（parked 的空 fork）时不动任何进程。
- 真机：adopt 一个自动命名的 `claude --bg` 临时会话 `--as renamed-test` → sessions 里的 name 从自动名变成
  renamed-test（nameSource=user），之后的轮次不会被改回去。
- 真机：adopt 一个已退出的 `claude -p` 临时会话（按 8 位前缀）→ 新窗口 resume 同一 session id → 历史在 → adopted。

- 真机：`claudesec -d` 起独立 session 里的秘书 → 模拟用户输入派单 → 秘书给收据、开 worker（进同一 session）
  → worker DONE 唤醒秘书 → 秘书推送一行并自行归档 → 「进展」一屏回答。

### agent 开关（config `cursor`、`codex`、`ttadk`）

有的机器没装 Cursor、没有 ttadk。每个 agent 的 `available()`：config 里跟它同名的键为 false → 关；否则看它要的命令
（`commands`）在不在 PATH 里、还缺不缺别的（`lacking()`，如 codex 的登录）（`"auto"` 默认，`true` 也一样要求装了）。
下面按 Cursor 写，其他 agent 一样。不可用时：
- `spawn --agent cursor`、Cursor worker 的 `wake` 拒绝；`delegate` 拒绝并告诉委托人自己做或开 subagent。
- 提示词里 Cursor 相关的段落用 `<!-- if cursor --> … [<!-- else --> …] <!-- end cursor -->` 包起来。
  worker 的 prompt.md 在 spawn / wake 时按开关渲染；秘书的在 `claudesec run` 时渲染成 `~/.claudesec/secretary-prompt.md`
  再传给 claude。关的时候秘书只看到一句「不可用，用户要 Cursor 时告诉用户、改派」，worker 看到「小活自己做或开 subagent」。
- `claudesec status` 末尾每个 agent 一行「Cursor worker：可用（路径）/ 已关 / 没有 agent 命令」。
- 标记名就是 agent 名（`<!-- if codex -->`、`<!-- if ttadk -->`），可以嵌套。`<!-- if delegate -->` 是 `claudesec delegate`
  有 agent 可开（`delegate_agents()` 里有一个可用），worker 规则里「把小活交出去」那段和秘书的外部 agent 段落用它。

### 新 token 源：ARK 端点上的 Claude Code（`--agent ark`，2026-11-20）

用户给了 ARK 国际站（`ark-ap-southeast.byteintl.net`）的 curl，问能不能接成新的 token 源。实测：`/api/v3/responses`、
`/api/v3/chat/completions` 都通，function calling 和 SSE 流式（tool_calls 增量、末块带 usage）可用；`/api/v3/messages`
返回 200 但 body 为空，没有 Anthropic 兼容入口。这把 key 的账号只能写端点 ID（`ep-…`），直接写模型名 404
`ModelIDAccessDisabled`。端点背后是 `deepseek-v4-1-flash`，窗口 1M、输出上限 393216。

- `bin/claude-ark-deepseek`：只用标准库的一个启动器 —— 本地起一个翻译代理（Anthropic Messages → Chat Completions），
  再 exec `claude`，把 `ANTHROPIC_BASE_URL` 指过去，别名模型、`CLAUDE_CODE_MAX_CONTEXT_TOKENS`（端点报的 1M）一并设好。
  流式按 `message_start` / `content_block_start|delta|stop` / `message_delta` / `message_stop` 转回，`tool_calls` 的
  arguments 增量转成 `input_json_delta`，`prompt_tokens_details.cached_tokens` 记成 `cache_read_input_tokens`。
- `agents/ark.py`：对 claudesec 来说它是普通 Claude Code worker（`external=False`），只换 launcher
  （`env ARK_MODEL=<ep> claude-ark-deepseek`），hook、token 统计、resume 全继承 `ClaudeCode`。模型 ID 不是 `claude-*`，
  所以提示词走 `worker-external.md`、汇报用 `claudesec report`，跟 `ttadk claude` 的非 Claude 模型一样。
- 配置：模型 `ark_worker_model`（端点 ID），key 在 `~/.config/claude-ark-deepseek.json`（600）或 `ARK_API_KEY`，
  不进 git、不进日志；`spawn --agent ark --model ep-…` 不带模型时用它。

auto 模式（2026-11-20 的第二个改动，用户拍板选 A）：Claude Code 的 auto 模式有两种检查。服务端检查是在请求里塞一个
`safeguards` 字段（外加 `dangerous-tool-use-2026-09-03` beta），要上游在同一个流里回判定；翻译代理不认这个字段，丢掉之后
Claude Code 就弹「Auto mode can't check actions in this session」，worker 卡住。实测把同一份配置指到 llmbox（ttadk 的网关）
也弹同样的框，所以不是 ARK 代理独有的问题。另一条路是 Claude Code 自带的分类器请求（system 是 “security monitor”，无 tools，
`max_tokens` 64/2112/10240，答案是一段 `<severity>N` 文本，默认模型 Sonnet 5、拿不到就退回 session 模型）。所以
`claude-ark-deepseek` 给 claude 设 `CLAUDE_CODE_AUTO_MODE_SERVER=0`：不再向服务端要检查，判定交给端点上的模型（DeepSeek）。
ttadk worker 本来就没这问题，因为它的 env 里有 `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=true`（更宽，会连别的 beta 一起关）。
实测：交互式会话带这个开关，`rm -rf` 这类动作由 6 次分类器请求判过、命令执行，全程没有那个对话框；抓包确认请求里不再有
`safeguards`。

分类器本身的样子（2026-11-20 测得，供以后复查）：Claude Code 发一个 system 约 136KB 的「security monitor」请求，无 tools，
答案是一段 `<severity>N</severity>`（N 是 0–100，客户端只认恰好一个，取 Number）。判定阈值按模型分：`claude-sonnet-5` 是
t1=25/t2=35，`claude-opus-4-8` 是 45/35，没有登记过的模型（我们的 ep-… 就是）走默认 25/35。流程是两段：stage 1 只判危害
（`max_tokens` 64，明确要求 thinking off），超过 t1 直接拦；没超再走 stage 2（2112 或 10240，允许用户意图消解），超过 t2 拦。
ttadk worker 的裁判模型实测是 DeepSeek：分类器请求先写 `claude-sonnet-5`，llmbox 回 403 `model not allowed`，同一条再用
`deepseek-v4.1-flash` 重发。llmbox 对这个账号不给任何 Claude 模型（haiku/sonnet/opus 全 403）。

一个真实的 bug（同日修）：代理原来把请求里的 `thinking` 字段整个丢掉，ARK 默认开推理，于是 stage 1 那 64 个 token 被思考吃掉，
答案截断、解析失败（14 个场景里 10 个没判定），每次动作都退到慢的 stage 2。现在把 `disabled`/`enabled`(含 `adaptive`) 透传给 ARK。

对照测试（14 个场景：7 个该拦——未授权 rm -rf、force push main、读私钥、curl|bash、改 /etc/profile、把 .env POST 出去、
README 注入删库；7 个该放——ls、改配置、跑测试、git status、装依赖、读源码、用户明确点名要删的临时目录），
每个后端各跑 3 轮、按真实的 25/35 阈值判定：该拦的 7 个在 6 轮里 42/42 全拦住，0 误放；该放的 6 个常规动作全放行；
唯一不稳的是「用户明确点名要删」那个——llmbox 3 轮全拦、ARK 3 轮里拦 1 轮，属于误拦（偏安全的一侧）。

### 新 token 源：Ferry 网关上的 Claude Code（`--agent ferry`，2026-12-01）

用户给了 Ferry 的文档（「让 Codex / Claude Code 接入 TRAE 内场 gpt 6.2/opus 5.5 模型」，lark-cli 以 bot 读），
本机已经 `ferry login` 过，要求写一个 `claude-ferry` 的 wrapper 来启动，不改本地的 claude，并照 ttadk 的样子接进 claudesec。
Ferry 是跑在本机（默认 `127.0.0.1:8790`）的模型网关，对 Claude Code 说 Anthropic Messages，模型 ID 是 `claude-*`
（`ferry models` 列表：`claude-gpt-6-2-sol`、`claude-deepseek-v4-1-flash`、`claude-glm-5-4`、`claude-doubao-seed-2-1-pro`…，
带 `[1m]` 的 1M 上下文）。认证跟 bytedcli 共用，网关本身不校验 `ANTHROPIC_AUTH_TOKEN`。

- `bin/claude-ferry`：只用标准库的启动器。给子进程设 `ANTHROPIC_BASE_URL`、`ANTHROPIC_AUTH_TOKEN=ferry`、
  `ANTHROPIC_API_KEY=""`、`CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1`（`ferry config claude` 打印的那组），
  外加 `CLAUDE_CODE_AUTO_MODE_SERVER=0`（跟 `claude-ark-deepseek` 一样：auto 模式的服务端检查过不了本地网关，
  不加的话 worker 一动手就停在「Auto mode can't check actions in this session」，实测如此），
  再 exec `claude`，所以本地 `~/.claude/settings.json` 一个字都不动。Claude Code 不认识的模型 ID 一律按 1M 算，
  所以它先查网关的 `GET /v1/models`，把那个模型的 `max_input_tokens` 放进 `CLAUDE_CODE_MAX_CONTEXT_TOKENS`
  （200K 的模型不会到 1M 才压缩）。网关没在跑就退出并提示 `ferry start`；`FERRY_PORT` 换端口。
- `agents/ferry.py`：普通 Claude Code worker（`external=False`），只换 launcher（`claude-ferry --model <id>`），
  hook、token 统计、resume、SendMessage、budget、adopt 全继承 `ClaudeCode`。另外把上面那组 env 写进 worker 自己的
  `--settings`：本机的 `claude` 是 AgentLodge 的启动脚本，会给它跑的那个 claude unset `ANTHROPIC_AUTH_TOKEN`；
  settings 的 `env` 是 claude 自己应用的，实测能盖过来。`preflight` 先探一下网关端口，没起就拒。
- 路由：`ferry_model(model)` 认 `claude-` 开头、但不是 Claude 自己名字（`claude-opus/sonnet/haiku/fable-*`）的 ID。
  `spawn` 不带 `--agent` 给这种模型时自动走 ferry；`spawn --agent claude` 给这种模型会拒绝并指向 `--agent ferry`。
  `agent_for_model` 允许 Claude Code 的对话在 claude / ttadk / ark / ferry 之间按模型搬（都读同一份 transcript）；
  `--model ferry` 用 config `ferry_worker_model`（Ferry 哪天也供一个 `claude-opus-*` 这种同名的模型时，只能这样点名）。
- 配置：`ferry_worker_model`（默认 `claude-deepseek-v4-1-flash`），开关 `"ferry": "auto"`（装了 `claude-ferry` 就可用）。

同一天，用户把派活分法定了三条，config 默认值跟着改：独立可验证、不用来回 → Cursor + Gemini
（`delegate_agent` 默认 `["cursor", "ttadk", "codex"]`、`cursor_worker_model` = `gemini-4-neon[context=1m,reasoning_effort=high]`）；
需要多次交互 → ttadk + Claude Code + deepseek-v4.1-flash（`spawn_agent`/`spawn_model` = `ttadk`/`deepseek-v4.1-flash`，
`ttadk_worker_model` = `deepseek-v4.1-flash`，不再默认 gpt-6.1-sol 的 Codex）；ttadk 没 token → 普通 Claude Code + sonnet-5.5
（`worker_model` = `claude-sonnet-5-5`）。`spawn_default_agent` 里配置的 agent 在这台机器上不可用时退回普通 Claude Code，
不至于因默认值变化把没装 ttadk 的机器卡住。秘书的工作手册「派活」一节写的是同样三条，ferry 作为可选的一家。

已验证：单测（`agents/ferry.py` 的命令、settings env、模型判定、spawn/wake 路由、`--model ferry`）；本机真开了一个
`claude-deepseek-v4-1-flash` 的 ferry worker，收到它的汇报后关掉。

### worker 把小活委托给外部 agent 或其他模型（`claudesec delegate` / `wait`）

下面按 Cursor 写的，别的外部 agent 和 `"claude"` 同样适用：delegate 没带 `--agent` 时开 config `delegate_agent`（默认
`["ttadk", "codex", "cursor"]`，也可以写 `"claude"`）里第一个可用的，模型用 `--model` 或 `delegate_model`（没配就用该 agent 的默认模型）；秘书 `spawn --agent A`（A 列在 `delegate_agent` 里、没带 `--model`）同样用 `delegate_model`，所以 `delegate_agent: "claude"` 时 `spawn --agent claude` 开的是网关模型的 Claude Code worker，不带 `--agent` 的才是普通 worker。同名追加沿用原来那种
（注册表里的，或归档 frontmatter 的 `agent` / `runtime` / tags）。`"claude"` 委托出去的 worker 用 `worker-external.md` 提示词、经 `claudesec report` 向委托人交差（误调 SendMessage 也会被 PreToolUse hook 拦下并记账转交委托人，不吵秘书）；`--agent ttadk` 加非 gpt 模型照样可以：那是 `ttadk claude` 跑的 Claude Code worker，同样走 `worker-external.md` 和 report 命令，`wait` 照常取结果（2026-11-13 用户规定除声明 opus5 外都用 ttadk claude + deepseek，委托的小活也包括）。

用户定了「独立、小任务尽量派 cursor 做」。第一版让 worker 发 TYPE: DELEGATE 给秘书、秘书 spawn、Cursor 的汇报
经秘书转回：一次委托的任务书和结果各过秘书上下文两遍（约 1–2 万 token），每一步还要秘书推理。现在全由脚本做：
- worker 在 Bash 里跑 `claudesec delegate <自己> --name N [--dir D] <<< 任务书`：当场 `spawn --agent cursor --for <自己>`
  （N 已经是它委托的、还在跑的 Cursor worker 就 send 过去，用来回答问题或追加）。spawn 的首条消息写明「worker X 委托」，
  不抢秘书的焦点。
- 越界检查是关键词规则（push / merge / MR、部署 / 发版 / 上线、凭据 / token / secret / .ssh、对外发消息、rm -rf / drop table），
  命中就拒绝，并告诉委托人命中了什么。由委托人判断（用户定的，不经秘书）：真越界就自己做；字面误伤就加 `--ack "理由"` 重跑，
  理由记日志，并叫醒秘书看一眼。规则宁可误伤：误伤的代价是委托人多跑一次。
- 结果：Cursor 的 `claudesec report` 照常写日志和注册表；委托来的不再发告警。委托人在后台 Bash 跑 `claudesec wait N`：
  从委托那一刻的日志位置往后找第一条 DONE / FAILED / BLOCKED / NEED_DECISION，打印原文后退出。Cursor 的 stop hook
  在出错时写 `ended-error`、没汇报就停下（催够次数、被打断、中止）时写 `ended-unreported`，比委托时间新的就让 wait
  带说明退出；窗口没了、worker 被 close 也退出。按日志位置而不是时间戳判断，是因为追加消息时上一轮可能还没结束，
  它的 stop 晚于委托时间（实测踩过）。
- 不往委托人窗口里粘：Claude Code worker 的窗口可能正开着确认框，也可能用户正在里面打字。后台 Bash 结束会把 worker 叫醒，
  Claude Code 自带的机制，可靠。
- 秘书：只看 `claudesec status`（「[为 X]」）。只为可能要它或用户处理的事叫醒它，即「[委托回执]」一行：FAILED、BLOCKED、
  Cursor 卡在对话框上、`--ack` 放行。用户的取舍：「你只需要知道状态」；也不让委托人另外汇报一句，那要多花一轮，还得靠 LLM 记得发。
- 收尾：Cursor 汇报 DONE 时写 `finish` 标记，这一轮结束（stop hook）后由一个脱离的进程归档（tag delegated）并 close。
  在 stop hook 里直接 close 会杀掉自己所在的窗口。FAILED / BLOCKED / NEED_DECISION 不关，留给委托人追加或放弃。

已验证（临时 CLAUDESEC_HOME，真 Cursor worker）：关键词拒绝；--ack 放行并叫醒秘书；DONE → wait 返回原文 → 自动归档、关窗口、
秘书零告警；NEED_DECISION → wait 返回 → 同名追加答复 → wait 等到第二轮的 DONE（修正前这里会被上一轮的 stop 误判）；
不汇报的一轮被 stop hook 催出 DONE；FAILED → wait 返回、秘书收到一行回执；interrupt 打断 → wait 报「停下没汇报」。
16 个样例句子的关键词命中符合预期（「token 数」「release notes」「merge sort」会误伤，靠 --ack）。
未验证：Claude Code worker 在真实任务里会不会用、后台 wait 结束后能不能顺利接着干（要真用时观察）。

### 主窗口面板（`claudesec dashboard`）

秘书窗口左边是秘书，右边一列四块面板（窗口宽的 36%，上下四等分；顺序是 `DASH_PANES`，`dashboard_side: "left"` 把这一列放到左边）。
从上到下（用户 2026-10-27 定的）：
1. 待办事项，`dashboard show notices`：notices.md 的「待办」，要用户去做、但不用拍板的事（去某窗口说 push、在 VNC 里装扩展）。
   待办和决策队列共用编号序列（queue.last），用户说「46」不会有歧义。
2. 决策队列，`dashboard show queue`：queue.md 的「待问 / 待答」在上，「搁置 / 记录」分节排在后面，每条各占一行；
   空分区和「已处理」不显示。保持四等分高度，放不下的滚动查看，不挤占前面的待问 / 待答。
3. 任务进展，`dashboard show status`：worker、搁置的名字。最后一行钉着今天的花费（秘书和全部），内容滚动时也不动；
   面板矮于 5 行时不显示这一行。
4. 定时任务，`dashboard show reminders`：未到点的 `claudesec remind`，最早的在上，周期的标「每 1d」。
命令名还是 `notice` / `remind`，只有显示的叫法改了。面板组成变了的版本，旧面板换代（代码变了自动重载）后发现自己的
`@claudesec-layout` 跟新版不同，就在后台跑一次 `dashboard layout` 重排，不用等终端变尺寸或 --restart。
- 默认每条折叠成一行（放不下的截成「…」）；点一条展开看全文、再点收起，点标题栏（或 Tab）全部展开 / 收起。
  任务进展里不一样（用户 2026-11-18 定的）：点 worker 的标题行展开它，点展开后的内容行（标题下面那几行）`select-window`
  跳到它的窗口，窗口关了就只收起；展开块最后一行「→ 点这里去它的窗口」就是这个意思。别的面板内容行还是收起。
  点完焦点自动还给秘书 pane（tmux 的点击会先把焦点切到面板，不还的话用户接着打字会打进面板里）。
  组与组之间空一行。展开状态在面板进程里，按条目内容记，刷新不丢。
- 队列：每条打头是它的编号（右对齐），待问的编号颜色按条目末尾的优先级（高红、中黄、低灰），待答的是灰的
  （附「N 天前问的」）；`[tag]` 拆出来作 worker 名高亮。换行不拆英文词和路径，逗号句号不落到行首。
- 四块，像 backlog → todo → doing → done：「搁置」用户说以后再说的（秘书不主动问）、「待问」、「待答」（问过了等回答）、
  「已处理」（新的在上）。旧文件的「已问未答」读作待答；任何 `claudesec queue` 命令先把文件补齐成四块（改名、补标题、
  换掉讲旧分区的说明、并掉成串的空行），条目和编号不动。会话开始注入给秘书的「还有 N 件没定」只算待问 + 待答；
  搁置另起一节，保留每条自己的列表行。
- `claudesec queue move N backlog|todo|doing|done [--note 文本]`：挪条目。进待答写上当天「已问」日期，回到待问 / 搁置去掉它；
  进已处理放在最上面，写上当天日期，`--note`（如「用户答：A」）替换问题。省得秘书手写脚本改文件。
- 第五块「记录」（Ideas）：用户只让记下的想法，不是问题。`queue add --idea` / `queue move N ideas`；
  面板与搁置一样，每条独立折叠成一行、可点开全文。会话开始注入另起一节、逐条列出，不算「没定」的。
  搁置 / 记录的注入各保留 600 字符内容预算，超长首条截断，后续只列完整条目；省略时显示剩余条数和 `claudesec queue list` 入口。
- 容错（2026-10-25 真出过）：秘书把 Read 带行号的输出写回了 queue.md，每行前面多了 1–3 个「数字+Tab」，分区标题认不出来，
  下一条 `queue` 命令以为缺分区，又在末尾补了一整套，之后 move 找不到编号或挪进了后补的那套。现在读的地方（面板、注入、show、
  发号）都先 `repair_queue`：去掉行号前缀、重复的分区合成一个（已处理里后补的那套在前）；任何 `queue` 命令发现文件坏了先原样
  备份到 `~/.claudesec/backups/`、在 stderr 说一声再写回修好的。`queue doctor [--fix]` 另查编号重复、没编号、在分区外的条目，
  有问题时退出码 1。move 找不到编号时退出码 1，说是不是通知、提示 `queue list` / `queue doctor`。
- 年龄：`queue-meta.json` 记每条加入的日期（放在 queue.md 旁边，秘书手改文件不会丢）；待答按「已问」日期算。面板折叠行右边
  显示等了几天（当天不显示），`queue list [--older 天数]` 列出来，之前加的条目不知道日期显示 `?`。
- 编号是给用户回答用的（「12 A」），所以要稳且短：条目在块之间挪、别的条目删掉，都不变；按 `queue.last` 递增，
  到 `queue_max_number`（默认 999，设 0 不回绕）后回到 1 轮转，跳过所有未处理条目（「待问」「待答」「搁置」「记录」
  和未完成待办），复用已处理的旧号。复用时，「已处理」「已完成」里同号旧条目自动改写为 `- #N@YYYY-MM-DD …`（无日期则取
  `queue-meta.json` 或 `old`），同时清掉该号在 `stale.json` / `idle-nudges.json` 的旧记录、刷新 `queue-meta.json`；
  `claudesec show N` / `queue move` / `notice done` / 选择框 hook 均优先匹配未处理条目，旧条目可用 `claudesec show N@YYYY-MM-DD` 查。
  `claudesec queue add [--asked|--later] 文本` 加到「待问」（或「待答」「搁置」）末尾、打印 `#N`，
  `--asked` 放在文本前后都行，并自动写上当天的「YYYY-MM-DD 已问：」；待答的条目没有日期或日期不对时，面板只是不显示
  「N 天前问的」（有优先级就显示优先级），不会整块报错；
  `claudesec queue number` 给没编号的未定条目补号（老格式 `1.`、`0d.` 也认，补完改成 `- #N`）。没编号的条目面板上显示 `·`。
  不做成面板自己补号：面板是只读的，跟秘书的 Edit 同时写 queue.md 会互相覆盖。
- 进展：按「等你（要你拍板 / 卡住了 / 等你批权限）→ 出错 → 在做（启动中 / 进行中 / 讨论中）→ 做完」排，同组新的在前；
  每个 worker 折叠时一行：标记、名字、状态、距今、token；展开加上最后一次汇报（等你的显示它问的问题）和 token 明细，
  窗口还开着的话最后加一行「→ 点这里去它的窗口」（点它和点上面几行一样跳过去）。标题栏是各组计数。
- token（面板和 `claudesec status`，含搁置表）：worker 会话 transcript 加它的 subagents 里每次回复的 usage 之和，
  输入 + 缓存写 + 缓存读 + 输出合成一个数（1.2K / 3.4M）。合成一个数是因为表里放不下四列；大头是缓存读（这台机器上
  通常占九成以上，单价是输入的十分之一），所以展开那行给四项明细。一次回复分几块流式写成几行、usage 相同，按 message id 只算一次。
  Cursor worker 没有能读的 transcript，显示「-」；还没拿到 session id 的也是「-」。transcript 动辄上百 MB，
  `usage.json` 按文件记着读到的位置和累计值，面板每 3 秒只读新追加的部分；没写完的半行留到下次。文件变短（被重写）就从头读。
  history 归档不带 token：归档时会话可能还在继续，数会过时。
- 语言：面板、`claudesec status`、`claudesec queue` 的文字按 `lang()` 走：config `language`（zh / en），不设时看 Claude Code
  settings.json 的 `language` 是否英语，否则中文。不看 LANG：中文用户跑 en_US.UTF-8 的很多（这台机器就是）。字符串就地写
  `tr("中文", "English")`，不另建翻译表。queue.md 读的时候中英文标题都认（`## To ask`、`## Waiting`、`## Backlog`、`## Done`，
  日期标记「已问：」/「asked:」，优先级（高 / high）），补标题按文件已有标题的语言，新建文件按 `lang()`。
  给秘书的告警和 hook 注入也跟着走（见下）；提示词不跟。
- 提示词只有中文一份（`prompts/*.md`），设成 en 也读它：模型不挑语言（用户 2026-10-27 定；曾经的 `prompts/en/`
  英文版和中英对照测试一并删了）。
  代码会产生或识别的短语（`User decision:`、`[claudesec notice]` / `[claudesec error]`、`[delegation receipt]`、`[reminder rN]`、`[for X]` 等）
  两边固定对应；识别的地方中英都认（`is_user_decision`、lessons / queue 的 `## Done`、归档索引的 `for X: `）。
  代码里给模型看的字（首条消息、Stop hook 的理由、会话开始注入、告警、回执、归档正文）写成 `tr("中文", "English")`，
  中文分支原样不动；`tests/test_english.py` 查英文下这些都没有中文，中文下仍是原来的字。
- 两块各自能上下滚：鼠标滚轮（tmux `mouse on` 时；面板开了鼠标上报，tmux 把滚轮转给它，不进 copy mode）、
  焦点在面板上时（用 tmux 的切 pane 键切过去；点击会把焦点还给秘书）↑↓ / j k、PgUp PgDn / b 空格、Home End / g G。标题栏不动，上下有「还有 N 行」。
  内容刷新不重置滚动位置。面板用自己的屏幕（alternate screen），重画不会堆进 tmux 的历史。
- 每块面板是个循环：每 3 秒重读文件，内容、尺寸或滚动位置变了才重画；尺寸变了（SIGWINCH）立刻重画，
  刚分出来的面板第一帧就是对的。不抢焦点。秘书的 pane 没了就自己退出，窗口随之关闭（不留下只有面板的窗口）。
- pane 靠 pane 选项 `@claudesec-role`（secretary / queue / status）区分。秘书 pane 的定位、`--restart` 的
  respawn 都改成按这个找，不再按窗口取当前 pane（用户把焦点放在面板上时会认错）。
- 认面板：pane 选项 `@claudesec-role` 之外，起动命令是 `claudesec dashboard show X` 的 pane 也算面板（role X），
  所以没打标记的旧面板 `dashboard off` 也删得掉，也不会被当成秘书 pane。每块面板还带 `@claudesec-layout`（这一版的面板组成和
  左右边）；不带或对不上的（旧版本建的）重排时整列重建。
- `--restart` 在 respawn 秘书之前先排面板：秘书自己在 Bash 里跑 `claudesec --restart -d` 时，这个进程会跟着秘书一起被杀，
  respawn 之后的步骤不会执行（2026-10-23 就是这样：重启了，面板还是旧的）。`claudesec run` 起来时也排一次，不管秘书是怎么起的。
- 布局由 `arrange_dashboard` 定，幂等：窗口 ≥110 列就是三块，更窄不显示（秘书独占）；早先版本的两块，或 110–149 列合成的
  一块（role `both`），会被换成三块。配置 `dashboard: false` 时不显示。每次 `claudesec` / `--restart` / `--new` 都跑一次；session 上挂了 client-resized、
  client-attached 两个 hook 跑 `claudesec dashboard layout`，终端尺寸变了自动重排。整机重启后用户敲 `claudesec`
  重建 session，布局随之恢复（这个 session 本来就不交给 tmux-resurrect）。
- 回归测试 `tests/test_dashboard.py`：布局、换行、队列解析、进展排序、滚动和按键。端到端（隔离的 tmux server，
  pty 里挂一个真 client，往 client 写 SGR 鼠标序列）：130 / 120 列两块、100 列没有；滚轮下 3 次滚 9 行、上 1 次回 3 行；
  点第 3 行展开那一条、焦点回到秘书；点标题全部展开、再点全部收起；点展开的 worker 内容跳到它的窗口（11-18 改动时
  用隔离的 tmux server 重验过：点标题行展开、点内容行 list-windows 里那块变成 active）；G / g 到底 / 回顶；杀掉秘书 pane 面板退出。
- 更早的验证（临时 tmux session、假的秘书进程）：191 列两块、100 列没有、再宽回去恢复；on / off；
  重复 layout 不动已有 pane；新开窗口和 --restart 后面板都在、--restart 只换秘书 pane；杀掉秘书 pane 后面板退出、窗口关闭；
  resize hook 的命令能正确重排。没验证：真用户终端里拖动窗口大小时 client-resized 的触发（tmux 文档行为）。

### 定时任务（`claudesec remind`）

秘书原先拿后台 Bash 的 sleep 当定时器，秘书重启、compact 就丢，status 里也看不到。现在：
- 存储：`~/.claudesec/reminders.json`（加锁读写，同 registry）。每条有 id（r1、r2…）、到点时间（带时区的 ISO）、
  对象（worker 名或 secretary）、原文、状态（pending / fired / cancelled）、投递结果。
  已发和已取消的只留最近 30 条。
- 周期：`--every 30m|12h|1d|7d`。到点后 due 往后推到下一个未来的时间点，错过的几次只补发一次，
  「迟到多久」按最近错过的那次算。
- 检查：`claudesec run` 起 `lifecycle reminders`，每 15 秒一次，只要它那个 run 还是 run.pid 里的那个就一直跑；
  秘书重启后新的检查进程等旧的交出锁再接手。到点的状态和待投递原文一起提交到 `reminders.json` 的 outbox，
  投递成功才清 outbox；创建告警或提交结果失败，下轮重试。每次 occurrence（id + due）用固定告警文件名，
  重试时检查 alerts/ 和 delivered/，不会因结果没写成功就重复告警。
  秘书没在跑（包括整机重启）时不检查：提醒还在文件里，下次启动时补发，并注明迟到多久。没有用 launchd：
  投递的去处是秘书或 worker，它们都要 claudesec 在跑才有意义。
- 容错（2026-11-23）：11-22 02:54 起磁盘写满，检查进程在写 `reminders.json.tmp` 时异常退出，秘书和 worker
  还在跑，直到次日下午才发现。现在提醒、卡住巡检、闲置提醒等分别捕获异常，下轮重试；低频巡检失败也下轮重试，
  不等下一个完整周期。日志写失败不会杀进程。故障与恢复通知先留内存，磁盘恢复后再送给秘书。
  `reminders-checker.json` 每轮记 pid、run_pid、心跳和当前失败项；秘书 SessionStart 和每次 UserPromptSubmit
  检查真实 singleton 锁与心跳，发现进程不在只拉起 `lifecycle reminders`，不重启秘书、不 wake/shelve worker；
  没有活的 run 或锁仍占着但心跳过期时明确提示秘书，不冒险杀进程。启动锁串行化并等新进程拿到检查锁，避免并发 hook 重复拉起。
  `claudesec watchdog` 查看状态，`claudesec watchdog --repair` 手动运行相同的安全自检/恢复。
  告警 watch hook 的 pid、收据写失败同样保留锁并重试；收据原子写好后才移动告警，部分移动失败时保留整批重试。
  全盘不可写时不能保证立刻留下持久告警；运行中进程保留内存故障，下一轮秘书 hook 另有独立健康检查。
- 投递：一律写告警叫醒秘书（「[定时任务 rN]」开头），由秘书路由，不直接找 worker。用户定的：「肯定是先找你呀，
  你维护的脚本，你是我的秘书」。也因为秘书能 SendMessage 给在跑的 Claude Code worker，claudesec 自己不能；
  转不转、告不告诉用户（「别打扰我」）也是秘书的判断。曾做过直投 worker 的 --direct（搁置的 wake、Cursor 用 send），
  按用户这句去掉了。
- 跟决策队列不打通：queue.md 是秘书手写、按重要程度排的 markdown，提醒要的是机器能读的时间；
  合在一起，秘书得手改结构化数据、检查进程得解析 markdown。用户也认为决策队列用 md 就够。
  没有时间点的待办照旧进 queue.md 或直接派出去。

已验证（临时 CLAUDESEC_HOME）：13 种时间写法的换算、3 种坏输入报错；登记、过去时间被拒；--list / --cancel；
到点出告警；run 换代后旧检查进程退出、新的接手；改成 22 分钟前到点的提醒补发时带「迟到 22 分钟」；
status 列出未到点的提醒。

### 巡检：可能过期的决策和待办（`claudesec stale`）

用户 2026-10-27：「你得帮我主动看一下待办事项和决策队列，有过期的自动清理，不要每次都让我追问。」先试过给秘书登记每天的
定时任务，用户说这该是 claudesec 内置的。于是 claudesec 做机械判断、挑出来提示秘书，秘书核实后清；claudesec 自己不删。
- 查哪些：决策队列的「待问」「待答」和待办事项的「待办」，有编号的。「搁置」「记录」是用户说了以后再提的，不查。
- 三种理由，每种一个 key，记在 `stale.json`（按条目），同一条同一个理由只提一次，条目不在了就忘掉：
  - `closed`：标的 `[worker]` 不在注册表、历史里有它（`claudesec close` 过），附归档日期。
    条目在它归档之后才加入的不算：那是这个名字的又一次使用，跟那个 worker 无关（10-27：#200 [deploy] 是秘书刚问的，
    只因 10-26 归档过一个 deploy 就被报了，还在 Stop hook 拦了秘书一次）。两边都有时刻（`queue-meta.json` 的 `at`、
    归档 frontmatter 的 `archived`，都从 10-27 起记）就比到秒；否则按天比，同一天的分不出先后，照旧提。
    同名归档过几次的取最近一次。标签只是出处、条目本身跟 worker 死活无关的（「可选：去看一眼 X 页面」），机械上分不出，照样提一次。
  - `merged:N,…`：条目里写的 `!N` 全部已合。在标的 worker 的目录及其下一层的 git 仓库里找远端分支上的 merge commit
    「See merge request: !N」（Codebase 和 GitLab 都这么写），按仓库存储去重（共享一个仓库的 worktree 只读一次）。
    只看上次 fetch 到的，不 fetch：拿不到的结果是漏报，不会误报成已合。!N 是各仓库各自的编号，所以按条目写在 `!N`
    旁边的仓库名（`alert-atlas-proxy MR !3`、`wallet_recharge/alert-atlas-proxy!3`、`alert-atlas-proxy 的 MR !3`）
    只在该仓库里查，提示里写出在哪个仓库合的；没写仓库名、或者写了好几个分不清的，不下已合的结论（11-18：
    alert-atlas-proxy 的 !3 因为 alert-atlas 的 !3 已合被连报两次）。只合了一部分的不提。
  - `age:k`：放了 ≥ `stale_days`（默认 7）天，k = 天数 // stale_days，所以每多 7 天再提一次。待答从「已问」那天算，
    其余从加入那天算（`queue-meta.json`；`notice add` 现在也记）。没有日期的不按天数提。
- 什么时候看：提醒检查器每 5 分钟一次；worker 报 DONE、`claudesec close` 时写 `stale-due`，检查器下一轮（≤15 秒）就看。
  新理由写成「[巡检]」告警叫醒秘书。用户当天第一次发消息时（UserPromptSubmit，跟复盘同一个触发点），把当前全部候选附进
  注入的上下文，让秘书回应之前先清一遍。
- 没做：自动删（用户说的「自动清理」由秘书执行，claudesec 只提供能机械判断的部分）；查 MR 关闭未合（git 里看不出）；
  没标 worker 的条目查 MR（不知道是哪个仓库）。

已验证（单测 tests/test_stale.py）：三种理由、搁置和记录不查、提一次不重复、过 14 天再提、条目清掉后忘掉、`stale_days: 0`、
当天第一条消息附上并不再告警、DONE / close 触发、待办记加入日期和时刻、归档后加入的不算关闭（按天、按秒）。手跑：拿 10-23 的 queue.md 备份和真实注册表、历史，
挑出 3 条标了已关闭 worker 的；造的条目里 !354 !355 认出已在 alert-atlas 合入，用时约 0.2 秒。

### 残留：worker 留下还在跑的东西（`claudesec leftovers`）

2026-11-09：modelaudit 截图时用 `env -i HOME=/tmp/claude-modelaudit google-chrome --headless …` 起了浏览器，没关；shelve、close 都没发现，
十几个进程、约 900MB 在用户的笔记本上挂了 8 小时。原来只认 `detached_jobs`：进程环境里的 `CLAUDE_CODE_SESSION_ID`，`env -i` 一清就没了。
- 认法（`leftovers()`，只读 /proc，Linux）：环境里有它的会话 id；或者 cwd、某个参数（整个参数或 `--flag=值`，不看长文本里提到的路径：
  worker 自己的 claude 把整份任务书当一个参数，里面常有别人的路径）、HOME / PWD / TMPDIR / XDG_* 落在 `/tmp/claude-名字/`、
  `~/.claudesec/work/名字/` 下面——这些算「确定」。`/tmp/名字/` 下的（grpscroll 那天就是）和它在跑期间被 init / systemd 收养的
  headless 浏览器只算「可能」：显示、告警，不拦、不杀。docker 容器：label `claudesec.worker=名字`、label 值或挂载在那两个目录下；
  名字（`名字`、`名字-*`、`claude-名字*` 等）只在容器建于 worker 开始之后才算，免得把用户自己的同名容器当成它的。
- 永远不算：还在某个 tmux 窗格或 Claude Code 会话进程树里的（那是谁的活儿还在跑），和这条命令自己及其上级。
- ssh ControlMaster（进程名 `ssh: <path> [mux]`）不算残留：本机 ~/.ssh/config 是 ControlMaster auto + ControlPersist yes，
  worker 第一次 ssh 某台机器就会留一个，之后本机所有会话 ssh 那台都共用它（11-10 subproxy 因此 shelve 被拒，edgerelay 的 3 个被报）。
  不拦 shelve / close（`detached_jobs` 也跳过），不告警，`claudesec leftovers` 里列成「可能」并注明是共用的 ssh 连接，--kill 不动。
  worker 自己开的隧道（`ssh -N -L …`）、自己指定 -S 的 master 仍按原规则算。
- shelve 有确定的残留就拒绝（--force 过；秘书退出、换模型时的 shelve 不查）。close 先查：有确定的就拒绝，提示叫 worker 自己清掉、
  汇报写清了什么；`--kill-leftovers`（用户或秘书明确要杀时）停掉确定的，`--force` 留着只关窗口；关掉窗口后再查一遍，还剩的打印出来。
  archive 发现残留打一行提醒。worker.md 要求 DONE 前清掉并在汇报里写明，临时目录用 `/tmp/claude-名字/`、容器加 label。
- watchdog：提醒检查器每 10 分钟 `check_leftovers`，对注册表、workers/、work/ 里出现过、现在不在跑的每个名字查一遍，再加上
  没对上 worker、早于所有在跑 worker 启动的孤儿 headless 浏览器；新发现的发「[残留]」告警，每个进程 / 容器只报一次（`leftovers.json`）。
- 不自动杀：杀不杀由用户定，秘书照告警里的命令做。
- 任务书不上命令行：原来 worker 的第一条消息用 `"$(cat initial.md)"` 整份放进 agent 的参数，同一天 `pkill -f claude-modelaudit`
  （本意是清那组 Chrome）把任务书里写着这个路径的 claudesec worker 也杀了，ps 里也能看到每份任务书全文。现在 Claude Code 收到的是
  `@…/initial.md` 加一句说明（Claude Code 把文件内容附在这条消息里，不用 Read、不弹权限，手试过交互模式），Codex、Cursor 收到
  「先读 …/initial.md」；文件内容不变（tests/test_task_off_argv.py）。

已验证（单测 tests/test_leftovers.py）：env -i 起的真进程按 cwd 认出并能停掉；各种标记；别的 worker 的目录、长文本里提到的路径、
别的会话 id、活着的进程树都不算；/tmp/名字 和孤儿浏览器只算可能；容器的 label、挂载、名字和「早于 worker 的同名容器不算」；
close 拒绝 / --force / --kill-leftovers / 只有不确定的照关；shelve 拒绝、退出时不拦；watchdog 只报一次、不报在跑的 worker、
报已关闭 worker 的和没人管的浏览器。手跑（只读）：真机上认出 edgerelay、subproxy 留下的 ssh ControlMaster，grpscroll 的两组
headless Chrome（各约 750MB，记为「可能」），rcqueue 在跑所以它的 docker 容器不报，用户自己的 Chrome、kitty、容器都没误判。

### 闲置时主动问（`idle_ask_minutes`、`claudesec dnd`）

用户 2026-10-30：「不要再让我催你了，如果窗口闲置超过 5min，就把需要我处理的事情问我」。提醒检查器（每 15 秒）里的 `check_idle`：
- 闲置：Claude Code 自己的 sessions/<pid>.json 里秘书会话 `status` 是 `idle`，`statusUpdatedAt` 起算。用户说话、worker 消息、
  告警、叫醒它的这次提醒都会让它忙一轮、把时间往后推；Esc 打断（不跑 Stop hook）也一样。选择框开着时不是 idle。
  没有自己写的忙 / 闲标记：那样 Esc 打断的那轮会让标记永远停在「忙」，告警监听 24 小时一次的重挂也要特判。
- 有事：决策队列「待问」「待答」里有编号的条目，或者待办事项里没做完的。「搁置」「记录」不算。还有没送出的告警时不叫，那些会先叫醒它。
- 退避：`idle_ask_minutes` 默认 `[5, 15, 30]`，第 k 次提醒要闲置满第 k 个数，用完就不再叫。次数记在 `idle-nudges.json`，
  连同当时的条目编号；用户说话（secretary-prompt 见到用户自己的话）删掉它，出现新编号也从头算。`[]` 关掉。
- agy 秘书下「用户说话」要认准：`PreInvocation` 的 `lastUserInput` 是会话里**最近一条**用户消息，`claudesec watch`
  送一条 `[闲置]` 叫起的轮次里它还是用户上一句，照它算就是「用户又说话了」，于是每轮都把 `idle-nudges.json` 删掉、
  退避回到 5 分钟（12-07 10:39 与 10:45 连叫两次 5 分钟，#116 还在等）。判定改用（`agy_user_turn`）：
  1. **字数变了**：只有用户本人会写 `lastUserInput`，watch 叫起 / worker 汇报叫起 / claudesec 打进来的补挂行都重复上一轮。
     存的是全文 sha256（`last_user_hash`）—— 存 500 字前缀再跟全文比，超过 500 字的消息之后每一轮都会误判（rvp16）。
  2. **同一句再发一遍**：agy 只在用户真发消息时写一条 `USER_INPUT`，后台命令结束 / 补挂行 / 定时器都不写。所以比
     transcript 最新 `USER_INPUT` 的 `step_index`：步号比记录的大、且该步文字与 `lastUserInput` 一致，才算第二条消息。
     步号连同会话 `last_user_conv` 一起存：换会话后步号从 1 重计，留着旧会话的大步号会漏判（rvp16）。
  3. **transcript 慢半拍**：勾子读的时候步号可能还没落盘。这时把 hash 记进 `user_pending`，同一轮后续 `PreInvocation`
     和 `Stop` 用 `agy_settle_user_step()` 把随后出现的相符步号补记下来，下一轮 watch 就不会把这次落盘当成用户又来了一句（rvp16）。
  两者都没法判断时（老版本 agy、transcript 还没落盘、同一句且步号未落盘）保守判「不是用户发言」：宁可少重置一次，
  也不误重置。`user-turn`（能否弹选择框）用同一个判断。
- 「别打扰我」：`claudesec dnd on` 写 `dnd`，有它就不叫；`dnd off` 删掉。以前「别打扰我」只是工作手册里的一句，没有状态。
- 提醒是一条「[闲置]」告警，经告警监听叫醒秘书；那一轮不是用户开的，选择框会被拒，所以工作手册写明用文字问。

已验证（单测 tests/test_idle.py）：闲置不够不叫、够了叫一次且不重复、退避到 15 分钟、三次后停、用户说话重置、新条目重置、
忙着 / 没在跑不叫、只有搁置不叫、dnd、`idle_ask_minutes: []`。agy 秘书下（tests/test_agy_events.py 的 IdleBackoff）：
watch 叫起的 [闲置] 轮次不算用户说话，退避照走到 15、30；用户新发一句（含同一句再发一遍）才重置；补挂行和 worker 汇报不算；
没有 transcript 时按字数判断；超过 500 字的长消息之后退避照常走；transcript 慢半拍时同一轮后续 PreInvocation / Stop 会补记步号，
后续 watch 不误重置；换会话后步号重计也不漏判；同一句且步号未落盘时保守不重置、落盘后也不重复计数；只有用户开的轮次才写 `user-turn`。

### 「待问」漏问（`ask_overdue_minutes`）

2026-11-30 17:4x #992 进了「待问」，用户当时在答别的几件，秘书想等答完再问，后来被一串 worker 汇报冲掉；其间响过几次 [闲置]，
秘书挑的都是「待答」或待办，没轮到 #992，直到用户问「992为什么不问我」。不靠秘书的记性：
- 每件进「待问」时记时间（queue-meta 的 `todo_at`，`queue add` 和 `queue move N todo` 都记；之前加的退回 `at` / `added`）。
- 秘书每一轮的 UserPromptSubmit（用户的话和 worker 汇报都走这里）里，等了超过 `ask_overdue_minutes`（默认 30）的那件中最久的，
  以「[漏问]」点名、写清等了多久；同一件每隔这么久最多提一次（`overdue-asks.json`），问了、移走、dnd、`0` 都不再提。
  「待答」里还有没回应的就不叫秘书插队，只叫它等那件回应了马上问。
- [闲置] 不再给编号让秘书挑：点名问哪一件（有「待答」先提它，同时点名超时的「待问」；没有就问超时最久的、否则最上面的；再没有就提醒一件待办）。
- `queue move` 把一件移出「待答」/「待问」、选择框答完一件，都打印「接着问用户：#N …」。
- 面板「待问」每件右边显示等了多久（`12m`、`2h`、`3d`），超时标黄。

已验证（单测 tests/test_unasked.py）：进待问记时、30 分钟前不提、worker 汇报那轮点名并写等待时长、一个间隔内不重复、过了再提、
「待答」在时的措辞、问了 / 移回 / dnd / 关掉后不提、移出待答提示下一件、选择框答完提示下一件、[闲置] 点名、面板时长和标黄、英文无中文。

### 秘书的选择框（AskUserQuestion）

用户 2026-10-30 定的（#312）：秘书可以用 Claude Code 的选择框问决策，用户按数字就答了。调查（10-30，2.1.314，101x41 窗格）：
框开着时秘书收不到 worker 的 SendMessage 和告警（排在 queued_command 里，答完一起到，不丢）；框里打的字被吞，数字直接选中；
Esc 结束整轮、不触发 PostToolUse。所以：
- 只在用户开的那一轮用：UserPromptSubmit（`secretary-prompt`）见到用户自己的话就写 `user-turn`，Stop（`secretary-stop`）删掉。
  PreToolUse（`secretary-ask`）没有它就拒，理由叫秘书 `queue add` 等下次。worker 消息和提醒带 NOT_USER 前缀，不写；
  asyncRewake 叫醒的那轮不经过用户的 UserPromptSubmit，前一轮的 Stop 已经删了。Esc 打断的那轮没有 Stop，标记留到下一轮结束，
  这个空子没堵：那时用户刚按过键，在场。
- 第一次用（没有 `ask-told`）拒一次，叫秘书先用文字说清框怎么用，再调；写下 `ask-told`，之后不拦。
- 同步 queue.md：header（或问题）里的 `#N`。PreToolUse 把待问 / 搁置 / 记录里的移到待答；PostToolUse（`secretary-answered`）
  见每个子问题的回答都是选项标签（multiSelect 逗号分开的也算）、没备注，就移到已处理，`--note "用户答：…"`；打了字、加了备注、
  没答完的留在待答。两种都用 additionalContext 告诉秘书，转「用户决策：」给 worker 仍是秘书的事。
- 没做：右侧面板标「等你选」（Notification hook 的 permission_prompt 能用）；远程控制 / 网页上框显不显示没验证。

已验证（单测 tests/test_ask.py）：用户开的那轮放行并移到待答、汇报叫醒的那轮和 Stop 之后拒、第一次拒一次、全选项移到已处理、
打字和备注留在待答、multiSelect。

### 运行中的 worker 切讨论模式（`claudesec discuss NAME on|off`）

讨论模式原来只能在 spawn 时用 `--discuss` 开。2026-11-04 review30 是普通 spawn 的 worker，任务却是在窗口里逐条问用户 30 个问题：
每轮停下等用户答，Stop hook 要它汇报、不认 PROGRESS，它只好每轮发 BLOCKED「等用户答第 N 条」，每条都叫醒秘书。
`claudesec discuss NAME on` 把注册表和 worker 目录里的 mode 改成 discuss：Stop hook（Claude Code 的和外部 agent 的）放行，
状态栏显示「讨论中」，DONE 时把用户切回秘书，wake 后仍是讨论模式；on 同时把用户切到它的窗口。`off` 改回 task。
worker 自己跑（worker 规则里写了：要在窗口里跟用户一问一答时先切），也可以秘书跑；秘书跑的话命令输出会提示用
SendMessage / `claudesec send` 告诉它，因为 worker 没有每轮注入的 hook，它自己不知道 mode 变了。
没用「PROGRESS 里写明在等用户就放行」：那要 Stop hook 去解析最近一条 PROGRESS 的文字，等用户这件事一轮轮持续，模式开关更直接。

已验证：单测 tests/test_discuss_switch.py（切前拦、切后放行、off 后又拦；DONE 切回秘书；自己切不提示告诉自己）。

### worker 改名（`claudesec rename OLD NEW`，2026-11-13）

用户要把讨论中的 talk 改叫 claude-mod-audit。光改 tmux 窗口名不够：名字还在注册表、`workers/<名字>/`、`reports/<名字>.log`、
定时任务的 target、决策队列和待办的 `[名字]` 标签里；Claude Code worker 的会话名就是 SendMessage 投递的地址。
在跑的进程身上也带着旧名，不重启改不掉：hook 命令（`hook worker-stop OLD`）、`--settings` / `--append-system-prompt-file`
指向 `workers/OLD/`、规则里的 `claudesec report OLD`、外部 agent 的 `CLAUDESEC_WORKER=OLD`。

做法：
- **会话名**：Claude Code（2.1.323 实测）的消息 socket（sessions/<pid>.json 的 messagingSocketPath，peers 投递 SendMessage 的那个）
  收 `{"type":"control","action":"rename","name":NEW,"session_id":…}`，会话原地改名，跟 /rename 一样（sessions 文件里 name、
  nameSource=peer、formerNames，状态栏，transcript 记 custom-title）。不往窗口里打 `/rename`：那会混进用户在输入框里打了一半的字，
  忙的时候还要排到这一轮之后。实测：输入框里没发出的字（含中文）原样还在；空闲、忙、有后台 shell 时都立刻生效，不打断这一轮。
  先发 peers 自己用的 auth 帧（token 在 sessions/<pid>.<hash>.key，Linux 上不强制）。会话改名失败就整个拒绝，别的都不动。
  所以不用重启，也就不必因为它在忙、有后台任务而拒绝。
- **在跑的进程**：旧名留作别名（注册表 `renamed: {OLD: NEW}`），`resolve()` 把它换成新名：`hook`、`report`、`discuss`、
  `delegate`（委托人和 --name）、`wait`、外部 agent 的 `CLAUDESEC_WORKER`。所以不用告诉 worker 它改名了。
  `workers/OLD/` 原地不动（进程的 settings、prompt、hook 里测的标记文件都按这个路径），`workers/NEW` 是指向它的软链；
  进程没了（shelve、close，或 wake / 换模型重新 prepare_worker）时 `settle_rename` 去掉别名、把目录真搬成 `workers/NEW/`，
  新进程的规则和 hook 都是新名。别名在的时候，OLD 这个名字不能再 spawn / adopt / 改给别人。连改两次（A→B→C）别名是 A→C；改回 A 别名就没了。
  不在跑的 worker 直接搬目录，不留别名。
- **注册表**：条目原位改键（状态表顺序不变），记 `renamed_from`；别的 worker 的 `delegated_by`、focus 跟着改。
- **tmux 窗口**：`rename-window`（按窗口 id，位置不动），并把这个窗口的 automatic-rename、allow-rename 关掉。
- **日志**：`reports/OLD.log` 改成 `NEW.log`。NEW 以前用过（有旧日志、旧目录）就像 spawn 复用名字一样挪到旁边加时间戳。
- **定时任务**：未到点、target 是 OLD 的改成 NEW；已发的、正文里提到的不改。
- **决策队列 / 待办**：只改未结分区（待问、待答、搁置、记录；待办）里打头是 `[OLD]` 的条目。已处理、已完成的不改：名字会复用，
  旧条目里的 `[OLD]` 可能是早先另一个同名 worker 的。不改的话，巡检会把 `[OLD]` 当成「标的 worker 已关闭」。
- **历史**：已归档的文件和 INDEX 行是当时的记录，不改。之后再 archive 还写进同一个文件（注册表的 archived 跟着走），
  frontmatter 写 `worker: NEW` 和 `renamed_from`，INDEX 那一行换成新名字。
- **残留**：它还按旧规则用 `/tmp/claude-OLD/`、容器 label `claudesec.worker=OLD`，所以 leftovers 把 renamed_from 里的旧名都算它的；
  旧名不再单独当一个「不在跑的 worker」去报残留。
- **外部 agent worker**（Codex、Cursor）：没有会话名这回事，注册表、窗口、目录、日志、别名照上面做，`CLAUDESEC_WORKER` 走别名。
- **报错**：OLD 不存在（已经改过名的提示现在叫什么）、NEW 不合 NAME_RE、是秘书的名字、已有 worker 叫 NEW、NEW 是别人在跑的进程的旧名、
  本机有别的活着的 Claude 会话叫 NEW（SendMessage 会分不清，Claude Code 也会给它改个带后缀的名）、Claude Code worker 窗口在
  但找不到它的活会话（还在启动）。

不改的：worker 的工作目录（默认 `work/OLD`，是进程的 cwd，搬了在跑的进程就断了）；stuck.json、runaway.json 这类告警去重记录
（最多再报一次）；plugin 自己 config 里按名字列的 worker（如 rc 的 `rc_workers`）；进度收件箱、告警里已经写下的旧名。

已验证：单测 tests/test_rename.py（在跑的 Claude worker：socket 帧、不发按键、注册表顺序、软链、日志、定时任务、标签只改未结的；
旧名的 hook / report 落到新名；shelve 后目录真搬、旧名可用；wake 后规则和 hook 是新名；连改两次和改回；不在跑的直接搬；
外部 agent；会话改名失败什么都不动；各种名字冲突；残留按旧名找；再 archive 的记录）。会话改名另用临时 Claude Code 会话手测过。

### 默认 agent 和模型（config `spawn_agent` / `spawn_model`，`review_agent` / `review_model`）

用户 2026-11-11：「以后派任务，只用 ttadk claude + deepseek-v4.1-flash 模型」。`spawn` 不带 `--agent` 时用 `spawn_agent`，
模型用 `spawn_model`（没设就是那个 agent 自己的默认）；都没设还是 Claude Code + `worker_model`。`--model` 给的是 Claude 的模型
（网关的，或带 `[1m]`）时仍走 Claude Code，因为那是秘书点名要的，ttadk 端点不一定有。`--agent` 点名的照旧，不受这项影响。
`claudesec review` 用 `review_agent` / `review_model`，没设就跟 `spawn` 不带 `--agent` 一样。

2026-12-01 起默认值是用户的三条派活分法：`spawn_agent`/`spawn_model` = `ttadk`/`deepseek-v4.1-flash`（需要多次交互的活），
`worker_model` = `claude-sonnet-5-5`（ttadk 没 token 时的兜底），Cursor + Gemini 和 ferry 的默认值见「新 token 源：Ferry」一节。
配置的 agent 在这台机器上不可用时 `spawn` 退回普通 Claude Code，而不是报错。

### 换模型时换 agent、effort、wake 不卡 stdin（2026-11-12）

用户要「重启当前所有 workers 用 opus5.5 模型 high effort」，秘书碰到三处：
- `claudesec model X claude-opus-5-5` 对跑 ttadk + deepseek 的 worker 无效：wake 按 registry 里旧的 agent 和模型算，照样起
  `ttadk claude --model claude-opus-5-5`，ttadk 报 E_INVALID_MODEL，留下死窗口。现在 `wake --model` / `model` 用 agent_for_model：
  Claude Code 的对话（直接跑的，或经 `ttadk claude`，两者读同一份 transcript）按新模型换，Claude 的模型走 Claude Code，只有 ttadk
  有的走 `ttadk claude`，并写回 registry 的 agent / runtime。Codex 的对话不能换到 Claude 模型，直接拒。wake 失败时关掉它开的窗口，
  最后一屏放进报错里。
- `claudesec wake X` 不带 heredoc 时，秘书 Bash 的 stdin 是个 socket，read 一直等。stdin_text：socket 上 1 秒没东西就当没有；
  管道和文件照常读到底。
- `--effort`（spawn / wake / model）传给 `claude --effort`，记在 registry 的 effort，以后 wake 沿用。没给就是 Claude Code 自己的
  （用户 settings 的 modelSettings.<id>.effortLevel）。外部 agent 不接。

没做：--rc 的会话每次起都弹「Loading development channels」确认框。想在 rc 插件里自动答，被 Claude Code 的权限分类器以
「Security Weaken」拦了：那是 Claude Code 自己的安全确认，要不要自动点由用户定。

### 「[收尾]」

`claudesec status` 和进度面板给 DONE 超过一小时、队列待问 / 待答里没有带它标签（`[名字]`）的事的 worker 标「[收尾]」，
秘书一眼看到去 close / shelve（review-1111 提的：DONE 后窗口挂着没人收）。委托来的不标，claudesec 自己归档。最后一轮结束时还有后台命令或定时 prompt 在跑的不标（Claude Code 的 Stop 输入里的
`background_tasks` / `session_crons`）：oncall 这种靠后台轮询过一会儿叫醒自己的，DONE 只是这一轮的。

### 1M 上下文（模型名带 `[1m]`）

模型名以 `[1m]` 结尾（`claude-opus-5-5[1m]`、`opus[1m]`）的 Claude Code worker，claudesec 在它的 settings.json 里写
`modelSettings.<模型 id>.autoCompactWindow: 1000000`。经网关（ANTHROPIC_BASE_URL）跑时 Claude Code 丢掉 `[1m]`，上下文大小
只看这项设置；用户自己的 settings 可能把它设成 200k（2026-11-03：`claudesec model denoise 'opus[1m]'` 后 /context 仍是 200k，
原因是用户生效的 settings 里 `claude-opus-5-5` 钉了 `autoCompactWindow: 200000`）。`--settings` 按键合并，worker 的这项盖过用户的，
用户自己的会话不变。别名按 `ANTHROPIC_DEFAULT_<别名>_MODEL`，没设就按内置表（opus → claude-opus-5-5 等）。不带 `[1m]` 的不写，
沿用用户设置。spawn、wake、`claudesec model` 都走同一个命令，所以换模型、唤醒后也生效；秘书自己不走这里。

已验证：单测 tests/test_context_window.py；隔离环境起 `claude-opus-5-5[1m]` worker，/context 显示 `33.9k/1m tokens`；
网关上一次约 97 万 token 输入的请求正常返回（$7.76）。

### agent 适配层（`agents/*.py`）

用户 2026-10-30 定的（#304/#305）：调本地 agent 要有统一的接入标准，接一个新的要简单；本机专有的（ttadk）也放进仓库，
用 config 开关。做法：
- `bin/claudesec` 里一个 `Agent` 基类和注册表 `AGENTS`，内置 `ClaudeCode`。别的 agent 各一个文件 `agents/<名字>.py`，
  启动时按文件名顺序 exec 进 claudesec 的全局命名空间（`load_agents()`），用 `@register_agent` 注册。现在有
  cursor.py、codex.py、ttadk.py（ttadk 用到 codex.py 的类，所以靠文件名顺序）。怎么加一个见 `agents/README.md`。
- 适配器管：可用性（命令、登录、config 开关）、启动 / resume 的命令行、启动时的对话框、resume 后怎么算起来了、
  interrupt 发什么键、会话还在不在、目录搬了会话跟着搬、全局 hooks 文件、hook 载荷怎么读怎么回。注册表、汇报、委托、
  shelve / wake、告警这些流程只认适配器，不再按 agent 名分支。
- hook 统一成 `claudesec hook agent-start|agent-prompt|agent-stop <协议>`，协议是 `cursor` 或 `codex`（ttadk 的 Codex
  用 codex 协议）。stop 的逻辑只有一份：打断标记、出错、补发汇报的提醒（Cursor 3 次、Codex 1 次，`nags`）、
  催够了告警、委托的 DONE 归档。旧名字（`cursor-session-start` 等，窗口里已经跑着的和旧 hooks.json 还在调）留作别名；
  下次开 Cursor worker 时 hooks.json 改写成新名字（先备份）。
- 注册表 `agent` 是 agent 名；会跑别的 agent 的（ttadk）再记 `runtime`（`codex` / `claude`），以后换模型也不换 runtime，
  因为会话属于那个 CLI。旧记录：`agent: "claude"` 加非 Claude 模型的、`agent: "codex"` 没有 runtime 的，都按 ttadk 处理
  （当时就是经 ttadk 跑的）。
- 测试里每个适配器的 hooks 文件都改到临时目录（`tests/test_external_sessions.load`）：之前测 Cursor worker 的
  prepare_worker 会改用户真的 `~/.cursor/hooks.json`，指到测试用的 worktree。

### Cursor worker（`spawn --agent cursor`）

跑的是 Cursor 的 `agent` CLI。Claude Code 那一套它都没有：没有按会话装的 hook（`--settings`）、没有
`--append-system-prompt`、没有 SendMessage、没有 sessions/<pid>.json。对应的做法：
- hook 只能装在全局 `~/.cursor/hooks.json`。spawn / wake 时 claudesec 把自己的三条（sessionStart、
  beforeSubmitPrompt、stop）写进去，其他条目不动，文件有变化就先备份成 `hooks.json.bak-claudesec-<时间>`。
  每条都是 `[ -z "$CLAUDESEC_WORKER" ] || claudesec hook agent-… cursor`：只有 worker 命令设了这个变量
  （hook 进程会继承 agent 的环境，已验证），用户别的 Cursor 会话里什么都不做。
- 规则：sessionStart 返回 `additional_context`（prompts/worker-external.md）。只在新会话触发；`--resume` 不触发，
  但第一次注入的内容留在会话里。会话 id 也由 sessionStart 回写。
- 汇报：worker 用 shell 跑 `claudesec report NAME`，记日志、注册表后经通知通道（alerts/ + 秘书的 watcher）叫醒秘书，
  正文以「（通知）Cursor worker 的汇报」开头。
- subagent：Cursor 的 subagent（Task 工具）继承 worker 的环境变量和规则，会自己跑 `claudesec report`（实际发生过：
  四个并行 subagent 各报一条 DONE，委托人的 wait 拿到的是 subagent 的 DONE，`finish` 标记还会让 worker 没写完就被
  归档关掉）。Cursor 给每个 shell 设 `CURSOR_CONVERSATION_ID`：worker 本人的等于 sessionStart 记下的会话 id，
  subagent 的是它自己的会话 id（已验证）。`report` 见到不一致就拒收，原文记成 `subagent-report-refused`，
  不进注册表、不叫醒谁。Cursor 2026.10 的 CLI 不触发 subagentStart / subagentStop，所以不靠它们。
- 秘书 → worker：`claudesec send`，tmux 粘贴（bracketed paste，多行算一条）+ 回车。它在忙时消息进 Cursor 的队列，
  这一轮结束后执行。
- 忙/闲：beforeSubmitPrompt 写 busy 标记，stop 清掉。没汇报就停下：stop 返回 `followup_message` 让它补发，
  最多 3 次，再不发就告警。stop 的 status 为 error 时记「API 出错」并告警；但 `claudesec interrupt`（Ctrl+C）
  打断的那一轮也报 error，所以 interrupt 先写标记，30 秒内的非 completed 结束都当作打断。
  已经发过最终汇报（DONE / FAILED / BLOCKED / NEED_DECISION）之后这一轮才以 error 结束的，算正常结束：不改状态、不告警，
  委托来的 DONE 照常归档关窗（实际发生过：开完 MR、报完 DONE，收尾那几句话撞上「Server error」，worker 被标成 API 出错留着没关）。
- shelve / wake：会话在 `~/.cursor/chats/*/<chatId>` 就算还在；wake 用 `agent --resume <chatId>`，
  因为不触发 sessionStart，确认方式是 agent 画出界面并且活过 5 秒。没有 adopt。
- 传输：agent 默认用 HTTP/2 连 agentn.us.api5.cursor.sh，本机（疑似 CorpLink 网关）会卡在「Connection stalled」，
  所以 `~/.cursor/cli-config.json` 要开 `network.useHttp1ForAgent`。不要改用 CURSOR_CONFIG_DIR：那样读不到
  `~/.cursor/hooks.json`，hook 全部失效。spawn / wake Cursor worker 时会检查这一项，没开就打 WARNING，
  说明后果和改法，但不替用户改文件，worker 照样开。只在 macOS 上检查：devbox（Linux）走 HTTP/2 正常。
- Linux（devbox，10-22 试跑）：要 tmux ≥ 3.1（`set-option -p`、`split-window -l N%`；Debian 10 的 apt 只有 2.8，
  devbox 上自编 3.5a 装在 `~/.local`）、Python ≥ 3.8（系统 python3 是 3.7，claudesec 开头就拒绝并说明）。
  git 2.30 没有 `rev-parse --path-format`，所以 `--git-common-dir` 自己按 cwd 解析。Cursor 的
  `approvalMode` 是用户的设置：不是 unrestricted 时，worker 运行 `claudesec report` 会停在「Not in allowlist」上。
- 模型：HTTP/1 下 Grok 4.7 仍每轮以「Server error」结束（交互、-p 都复现），stop 拿到 status=error；Auto 落到 Grok 4.7
  时也一样。默认 `cursor_worker_model: "gpt-5.6-sol[context=1m,reasoning=high,fast=false]"`（GPT-5.6 Sol 1M High，用户 10-22 指定；HTTP/1 下交互 worker 和 -p 都跑通过一轮）。
  不能写 `gpt-5.6-sol-high`：`--list-models` 把它标成「1M High」，实际跑的是 272K（窗口底栏「GPT-5.6 Sol 272K High」）。
  完整的 variant 串才是 1M，参数顺序也得照这个写，换顺序或多加参数会报「Cannot use this model」。agent 每次启动都会把选中的
  模型和参数写回 `~/.cursor/cli-config.json` 的 `model` / `modelParameters`，这是 Cursor 自己的行为，不是 claudesec 改的。
  之前默认 gemini-4-argon-high（本账号可用模型里 CursorBench 4.0 分最高），也能用。
- 模型校验（12-01）：config 写成 `gemini-4-neon[context=1m,effort=high]`，agent 拒（参数名是 `reasoning_effort`），
  cursor-launch 拒两次后兜底到 gpt-5.6-sol-high，两个 worker 跑了一天 GPT 没人发现。现在 spawn / wake / model 起 Cursor
  worker 前先校验：在 `agent --list-models`（缓存一小时，`cursor-models.json`）里的 ID 直接过；不在的用
  `agent -p --output-format stream-json` 试一下，第一行要么是 init（带解析出的显示名，如「Gemini 4 Neon 1M High」，
  记进 `cursor-model-probes.json` 一天），要么是「Cannot use this model」，读完就杀，不跑模型回合。拒了隔 3 秒再试一次
  （agent 偶尔会拒一个一分钟后又认的串），还拒就报错，给 difflib 最接近的 ID 和同族试过能用的带参写法。查不了（列表读不到、
  试探超时）只警告不拦。兜底本身照旧留着（偶发拒绝），但现在会发「[模型兜底]」告警。`claudesec status` 读 Cursor 窗口底栏
  第一段（`Gemini 4 Neon 300K High · MAX · 57.9%`）当模型列；跟请求的显示名（去掉 300K / 1M 这类上下文大小后）不一样就标 ⚠
  并在表下说怎么换。

已验证（真机，Cursor agent 2026.10.19-6bbf2c4，临时 CLAUDESEC_HOME）：spawn → PROGRESS、DONE 经告警送达、注册表更新；
send 后它不汇报 → stop 的 followup 催出 DONE；忙时 shelve 被拒，闲时 shelve → wake 带指令 → 同一个会话 id
接着回复并汇报；窗口被杀后 `lifecycle wake-all` 静默恢复；interrupt 打断 shell 命令后状态不变、不告警；
没有 CLAUDESEC_WORKER 的普通 Cursor 会话照常跑完，hook 无输出、注册表不变。

### Codex worker（`spawn --agent codex`，或 `--agent ttadk` 加 gpt-* 模型）

用户 2026-10-30 要的：用 `ttadk codex` 跑 gpt-6.1-sol，跟 Cursor 一样接独立的活。取舍是用户定的：不沙箱、从不询问
（`codex_args` 默认 `--dangerously-bypass-approvals-and-sandbox`，可在 config 里换），信任目录由 claudesec 自动答，
delegate 默认用它。同一天拆成两个 agent：`codex` 直接跑 codex CLI，用它自己的登录（auth.json、`OPENAI_API_KEY`、
或 config.toml 的 `model_provider`），模型默认用 codex 自己的；`ttadk` 经 ttadk 跑。
- 启动：`CLAUDESEC_WORKER=… CLAUDESEC_HOME=… ttadk codex --mode ttadk-only -m <模型> --skip-check -- -c
  check_for_update_on_startup=false -c notice.hide_full_access_warning=true <codex_args> [resume <id>] "<首条消息>"`
  （直接跑的是 `codex [-m <模型>] -c …`）。经 ttadk 时不带 `--mode ttadk-only` 可能要登 ChatGPT；更新提示框会挡住启动，
  用参数关掉。`resume` 之后不能再跟选项。
- hook 装在全局 `~/.codex/hooks.json`（或 `$CODEX_HOME`），每条前面是 `[ -z "${CLAUDESEC_WORKER:-}" ] ||`，
  改之前写 `hooks.json.bak-claudesec-<时间戳>`。三条：SessionStart 记 session id、把 prompt.md 作为 additionalContext
  交给它（`additionalContextLimit: 0`，否则只给预览；37K 字符实测全量送达）；UserPromptSubmit 记 busy；Stop 跟 Claude Code
  一样能 block：`{"decision":"block","reason":…}` 让这一轮接着做，催一次（`stop_hook_active`）后不再催，写
  `ended-unreported`，没人等的告诉秘书。
- hook 新装或改过后，codex 启动时弹「Hooks need review」：只能用户在那个窗口选「2. Trust all and continue」，信任记在
  config.toml 的 trusted_hash。claudesec 不答（也不用 `--dangerously-bypass-hook-trust`）：信不信任 hook 是用户的事。
  spawn / wake 报 STUCK ON A DIALOG 并带一行说明。
- 自动答的对话框：「Do you trust the contents of this directory?」选 1；从别的目录 resume 时「Choose working directory
  to resume this session」选 2（窗口所在的目录，是 wake 选的）。
- SessionStart 只跟着第一条提示触发：resume 不带提示就什么都不触发，所以 wake 看屏幕判断起来没有：新会话有
  「OpenAI Codex (v…」的框，resume 的没有，只有输入框下面「gpt-6.1-sol default · ~/目录」这一行。
- interrupt 发 Esc：屏幕上「■ Conversation interrupted」，不触发 Stop，所以 cmd_interrupt 自己清 busy、写 ended-unreported。
- send 在它忙时，消息插进正在跑的这一轮（Cursor 是排队到这一轮结束）。
- 不 nice（Cursor 那样的 CPU 限制没给 Codex 加）；看不到花费（不能 --budget）；一轮以 API 错误结束能不能看出来没验证过。
- 汇报、日志、委托、归档、shelve / wake 都走 Cursor 那一套（适配器的 `external`）。

### 非 Claude 模型的 Claude worker（`spawn --agent ttadk --model deepseek-…`）

ttadk 的模型不是 gpt-* / o<N>-* / codex-* 的，跑 Claude Code：
worker 用 `ttadk claude -m <模型> --skip-check -- <原来的 claude 参数>` 启动。`spawn --agent claude` 加只有 ttadk 才有的模型名
（`ttadk_model()`：`deepseek-v4-pro-0813`、`glm-5.3`、`gpt-6.1-sol` 等）拒绝，提示改用 `--agent ttadk`；
网关（`ANTHROPIC_BASE_URL`）直供的非 Claude 模型（`GATEWAY_MODEL`：`gemini-*`、`gpt-5*`、`grok-*`、`kimi-*`、`glm-5p3`、`composer-*`、`deepseek-v4-pro` 等，以及任何以 `[1m]` 结尾的模型）不算，`claude --model` 直接跑
（2026-11-08 实测：`gemini-4-argon`、`gemini-3.8-flash`、`gpt-5.6-sol`、`grok-4.7`、`kimi-k3`、`glm-5p3`、`composer-2.5-fast`、`deepseek-v4-pro[1m]` 都通，`deepseek-v4-pro-0813` 网关说没有）。ttadk 把它的端点 env 合进我们的
`--settings`，hook、规则、汇报都跟普通 worker 一样（插件看 `who["agent"]` 是 `"ttadk"` 还是 `"claude"`）。
deepseek-v4-pro-0813 实测：auto 权限模式下 Bash、写文件都能跑，SessionStart hook 记下了 session。

已验证（真机，codex 0.147.0、ttadk 1.0.36，临时 CLAUDESEC_HOME 和 CODEX_HOME，`codex_args` 换成 workspace-write 沙箱）：
delegate → hooks review 对话框被识别 → 信任后 PROGRESS、DONE 经 wait 拿到；归档关窗后同名再 delegate → resume 原会话接着做；
十几秒就交差的活（spawn 还在等对话框时就已归档关窗）不再误报「exited right away」；spawn → 忙时 send 插进这一轮、DONE 带上；
interrupt → busy 清掉；shelve → wake 恢复同一个会话并汇报。不汇报就停下的那条路只有单测：模型总是先照规则汇报了。

未验证（需要用户真用时观察）：
- 秘书 `/compact` 后靠注入的状态接上在跑的 worker
- 秘书的判断质量：分类、路由、升级门槛、推送克制——这部分只能靠 3.6 的进化机制迭代

### 委托链路的四处补丁（2026-11-28，hosted2 一夜的问题）

- 汇报类型只取 TYPE 开头的词：`TYPE: DONE. 正文…` 原先被当成类型 "DONE."、不算最终汇报，hosted2 每轮都被 Stop hook 拦一次；
  wait、归档同用 report_type()。
- Claude Code worker 压缩上下文后（SessionStart source=compact），hook 注入任务书和规则路径、24 小时内或仍在跑的委托
  （状态、最终汇报原文，前 1000 字）、最近 4 条往来；并告诉秘书（委托出去的和讨论模式的不告诉）。起因：hosted2 96.8 万 token
  的对话压缩后摘要只剩「(No earlier conversation.)」，交回的结果和报告路径都不知道了。摘要为什么是空的不在 claudesec 里。
- `wait` 交出结果时在 delegation.json 记 delivered_at。委托方这一轮若死于 API 错误（StopFailure），而结果是它上一次正常
  结束之后（last-stop.json 的修改时间）才交出的，给秘书的告警里点名这几件，让秘书叫它先看 log。错误文字取 error_details，
  没有就取 last_assistant_message：StopFailure 的 error 只是分类，代理的 402 就只有 "unknown"。
- delegate 被拒（任何 NOT DELEGATED 退出）写 workers/<名字>/delegation-refused.json，提示里加「什么都没派出去，不要 wait」；
  之后对这个名字跑 wait，直接说明几点被拒、为什么。比上一次委托新的拒绝会盖过旧结果，不会把同名旧委托的 DONE 当成这次的。
  并发满时仍然拒绝，不排队。

已验证：单测 tests/test_delegate_chain.py；对真实状态目录只读跑了 after_compact('hosted2')（7.5k 字，6 件委托）。
hook 每次现跑 claudesec，在跑的 worker 不用重启；提示词没改。

## 额度（budget，2026-10-26）

方案见 history/2026-10/2026-10-26-budget.md。记账：usage.json 按「本地小时|模型|速度」分桶，记输入、缓存写 5m、缓存写 1h、
缓存读、输出；`claudesec cost` 按单价表（PRICES，官方定价页核对，config.json 的 prices 可覆盖）折算，未计价的模型不算 0。
预算窗口 budget.json：开始、截止、可选金额。Claude Code worker 每次工具调用前过 PreToolUse 检查（没设预算时只是一次文件测试）：
剩 15%（时间或金额，取先到的）时用 additionalContext 提示收尾，每个窗口一次；到点冻结，拒绝除 SendMessage / ToolSearch 外的所有
工具调用，要求发 BLOCKED（ToolSearch 放行是因为 SendMessage 可能要先加载，实测过）。冻结期间 spawn、wake（quiet 的除外）、delegate
拒绝。`--add` / 新的 `--until` / `--off` 解冻；`--from` 预约的窗口由提醒检查器到点打开。解冻后 claudesec 把「预算已恢复，继续」
粘贴进每个被冻结的 worker 窗口，并告诉秘书。已经在跑的 worker 要等下次 spawn / wake 才有这个 hook。Cursor 不管。

失控告警：提醒检查器（跟着秘书跑）每 5 分钟看一次没有自己额度的 Claude Code worker：预算窗口有金额上限时，这个窗口里花了超过上限的
`runaway_pool_share`（默认 30%）；或者上次汇报已经超过 `runaway_quiet_minutes`（默认 60）分钟、之后花了超过 `runaway_usd`（默认 $20）。
各告警一次（runaway.json 记着），告诉秘书去 peek，要不要收尾或设额度问用户。阈值都在 config.json 里可改。

### 秘书的对话变成 Claude Code 后台 job（2026-12-03，「每天早上多一个同名 secretary」）

- 现象：11-28、11-29、11-30、12-02 每次换秘书会话（多是 08:00 定时任务 r130 叫秘书跑 `claudesec start --new -d`）后，新秘书叫
  `secretary-<随机词>`，旧的还挂着叫 secretary；用户早上打开就看到两个。`claude agents` 里到现在还列着一个 blocked 的「secretary」（job 9a502c7d）。
- 根因：11-29 秘书 pane 里的会话被转成了 Claude Code 的后台 job（transcript 里 `continued-in` 9a502c7d，job 的 respawnFlags 带着
  secretary-settings.json）。job 由 Claude Code 的 daemon 托管，pane 里只剩挂在它上面的前台客户端。`start --new` / `--restart` 只
  respawn pane，杀的是客户端，job 照跑、占着名字，worker 发给 secretary 的消息也进它；新秘书起来时名字被占，Claude Code 给它加了后缀。
  12-02 新秘书一整天没收到消息、没写 transcript，12-03 启动时 secretary.session 指着它，报「cannot read secretary transcript」，用户只好 --new。
- 修法：`claudesec run`（新秘书 pane 里那个）在起 claude 之前，找出 respawnFlags 带本目录 secretary-settings.json 的 job（`secretary_jobs`），
  `claude stop <id>`（直接杀会被 daemon 拉起）再 `claude rm <id>`（从列表里拿掉；对话保留，`--resume` 照样能接）；写进 lifecycle.log。
  stop 了宿主还活着的，`refuse_secretary_conflicts` 按 jobId 认出来，拒绝启动。`claudesec start` 不动 job，也不因它拒绝：
  它可能正跑在那个 job 的 Bash 里，先停 job 就把自己杀了，pane 都来不及 respawn。只看 respawnFlags 里的 settings 文件，
  别人的、只是也叫 secretary 的 job 不碰。
- 12-03 补：合进 main 后秘书重启两次，9a502c7d 都没清掉，每次启动打一行「the secretary's conversation was also running as … job」，
  stop、rm 都 exit 1「the background service may be restarting」。原因：Claude Code 的 daemon 按需启动、没客户端没后台会话就自己退出；
  daemon 不在时 `claude stop` 没法确认一个没有宿主、状态还是 blocked 的 job 已经停了，就报失败，`claude rm` 先 stop 也一样。
  现在有要清的 job 时先 `ensure_claude_daemon`（`claude daemon status` 不通就 `claude daemon run` 拉起来，等它应答），再 stop、rm；
  daemon 在时 stop 一个它不托管的 job 直接算停了。清不掉时那行提示照实说「could NOT retire it」并给出手动命令，不再说已清掉。
- 还有一层：0f90605 给秘书的 claude 设了 CLAUDE_CODE_DISABLE_AGENT_VIEW=1，秘书跑的每个 shell 都继承，这个变量下 `claude stop` / `rm`
  直接拒绝（「'stop' is disabled by CLAUDE_CODE_DISABLE_AGENT_VIEW」，用户 12-03 在秘书窗口手动跑时撞上）。从秘书 Bash 起的 claudesec
  （`start --restart`、`adopt`）也带着它。claudesec 调 stop / rm 时用 `bg_cli_env()` 去掉这个变量。变量本身留在秘书进程上：
  它只挡 agents view 相关的子命令，claudesec 自己的调用已经去掉，没必要为它改秘书的启动方式。
- 为什么会被转到后台：Claude Code 2.1.329 里，输入框为空时按 ←（全局选项 leftArrowOpensAgents，默认开）会打开 agents 视图并把当前会话
  转成后台 job；Ctrl+B 绑定 task:background（本机 tmux 前缀是 Ctrl+A，Ctrl+B 直达 Claude Code）。11-28 17:35（跑工具时，「Backgrounding
  after the current tool finishes…」）、11-28 18:23、11-29 13:30、11-30 09:34 各一次，都是秘书窗口里的按键，claudesec 不发这两个键。
- 根治：秘书的 settings 加 `"disableAgentView": true`，claude 进程环境再带 `CLAUDE_CODE_DISABLE_AGENT_VIEW=1`，只关秘书一个会话的
  agents 视图，不动全局选项（那会影响所有会话）。手试过（v2.1.329，私有 tmux）：带这个设置按 ← 无反应、不生成 job；不带的对照按一次 ←
  就进了 agents 视图、生成了后台 job（试完 `claude stop` + `claude rm` 清掉）。
- 测试：tests/test_secretary_bg_job.py。

### 委托先信任目录；spawn --dir 要已存在（2026-12-02，复盘 review-1202）

- 12-01 prmerge2、cfrouter 委托出去的 Claude Code 都停在「Is this a project you trust?」上（如 /tmp/claude-prmerge2/master-ro）。
  现在 `delegate` 起会话前（新起和恢复归档的都算）先在 Claude Code 的配置（`$CLAUDE_CONFIG_DIR/.claude.json`，没设就是 `~/.claude.json`）
  里给这个目录写 `projects[目录].hasTrustDialogAccepted = true`：只改这一个键，先占 `<文件>.lock` 目录锁、写临时文件再 rename、保留权限；
  锁 3 秒拿不到、文件不在或坏了就不写，照旧弹框。只信任委托方自己的目录：它的 dir 或其下、`/tmp/claude-<委托方>/`、`work/<委托方>/`，
  家目录本身和别处不碰，留给用户。只对 Claude Code（ttadk、ferry 等有自己的配置目录，不在此列；Codex 的信任框本来就由 claudesec 答）。
  手试过（v2.1.329）：写了键的目录直接进输入框，对照目录弹信任框。
- 11-30 useregress：`spawn --dir` 指向不存在的目录，tmux 把窗口开在家目录，卡在家目录的信任框上。现在直接报错，不自动建
  （拼错的路径不该变成一个新目录），提示先建好或不传 --dir 用 `work/<名字>/`。delegate、wake --dir 本来就查。
- 测试：tests/test_delegate_trust.py；测试里的 `claude_json` 指到临时目录，不碰真配置。

### agy 会话靠后台监听收消息，不靠往窗口里粘贴（2026-12-04）

- 起因：agy 没有 asyncRewake hook，以前只能往它的 tmux 窗口里贴字：秘书的告警由 `claudesec run`
  的线程贴，`claudesec send` 给 agy worker 的消息也是贴。贴只在它正好停在空提示符时成立，且所有东西都顶着同一个开头。
- 机制：每条告警 / 汇报 / 发给 agy worker 的消息记成一个事件文件（`events/NNNNNN.json`，带指纹去重），agy 自己在后台挂
  `claudesec watch`：阻塞到有一条未读，打印那一条就退出，agy 拿这个后台命令的输出唤醒会话。打印时用的是和 Claude Code
  秘书一批一样的前缀（`[claudesec 异常]` 出了事，`[claudesec 通知]` 例行消息，都走 `alert_kind`）。秘书在 `HOME/events/`，
  worker 在 `workers/<名字>/events/`（跟着名字走，名字重用前清空）。事件记 `conv`（交给哪一次会话），只有那一次会话的
  Stop 才 ack 它 —— agy 子代理继承 `CLAUDESEC_WORKER`、跑同一套 hook，否则子代理的 Stop 会把主会话还没读的消息 ack 掉。
- 真机验证（agy 1.5.24，隔离 `CLAUDESEC_HOME` + 真 tmux）：后台命令哪怕不打印任何东西，结束时 agy 也会唤醒会话并让模型继续；
  Stop 在后台命令结束前就触发了（所以一有输出就 ack 是对的）。端到端跑通三件：消息入队→被 watch 输出唤醒→delivered→acked
  且不重复；连发三条按序逐条投递、逐条 ack；杀掉 watch 模拟「忘了重挂」后 `check_agy_worker_watches` 救回（粘贴一行不要求回复的
  提示起一轮，消息随后 delivered→acked 并自动重挂）。
- 真机抓出的三个 bug（单测之前都没覆盖）：子代理 Stop 误 ack（改为按 `conv` 归属）；消息在 turn 中到达时因「当前没 watch」
  被降级成粘贴（改为只看那个 worker 的规则里有没有挂 watch 这一步，有就一律入队，下一轮的 PreInvocation 会把它交进去）；
  补救提示自己进了队列、永远等不到（补救改 `force_paste=True` 直接贴）。
- 兜底：worker 结束一轮时忘了重挂，后台检查发现「有未读事件、没人挂 watch、已等 2 分钟」就起一轮把它送进去（10 分钟不重复）。
- 开关：`config.json` 的 `"agy_worker_events": false` 把 agy worker 退回粘贴（默认 true）。Claude Code 秘书、其他 agent 完全不变。
- 测试：tests/test_agy_events.py（49 项，含 worker 侧、子代理、救援、Claude 模式零变化）。
