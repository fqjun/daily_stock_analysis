# 同一股票工作区的共享取数

独立部署无须设置任何新选项。嵌套在股票工作区、已经获准使用及缓存供应商数据的部署，可以在其现有运行环境中显式启用以下能力。

| 开关值 | 对应入口 |
|---|---|
| `baostock_protection` | BaoStock SDK 会话及逻辑查询 |
| `baostock_stock_basic` | 实际查询 BaoStock 名称时，与主仓和技能共享基本资料 |
| `baostock_qfq_daily` | 沪深 A 股相同起止日期的 BaoStock 前复权日线；与主仓换手率入口及技能共用同一原始记录 |
| `baostock_quarterly` | Agent 工具 `get_quarterly_financial_indicators`，按沪深 A 股、年份和季度读取 BaoStock 最新版本指标；与主仓和技能共享 |
| `sse_margin` | Agent 工具 `get_margin_data` 传入 `trade_date` 及 `.SH` 后缀，使用上交所指定日期明细 |
| `szse_margin` | Agent 工具 `get_margin_data` 传入 `trade_date` 及 `.SZ` 后缀，使用深交所对账后的明细 |
| `szse_margin_report_cache` | 与 `szse_margin` 同时启用，主仓、DSA 和技能按指定交易日共用已校验的深市明细 |
| `baostock_valuation_history` | Agent 工具 `get_valuation_history`，按沪深 A 股及明确日期窗口与主仓、技能共享不复权日频估值 |
| `baostock_history_minute` | Agent 工具 `get_historical_minute_bars`，按沪深 A 股及历史截止日读取与主仓、Brooks 和 a-stock-data 共用的分钟缓存 |
| `tdx_postclose_market` | Agent 工具 `get_postclose_market_session` 按交易日读取本地通达信盘后市场。显式选择 `basis=industry_concentration` 可读含 ST 的中上协行业成交额 CR3 区间。选择 `basis=market_pb` 可读沪深已成交普通 A 股的正 PB 中位数及五年窗口覆盖，支持 `all` 和 `without_st`。两项均须带时区的 `as_of`，缺席交易日不代填。 `get_active_turnover_session` 只读已核验的年末活跃流通市值截面。 |
| `tdx_archived_security` | Agent 工具 `get_archived_security_snapshot`，按证券、交易日和证据截止时点读取本地通达信盘后包及已验证证券资料 |
| `eastmoney_protection` | 既有东财直连、DSA 自有 `clist` 分页和 AKShare 已核查的 A 股／ETF 日线。开启后跳过无法约束重试及分页的旧 AKShare 批量入口，以及无法暴露 HTTP 拒绝的筹码分布 SDK。筹码入口仍检查同一日线端点的冷却，允许独立来源处理后续请求。东财程序化使用条件单独确认 |
| `tencent_quote` | DSA 腾讯个股路由、主仓和两份技能可共享 `qt.gtimg.cn` 报价快照。仅在程序化访问和短期缓存均获准时开启 |

`STOCK_DATA_SHARED_CAPABILITIES` 是逗号分隔的能力。设置 `STOCK_DATA_SHARED_DB` 为同一台机器上已授权的绝对 SQLite 路径，`STOCK_DATA_SHARED_ENTITLEMENT` 为非秘密授权范围名称。不同授权范围的数据键隔离。对于明确开启的能力，协调模块或文件不可用时，相关入口按原错误或数据缺失机制传播，避免跳过保护发请求。去掉相应能力开关即可回到原入口。尚有效的访问限制必须保留并遵守。

开启 `eastmoney_protection` 后，资金流和未指定日期的两融使用已接入保护的东财入口。资金流结果会保留可取得的个股和行业状态、数据时点与请求诊断。默认沿用上游的 AkShare 入口。

项目持久试点使用 `.local/stock-data/baostock-shared.sqlite3` 和权益 `local-research-baostock`。五项试点均已通过，从主仓运行 `. ./投研会/scripts/verified_baostock.ps1`，在该 PowerShell 内启动各仓入口。启动器只读取已验收能力清单，并拒绝覆盖当前会话的其它共享数据库。回滚在同一会话运行 `. ./投研会/scripts/verified_baostock.ps1 -Disable` 再重启入口，保留持久库及已有冷却。运行中的服务不会自动切换。

日线缓存按证券、完整起止日、前复权基准日和权益隔离。含当日数据的窗口直接走查询，保留原交易状态。缓存热读沿用原始采集时间。DSA 仍输出其惯用列，Agent 历史工具在取得该能力时附带日线来源时间及单位。[BaoStock 本地行情与复权指引](https://www.baostock.com/mainContent?file=localdatafactorInfo.md)

季度指标使用显式报告期。结果按盈利、偿债和现金流分组，保留各自披露日期、采集时间、金额和股本单位、真实零值及缺失字段。查询采用供应商当前修订版本，适用于报告期研究。回测需要另行取得当时已知版本，完整财务报表及既有综合基本面继续通过各自的入口获取。

历史估值要求明确沪深市场，例如 `600519.SH`，查询窗口含起止日最多 92 个自然日，截止日须早于北京时间当天。它返回估值倍数、不复权收盘价（元）、换手率（百分点）、交易与 ST 标志。缺值保留空值，真实零值与负估值保留。实际数据截止日可能早于查询截止日。返回供应商当前修订的数据，当时已知版本需要另行核验。

要复现某个交易日已归档的日终版本，可在同一工具给出相同的起止日期及带时区的 `as_of`。例如 `get_valuation_history(stock_code="600519.SH", start_date="2026-12-04", end_date="2026-12-04", as_of="2026-12-06T18:00:00+08:00")`。工具读取本地 BaoStock 批量快照，分别返回交易日、归档采集时间和查询截止。当天无档或截止时归档尚不可知时返回明确的缺失状态，本入口不回退至实时网络查询。

历史分钟线支持 5、15、30、60 分钟周期和最多 320 根。截止日须早于北京时间当天，可给出明确起始日或仅指定截止日读取尾段。使用工作区现有分钟校验和有超时的取数子进程，返回不复权价格、成交股数、人民币成交额、实际截止时间和交易时段覆盖。冷读分别统计 SDK 逻辑查询及 TCP 会话，热读均为零。数据用于历史研究。

腾讯报价以带市场的完整证券集合及访问权益为键。不同顺序可复用同集合，小批查询不复用大批缓存。只有当日、完整且证券身份通过校验的批次可缓存 10 秒。旧交易日仍可展示为过期快照，保留原报价时点和本次采集时间。行情性质为 `snapshot`，历史证据尚不足以判定盘中延迟。每个共享 HTTP 调用只发起一次 HTTPS 请求，不跟随跳转。共享限速为至少 5 秒间隔及单路并发，明确拒绝时跨已接入入口暂停，尊重 `Retry-After`。`request_count` 是当前批次的客户端调用次数，批内多条记录的该字段不可相加。等待方复用同次执行结果时，`shared_waited` 为真，当前调用次数为零。

DSA 管理器现有腾讯个股选源保留。两种腾讯别名合为一次尝试，Agent 报告保留供应商原报价时点、采集时点、缓存命中及旧日期状态。共享分支不混合证券市场、报价日期或时点不同的补充字段。ETF 与指数继续按 DSA 原业务路由处理，主仓和技能的显式证券报价仍按原入口使用。移除 `tencent_quote` 即可关闭共享，已有供应商禁止访问条件仍须遵守。 [实测范围](../../reports/GOAL_ACCEPTANCE_EVIDENCE.json)

Agent 工厂在首次建立工具列表时读取能力开关。在进程启动前配置所需能力。关闭对应能力后，下一次启动不注册其工具。

盘后市场工具需要明确交易日，可选沪深北含 ST 或剔除 ST 的样本。返回上涨、下跌、平盘、涨跌幅分布、人民币成交额、成交额集中度和 MA20 中各自的分母。有同口径归档时另附前十交易日成交额比较及按规则计算的收盘涨停候选。包哈希或成交样本不一致的分项留空，日期缺报返回 `no_data`。工具只读现有归档，该能力本身只需开关值，当前文件无需配置 SQLite 或供应商凭据。采集时间指盘后 ZIP 入库时间。

单证券归档工具需要交易所后缀、证券类型、准确交易日和含时区的 `as_of`。例如查询 `000001.SH` 时选 `index`，查询 `000001.SZ` 时选 `a_share`。读取工作区已有归档，通达信盘后包须通过哈希和入库时间校验。早于入库时间时，盘后价格状态为 `after_cutoff`。有可验证成交时返回不复权 OHLC、参考昨收及单位，保留 ETF 份数和指数点数。可用的历史股本、证券状态及行业证据分列，缺值保留空值。停牌使用对应公告证据。此能力单独启用，无须设置共享缓存连接或供应商凭据。

`sse_daily_capitalization` 保留已取得的上交所公司日成交披露及展示精度。与本地盘后归档的原价、成交量、成交额通过核对时，可附上带舍入假设的 A 股整股区间。发行人整股披露仍由 `caps` 按报告期和可知时间计算。观测时间较晚时只返回 `after_cutoff`。量价比对有分歧时保留披露值和差额，市值集中度复算排除该样本。

单 Agent 和多 Agent 决策仪表盘都会从实际调用的行情、历史、资金流、盘后市场、财务和资讯工具提取 `market_data_evidence`。详细 Markdown 和历史 Markdown 导出使用同一字段。报告区分数据日期、归档取得时间和请求截止时间，同时保留可获得的来源、单位、复权、缓存及错误状态。缺报或早于归档截止时间时数据日期留空。没有提供时点的报价标为快照。

单证券归档的报告证据可以使用已核实的停牌公告。只有该日证券主数据中的停牌事实已知且为真，报告才显示 `confirmed_suspension`。若该日归档同时显示成交，报告显示 `suspension_trade_conflict`，供投研者核对。原始报价观测字段继续保留独立含义。

多 Agent 记录参与的阶段，同一证据合并阶段名称。情报等可降级阶段失败时，其工具已返回的证据继续参与汇总。预算不足但仍能生成降级报告时，报告保留已经取得的工具证据。技术和情报阶段仅在相应工作区能力启用后看到归档工具。没有证据字段的早期历史记录保持原样。

同步报告、异步任务结果和历史详情通过 `details.market_data_evidence` 提供专用字段，Web 报告在「行情与数据证据」展示来源、实际数据时间、归档时间、查询截止时间、单位和状态。请求日期与实际数据时点独立显示，缺少实际时点时显示「未取得」。公共字段不包含请求头、原始异常或原始 URL。旧报告没有工具证据时不显示该区块。

若资产负债率与同条记录的资产权益比呈现 100 倍的单位差异，指标值留空，`quality_flags.liabilityToAsset` 保留供应商原值和交叉检查依据，供使用方回查财报。

东财共享保护使用同一发起间隔和并发许可。DSA 自行发起的分页逐页计数，沿用任务截止时间及共享请求预算。已接入的 AKShare 日线按 SDK 调用计数。AKShare 1.20.71 的 A 股、ETF 和港股批量行情以及行业、概念板块排行使用内部重试，HTTP 429 最多可重复三次每页。概念排行还会轮换主机。共享模式在调用这些 SDK 入口之前检查现存冷却，没有冷却时返回 `unsupported/sdk_pagination_unbounded`，两种情况下均为零上游请求。已有独立来源可以继续回退，DSA 自有分页仍按每页执行，关闭共享选项时旧独立模式入口保持原契约。已有进程内行情缓存继续使用。

并发共享失败时，DSA 的历史分钟、估值和指定季度工具会保留可用的冷却范围、Unix 秒截止时间和数字业务码。等待方的 `shared_failure_replayed` 表示复用了另一个调用的失败，`request_count: 0` 只针对该等待方的本次共享操作。首发调用次数沿用各入口的计数。已明确允许使用过期缓存的内部调用可在缓存结果的 `failure` 字段查询刷新失败原因。

启用共享保护时，DSA 跳过当前 efinance SDK 中关闭证书校验的日线入口，允许管理器继续尝试其它来源。受管路径要求正常证书校验，并拒绝和已激活的旧东财请求补丁同时运行。其它 SDK 业务仍使用原路径。该开关用于协调已获准的接口调用，访问权限仍由供应商确认。

## 交易所份额及公告共享保护

在已符合交易所访问条件的部署中，`exchange_etf_shares` 保护 `market-indicators/refresh.py` 的沪深 ETF 份额查询。清算后份额仍按同日交易所报告读取。深市短报告按页核验和扣除 HTTP 额度。预览超过 20 页时，受管入口读取一次交易所同日 XLSX，核对日期、记录数及首屏份额显示精度后返回整数份额。预览和导出各扣一次额度。上交所报告保留一次请求上限。

DSA 的公开公告查询仍需 `OFFICIAL_DISCLOSURE_INTEL`。工作区再启用 `exchange_disclosures`，可让沪深交易所公告共享 HTTP 预算和冷却，并保留失败原因和请求次数。两个交易所独立处理。开启这些选项不会启动采集任务。命名共享任务会在发送前拒绝尚未接入护栏的央行 RSS。独立 RSS 路由可继续按原配置读取。 [上交所数据用途](https://www.sse.com.cn/home/legal/) · [真实验收](../../reports/GOAL_ACCEPTANCE_EVIDENCE.json#p8c_etf_and_announcements_guarded_sse_live)

## 交易所两融定日查询

个人非商业研究可根据所需交易所选择相应能力。例如 `get_margin_data(stock_code="159915.SZ", trade_date="2026-12-01")`。单次至多发出沪市 1 次或深市 2 次 HTTP 请求，与主仓 CLI 共享交易所级限速和冷却。上交所样本未披露融券余额金额与合计时，返回 `partial` 和 `null`。未传日期的旧查询保留原入口。 [上交所声明](https://www.sse.com.cn/home/legal/) · [深交所声明](https://www.szse.cn/application/laws/)


## 同一任务的跨进程请求预算

在共享存储已配置的环境中，调度者可以用 `stock_data_shared.protection.shared_operation(cache, entitlement, maximum, wait_seconds)` 打开一个有截止时间的任务，使用 `operation.child_environment(env)` 为同一批子进程递交原有的运行参数。该方法传入同一 SQLite 路径、权益分区和临时任务标识。各路径的原有额度、限速、冷却和业务校验继续生效。

- 任务剩余额度由 SQLite 事务协调。请求护栏即将把控制权交给上游时扣减，按 `http`、`sdk_query`和 `tcp_session` 分开计数。如果扣减后进程立即崩溃，该次仍保留为一次已分配尝试。
- 供应商冷却、锁等待超时和发送前取消时，链路保留原因，任务剩余额度保留。调度者退出任务时，同组子进程后续请求返回 `shared_operation_closed`。
- 沪深交易所两融路径已在 DSA、主仓和 a-stock-data 技能共用一个任务预算。在有该任务标识但没启用交易所开关时，交易所两融调用会在发送前结束。无共享任务的独立使用流程继续保留。
- 该任务预算覆盖走 `ProviderGuard` 的入口。SDK 逻辑查询与实际 HTTP 次数分开记录。未受护栏管理的入口仍需逐项迁移。


## 深市两融明细按交易日共享

同时启用 `szse_margin,szse_margin_report_cache` 后，取数层先用 JSON 预览核对交易日和总条数，再下载 XLSX 并对账首屏证券识别和金额。仅校验通过的明细可写入本机共享库，复用窗口为 120 秒。同交易日、供应商、权益和契约版本的请求共享一次在途取数，验证完整表后各入口再按证券筛选。试点仅限个人非商业研究可用的库范围。 [深交所声明](https://www.szse.cn/application/laws/)

结果保留披露交易日、原采集时间、XLSX SHA-256 和当前调用计数。缓存命中或跟随其他进程的返回不扣上游额度。一份已发布的报告不含某证券时，仍可用同表查其他证券。报告未发布、工作簿校验失败、上游限制及取数预算不足都不写入可复用数据缓存。过期时由后续合格请求重新核验，已过期的数据不用于回退。

## 共享缓存维护

在项目根目录使用 `& $PY -B ./stock_data_shared/cache.py $db` 查看已有库里可清理的条目和 SQLite 空间。预览以只读模式访问数据库，SQLite 可能创建 WAL 或 SHM 协调文件。维护需明确指定保留期，例如 `& $PY -B ./stock_data_shared/cache.py $db --apply --retained-seconds 86400`。此例在缓存到期后再保留一天，部署时应按业务仍允许回读的旧缓存期限选择。清理提交为一个本地事务，保留有效租约、提供商冷却及付费台账。报告中的 `reusable_bytes` 是可复用页空间，`database_file_bytes`、`wal_file_bytes` 和 `shm_file_bytes` 分别是磁盘文件大小。正常读写流程继续按原 TTL 和租约运行。

验收时，历史分钟、前复权日线和历史估值的共享记录 TTL 为 1 小时，基础资料和季报为 6 小时。已有历史记录在有效期内跨仓复用。季度资料仍返回已覆盖的三类指标及其部分状态。 [实取与跨进程热读](../../reports/GOAL_ACCEPTANCE_EVIDENCE.json#p8e_local_baostock_verified_activation)

工作区可选项 `sina_public_financial_reports` 为 `quotes.sina.cn` 旧财报读取纳入共享 HTTP 预算和拒绝冷却。主仓、DSA、独立技能及技能副本共用护栏。没有权限样本时保持关闭，命名任务中的未配置入口零发包。该路由无需凭据、不进行持久化响应缓存，也不会自动调用新浪正式付费服务。旧公开端点的单票利润表样本见 L18。受管链路及业务分类已离线验收。 [新浪财经协议](https://finance.sina.com.cn/roll/2021-05-12/doc-ikmxzfmm2033220.shtml) · [验收记录](../../reports/GOAL_ACCEPTANCE_EVIDENCE.json)
