import { render, screen, within } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import apiClient from '../../../api';
import { historyApi } from '../../../api/history';
import { toCamelCase } from '../../../api/utils';
import type { ReportDetails } from '../../../types/analysis';
import { MarketDataEvidencePanel } from '../MarketDataEvidencePanel';

describe('MarketDataEvidencePanel', () => {
  it('preserves real archive dates, sources, units and distinct request cutoffs', () => {
    const details = toCamelCase<ReportDetails>({
      market_data_evidence: [
        {
          tool: 'get_archived_security_snapshot', status: 'ok', source: 'tdx',
          data_time: '2026-12-04', observed_at: '2026-12-05T05:47:50+00:00',
          price_unit: 'CNY', adjustment: 'none', stages: ['technical'],
        },
        {
          tool: 'get_daily_history', status: 'no_data',
          requested_cutoff: '2026-12-04T15:00:00+08:00', reason: 'after_cutoff',
        },
        { tool: 'get_capital_flow', status: 'restricted' },
      ],
    });
    render(<MarketDataEvidencePanel entries={details.marketDataEvidence} language="zh" />);
    expect(screen.getByRole('heading', { name: '行情与数据证据' })).toBeInTheDocument();
    expect(screen.getByText('tdx')).toBeInTheDocument();
    expect(screen.getByText('2026-12-04')).toBeInTheDocument();
    expect(screen.getByText('2026-12-05T05:47:50+00:00')).toBeInTheDocument();
    expect(screen.getByText('2026-12-04T15:00:00+08:00')).toBeInTheDocument();
    expect(screen.getByText('CNY')).toBeInTheDocument();
    expect(screen.getByText('归档在查询截止后才取得')).toBeInTheDocument();
    expect(screen.getByText('访问受限')).toBeInTheDocument();
    expect(screen.getAllByText('未取得')).toHaveLength(2);
  });

  it('localizes state and omits evidence for legacy reports', () => {
    const { rerender } = render(<MarketDataEvidencePanel entries={null} language="en" />);
    expect(screen.queryByRole('heading', { name: 'Market Data Evidence' })).not.toBeInTheDocument();
    rerender(<MarketDataEvidencePanel entries={[{
      tool: 'get_realtime_quote', status: 'ok', mode: 'snapshot', reason: 'timestamp_unverified',
    }]} language="en" />);
    expect(screen.getByText('Snapshot')).toBeInTheDocument();
    expect(screen.getByText('Quote time is unverified')).toBeInTheDocument();
    expect(screen.queryByText('Real time')).not.toBeInTheDocument();
    expect(screen.queryByText('Data basis')).not.toBeInTheDocument();
  });

  it.each([
    ['zh', '数据口径', '红利股债利差',
      ['日度正 PB 中位数', '月度 PB 样本', '中证官方 D/P2', '价格与全收益指数推算']],
    ['en', 'Data basis', 'Dividend yield spread',
      ['Daily median positive P/B', 'Monthly P/B series', 'Official CSI D/P2', 'Estimate from price and gross-return indices']],
  ] as const)('renders distinct bases from historical API reports in %s', async (language, field, dividendTitle, labels) => {
    const snapshots = [
      { tool: 'get_postclose_market_session', status: 'ok', source: 'baostock', mode: 'historical', basis: 'market_pb',
        data_time: '2026-11-30', observed_at: '2026-12-06T01:51:22.176798+08:00' },
      { tool: 'get_postclose_market_session', status: 'ok', source: 'legulegu', mode: 'historical', basis: 'market_pb_monthly',
        data_time: '2026-11-30', observed_at: '2026-12-05T14:29:04+00:00', requested_cutoff: '2026-12-05T22:29:04+08:00' },
      { tool: 'get_archived_dividend_spread', status: 'ok', security: '000922', source: 'csi_and_chinabond',
        mode: 'historical', basis: 'official_dp2', data_time: '2026-12-04', observed_at: '2026-12-05T13:05:32.285508+00:00' },
      { tool: 'get_archived_dividend_spread', status: 'ok', security: '000922', source: 'csi_price_gross_and_chinabond',
        mode: 'historical', basis: 'implied_estimate', data_time: '2026-12-04', observed_at: '2026-12-05T15:32:52.290943+00:00' },
    ];
    const get = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: { details: { market_data_evidence: snapshots } } });
    try {
      const report = await historyApi.getDetail(42);
      expect(get).toHaveBeenCalledWith('/api/v1/history/42');
      render(<MarketDataEvidencePanel entries={report.details?.marketDataEvidence} language={language} />);
      const cards = screen.getAllByRole('listitem');
      expect(cards).toHaveLength(snapshots.length);
      expect(screen.getAllByRole('heading', { name: dividendTitle })).toHaveLength(2);
      for (const [index, card] of cards.entries()) {
        const evidence = within(card);
        expect(evidence.getByText(field)).toBeInTheDocument();
        expect(evidence.getByText(labels[index])).toBeInTheDocument();
        expect(evidence.getByText(snapshots[index].source)).toBeInTheDocument();
        expect(evidence.getByText(snapshots[index].data_time)).toBeInTheDocument();
        expect(evidence.getByText(snapshots[index].observed_at)).toBeInTheDocument();
      }
      expect(within(cards[1]).getByText('2026-12-05T22:29:04+08:00')).toBeInTheDocument();
    } finally {
      get.mockRestore();
    }
  });

  it('labels both archived market-cap concentration bases', () => {
    render(<MarketDataEvidencePanel entries={[
      { tool: 'get_postclose_market_session', status: 'ok', basis: 'exchange_year_end_cap' },
      { tool: 'get_postclose_market_session', status: 'ok', basis: 'float_cap_turnover' },
    ]} language="zh" />);
    expect(screen.getByText('交易所年鉴年末市值集中度')).toBeInTheDocument();
    expect(screen.getByText('换手率推算流通市值集中度')).toBeInTheDocument();
  });
});
