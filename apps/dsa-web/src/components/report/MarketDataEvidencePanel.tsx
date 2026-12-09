import type { MarketDataEvidence, ReportLanguage } from '../../types/analysis';
import { formatMarketDataEvidence } from '../../utils/marketDataEvidence';
import { normalizeReportLanguage } from '../../utils/reportLanguage';
import { Badge, Card } from '../common';

export function MarketDataEvidencePanel({
  entries,
  language,
}: {
  entries?: MarketDataEvidence[] | null;
  language?: ReportLanguage;
}) {
  if (!entries?.length) return null;
  const locale = normalizeReportLanguage(language) === 'en' ? 1 : 0;
  const localized = (zh: string, en: string) => locale ? en : zh;

  return (
    <Card variant="bordered" padding="md" className="home-panel-card">
      <h2 className="mb-3 text-sm font-semibold text-foreground">
        {localized('行情与数据证据', 'Market Data Evidence')}
      </h2>
      <ul className="grid grid-cols-1 gap-2 md:grid-cols-2">
        {entries.map((entry, index) => {
          const { title, status, fields } = formatMarketDataEvidence(entry, locale);
          return (
            <li key={`${entry.tool}-${index}`} className="home-subpanel p-3">
              <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
                <h3 className="text-sm font-medium text-foreground">{title}</h3>
                <Badge variant={entry.status === 'ok' ? 'success' : 'default'}>
                  {status}
                </Badge>
              </div>
              <dl className="space-y-1 text-xs leading-5">
                {fields.map(([title, value]) => value && (
                  <div key={title} className="grid grid-cols-[minmax(0,1fr)_minmax(0,1.4fr)] gap-2">
                    <dt className="text-muted-text">{title}</dt>
                    <dd className="break-words text-foreground">{value}</dd>
                  </div>
                ))}
              </dl>
            </li>
          );
        })}
      </ul>
    </Card>
  );
}
