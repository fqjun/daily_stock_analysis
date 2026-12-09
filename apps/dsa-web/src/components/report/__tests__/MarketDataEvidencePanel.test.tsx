import { render, screen } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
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
  });
});
