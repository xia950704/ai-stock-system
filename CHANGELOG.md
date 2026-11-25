# Changelog

All notable changes to this project will be documented in this file.

> 格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)。

## [Unreleased]

- [新功能] src/data_provider/social_fund_live.py：按股票实时查询东财十大流通股东，提取社保组合持仓/增减/退出信号；ETF 显式标 not_applicable
- [新功能] src/data_provider/social_fund_snapshot.py：本地归一化快照降级源，统一标注 coverage=stale_snapshot
- [改进] src/data_provider/adapters.py：SocialFundDataSource 门面改为实时优先、失败回退快照并标明来源；data_provider 自行加载 .env，不再依赖调用方顺序
- [改进] src/monitor/decide.py：社保数据源进程内单例，实时源故障只探测一次，避免逐票重复超时
- [改进] src/monitor/jev_questions.py：社保 state 增加 status/coverage/as_of/exit_period/holders；问句区分「未进前十」「ETF 不适用」「数据不可用」「快照降级」
- [改进] src/monitor/report_writer.py、src/monitor/social_fund_view.py：报告新增社保列与逐股段落，明确「不在名单 ≠ 未持有」
- [改进] scripts/daily_commit_bot.py：每日以 mock JEV 跑通监测全链路，输出到 reports/monitor_shadow/，不占用 AMD 额度
- [测试] src/monitor/tests/test_monitor.py：新增社保提取/门面降级/渲染/数据源缓存用例，共 43 项
- [新功能] 全市场社保持仓观察：fetch_kline.py（东财前复权日 K，替代腾讯/补监控池股）+ observe_allmarket.py（141 只社保持仓股实时近似价 + QoQ 信号 + 监控池交叉），数据落 ~/harness/kline_tencent/，报告 01_报告与md/social_fund_allmarket_obs_*.md
- [新功能] fetch_universe.py 新增 QoQ prev_shares / change_type_qoq 字段（读上季 normalized 算增减），backtest.py 信号分组优先用 change_type_qoq
- [改进] src/monitor/run.py：banner 后输出社保数据源模式（实时优先 / 快照降级），不阻塞运行
- [改进] .env 新增 SOCIAL_FUND_DATA_DIR 指向外置盘归一化目录（.env 不入库）
- [新功能] src/data_provider/adapters.py：SocialSecurityFundDataSource 适配器（读外置盘归一化社保 JSON，fetch_holdings/fetch_fund_summary/fetch_stock_holders/fetch_changes）
- [新功能] src/monitor/jev_questions.py：build_state 新增 social_fund 字段（held/funds_count/total_shares/latest_change/quarter），问题文本追加社保持仓句
- [新功能] src/monitor/decide.py：judge_stock 自动读取社保持仓并注入 JEV state（不可用时显式标 unavailable，不当作未持有）
- [新功能] src/monitor/tests/test_monitor.py：TestSocialFundState 5 项（有持仓/无持仓/文本包含社保句/no_text 更新）
- [测试] src/monitor/tests/test_monitor.py：22 项全过
- [文档] reports/social_fund/daily_YYYYMMDD.md：社保持仓日报（监控池 8 只状态 + 新增/退出/增持/减持 diff + 异动 Top10）
- [新功能] src/stock_codes.py：集中式股票代码注册表（P0=7, P2=1, HK=3, ETF=32, LEGACY=36），所有模块统一引用
- [新功能] src/decision/adapter.py：AMD Decision Model 适配层（Clef / d3 / d3-flash，endpoint=/v1/systemone）
- [新功能] src/decision/registry.json：注册 3 个 AMD 决策模型（Clef primary, d3, d3-flash fallback）
- [新功能] src/monitor/：每日 A 股持仓池 + ETF 监测模块（行情/锚价偏离 → Search API 新闻 → JEV 三问 → 动作映射 → Markdown 报告）
- [新功能] src/monitor/run.py：监测 CLI，支持 --date/--dry-run/--mock-jev/--no-search/--json/--force
- [新功能] src/monitor/session_guard.py：交易时段守卫，仅收盘后运行（09:30-11:30 / 13:00-15:00 连续竞价内跳过）
- [新功能] src/monitor/market.py：真实大盘指数行情（四大指数）+ 本地池聚合，事实层与推断层分离
- [新功能] src/monitor/tests/test_monitor.py：17 项离线单测（JEV 重试、error_code 归一化、动作映射、时段守卫）
- [新功能] reports/monitor/YYYY-MM-DD.md：每日监测报告，CONSIDER_ENTRY/REDUCE/EXIT 加粗标注
- [改进] src/engine/daily_judge.py：新增 --decision-model CLI 开关，第 5.25 步调用 AMD Decision Model
- [改进] src/engine/report.py：新增 C2 节展示 AMD Decision Model 个股判断
- [改进] src/engine/daily_judge.py：股票池引用从 data_loader 迁移到 stock_codes（唯一真源）
- [改进] src/decision/adapter.py：429 速率限制指数退避（4s/8s/12s/16s/20s），最多 5 次重试
- [改进] src/monitor/jev_questions.py：JEV 调用重试/退避（429/transport/bridge_error 按 4s/8s/12s/16s/20s 重试）+ 调用间隔限速
- [改进] src/monitor/jev_questions.py：http_status 429 归一化为 error_code=rate_limit（此前误判为 unknown）
- [改进] src/scripts/fetch/fetch_realtime.py、update_anchor.py：股票代码改引 src/stock_codes.py，补入缺失的荣昌生物 sh688331
- [改进] .env：新增 AMD_API_KEY / AMD_API_BASE / AMD_DECISION_MODEL 配置
- [chore] 安装 @tencent-qqmail/agently-cli：Agent Mail CLI 已授权（xiahshuang@agent.qq.com）

## [2026-10-21] — data_provider 基础设施

### 新功能

- `src/data_provider/base.py`：DataSource 抽象基类 + DataSourceRegistry
- `src/data_provider/adapters.py`：data_loader / jev_adapter / search.client 三个适配器
- `src/data_provider/health.py`：统一健康检查入口

### 改进

- `daily_judge.py`：启动时输出三个数据源的健康状态
- `AGENTS.md`：建立开发治理规范
- `requirements.txt`：锁定核心依赖版本

## [2026-10-21] — 全自动整改

### 新功能

- `scripts/daily_positions_snapshot.py`：持仓每日归档，幂等
- `src/search/probe.py`：`relay_verify_claim()` — relay LLM 池作为第二路独立证据通道

### 改进

- `src/engine/trading_day.py`：中国 A 股静态节假日表（2026-2027），节假日正确识别为 NON_TRADING_DAY
- `src/search/evidence.py`：`RELAY_VERIFIED_TIER=2`，`add_source()` 和 `independent_sources()` 支持 relay_verified 源类型
- `scripts/daily_commit_bot.py`：真实模式运行（去掉 `--mock-jev`/`--mock-search`），串入持仓快照

---
*本项目从 2026-10-21 开始建立 CHANGELOG 纪律。*
