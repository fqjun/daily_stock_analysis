import type { MarketDataEvidence } from '../types/analysis';

const tools: Record<string, [string, string]> = {
  get_realtime_quote: ['行情快照', 'Quote snapshot'],
  get_daily_history: ['历史日线', 'Daily bars'],
  get_archived_security_snapshot: ['单证券盘后归档', 'Archived security'],
  get_postclose_market_session: ['市场盘后归档', 'Archived market session'],
  get_archived_dividend_spread: ['红利股债利差', 'Dividend yield spread'],
  get_capital_flow: ['个股资金流', 'Stock capital flow'],
  get_historical_minute_bars: ['历史分钟线', 'Historical minute bars'],
  get_valuation_history: ['历史估值', 'Historical valuation'],
  get_quarterly_financial_indicators: ['季度财务指标', 'Quarterly financial indicators'],
  search_stock_news: ['资讯检索', 'News search'],
};

const statuses: Record<string, [string, string]> = {
  ok: ['可用', 'Available'],
  partial: ['部分可用', 'Partial'],
  no_data: ['无数据', 'No data'],
  unavailable: ['不可用', 'Unavailable'],
  restricted: ['访问受限', 'Access restricted'],
  stale: ['已过期', 'Stale'],
  cooldown: ['冷却跳过', 'Skipped during cooldown'],
  not_supported: ['不支持', 'Not supported'],
  not_enabled: ['未启用', 'Disabled'],
  error: ['取数错误', 'Fetch error'],
  failed: ['取数失败', 'Fetch failed'],
  timeout: ['超时', 'Timed out'],
  budget_exhausted: ['请求预算用尽', 'Request budget exhausted'],
  unknown: ['状态未确认', 'Unverified status'],
};

const modes: Record<string, [string, string]> = {
  historical: ['历史', 'Historical'],
  historical_quarterly_indicators: ['历史季度指标', 'Historical quarterly indicators'],
  snapshot: ['快照', 'Snapshot'],
  realtime: ['实时', 'Real time'],
  delayed: ['延迟', 'Delayed'],
};

const bases: Record<string, [string, string]> = {
  exchange_year_end_cap: ['交易所年鉴年末市值集中度', 'Exchange year-end market-cap concentration'],
  float_cap_turnover: ['换手率推算流通市值集中度', 'Turnover-implied float-cap concentration'],
  market_pb: ['日度正 PB 中位数', 'Daily median positive P/B'],
  market_pb_monthly: ['月度 PB 样本', 'Monthly P/B series'],
  native_close_archive: ['个股日终估值归档', 'Archived closing valuation'],
  official_dp2: ['中证官方 D/P2', 'Official CSI D/P2'],
  implied_estimate: ['价格与全收益指数推算', 'Estimate from price and gross-return indices'],
};

const reasons: Record<string, [string, string]> = {
  after_cutoff: ['归档在查询截止后才取得', 'Archive acquired after the requested cutoff'],
  timestamp_unverified: ['行情时间未验证', 'Quote time is unverified'],
  missing_package: ['该交易日尚无归档', 'No archive for that trading date'],
  date_not_in_postclose_archive: ['该交易日尚无盘后归档', 'No post-close archive for that trading date'],
  date_not_in_close_archive: ['该交易日尚无估值归档', 'No valuation archive for that trading date'],
  source_not_observed_by_cutoff: ['截止时尚未取得归档', 'Archive unavailable at the requested cutoff'],
  trade_not_verified: ['归档中未确认成交', 'Archive does not establish a trade'],
};

function label(translations: Record<string, [string, string]>, value: string, language: 0 | 1) {
  return Object.hasOwn(translations, value) ? translations[value][language] : value;
}

export function formatMarketDataEvidence(entry: MarketDataEvidence, locale: 0 | 1) {
  const localized = (zh: string, en: string) => locale ? en : zh;
  const fields = [
    [localized('证券', 'Security'), entry.security],
    [localized('来源', 'Source'), entry.source],
    [localized('数据时间', 'Data time'), entry.dataTime ?? localized('未取得', 'Unavailable')],
    [localized('采集或入库时间', 'Acquired at'), entry.observedAt],
    [localized('请求交易日', 'Requested date'), entry.requestedDate],
    [localized('查询截止时间', 'Requested cutoff'), entry.requestedCutoff],
    [localized('数据属性', 'Data mode'), entry.mode && label(modes, entry.mode, locale)],
    [localized('数据口径', 'Data basis'), entry.basis && label(bases, entry.basis, locale)],
    [localized('价格单位', 'Price unit'), entry.priceUnit],
    [localized('成交量单位', 'Volume unit'), entry.volumeUnit],
    [localized('金额单位', 'Amount unit'), entry.amountUnit],
    [localized('复权', 'Adjustment'), entry.adjustment === 'none'
      ? localized('不复权', 'Unadjusted') : entry.adjustment],
    [localized('状态原因', 'Reason'), entry.reason && label(reasons, entry.reason, locale)],
    [localized('缓存', 'Cache'), entry.cache === 'stale' ? localized('过期', 'Stale')
      : entry.cache === 'hit' ? localized('命中', 'Hit') : entry.cache],
    [localized('回退原因', 'Fallback reason'), entry.fallbackReason],
    [localized('工具调用阶段', 'Tool stages'), entry.stages?.join(' / ')],
  ];
  return { title: label(tools, entry.tool, locale), status: label(statuses, entry.status, locale), fields };
}
