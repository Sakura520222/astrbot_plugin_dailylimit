# 测试说明

运行全部测试（无外部服务依赖；aiosqlite 缺失时自动跳过存储类用例）：

```bash
python -m unittest discover -s tests -v
```

## 结构

- `fake_astrbot.py` — fake `astrbot` 包：宿主 API 的真实装饰器机制
  （`command_group` 返回注册器、`permission_type` 注解同一函数对象），
  使测试能断言**真实装饰器栈**而非被剥离的源码。
- `helpers.py` — 将插件目录作为包导入 `main.py`（相对导入生效），
  提供 `FakeEvent`/`FakeStarMetadata`/`build_plugin` 等夹具。
- `test_registration.py` — 真实注册断言：全部管理子指令携带 ADMIN 过滤
  （回归 v2.8.11 `/limit set` 缺权限过滤的 P0）、用户指令保持开放、
  真实子组、LLM 钩子、Page 固定路由。
- `test_rules.py` — 历史多行文本规则语义：`ID:次数`、`ID:shared|individual`、
  `HH:MM-HH:MM:次数[:启用]`、窗口身份稳定性、`#` 前缀非注释等旧行为保留。
- `test_cycles.py` — 重置周期时钟（跨重置时间的周期归属与边界）。
- `test_storage.py` — SQLite 契约：admit 原子性（并发抢末位只有一者成功）、
  零额度、重置目标隔离、封禁持久化、损坏库保护、schema 版本检查。
- `test_plugin_flow.py` — 端到端流：迁移门、豁免/跳过/超限/提醒、共享与独立
  计数、时段桶、防刷持久化、配置编辑快照发布、Page API 边界、存储故障拒答。
- `test_migration.py` — 快照校验（摘要篡改、非法 scope、阻断问题）、
  幂等导入、基线冲突拒绝、全新开始记录。

## 约定

- 每个场景在单个 `asyncio.run` 内完成（存储的 asyncio 原语绑定首个事件循环）。
- 需要身份一致的异常类（如 `StorageError`）必须经
  `helpers.plugin_module("core.storage")` 从插件自身的包实例导入，
  避免双重导入产生第二个不兼容的类对象。
- 测试产物写入 `.test_runtime/`（已加入 `.gitignore`）。
