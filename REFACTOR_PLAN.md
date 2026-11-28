# 每日调用限制插件重构方案

> 状态：只读调研与实施设计，未修改运行时代码，未执行迁移。基线：插件 `v2.8.11` / `e83b1c6`，包含扫描开始前已暂存的 6 个文件；宿主 PyaBot `4.30.0-beta.2` / `5993b8eb5`，另对照上游 AstrBot `v4.30.0-beta.1`。本文中的插件行号指该工作区；标注「宿主」的路径相对于 PyaBot 根目录。

## 1. 结论与范围

建议按 **2.8.x 过渡版 → 3.0 原生版** 交付：先提供可验证的旧数据导出，再切换到 **AstrBot 插件 Page + 插件目录 SQLite**。新版不启动自己的 HTTP 服务，不安装或连接 Redis，不为版本检查单独联网，也不向宿主数据库加表。配置仍由 AstrBot 管理，聊天指令和 Page 使用同一套额度和统计逻辑。

| 3.0 必须完成 | 明确不做或单独排期 |
| --- | --- |
| 移除 Flask、独立端口和登录；恢复页面中的概览、趋势、筛选、排序与导出 | 不恢复旧 HTTP API；不新增第二套 Page 配置编辑器、登录、实时推送或前端构建链 |
| 保住现有规则、模板、当期额度与可恢复历史；没有 Redis 的新装可直接使用 | 不承诺等价替代跨宿主 Redis 共享额度；多实例分开存储，原本共享额度的部署不能直接按单实例流程升级 |
| 修复权限、静默拦截、时段重置、错报统计、生命周期及发包问题；覆盖 #13/#21 已修行为的回归 | 群成员例外、群白名单、Token 统计列为独立验收项，不以它们阻断安全和迁移主线；周/月**额度**、额度滚存、预测和定时报表不纳入本次 |

推荐发布验证基线为 **上游 AstrBot 4.30.0-beta.1、PyaBot 4.30.0-beta.2，Python 3.12+**。当前 metadata 声明 `>=4.10.0,<5`，不能原样沿用；建议新版先按 `>=4.27.0,<5` 验证宿主和 Dashboard 后再写入 metadata。若希望覆盖 4.29.4，单独跑完发布包、配置保存、Page 与停启矩阵后才上调。`register_web_api` 存在不等于 Page/bridge 契约齐全；主题变量需要回退，不依赖开发分支专属的 `get_locale()` 接口。不要改 `metadata.yaml` 的 `name: daily_limit`、`author` 或现有安装目录名：页面前缀、KV 身份与市场身份依赖 metadata，**配置文件反而由安装目录名决定**（宿主 `astrbot/core/star/star.py:80`、`astrbot/core/star/star_manager.py:1179`）。也不要为此改变宿主版本。

## 2. 现状盘点与修复清单

### 2.1 代码与事实源

现有入口 `main.py`（约 3,749 行）既注册钩子和指令，也编排 Redis、Web 服务和后台任务。`main.py:21–89` 操作 `sys.path` 并按文件动态加载核心模块；构造函数启动 Redis 探测线程、Web 服务和版本轮询（`:144–182`）。先确认哪条路径在运行，再删副本：

| 路径 | 实际提供能力的代码 | 重构去向 |
| --- | --- | --- |
| 规则解析、修改 | `core/config_loader.py:27`、`core/limiter.py:78`、`main.py:690`；`ConfigManager` 的同类解析/保存没有主链路调用 | 单一配置解析、校验和快照发布；删除旧 `ConfigManager`、过期代理和 `main.py:310/666` 的重复校验定义 |
| 时间、额度、请求 | `core/redis_keys.py`、`core/time_period_manager.py`、`main.py:1163/1759`；`main.py:1061–1161` 保留了正常构造下不可达的 Limiter 兜底 | 一个时间/规则模块和一个事务服务；旧键名仅留在迁移工具 |
| 统计和历史 | `core/usage_tracker.py:28/330` 写、`core/stats_analyzer.py:352` 和 `web_server.py:694` 等分开读、`TrendDataStorage` 另存日文件；`main.py:904–1039` 另有未接入的趋势写入实现 | 一个查询层，Page 和指令共同消费；保留旧数据导入，不保留旧聚合器 |
| 防刷、通知、文案 | `core/security.py` 对内存状态判定，`core/security_handler.py` 管理，`main.py:1517/1609` 发通知，`core/message_builder.py` 渲染模板 | 保留业务规则；统一状态所有权，模板和帮助各只维护一份 |
| HTTP / 版本 / 日志 | `web_server.py`、`templates/`、`core/web_manager.py`、`core/version_checker.py`、`core/logger.py` | 删除；使用 Page、框架插件更新入口和标准日志，不留 Flask 或版本轮询兼容层 |

### 2.2 历史问题、优先级和验收

Issue 状态不等于当前代码状态。下表把已发布修复、暂存缓解、仍有问题和新需求分开；未做现场复现的不写成已证实的运行事故。

| 优先级 / 来源 | 现状与证据 | 修复及通过条件 |
| --- | --- | --- |
| P0 · [#24：长时间运行后 WebUI 无响应、重载拖住宿主](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/24) | 暂存区已有 Redis socket 超时、后台 ping、Werkzeug 多线程、部分 `SCAN`、`to_thread(stop)`（`core/redis_client.py:31–75`，`web_server.py:1793–1835`，`main.py:3372–3393`）。启动仍同步探测/等待，`shutdown()` 没有独立截止时间，`join(3)` 仍可阻塞主循环；`/limit stats` 仍走 `KEYS`（`core/stats_analyzer.py:352–375`）。报告现场是否由 Redis 断连触发，缺运行日志 | 删除独立服务与 Redis 热路径。大数据、慢查询、存储不可用和并发重载时，宿主消息和其他 Dashboard 请求仍可用；加载失败、停启和卸载不得遗留请求、路由可用性或工作任务 |
| P0 · `/limit set` 权限遗漏 | `main.py:1961` 的组没有权限过滤，`:2226–2248` 的子指令没有 `ADMIN` 或方法内权限校验，且会修改并保存配置。静态确认默认注册缺保护，未在用户宿主试调 | 每条管理指令显式 `ADMIN`，关键写入在业务入口再核验聊天身份。真实注册测试要对**全量**管理命令断言未授权无副作用；不给群管或通知收件人隐式权力 |
| P0 · 旧 Web 安全边界 | 独立登录有公开默认密码、空密码放行、无失败限速；配置接口会返回 Redis 密码；动态数据拼入 `innerHTML`（`web_server.py:412–413/544–593/848–865/1634–1647`、`templates/index.html:1369/1646/1666`）。上游 [#61–#64](https://github.com/left666/astrbot_plugin_daily_limit/issues?q=is%3Aissue+sakura-scan) 是历史线索，不能据此断言所有部署均可从公网访问或已发生攻击 | 发版包无旧登录、端口、CORS、密钥响应或未转义 DOM 渲染。验证匿名、仅资产令牌、无相应 scope 的 API key 均不能调用数据接口；停用/卸载后旧页面和残留 API 不返回业务数据 |
| P0 · Release 附件无法加载 | 发布脚本复制 `main.py`、模板等，遗漏 `core/`（`.github/workflows/release-on-pr-merge.yml:498–542`），但 `main.py:57–89/132–141` 依赖它。已下载并只列目录核实 **v2.8.11 自定义 ZIP**确实缺 `core/`；未逐包核实所有历史版本 | 从最终 ZIP 安装、加载和打开视图后才发布；明确区分作者上传附件与 GitHub 自动源码归档。可独立修复旧分支并发新版本，不覆盖已发布附件 |
| P0 · 存储故障处理前后矛盾 | 入口 ping 失败会静默停止非豁免请求；ping 成功后读失败可能被当作零、写失败仍放行（`main.py:1468–1478/1763–1780/1163–1230/1801–1805`） | 区分超限、缺记录、读写失败和待迁移。未确认扣减时不能返回「计数成功」；按明确策略拒绝或放行并报告降级，不伪造零值或悄悄建空库 |
| P1 · [#13 群/用户规则失效](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/13)、[#10 保存跳过模式报错](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/10) | #13 主链路读写错位已修（`core/config_loader.py:42–69`、`core/limiter.py:84–96`），同类的状态副本仍在；#10 已改按列表处理（`web_server.py:921/1112`） | 键名和值保留；从配置页/命令增、改、删、清规则均看见同一个完整快照；保存失败不留下半套规则；默认和恢复默认一致 |
| P1 · [#21 指令与统计回归](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/21) | [PR #22](https://github.com/Sakura520222/astrbot_plugin_dailylimit/pull/22) 修复了群重置参数及目标隔离、豁免用户查共享额度、今日统计错误、`resettime`、防刷配置一致性、趋势身份解析；没有实现群内例外和 Token 统计 | 迁移复用行为断言，不复用旧 Redis 键或错误统计口径。`/limit_status` 中豁免用户仍可按权限看共享预算；查询不写计数或改变有效期 |
| P1 · 上游 [#55 图片拦截](https://github.com/left666/astrbot_plugin_daily_limit/issues/55)、[#52 时段指令](https://github.com/left666/astrbot_plugin_daily_limit/issues/52)、[#2 QQ 群状态](https://github.com/left666/astrbot_plugin_daily_limit/issues/2) | 当前仍用空 `req.prompt` 停止事件（`main.py:1475/1769`），宿主允许媒体消息进入 Agent（宿主 `astrbot/core/pipeline/process_stage/method/agent_sub_stages/internal.py:95`、`astrbot/core/astr_agent_runtime/main_agent/request.py:84–110`）。时段指令当前完整名带空格可匹配，但不是实际子组（`main.py:3422`） | 已触发 LLM 钩子的图片/附件不因空文本被挡；正常参与额度判定。时段改用真实子组，保留原完整命令，面板无冲突；QQ/OneBot 与 Telegram 分别验证群号、群模式和群内状态，不能仅以旧 Issue 关闭认定平台回归通过 |
| P1 · 今日、历史、趋势读写分叉 | 今日的「活跃用户」实际数额度键，包含共享群键；用户列表和概览在非午夜重置时可能看不同日期（`core/stats_analyzer.py:352–386`、`web_server.py:708/828–846/1138`）。私聊历史单读一次后又被通配遍历累计（`main.py:2659–2692`）。运行路径只写日/小时趋势，旧峰值读另一前缀，趋势填充可能重复或以零覆盖缺失状态（`core/usage_tracker.py:330–412`、`web_server.py:809–819/1262–1284/1399–1416`） | 定义额度与使用统计两套指标；指令与 Page 用同一查询；有数据、真实零、缺失和出错分别显示；按正确周期查用户历史，按日数据计算周/月趋势；历史导入不制造不存在的用户明细 |
| P1 · 时段重置、防刷与通知 | `/limit reset` 只清日额度，活动时段仍会拒绝（`main.py:3329–3364`、`:1169–1173`）。封禁仅内存，同时存在判定/封禁的并发窗口；通知写死 QQ 实例名（`core/security.py:17–34/266–298`，`main.py:625–664/1517–1585`） | 明示重置到哪个桶，支持重置时段计数；持久化有效封禁和必要冷却，限制窗口和状态规模；按已配置私聊 UMO 发通知，不猜平台实例，不把通知失败变成放行 |
| P1 · 上游 [#44 检查更新外链](https://github.com/left666/astrbot_plugin_daily_limit/issues/44)、[#34 升级配置](https://github.com/left666/astrbot_plugin_daily_limit/issues/34) | 暂存的 GitHub Release 查询替代旧域名，但任务句柄留在 `VersionChecker`，插件清理和 `/limit version` 读的是另一份（`core/version_checker.py:41–59/114`，`main.py:121–123/3402–3408/3709–3716`）。#34 的现场只能确认重配后恢复，不确定具体坏字段 | 删除客户端、后台轮询和幽灵状态；`version` 只读已安装元数据，`checkupdate` 可留一版指引。升级验证旧配置在框架裁剪前已有备份，规则和模板保真，不要求删除配置文件 |
| P2 · 使用与文档 | 独立模式筛选使用 `independent` 而后端用 `individual`；弹窗的倍率/重置时间不生效；未锁定 CDN、重复拉用户/群列表（`templates/index.html:1050/1383/1496/1697/1771–1790`）。README 版本、配置路径、命令表与实际不一致 | 原生配置页只编辑真实字段，页面只读，断网也能打开；错误可重试、筛选正确；README/CHANGELOG/帮助与实际注册和配置契约对照校验 |

**需求与缺陷分开立项。** [#6](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/6) 和上游 [#54](https://github.com/left666/astrbot_plugin_daily_limit/issues/54) 的「限私聊、不影响某群」，可做默认空名单的显式群豁免；[#21](https://github.com/Sakura520222/astrbot_plugin_dailylimit/issues/21) 的「仅某人在某群不占共享池」需要 `(平台实例, 群, 用户)` 范围规则，与全局豁免、独立池和时段额度的顺序要单独冻结。采集 Token 也独立：`LLMResponse.usage` 可能缺失，工具循环可能有多轮响应；正确聚合实际模型轮次，不把中间增量、最终汇总和重试重复相加，不把缺失写成零。宿主 `provider_stats` 有 UMO 但没有群内 sender 维度（宿主 `astrbot/core/db/po.py:63–84`），不直接拿它补造旧账。#7 的建议不是已有功能的破损，不应一起擅自上线。

## 3. 新架构与行为契约

### 3.1 入口、配置、命令

- `main.py` 保留 `Star(Context, AstrBotConfig)`、框架装饰器和生命周期；使用相对导入。按实际职责合并为规则/配置、额度与持久化、统计查询、防刷与通知、消息渲染、Page 路由几块。不再为每个私有方法做转发层。
- 构造阶段只装配，不扫描文件、不连网络、不起线程。`initialize()` 打开存储、验证迁移结果，成功后设为 ready；`terminate()` 先撤销就绪状态，再有界地等待在途操作、关闭连接。目标宿主重新启用时调用 `reload()`（宿主 `astrbot/core/star/star_manager.py:2043–2061`）；不要在旧 Page handler 中自动调用 `initialize()` 复活被停用实例。初始化失败也要关闭部分资源。
- `_conf_schema.json` 和注入的 `AstrBotConfig` 是唯一规则事实源。保留 `limits`（含优先、豁免、群模式、时段、重置时间、原模板与显示字段）及 `security` 的有效键。移除 Redis/Web/版本轮询设置前先按第 4 节导出或备份；移除 `detailed_stats`、`cache_expire_time` 等无效设置，`stats_retention_days` 经过范围验证后实际生效。旧配置中存的非默认保留值要在预检回显其真实影响，不能初次启动就清历史。
- 首版保留四个历史多行文本规则的读取格式：用户/群 `ID:次数`、群 `ID:shared|individual`、时段 `HH:MM-HH:MM:次数[:enabled]`；保留有效旧值和禁用项顺序。新增编辑明确校验、行号、重复策略。历史中以 `#` 开头且曾可解析成规则的行不得直接悄悄改义；预检列为待确认，新编辑再统一注释语义。ID 始终用字符串，不丢前导零；只在目标平台确需时要求数字。参数值 `0` 在原本允许的入口表示零额度，不映射为不限。
- 配置编辑以框架配置页为主。聊天指令保留合法的定点更新，走同一候选配置校验、异步保存、成功后整体发布不可变运行快照；保存失败继续使用旧快照。不得用临时快照覆盖新一代实例的配置。框架页面保存会触发重载，与命令保存不是一个生命周期（宿主 `astrbot/dashboard/services/config_service.py:1147–1180`、`astrbot/core/config/astrbot_config.py:288–319`）；并发编辑与保存失败必须测试，维护说明明确不能用过期表单覆盖刚提交的设置。
- 普通用户：`/limit_status`、`/限制帮助` 保留。`allow_normal_users_check_limit=false` 时按框架 `event.is_admin()`，防刷通知名单不再承担权限职责。管理指令保留 `help`、`set/setgroup/setmode/getmode`、`exempt/unexempt/priority/unpriority`、四个 `list_*`、`messages/skip_patterns/resettime`、`security`、`timeperiod`、`stats/history/trends/analytics/top/status/reset`。`security`、`timeperiod` 等改真实子组并验证旧完整命令与面板持久改名/权限记录的影响；文本模板需要保留空格的参数使用受支持的贪婪参数绑定。`trends_api` 若已有用户依赖则保留一版指向同一查询，它是聊天命令，不是 HTTP API。`domain` 和 `checkupdate` 一版只回复新入口说明，不再创建端口或另发请求；`version` 保留元数据版本。宿主的市场更新提示按安装来源解析，手工部署不保证有自动提示（宿主 `dashboard/src/views/extension/useExtensionPage.js:774–818`、`astrbot/core/star/star_manager.py:1925–1965`）。

### 3.2 额度及防刷

`on_llm_request` 执行一次**预留额度**，口径是插件允许的 LLM 请求，不是供应商成功响应，也不是工具循环中的模型调用数。应用于触发该钩子的框架请求路径，不能承诺覆盖其他插件直接调用供应商的路径。框架的 RateLimit 按 UMO 做短窗消息限流（宿主 `astrbot/core/pipeline/rate_limit_check/stage.py:31–92`），不能替代持久日额度和用户防刷。权限/提醒逻辑不得阻塞其事件循环。

1. 保持全局豁免优先且不限、不计数；仍可在共享群查询公共预算。对 `skip_patterns` 保留已有「拦截且不扣减」语义，文档说清，不把它悄悄改成自动放行。去掉「空 prompt 等于非法输入」推断，由宿主判断消息是否值得调用模型。超限时先 `event.stop_event()`，再按冷却发送明确提示；用钩子的 `await event.send(...)`，不依赖 `set_result()` 或布尔返回值拒绝请求。发送失败不能撤销拒绝（宿主 `astrbot/core/pipeline/context_utils.py:139–180`）。
2. 保持时段 > 优先用户 > 用户专属 > 群组专属 > 默认的旧顺序；时段内使用时段桶而非额外扣日桶。共享模式记群，独立模式记 `(群, 用户)`，私聊记用户。旧版共享池可用「成员专属阈值」与同一个群计数比较；首版保留该语义，在状态中明确**所用桶和当前阈值来源**，不能把它描述成独立额度。显示下一重置点或时段结束后重新判定的时间，不保证时段结束后日额度仍有余量。
3. 一次操作取一次时钟和规则快照。迁移当期使用**原宿主本地时区及原重置时刻**，不隐式改用框架默认时区；新配置支持显式 IANA 时区时定义 DST 跳空/重复时的单一边界。沿用起止分钟包含边界、跨午夜和「第一个启用且命中」的行为（`core/time_period_manager.py:278–323`），同一窗口重排、启停或仅改额度不换身份。改窗口起止即新身份；改重置时刻/时区须预览当前桶映射，建议下一周期生效，不因保存配置瞬间恢复额度。新身份模型可容纳平台实例，但旧键不含平台；首次切换继续使用旧共享命名空间，或经管理员明确一对一映射后再启用平台隔离，禁止把一份旧额度复制给每个平台。
4. `/limit reset [all|<用户>|group <群>]` 保留原参数，整理为清当期目标**日桶**，不影响统计。新增明确的时段重置选项或命令，成功提示同时说明还有哪些桶未清；批量重置要求有界确认。计数与重置在存储中串行，不能把同数字的用户与共享群当成同一个目标。
5. 防刷阈值与显示读取同一配置，不让冷却误跳过封禁。请求失败、手动解封、禁用防刷和再次启用分别有确定语义；短窗检测记录可用有界内存，生效封禁、必要冷却用到期时间持久化。主动通知首选显式的框架 UMO，核验平台实例，限制重试，不向猜测的群/用户发送。

### 3.3 为什么不用框架 KV 当计数库

| 选型 | 结论 |
| --- | --- |
| `Star` 插件 KV | 公开异步接口适合低频状态，但无原子自增、TTL 或事务组合接口；每次读写分开不能防止丢增量（宿主 `astrbot/core/utils/plugin_kv_store.py:9–28`） |
| 内存 + JSON 快照 | 小规模可行，崩溃丢失未刷盘额度，并发、历史检索和按条件重置需另做，不作为主方案 |
| 独立 SQLite | 采用宿主版本都验证过的 `aiosqlite`，事务和索引足够，不使用宿主 ORM 模型或 `data_v4.db`；在框架解析的 `data/plugin_data/daily_limit/` 存储。不硬编码 `data/` 相对路径；路径被非目录文件占用时报告，不覆盖它 |

设计一个 `admit` 事务：取用/检查稳定桶，检查 `limit > 0`，通过带条件的更新（或先写锁再比较）得到**是否确实增加**，然后更新历史汇总，全部成功才提交。`used == limit` 既可能是最后一次合法扣减后的值，也可能是此前已耗尽，不能从返回计数单独判断放行。共享连接时 `aiosqlite` 只串行单条操作，不会隔离多个协程的多语句事务；写事务要有单一所有者/异步锁，查询需要一致快照，重置、导入和清理走同一写入约束。提交失败、取消或结果不确定要明确处理，不盲重试扣减。用临时根目录压测后再定 WAL、同步级别、等待上限和清理批次，不在本次承诺毫秒指标或绝对零丢失。数据库损坏或版本过新必须保留原文件并明确告警，不自动改名建空库。

建议最小模型：`quota(cycle, scope, namespace, group_id, user_id, window_id, used)`、日/小时用量汇总及日活跃身份、`blocks` 与迁移账本。各实体区分私聊、个人和共享，使用显式作用域及组合主键，避免拼接 ID 冲突。用量报表以**已记账的放行请求**为准；活跃用户和群是有记录的真实去重身份，群的个数不限共享模式；月/周范围不把每日活跃人数相加冒充去重人数。额度表中的「当前已用」可被 reset 改动，累计用量和历史不受影响。没有身份明细的旧日，只能显示注明来源的旧汇总，不能推算去重日活或跨日去重。按配置保留用量历史，新旧口径与覆盖范围同时记录；过期额度桶和封禁状态分批清理，不在每条消息上扫全库。

## 4. 无 Redis 的迁移与回滚

**推荐先导出，再离线导入，最后切换；不在 3.0 运行时探测 Redis。** 过渡版或随仓库提供的单独迁移工具才需要旧 Redis 客户端。旧端使用已有连接信息，导出的中性快照不含 Redis 密码、旧 Web 密码、消息内容或 Token。导出文件与完整旧配置备份分别保存在权限受限的本地位置；不得作为插件静态资源对外提供。过渡版不是强制安装跳板：直接从旧版导出的等规格快照也可导入。不能判断是否为升级的环境，首次启用时显式区分「导入旧数据」与「确认全新开始」，不得把连不上旧库或找不到备份当作空库成功。

### 4.1 数据映射与冲突规则

| 旧来源 | 处理 |
| --- | --- |
| `astrbot:daily_limit:{date}:{group}:{user}`、`…:{date}:group:{group}` | 导入截点仍有效的周期额度；`private_chat` 按私聊处理；值与 ID 保真，检查 TTL 类型、前导零、保留段冲突及不合法记录。不要从累计统计倒推出当前额度 |
| `astrbot:time_period_limit:{date}:{period}:{group}:{user}` | `v2_…` 保留窗口身份；共享桶尾段 `None` 显式归群。数字下标先读 `astrbot:time_period_limit:legacy_ids:v2`；缺 sidecar 只能用可信原有顺序（含禁用项）推导。旧写入可能按自然日或重置日，按 `core/time_period_manager.py:353–418` 归桶；确认属于中断旧迁移、可互斥/可合并的记录才归并。影响当期额度的未知映射、歧义 ID 或类型错误阻止切换，不跳过、不重置为零 |
| `astrbot:trend:daily:{date}`、`astrbot:trend:hourly:{date}-{HH}`、`usage_record`、`usage_stats` | 日哈希真实身份与总数优先；有效明细用于核验或回补缺失维度，不叠加同一请求的重复投影。记录/日统计一般只存到下一次重置。小时读 `count`，不把 `peak_count` 当峰值；现写入路径没有为小时哈希设置 TTL（`core/usage_tracker.py:343–349/370–412`），不能假定只剩七天。不按新时区重解释旧自然小时；同一小时无法拆分到两个周期时标记旧口径 |
| 旧 `astrbot:trend_stats:*`、周/月趋势、群日统计 | 当前没有对应持续写入的证据，不默认当主来源；若旧部署确有这些键，预检报告规模、字段和来源，把可证实的独有历史保留为 legacy 不直接加到日汇总。已有日趋势可按日期生成周/月请求数 |
| `data/plugin_data/daily_limit/trend_data/*.json` 及旧 `data/trend_data` 下的趋势 JSON | 在框架数据根下只读查找，只导入有效文件。不执行旧 `os.replace` 搬目录，不删除源文件。历史快照包含额度键口径、采样时点且可能回填零；作为按日期的带来源备选，不与 Redis 汇总叠加，不伪装为真实人数。损坏文件报告日期和原因，其余可导入 |
| 旧 `_config.json` | 备份实际安装目录对应的配置；保留有效规则、模式、名单、重置时刻、模板等，验证旧字段进入 `AstrBotConfig` 前是否会被裁剪（宿主 `astrbot/core/config/astrbot_config.py:115–131/267–286`）。`invisible` 只是 UI 属性，不是秘密隔离。推荐外置快照后删弃用键；若保留桥接 schema，也不能只凭隐藏字段作为秘密保护或跨版本回滚保证 |

### 4.2 操作顺序、失败和回滚

1. **预检并备份**：记录实际安装目录、版本、时区、重置时刻、模式、时段顺序、导出范围与源实例标识；保护原始配置备份。只读枚举有界、游标去重，按键类型读，限制批量与总大小。Redis 旧命名空间没有宿主标签：共享相同前缀的多个写入方无法由脚本自动分家，必须说明或停在预检。预检不能替代最终导出。
2. **短暂停写切换**：停旧插件及所有共享 Redis 写入方并等待在途写入结束；避免在重置边界附近执行。核验同一时钟、周期和源 TTL 后生成最终快照；边界跨越就停止并用新截止点重做，不挪用昨天的额度。快照包括版本、范围、时间、完整性校验、分桶数量与总量，不写源 Redis，不删键。
3. **导入并核对**：新库未开放写入时，校验快照、预览冲突和历史缺口；当期额度必要桶齐全才允许切换。用一个事务或受控的 staging/原子提交导入，账本记快照 ID/内容摘要和结果；同快照重试为 no-op，失败回滚，不留下半库。**不使用 `MAX(旧计数, 新计数)`、不做双写。** 两边若都已接受请求，最大值会少算，直接求和又可能重复基线；正常运行中的新库拒绝重放另一份当期快照。历史补导只允许明确无冲突的日期/来源，并单独审核。
4. **开放流量**：切换后检查共享群、独立群、私聊、当期时段及其剩余额度；页面显示迁移状态和历史覆盖范围。只读 Page 可展示迁移结果，不承担 Redis 连接和在线导入。未完成升级导入属于 `migration_pending`，不走一般存储异常的放行策略。
5. **故障策略**：建议默认有提示地拒绝未能可靠记账的请求，避免故障绕过额度；只有明确需要可用性优先的部署才提供经确认的 fail-open，清楚标注未计费并限频告警。已批准从新开始也必须记操作者确认和时间。本次调研没有读取任何运行 Redis、现有用户配置或数据库。
6. **回滚**：切换前失败，原样恢复旧版和备份配置，使用未被工具修改的 Redis。切换后才回退，3.0 用量已不在 Redis，且旧键可能过期；先停新写入并保存 SQLite 和原配置，再择下一重置周期启用旧版。若业务要求同周期无损回退，必须另行设计并验证反向迁移；当前方案不宣称无损。重新升级时用新截点并保留上次迁移账本，不盲目重放旧快照。留存与安全清理由管理员确认，工具绝不自动删除原件。

## 5. 原生插件 Page

固定入口 `views/dashboard/index.html`、`app.js`、`style.css`，在 metadata 声明 `target: plugin_page`。页面从 AstrBot/PyaBot WebUI 的插件卡片/侧栏进入，当前宿主路由为 `/plugin-view/daily_limit/dashboard`，不让用户再开 `10245`。配置编辑跳转框架插件配置页；Page 首版只读。

| 页面 | 新接口（后端实际注册时加 `/daily_limit/`） | 迁移要求 |
| --- | --- | --- |
| 概览与状态 | `GET overview` | 当前周期、下次重置、额度与用量区分、活跃数、峰值与统计缺口、存储/迁移状态 |
| 用户、群组 | `GET users`、`GET groups` | 按需分页和筛选；`shared`/`individual` 全链统一；ID 不以数字排序转换；无限额用 `null` 和显式状态，不发 `Infinity` |
| 趋势与导出 | `GET trends`、按需 `GET export` | 保留旧 7/28/90 天视野并把范围标清（不是三套独立计数）；有界范围、去重日期和确定排序；CSV 做字段转义并防止电子表格把数据当公式 |
| 生效设置与迁移结果 | 可并入 `overview`，或 `GET settings` | 只展示白名单字段；不序列化整份配置、不显示凭据或本地路径，不向前端提供任意文件读取/Redis 地址入口 |

- 后端异步使用 `astrbot.api.web` 的 `request` / `json_response` / `error_response`。API 路径按 `metadata.name` 显式注册，前端 `await bridge.ready()` 后用 `apiGet("overview", params)`；使用相对静态资源、宿主 `data-theme` 与 `.astrbot-plugin/i18n`，给主题 token 和 Bridge 错误状态回退。视图不读父窗口 DOM、Cookie 或 `localStorage`（宿主 `dashboard/src/components/plugins/PluginViewFrame.vue:135–138/405–426/687–697`）。不加载未锁定 CDN 脚本；若用图表库，锁定版本连许可证本地打包，也提供可访问的数据表。
- 认证由宿主负责：Dashboard 会话或符合权限的 `plugin` scope，不复用聊天管理员名单；页面资产令牌不是业务 API 权限。若未来加写操作，另行定义后台操作权限和审计。读取分页/日期/排序均有边界，错误不泄露详情；DOM 用文本 API。只拉当前页签的数据，避免重复轮询和过期响应覆盖新页签。
- 此基线的 `register_web_api` 同路由和方法可替换，但宿主分发没有按插件激活状态核验绑定的处理器，卸载也没有自动移除该列表中的路由（宿主 `astrbot/core/star/context.py:805–827`、`astrbot/core/star/star_manager.py:783–826/1861–1923`、`astrbot/dashboard/api/plugins.py:233–272/398–440`）。因此用**固定路由 + 不捕获实例的分发器**，在每次请求时通过公开 `Context.get_registered_star("daily_limit")` 获取当前活动且 ready 的实例，否则返回不可用。已开始的请求持有生命周期租约，不在旧连接关闭后继续查询。若未来宿主提供正式注销，就换正式 API，不直接修改内部全局列表。

## 6. 实施顺序与发布闸门

| 阶段 | 交付物 | 不能跳过的验证 |
| --- | --- | --- |
| A · 建立基线与止血 | 固化默认配置与权限、配额、统计夹具；旧分支可单独修 `/limit set` 权限、重载阻塞与可安装附件 | 真实命令注册的负权限回归；最终 ZIP 解包后导入并加载，不只校验仓库源码。维护者现有暂存修复独立处理，不把它当已发布版本 |
| B · 存储与迁移 | SQLite 契约、过渡导出工具、只读预检、空库和升级两条路径 | 并发抢最后一次只有一次成功；零额度、重置与写冲突、取消与提交失败、锁忙/只读/损坏、重启、旧下标/旧 day、重复导入与回滚都在隔离环境通过 |
| C · 插件入口与 Page | 移除旧服务、换公开接口；指令和 Page 接同一数据；中文升级与配置文档 | QQ/OneBot、Telegram 或可验证的适配器夹具；空文本图片、非管理员、豁免查询、时段跨午夜、停用与启用、配置保存重载、bridge 授权。真实后台打开页面再判断通过，不以 mock 代替 |
| D · 发布 3.0 | 替换 CI 的常规 Redis 依赖，保留旧数据导出集成任务；README、CHANGELOG、CONTRIBUTING、tests/README 同步；发布标签/产物与 metadata 一致 | 检出并打包**同一提交**；包含 `core/`、`views/`、本地资源、metadata/schema、许可证及所需 i18n。修正强制 `requirements.txt` 检查（或先留空文件），验证压缩包内无用户数据或凭据；手动触发 workflow 不依赖 PR 上下文 |

当前 CI `.github/workflows/regression-tests.yml` 的源码过滤器＋真 Redis 矩阵只覆盖到 4.29.1；`tests/support.py:147–175` 的 AST 测试会剥掉装饰器，不能证明真实注册。现有回归保留语义而不锁死 Redis 键/TTL：`test_issue21.py` 的目标隔离和豁免查询、`test_command_followups.py` 的重置/防刷/趋势、`test_review_regressions.py` 的旧窗口和重载原子性、`test_release_version.py` 的版本解析。新增用实际发布 ZIP 在宿主隔离根加载，浏览器验证原生 Page，正常 CI 不启动真实平台、不发消息、不请求付费模型。Windows 与 Linux 都跑本地存储、重载和路径测试。

**本次哪些已验证**：静态核对插件入口、命令注册与核心模块、配置、Redis 读写、旧页面前后端、框架 Page/配置/生命周期源码、历史 Issue/PR 和发布工作流；仅检查了 v2.8.11 自定义 ZIP 的文件清单。部分并行盘点因额度中断，未把不完整报告当作完成证据；关键结论以当前源码为准。没有在用户宿主重载插件，没有实际切换数据，也没有运行新实现、浏览器验收或故障注入。第 6 节均是实施后门禁，不是本次已通过的测试。
