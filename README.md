# AstrBot 日调用限制插件（3.0）

管理用户与群组的大模型调用额度：共享/独立计数、时间段限制、防刷与用量统计。
3.0 起为 **AstrBot 原生插件形态**：本地 SQLite 存储、宿主原生插件页管理界面，
不再依赖 Redis、不再开放独立端口。

- 作者：left666（原作者）/ 车厘子小樱 Sakura520222（维护）
- 仓库：<https://github.com/Sakura520222/astrbot_plugin_dailyLimit>
- 宿主要求：**PyaBot `>=4.30.0-beta.1,<5`**（原生插件页契约自该版本提供；上游 AstrBotDevs 发行版暂不支持插件页），Python 3.10+（宿主自带 aiosqlite）

---

## 3.0 的变化（从 2.8.x 升级必读）

| 2.8.x | 3.0 |
| --- | --- |
| 外接 Redis 存额度 | 插件数据目录下的 SQLite（`data/plugin_data/daily_limit/`） |
| 独立 Flask 服务（默认 `127.0.0.1:10245` + 密码） | 宿主 WebUI 的原生插件页，认证由宿主 Dashboard 会话负责 |
| 插件自行轮询 GitHub 检查更新 | 使用框架的插件市场/插件管理页更新 |
| `security.admin_users`（写死 QQ 实例） | `security.admin_notify`（显式 UMO 会话列表） |

**升级不会自动迁移旧数据。** 首次启用 3.0 后，插件处于「待迁移确认」状态：
非豁免用户的请求不会被放行记账，直到完成下面的迁移导入，或明确确认全新开始。
这是防止旧 Redis 额度被静默清零的安全设计。

### 从 2.8.x 迁移（保留当期额度与历史）

1. **备份**：复制旧插件配置文件（`data/config/astrbot_plugin_daily_limit*`）。
2. **停旧插件**：在 WebUI 停用旧版插件，等待在途请求结束；避免在重置时间附近操作。
3. **导出快照**（离线、只读，不改动旧 Redis）：

   ```bash
   pip install "redis>=4.5.0"
   python tools/export_snapshot.py \
     --redis-host 127.0.0.1 --redis-port 6379 --redis-db 0 \
     --reset-time 00:00 \
     --window-order "$(旧行的 time_period_limits 配置文本，仅旧版无迁移映射时需要)" \
     --output dailylimit-snapshot.json
   ```

   导出仅包含**当前周期仍有效**的额度桶、日/小时用量汇总与去重活跃身份；
   快照不含密码、消息内容或 Token。输出末尾会列出「阻断问题」——存在阻断时
   插件会拒绝导入，需要按提示解决后重新导出。

4. **安装 3.0**：替换插件目录（保留目录名不变），在 WebUI 重载。
5. **导入**：聊天发送（管理员）：

   ```
   /limit migration import /绝对路径/dailylimit-snapshot.json
   ```

   导入是单事务、幂等的：同一快照重复导入为空操作；导入失败自动回滚不留半库。
6. **验证**：`/limit_status`、`/limit stats`，以及 WebUI 插件页概览。

### 全新安装 / 放弃旧数据

```
/limit migration fresh
```

确认全新开始（记录操作者与时间，不删除任何数据）。**不能把「连不上旧库」
当作空库成功**——请务必显式选择上面两条路径之一。

### 旧配置字段处理

3.0 配置模式已移除 `redis`、`web_server`、`version_check` 配置段及
`detailed_stats`、`cache_expire_time` 等无效项；框架在保存时会自动裁剪这些键。
有效规则（`limits`）与防刷（`security`）字段全部保留原格式与默认值，
旧值无需修改即可继续使用。`security.admin_users`（旧 QQ ID 列表）不再读取，
请改配 `security.admin_notify`。

---

## 核心特性

- **多级限额**：豁免用户 > 时间段限制 > 优先用户 > 用户专属 > 群组专属 > 默认。
- **三种计数口径**：私聊按个人；共享群按群计数；独立群按成员计数。
  优先用户在共享群使用个人阈值与群计数比较（沿用旧语义，状态中会标注桶与阈值来源）。
- **时间段限制**：`HH:MM-HH:MM:次数[:是否启用]`，支持跨午夜；时段内使用时段
  额度而非额外扣当日次数。时段的窗口身份由起止时间决定——重排、启停、改次数
  不影响已计入的额度；修改起止时间视为新窗口。
- **原子记账**：每条请求在单个 SQLite 事务内完成「预留额度 + 用量汇总」，
  并发抢最后一次名额只有一者成功；存储故障时默认**拒绝请求**（不伪造放行，
  不静默清零），提示明确。
- **防刷**：短窗检测（快速/连续请求）+ 持久化封禁（到期自动解除，重载不丢失）；
  关闭防刷只停止新封禁，已生效封禁仍按到期执行；管理员可手动解封。
- **用量统计**：放行请求的日/小时汇总、去重活跃身份、排行榜与趋势；
  手动重置只清额度桶，不影响统计。
- **原生插件页**：概览、用户/群组额度（分页/筛选、一键清额度）、7/28/90 天趋势、
  CSV 导出，以及**配置管理面板**——基础/显示/防刷参数开关与步进器、名单管理、
  时段编辑、用户/群组专属限额与模式、一键预设（默认/严格/宽松）；所有修改走与
  聊天指令相同的校验保存路径并记录操作审计。
- **零联网**：插件自身不发起任何网络请求；更新请使用框架插件管理页。

## 优先级规则

1. 🏆 豁免用户：不限、不计数、不受防刷；共享群中仍可查询群公共预算
2. ⏰ 时间段限制：时段内按时段额度判定
3. 👤 优先用户：使用个人专属限额（未配置则用默认限额），不使用群组限额
4. 👥 用户专属限额
5. 🏠 群组专属限额
6. ⚙️ 默认限额

参数值 `0` 表示零额度（不允许调用），不是「不限」。

## 快速开始

1. WebUI → 插件市场/插件管理 → 安装或更新本插件。
2. 配置默认限额、豁免/优先名单（WebUI 插件配置页，或聊天指令定点修改）。
3. 全新部署执行 `/limit migration fresh`；从 2.8.x 升级则按上文迁移流程导入。
4. 管理界面：WebUI → 插件 → 每日调用限制 → 打开页面
   （路由 `/plugin-view/daily_limit/dashboard`）。

### 基础配置（`limits`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `default_daily_limit` | `20` | 默认每日限制次数 |
| `daily_reset_time` | `00:00` | 每日重置时间（宿主本地时间，`HH:MM`） |
| `skip_patterns` | `["#", "*"]` | 消息前缀命中即拦截且不计数（不调用模型） |
| `exempt_users` | `[]` | 豁免用户 ID 列表 |
| `priority_users` | `[]` | 优先用户 ID 列表 |
| `user_limits` | 空 | 文本：`用户ID:次数`，一行一个 |
| `group_limits` | 空 | 文本：`群组ID:次数`，一行一个 |
| `group_mode_settings` | 空 | 文本：`群组ID:shared\|individual`，一行一个 |
| `time_period_limits` | 空 | 文本：`HH:MM-HH:MM:次数[:true/false]`，一行一个 |
| `show_remaining_count` / `show_progress_bar` / `usage_tip` | — | 状态消息显示开关与提示文本 |
| `allow_normal_users_check_limit` | `true` | 关闭后仅 AstrBot 管理员可用 `/limit_status` |
| `stats_retention_days` | `30` | 用量历史保留天数（1–365，超期分批清理） |
| `custom_messages` | — | 各类提示模板（变量见配置页 hint） |

配置修改建议使用 WebUI 插件配置页；聊天指令修改会即时保存并发布新规则快照，
保存失败时沿用旧快照。修改重置时刻建议让其从下一周期生效（不会立即恢复额度）。

### 防刷配置（`security`）

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `anti_abuse_enabled` | `false` | 启用防刷检测 |
| `rapid_request_threshold` / `rapid_request_window` | `10` / `10` | 窗口内请求数达到阈值判定为快速请求异常 |
| `consecutive_request_threshold` / `consecutive_request_window` | `5` / `30` | 相邻间隔不超过窗口时累计，达到阈值判定为连续请求异常 |
| `auto_block_duration` | `300` | 自动限制时长（秒） |
| `admin_notification_enabled` | `true` | 异常时通知管理员 |
| `admin_notify` | `[]` | 管理员通知 UMO 会话列表（显式配置，不再猜测平台实例） |
| `block_notification_template` | — | 用户被限制通知模板 |
| `notification_cooldown` | `300` | 通知冷却（秒） |

## 指令一览

普通用户：

- `/limit_status` — 查看自己的使用状态与剩余次数
- `/限制帮助` — 显示帮助

管理员（`/limit` 组，全部显式要求管理员权限）：

| 分类 | 指令 |
| --- | --- |
| 规则 | `set <用户ID> <次数>`、`setgroup <次数>`、`setmode <shared\|individual>`、`getmode` |
| 名单 | `exempt/unexempt <用户ID>`、`priority/unpriority <用户ID>`、`list_exempt/list_priority/list_user/list_group` |
| 文本规则 | `skip_patterns list/add/remove/reset`、`timeperiod list/add/remove/enable/disable/resetperiod`、`resettime get/set/reset`、`messages list/set/reset/reset_all` |
| 统计 | `stats`、`history [用户ID] [天数]`、`trends day\|week\|month`、`trends_api`、`analytics [日期]`、`top [数量]`、`status` |
| 重置 | `reset all`、`reset <用户ID>`、`reset group <群组ID>`（只清当期额度桶，不影响统计） |
| 防刷 | `security status/enable/disable/config/blocklist/unblock/stats` |
| 迁移 | `migration status/fresh/import <快照路径>` |
| 其他 | `help`、`version`、`checkupdate`（更新指引）、`domain`（页面入口说明） |

`/limit reset <用户ID>` 重置该用户当期日额度（私聊与所在独立群的桶），
不会误清同号码的共享群桶；`/limit timeperiod resetperiod <用户ID>` 只清时段桶。

## 存储

数据位于框架解析的 `data/plugin_data/daily_limit/dailylimit.sqlite3`：
当期额度桶、日/小时用量汇总、去重活跃身份、生效封禁与迁移账本。
数据库损坏或版本过新时会**保留原文件并明确报错**，绝不自动改名重建。
过期额度桶、封禁与超保留期历史由后台任务分批清理，不在消息路径上扫描全库。

## 数据与口径说明

- 「活跃用户/群组」是当期有放行记录的**去重身份数**；跨日区间不把每日活跃数相加。
- 共享群放行同时记到请求者个人名下（历史可见），额度判定的桶是群桶。
- 手动重置影响当期额度桶；历史用量与累计统计不受影响。
- 旧版导入的历史无身份明细时，仅保留注明来源的旧汇总，不推算去重人数。

## 已知边界

- 额度钩子覆盖 AstrBot 框架触发的 LLM 请求；其他插件直接调用供应商的路径不受管。
- 时段结束后按当日额度重新判定；不保证时段结束日额度仍有余量。
- 跨宿主共享额度（多实例共用一个 Redis）没有等价替代：多实例请分开迁移、分开存储。
- 周/月额度、额度滚存、用量预测、定时报表不在 3.0 范围。

## 开发与测试

```bash
python -m unittest discover -s tests -v   # 无外部服务依赖（aiosqlite 可选，缺失时跳过存储用例）
ruff format . && ruff check .             # 与宿主一致的 lint/格式
```

测试通过 fake `astrbot` 包**真实导入** `main.py` 并走真实装饰器注册
（回归 v2.8.11 `/limit set` 缺管理员过滤的 P0），覆盖额度判定、共享/独立/时段计数、
防刷持久化、迁移幂等与冲突、Page API 边界与失败策略。

## License

见 [LICENSE](LICENSE)。
