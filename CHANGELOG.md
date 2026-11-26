# Changelog

All notable changes to this project will be documented in this file.

> 格式基于 [Keep a Changelog](https://keepachangelog.com/en/1.0.0/)。

## [Unreleased]

- [新功能] src/data_provider/social_fund_allmarket.py：按社保组合号段（700101xx / 700104xx）反向查询东财十大流通股东，分页拉全不截断；命中 0 行（code=9201）视为正常空结果而非故障
- [新功能] src/scripts/fetch/fetch_social_allmarket.py：全市场社保持仓抓取器，只保留目标季度季末行，变动口径复用 social_fund_live 的 _classify/_delta_shares，输出 holdings_<quarter>.json + holdings_latest.json + manifest.csv
- [改进] src/data_provider/social_fund_snapshot.py：区分全量组合口径（coverage=top10_free_float_snapshot，status=snapshot）与旧首页快照（coverage=stale_snapshot，status=degraded），不再把完整数据说成已知残缺
- [改进] src/monitor/market_social.py：按行 source 判定口径并渲染对应说明；混入旧快照行时保守回落到下限口径；新增 staleness_days，快照超 120 天才提示刷新（正常披露滞后 57 天不报警）
- [测试] src/monitor/tests/test_monitor.py：新增全量组合口径不标下限、新旧行混用回落、过期提醒 120 天阈值、空结果 code=9201、真实错误仍抛错、组合号段覆盖 70010110/70010410/70010418，共 92 项
- [新功能] src/monitor/market_social.py：新增全市场社保动向（覆盖全部社保持仓股，按新进/增持/减持/跌出前十分组，按股票聚合多组合持仓，并与监控池交叉）
- [改进] src/monitor/report_writer.py：报告新增 C「全市场社保动向」段，逐股明细顺延为 D，需重点关注为 F，口径免责为 G
- [测试] src/monitor/tests/test_monitor.py：新增全市场覆盖池外标的、多组合聚合、跌出前十取上期口径、快照下限标注、不可用不渲染空表，共 86 项
- [改进] src/monitor/price_call.py：B0「直接结论」表新增社保（最新期）列，社保动向不再只藏在 B 汇总表与逐股段落
- [新功能] src/monitor/price_call.py：新增 B1「社保基金动向」段，只列本期新进/增持/减持/跌出前十，未进前十单独标注「不代表未持有」，ETF 单列不适用口径
- [修复] src/monitor/run.py：非 dry-run 默认与 md 并排写出 JSON，重渲染报告不必再消耗 JEV 额度
- [测试] src/monitor/tests/test_monitor.py：新增 B0 社保列、state 回退、B1 变动列举、未进前十不误报未持有、ETF 不误归入未进前十、社保不可用不静默中性，共 80 项
- [新功能] 报告头与 JSON 记录运行期模型口径：jev_runtime 汇总请求模型、供应商回显模型（served_models）、实际调用次数/重试/429 次数、时间窗与实际 RPM，配置值不再冒充实测值
- [改进] src/monitor/jev_questions.py：每次 JEV 调用记录 requested_model/served_model/attempts/rate_limited/elapsed_s
- [新功能] src/monitor/runtime_audit.py：新增 summarize_runtime()/render_model_facts()，汇总期望模型、供应商回显模型、调用/重试/429 次数与实际 RPM
- [改进] src/monitor/runtime_audit.py：实际速率改用「相邻调用首尾跨度」算稳态 RPM，避免短批次被 calls/window 高估（3 次 24s = 5.00 RPM，而非 6.58）
- [改进] src/monitor/jev_rate.py：限速闸门拆为独立模块（RPM 5 → 12s/次），jev_questions 再导出保持导入兼容；自动加载仓库 .env 的 MONITOR_JEV_RPM/MONITOR_JEV_MODEL
- [修复] src/monitor/jev_rate.py：限速闸门改为跨进程共享（scratch/jev_rate_gate.json + fcntl.flock，墙钟时间原地写入），收盘 cron 与 heartbeat 并发时共用同一份 5 RPM 预算，不再叠成 10 RPM
- [修复] src/monitor/jev_rate.py：闸门状态里出现过远的未来时刻（时钟回拨/脏文件）时自动失效重置，避免整条链路被卡死
- [修复] src/monitor/run.py：午休（lunch_break）默认跳过，避免生成上午收盘快照报告；--force 仍可强制运行
- [新功能] src/monitor/instance_lock.py：真实运行加单实例锁（scratch/monitor_instance.lock），收盘 cron 与 heartbeat 撞车时第二路直接跳过，避免整轮 24 问被跑两遍
- [改进] src/monitor/social_fund_signal.py：社保事实句拆为独立模块，供 JEV 问句与报告共用
- [改进] src/monitor/report_writer.py：报告头新增「决策模型」「调用速率」两行；mock 运行不计 RPM，模型未回显时显式写「未回显」
- [修复] src/monitor/report_writer.py：逐股段不再写死「AMD Clef 决策模型」，改为按请求模型与供应商回显动态显示（mock / 回显混合 / 未回显都如实标）
- [改进] src/monitor/jev_questions.py：限速统一为 MONITOR_JEV_RPM 单旋钮，默认 5 RPM 串行 12s/次；MONITOR_JEV_MODEL 可覆盖模型名
- [改进] src/monitor/price_call.py：报告新增 B0「直接结论与参考单价」，参考价以现价 ±3% 推算，深跌时提示锚价需人工复核；依据列取真实 action_basis，价格分档不再误标为 JEV
- [改进] src/monitor/market.py：指数成交额按单指数展示（字段 37），明确四大指数成分重叠不可加总
- [改进] src/monitor/report_writer.py：盘中快照报告显式标注「不是当日收盘价」
- [改进] src/monitor/action_map.py：价格分档与 JEV 方向相反时输出显式分歧说明
- [改进] scripts/daily_commit_bot.py：改到 16:10（避开 15:40 heartbeat 真实监测）、交易时段自动跳过、mock 引擎探针，安装时替换旧的 13:00 条目
- [修复] scripts/daily_commit_bot.py：--dry-run 下不再真实执行引擎（原先会写 reports/shadow/ 并消耗真实数据源），只打印计划
- [测试] src/monitor/tests/test_monitor.py：新增运行期模型/速率口径、参考单价、快照标记、成交额口径、跨进程限速闸门、单实例锁、午休时段识别、run() 装配冒烟用例，共 74 项
- [测试] p4-audit/tests/test_backtest.py：R1 旧断言「空注册表=0」在 registry.json 落地后必然失败，改为校验已注册模型与 primary 一致性；新增 R1b 覆盖文件缺失回退空注册表
- [文档] src/decision/registry.py：模块说明从「空候选列表，等待填写」更新为已登记 AMD 三路模型的实际状态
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
