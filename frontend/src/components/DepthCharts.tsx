// Графики глубокого анализа (3 года): цена с коридором и выбросами,
// подводная просадка и сезонность по месяцам. Чистый SVG, без библиотек.
import { useMemo } from 'react';

export interface DepthPoint { date: string; close: number; dd: number }
export interface SeasonMonth { month: number; 'avg_%': number | null; years: number }
export interface ForecastPoint { date: string; center: number; upper: number; lower: number }
export interface Forecast { trend: string; points: ForecastPoint[] }

interface Props {
  series: DepthPoint[];
  rangeLow: number;
  rangeHigh: number;
  outliers: { date: string; 'move_%': number }[];
  seasonality: SeasonMonth[];
  currentMonth: number;
  price: number;
  forecast?: Forecast | null;
}

const W = 960; const H = 240; const PAD_R = 56; const PAD_T = 8; const PAD_B = 22;

function fmt(n: number): string {
  return Math.abs(n) >= 100 ? n.toFixed(0) : Math.abs(n) >= 1 ? n.toFixed(1) : n.toFixed(2);
}

// ---------- цена + коридор + выбросы + прогнозный конус ----------
function PriceChart({ series, rangeLow, rangeHigh, outliers, price, forecast }: Props) {
  const { path, area, dates, outlierMarks, y, ly, cone } = useMemo(() => {
    const n = series.length;
    if (n < 2) return { path: '', area: '', dates: [] as JSX.Element[], outlierMarks: [] as JSX.Element[], y: (_p: number) => 0, ly: 0, cone: null as JSX.Element | null };
    const fpts = forecast?.points ?? [];
    const total = n + Math.max(0, fpts.length - 1);   // конус начинается от последней свечи
    const lo = Math.min(rangeLow, ...series.map((s) => s.close),
                        ...fpts.map((f) => f.lower)) * 0.995;
    const hi = Math.max(rangeHigh, ...series.map((s) => s.close),
                        ...fpts.map((f) => f.upper)) * 1.005;
    const plotH = H - PAD_T - PAD_B;
    const yfn = (p: number) => PAD_T + (1 - (p - lo) / (hi - lo)) * plotH;
    const step = (W - 8 - PAD_R) / (total - 1);
    const pts = series.map((s, i) => `${8 + i * step},${yfn(s.close)}`);
    const xOf = (date: string) => {
      const i = series.findIndex((s) => s.date === date);
      return i >= 0 ? 8 + i * step : null;
    };
    const marks = outliers.map((o, i) => {
      const x = xOf(o.date);
      if (x == null) return null;
      const neg = o['move_%'] < 0;
      return <g key={i}>
        <circle cx={x} cy={yfn(series[series.findIndex((s) => s.date === o.date)].close)}
                r={4} style={{ fill: neg ? 'var(--red)' : 'var(--green)',
                               stroke: 'var(--panel)' }} strokeWidth={1}>
          <title>{o.date}: {o['move_%'] > 0 ? '+' : ''}{o['move_%']}%</title>
        </circle>
      </g>;
    }).filter(Boolean) as JSX.Element[];
    const dIdx = [0, Math.floor(n / 4), Math.floor(n / 2), Math.floor(3 * n / 4), n - 1];
    const labels = dIdx.map((i) => (
      <text key={i} x={8 + i * step} y={H - 6} fontSize={11} style={{ fill: 'var(--muted)' }}
            textAnchor={i === 0 ? 'start' : i === n - 1 ? 'end' : 'middle'}>
        {series[i].date}
      </text>
    ));
    const lastY = yfn(series[n - 1].close);
    const tColor = forecast?.trend === 'up' ? 'var(--green)'
      : forecast?.trend === 'down' ? 'var(--red)' : '#3b82f6';
    let coneEl: JSX.Element | null = null;
    if (fpts.length >= 2) {
      const x0 = 8 + (n - 1) * step;
      const up = fpts.map((f, j) => `${8 + (n - 1 + j) * step},${yfn(f.upper)}`);
      const dn = fpts.map((f, j) => `${8 + (n - 1 + j) * step},${yfn(f.lower)}`).reverse();
      const lastF = fpts[fpts.length - 1];
      coneEl = (
        <g>
          <polygon points={`${x0},${lastY} ${up.join(' ')} ${dn.join(' ')}`} fill={tColor} opacity={0.13} />
          <line x1={x0} y1={lastY} x2={8 + (total - 1) * step} y2={yfn(lastF.center)}
                style={{ stroke: tColor }} strokeDasharray="6 4" strokeWidth={1.6} />
          <line x1={x0} y1={lastY} x2={8 + (total - 1) * step} y2={yfn(lastF.upper)}
                style={{ stroke: tColor, opacity: 0.55 }} strokeDasharray="2 4" strokeWidth={1} />
          <line x1={x0} y1={lastY} x2={8 + (total - 1) * step} y2={yfn(lastF.lower)}
                style={{ stroke: tColor, opacity: 0.55 }} strokeDasharray="2 4" strokeWidth={1} />
          <text x={W - PAD_R + 4} y={yfn(lastF.center) + 4} fontSize={10}
                style={{ fill: tColor }} fontWeight={600}>
            {fmt(lastF.center)}
          </text>
        </g>
      );
    }
    return {
      path: `M${pts.join(' L')}`,
      area: `M${8},${H - PAD_B} L${pts.join(' L')} L${8 + (n - 1) * step},${H - PAD_B} Z`,
      dates: labels,
      outlierMarks: marks,
      y: yfn,
      ly: lastY,
      cone: coneEl,

    };
  }, [series, rangeLow, rangeHigh, outliers, forecast]);

  if (!path) return null;
  return (
    <svg viewBox={`0 0 ${W} ${H}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
      {/* коридор 3 лет */}
      <rect x={8} width={W - 8 - PAD_R} y={y(rangeHigh)} height={Math.max(1, y(rangeLow) - y(rangeHigh))}
            style={{ fill: 'var(--border)' }} opacity={0.25} />
      <line x1={8} x2={W - PAD_R} y1={y(rangeHigh)} y2={y(rangeHigh)}
            style={{ stroke: 'var(--muted)' }} strokeDasharray="4 3" strokeWidth={1} />
      <text x={W - PAD_R + 4} y={y(rangeHigh) + 4} fontSize={10} style={{ fill: 'var(--muted)' }}>макс {fmt(rangeHigh)}</text>
      <line x1={8} x2={W - PAD_R} y1={y(rangeLow)} y2={y(rangeLow)}
            style={{ stroke: 'var(--muted)' }} strokeDasharray="4 3" strokeWidth={1} />
      <text x={W - PAD_R + 4} y={y(rangeLow) + 4} fontSize={10} style={{ fill: 'var(--muted)' }}>мин {fmt(rangeLow)}</text>
      <path d={area} fill="#3b82f6" opacity={0.12} />
      <path d={path} fill="none" stroke="#3b82f6" strokeWidth={1.6} />
      {cone}
      {outlierMarks}
      {/* текущая цена */}
      <circle cx={W - 8 - PAD_R} cy={ly} r={3.5} fill="#f59e0b" />
      <text x={W - PAD_R + 4} y={ly + 4} fontSize={10} fill="#f59e0b" fontWeight={600}>
        {fmt(price)}
      </text>
      {dates}
    </svg>
  );
}

// ---------- подводная просадка ----------
function DrawdownChart({ series }: Props) {
  const { path, maxDd, labels } = useMemo(() => {
    const n = series.length;
    if (n < 2) return { path: '', maxDd: 0, labels: [] as JSX.Element[] };
    const step = (W - 8 - PAD_R) / (n - 1);
    const bottom = H - PAD_B;
    const scale = (H - PAD_T - PAD_B) / Math.min(-5, Math.min(...series.map((s) => s.dd)));
    const yfn = (v: number) => PAD_T - v * scale;   // dd отрицательный → вниз
    const pts = series.map((s, i) => `${8 + i * step},${yfn(s.dd)}`);
    const dIdx = [0, n - 1];
    const lab = dIdx.map((i) => (
      <text key={i} x={8 + i * step} y={H - 6} fontSize={11} style={{ fill: 'var(--muted)' }}
            textAnchor={i === 0 ? 'start' : 'end'}>{series[i].date}</text>
    ));
    return { path: `M${8},${bottom} L${pts.join(' L')} L${8 + (n - 1) * step},${bottom} Z`, maxDd: Math.min(...series.map((s) => s.dd)), labels: lab };
  }, [series]);
  if (!path) return null;
  return (
    <svg viewBox={`0 0 ${W} ${H / 2}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
      <path d={path} fill="#ef4444" opacity={0.35} />
      <text x={12} y={16} fontSize={11} fill="#ef4444">
        Просадка от максимума (подводная часть) · максимум {maxDd}%
      </text>
      {labels}
    </svg>
  );
}

// ---------- сезонность ----------
const MONTHS = ['янв', 'фев', 'мар', 'апр', 'май', 'июн',
  'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];

function SeasonChart({ seasonality, currentMonth }: Props) {
  const vals = seasonality.filter((m) => m['avg_%'] != null).map((m) => m['avg_%'] as number);
  const maxAbs = Math.max(1, ...vals.map((v) => Math.abs(v)));
  const cw = (W - 8 - PAD_R) / 12;
  const mid = (H - PAD_T - PAD_B) / 2 + PAD_T;
  const scale = (mid - PAD_T) / maxAbs;
  return (
    <svg viewBox={`0 0 ${W} ${H / 2}`} style={{ width: '100%', height: 'auto', display: 'block' }}>
      <line x1={8} x2={W - PAD_R} y1={mid} y2={mid} style={{ stroke: 'var(--muted)' }} strokeWidth={1} />
      {seasonality.map((m) => {
        const v = m['avg_%'];
        const x = 8 + (m.month - 1) * cw;
        const h = v == null ? 0 : Math.abs(v) * scale;
        const cur = m.month === currentMonth;
        return (
          <g key={m.month}>
            {cur && <rect x={x + 1} y={PAD_T} width={cw - 2} height={H - PAD_T - PAD_B}
                          fill="#f59e0b" opacity={0.12} rx={4} />}
            {v != null && (
              <rect x={x + cw * 0.22} width={cw * 0.56}
                    y={v >= 0 ? mid - h : mid}
                    height={Math.max(1.5, h)}
                    style={{ fill: v >= 0 ? 'var(--green)' : 'var(--red)' }}
                    opacity={cur ? 1 : 0.75}
                    rx={2}>
                <title>{MONTHS[m.month - 1]}: {v > 0 ? '+' : ''}{v}% (лет {m.years})</title>
              </rect>
            )}
            <text x={x + cw / 2} y={H - 6} fontSize={10.5}
                  style={{ fill: cur ? '#f59e0b' : 'var(--muted)' }} textAnchor="middle"
                  fontWeight={cur ? 700 : 400}>
              {MONTHS[m.month - 1]}
            </text>
            {v != null && (
              <text x={x + cw / 2} y={v >= 0 ? mid - h - 3 : mid + h + 11}
                    fontSize={9.5}
                    style={{ fill: v >= 0 ? 'var(--green)' : 'var(--red)' }} textAnchor="middle">
                {v > 0 ? '+' : ''}{v}
              </text>
            )}
          </g>
        );
      })}
    </svg>
  );
}

export default function DepthCharts(props: Props) {
  return (
    <div>
      <div style={{ margin: '8px 0 2px' }} className="muted">Цена за 3 года, коридор мин–макс,
        точки — резкие дневные выбросы. Справа — <b>прогнозный конус</b>: пунктир — куда цена
        дрейфует сейчас (центр), заливка — обычный размах колебаний (±1σ). Оценка, не гарантия:</div>
      <PriceChart {...props} />
      <div style={{ margin: '8px 0 2px' }} className="muted">Подводная просадка (сколько теряли
        от максимума и как выкарабкивались):</div>
      <DrawdownChart {...props} />
      <div style={{ margin: '8px 0 2px' }} className="muted">Сезонность по месяцам, % (среднее
        за годы наблюдений; жёлтым — текущий месяц):</div>
      <SeasonChart {...props} />
    </div>
  );
}
