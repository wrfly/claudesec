# plugins/calendar: 通用日历集成插件（L1 + L2 + 预留 L3）

为 `claudesec` 提供可选、后端可插拔的日历感知与提醒联动能力；未软链启用时对主程序零侵入、零开销。

## 能力分层

| 层级 | 状态 | 说明 |
|---|---|---|
| **L1（已落地）** | 默认启用 | 只读日程查询（`today` / `range` / `ooo` / `freebusy` / `search` / `check`）；设/改 `secretary` 提醒时提示冲突；后台 watchdog 定期扫描未来 7–14 天休假，仅将撞休假的 `target=secretary` 提醒按原编号（`remind --move`）顺延至复工首个工作日同一时间并告知一行，给 worker 的后台定时任务不受影响。 |
| **L2（已落地）** | 默认启用 | 每日首次对话（`first_sight`）与秘书启动简报（`session_start`）注入「今日日程 + 未来两周休假」；同步注入秘书 prompt 片段（设提醒前看日程、只做日程×手头任务联动提醒、不重复日历 App 自带的普通会前弹窗）。 |
| **L3（预留接口）** | **默认关闭** | `freebusy` 已提供只读空档查找；`create` 写日程接口默认关闭（`write.enabled: false`），并保留双层护栏（独立配置开关 + 写权限隔离 + 用户确认标记 `--confirmed-by-user`）。 |

## 挂载点（Hooks）

| Hook | 作用 |
|---|---|
| `commands` | 注册 `claudesec plugin calendar today|range|ooo|freebusy|search|check|create` |
| `prompt` | 向 `secretary` 注入日程联动与免噪音规则（worker 不注入） |
| `remind_check` | 新建或 `--move` 改期 `secretary` 提醒后做只读冲突/休假提示 |
| `daily_context` | 在 `first_sight` 与 `session_start` 注入「今日日程 + 未来两周休假」 |
| `watchdog_tick` | 后台按 `sync_interval_minutes` 扫描休假并自动顺延撞休假的 `secretary` 提醒 |

## 统一事件模型与休假（OOO）判定

所有后端事件归一化为统一结构，核心分类为 `kind ∈ {"ooo", "busy", "free"}`：
- 已取消（`status=cancelled`）或已拒绝（`rsvp=decline`）的事件归为 `free`，不触发冲突或顺延。
- **原生 OOO/请假字段优先**：识别 `event_type`（如 `outOfOffice` / `leave` / `holiday`）、ICS `X-MICROSOFT-CDO-BUSYSTATUS:OOF` / `CATEGORIES`、以及 Lark 请假系统生成的原生说明特征（无论全天还是半天时段）。
- **可配关键词兜底**：对全天事件（纯日期或 `00:00:00`–`23:59:xx` / 次日 `00:00:00`），按 `ooo_keywords` / `extra_ooo_keywords` 匹配（默认含 `休假 / 请假 / 年假 / 病假 / 事假 / 公共假期 / 法定假日 / 调休 / OOO / Out of Office / Time off / Public holiday / PTO / Vacation / Annual Leave`），避免误伤标题偶然提到假期的普通短会。

## 启用与配置

### 1. 软链启用插件

```sh
repo=$(dirname "$(dirname "$(readlink -f ~/.local/bin/claudesec)")")
mkdir -p ~/.claudesec/plugins
ln -s "$repo/plugins/calendar" ~/.claudesec/plugins/calendar
```

### 2. 写入 `~/.claudesec/calendar.json`

#### 方式 A：Lark（调用本机 `lark-cli --as user`，只读）

```json
{
  "provider": "lark",
  "ooo_lookahead_days": 14,
  "sync_interval_minutes": 30,
  "auto_defer_secretary_reminders": true
}
```

#### 方式 B：通用 ICS（本地 `.ics` 文件或只读 `https://` 订阅链接）

```json
{
  "provider": "ics",
  "ics": {
    "path": "~/calendar.ics",
    "self_email": "me@example.com"
  }
}
```

#### 方式 C：自定义命令后端（适配 Google / Apple Calendar 等任意外部脚本）

```json
{
  "provider": "command",
  "command": {
    "events": ["/path/to/fetch-events.sh", "{start}", "{end}"]
  }
}
```

命令标准输出打印 JSON 数组（或 `{"events": [...]}`），每条含 `summary`、`start`、`end`，可选 `all_day`、`event_type`/`kind`、`rsvp`、`status`、`description`。占位符 `{start}`、`{end}`、`{start_date}`、`{end_date}`、`{query}` 作为独立 argv 元素替换，不经过 shell。

### 3. 验证并重启生效

```sh
claudesec plugin calendar check --dry-run   # 只读预览连通性、休假与待顺延提醒
claudesec plugin calendar check             # 执行连通性检查并对撞休假的 secretary 提醒顺延
claudesec --restart
```

## 完整配置项参考

| 字段 | 默认值 | 说明 |
|---|---|---|
| `provider` | 必填 | `lark` / `ics` / `command` |
| `timezone` | 系统本地时区 | 可选 IANA 时区，如 `Asia/Shanghai` |
| `workdays` | `[1,2,3,4,5]` | 工作日（ISO 周一=1 .. 周日=7），用于复工日与空档计算 |
| `ooo_lookahead_days` | `14` | 扫描休假与顺延提醒的前瞻天数 |
| `sync_interval_minutes` | `30` | watchdog 后台同步间隔（分钟） |
| `cache_ttl_seconds` | `300` | 本地只读缓存有效期（秒），供 `remind_check` 与 `daily_context` 复用 |
| `auto_defer_secretary_reminders` | `true` | 是否自动顺延撞休假的 `target=secretary` 提醒 |
| `conflict_window_minutes` | `0` | 设提醒冲突提示的前后缓冲分钟数 |
| `ooo_keywords` | 内置列表 | 覆写全天事件 OOO 关键词列表 |
| `extra_ooo_keywords` | `[]` | 在默认列表基础上追加 OOO 关键词 |
| `work_hours` | `"09:30-18:30"` | `freebusy` 查找空档的工作时段 |
| `write.enabled` | `false` | L3 写日程总开关（默认关闭） |
| `write.require_confirmation` | `true` | L3 写日程是否强制要求 `--confirmed-by-user` |

## L3 写日程护栏设计（默认关闭）

因为秘书执行 `claudesec plugin ...` 免工具确认弹窗，任何会对外产生副作用的写日程操作必须经过三层隔离：
1. **配置显式开启**：`calendar.json` 中 `write.enabled` 默认 `false`，关闭状态下 `create` 立即拒绝；
2. **凭证权限隔离**：例如 `lark-cli` 默认仅需只读权限（`calendar:calendar:read`、`calendar:calendar.event:read`、`calendar:calendar.free_busy:read`），开通 L3 前需用户另行授权写 scope；
3. **用户确认护栏**：`write.require_confirmation` 默认 `true`，未传 `--confirmed-by-user` 时只输出待确认摘要（标题、起止时间、参会人）并拒绝执行。

## 测试

```sh
env -u ANTIGRAVITY_CONVERSATION_ID -u CLAUDESEC_WORKER python3 -m unittest tests/test_calendar_plugin.py
```
