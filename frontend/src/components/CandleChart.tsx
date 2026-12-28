// Свечной график на чистом SVG — без внешних библиотек.
// Данные приходят из /api/candles/{ticker} (T-Invest InvestAPI → фолбэк MOEX ISS).
// Управление: колесо мыши — приблизить/отдалить (вокруг курсора),
// зажать мышь и тянуть — сдвинуть по времени, двойной клик — весь период.
// Наведение на свечу — подсказка с ценами (нативные <title>).
// Справа от последней свечи — прогнозный конус на 3 дня: пунктир — куда цена
// дрейфует сейчас (регрессия по 60 дням), заливка — обычный размах (±1σ).
import { useEffect, useMemo, useRef, useState } from 'react';
import { shortForecast as computeForecast } from '../forecast';

export interface Candle {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

const W = 960;          // логическая ширина (viewBox — растягивается по панели)
const H = 340;          // логическая высота
const PAD_L = 8;        // отступы
const PAD_R = 64;       // справа место под подписи цен
const PAD_T = 10;
const PAD_B = 26;       // снизу место под даты
const VOL_H = 54;       // высота зоны объёмов внизу
const MIN_VISIBLE = 10; // минимум свечей при зуме

function fmt(n: number): string {
  return n >= 100 ? n.toFixed(1) : n >= 1 ? n.toFixed(2) : n.toFixed(4);
}

export default function CandleChart({ candles, why, calib, season }: {
  candles: Candle[]; why?: string;
  calib?: { band_mult: number; drift_scale: number; n?: number } | null;
  season?: boolean;   // режим «сезонность»: годы наложены друг на друга
}) {
  const n = candles.length;
  const [view, setView] = useState<[number, number]>([0, n]);
  const [dragging, setDragging] = useState(false);
  const boxRef = useRef<HTMLDivElement>(null);
  const dragRef = useRef<{ x: number; start: number; count: number } | null>(null);

  // ВАЖНО (баг «чёрный экран 28.12»): ВСЕ хуки — до любых ранних return.
  // Раньше useMemo для прогноза стоял ПОСЛЕ ветки сезонности: при «3Г» он не
  // вызывался, число хуков скакало между рендерами — React валил всё дерево
  // («Rendered fewer hooks than expected»), страница темнела целиком.
  // Прогноз считаем всегда — в сезонном режиме он просто не рисуется.
  const fc = useMemo(() => {
    const r = computeForecast(candles, 60, 3, calib ?? null);
    return r ? { points: r.points, trend: r.trend } : null;
  }, [candles, calib]);

  // новый тикер/данные — сброс окна на всю историю
  useEffect(() => { setView([0, candles.length]); }, [candles]);

  // зум колёсиком: слушатель с passive:false, иначе браузер листает страницу
  useEffect(() => {
    const el = boxRef.current;
    if (!el) return;
    const onWheel = (e: WheelEvent) => {
      e.preventDefault();
      setView(([s, en]) => {
        const count = en - s;
        const factor = e.deltaY > 0 ? 1.25 : 0.8;
        const nc = Math.max(MIN_VISIBLE, Math.min(n, Math.round(count * factor)));
        const rect = el.getBoundingClientRect();
        const frac = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
        let ns = Math.round((s + frac * count) - frac * nc);
        ns = Math.max(0, Math.min(n - nc, ns));
        return [ns, ns + nc];
      });
    };
    el.addEventListener('wheel', onWheel, { passive: false });
    return () => el.removeEventListener('wheel', onWheel);
  }, [n]);

  if (!n) {
    return <p className="muted">Свечей пока нет — рынок закрыт или тикер не найден.</p>;
  }

  // ===== Режим «сезонность»: годы наложены друг на друга =====
  // X — день от начала года (0..365), Y — цена. Прошлые годы — бледные тонкие
  // линии НА ЗАДНЕМ плане (не затирают), текущий год — ПОЛНОЦВЕТНЫЕ СВЕЧИ
  // (просьба владельца 28.12: «текущий год оставь свечами») + флажок цены.
  if (season) {
    const byYear = new Map<number, { d: number; o: number; h: number; l: number; c: number; ts: string; vol: number }[]>();
    for (const c of candles) {
      const dt = new Date(c.ts);
      if (isNaN(dt.getTime())) continue;
      const yr = dt.getFullYear();
      const d = Math.floor((dt.getTime() - new Date(yr, 0, 1).getTime()) / 86400000);
      if (!byYear.has(yr)) byYear.set(yr, []);
      byYear.get(yr)!.push({ d, o: c.open, h: c.high, l: c.low, c: c.close, ts: c.ts, vol: c.volume });
    }
    const years = [...byYear.keys()].sort((a, b) => a - b);
    if (years.length < 2) {
      return <p className="muted">Для сезонности нужно минимум 2 года истории — данные копятся.</p>;
    }
    const cur = years[years.length - 1];
    const all = [...byYear.values()].flat().flatMap((p) => [p.h, p.l]);
    const lo = Math.min(...all), hi = Math.max(...all);
    const span = hi - lo || hi * 0.01 || 1;
    const plotH = H - PAD_T - PAD_B;
    const y = (p: number) => PAD_T + (1 - (p - lo) / span) * plotH;
    const x = (d: number) => PAD_L + (d / 366) * (W - PAD_L - PAD_R);
    const palette = ['#8b93a7', '#5f7fd9', '#4ea88f'];
    const MONTHS = ['янв', 'фев', 'мар', 'апр', 'май', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
    // накопленные дни до начала месяца (невисокосный год)
    const CUM = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    const step = (W - PAD_L - PAD_R) / 366;
    const bw = Math.max(1.6, step * 0.62);   // ширина тела дневной свечи
    const curPts = byYear.get(cur)!;
    const lastPt = curPts[curPts.length - 1];
    return (
      <div>
        <svg viewBox={`0 0 ${W} ${H}`}
             style={{ width: '100%', height: 'auto', display: 'block' }}>
          {/* сетка: уровни цены + месяцы */}
          {[0, 0.25, 0.5, 0.75, 1].map((f) => {
            const p = lo + span * f;
            return (
              <g key={f}>
                <line x1={PAD_L} x2={W - PAD_R} y1={y(p)} y2={y(p)}
                      stroke="var(--border)" strokeWidth={1} />
                <text x={W - PAD_R + 6} y={y(p) + 4} fontSize={11} fill="var(--muted)">{fmt(p)}</text>
              </g>
            );
          })}
          {CUM.map((d, i) => (
            <g key={i}>
              <line x1={x(d)} x2={x(d)} y1={PAD_T} y2={H - PAD_B}
                    stroke="var(--border)" strokeWidth={0.5} opacity={0.5} />
              <text x={x(d) + 3} y={H - PAD_B + 16} fontSize={10} fill="var(--muted)">{MONTHS[i]}</text>
            </g>
          ))}
          {/* прошлые годы — бледные тонкие линии НА ЗАДНЕМ плане */}
          {years.slice(0, -1).map((yr, i) => {
            const pts = byYear.get(yr)!.map((p) => `${x(p.d)},${y(p.c)}`).join(' ');
            const col = palette[i % palette.length];
            return (
              <g key={yr} opacity={0.38}>
                <polyline points={pts} fill="none" stroke={col}
                          strokeWidth={1.1} strokeLinejoin="round" />
                <text x={W - PAD_R - 8} y={y(byYear.get(yr)![byYear.get(yr)!.length - 1].c) - 6}
                      fontSize={10} fill={col} textAnchor="end" fontWeight={500}>{yr}</text>
              </g>
            );
          })}
          {/* текущий год — СВЕЧИ (полноразмерные OHLC, зелёные/красные) */}
          {curPts.map((p, i) => {
            const up = p.c >= p.o;
            const col = up ? 'var(--green)' : 'var(--red)';
            const cx = x(p.d);
            const top = Math.min(y(p.o), y(p.c));
            const h = Math.max(1, Math.abs(y(p.c) - y(p.o)));
            return (
              <g key={i}>
                <title>{`${p.ts.slice(0, 10)} (${cur})  O ${fmt(p.o)}  H ${fmt(p.h)}  L ${fmt(p.l)}  C ${fmt(p.c)}`}</title>
                <line x1={cx} x2={cx} y1={y(p.h)} y2={y(p.l)}
                      stroke={col} strokeWidth={1} opacity={0.9} />
                <rect x={cx - bw / 2} y={top} width={bw} height={h} fill={col} />
              </g>
            );
          })}
          {/* флажок последней цены текущего года — сразу видно, где мы */}
          <line x1={PAD_L} x2={W - PAD_R} y1={y(lastPt.c)} y2={y(lastPt.c)}
                stroke="#f59e0b" strokeWidth={1} strokeDasharray="4 3" opacity={0.9} />
          <rect x={W - PAD_R + 2} y={y(lastPt.c) - 9} width={PAD_R - 4} height={18}
                fill="#f59e0b" rx={3} />
          <text x={W - PAD_R + 6} y={y(lastPt.c) + 4} fontSize={11} fill="#111" fontWeight={600}>
            {fmt(lastPt.c)}
          </text>
          {/* подпись года у последней свечи */}
          <text x={x(lastPt.d) + 6} y={y(lastPt.h) - 6}
                fontSize={11} fill="#f59e0b" fontWeight={700}>{cur}</text>
        </svg>
        <p className="muted" style={{ margin: '2px 0 0', fontSize: 12 }}>
          🔁 Сезонность: годы наложены (X — день года). <b style={{ color: '#f59e0b' }}>{cur}</b> — свечи
          (зелёные вверх, красные вниз) с флажком текущей цены; бледные линии — {years.slice(0, -1).join(', ')}.
          Совпадают подъёмы/провалы в одни месяцы — значит, сезонность живая.{' '}
          {why ? <span title={why}>ℹ️</span> : null}
        </p>
      </div>
    );
  }

  const [s0, e0] = [Math.max(0, Math.min(view[0], n - 1)),
                    Math.max(Math.min(view[1], n), Math.min(view[0], n - 1) + MIN_VISIBLE)];
  const vis = candles.slice(s0, e0);
  const m = vis.length;

  // конус рисуем, когда окно досматривает последнюю свечу (иначе — за краем);
  // прогноз откалиброван журналом (band_mult/drift_scale), если накопились факты
  const fut = e0 === n && fc ? fc.points.length : 0;

  let lo = Math.min(...vis.map((c) => c.low));
  let hi = Math.max(...vis.map((c) => c.high));
  if (fut && fc) {
    lo = Math.min(lo, ...fc.points.map((p) => p.lower));
    hi = Math.max(hi, ...fc.points.map((p) => p.upper));
  }
  const span = hi - lo || hi * 0.01 || 1;   // защита от «плоской» бумаги
  const yMin = lo - span * 0.03;
  const yMax = hi + span * 0.03;
  const plotH = H - PAD_T - PAD_B - VOL_H - 6;
  const y = (p: number) => PAD_T + (1 - (p - yMin) / (yMax - yMin)) * plotH;

  const maxVol = Math.max(...vis.map((c) => c.volume)) || 1;
  const volTop = H - PAD_B - VOL_H;
  const volY = (v: number) => volTop + VOL_H - (v / maxVol) * (VOL_H - 6);

  const step = (W - PAD_L - PAD_R) / (m + fut);
  const bw = Math.max(1.5, step * 0.62);   // ширина тела свечи

  // перетаскивание: сдвиг окна по горизонтали мыши
  const onMouseDown = (e: React.MouseEvent) => {
    dragRef.current = { x: e.clientX, start: s0, count: e0 - s0 };
    setDragging(true);
  };
  const onMouseMove = (e: React.MouseEvent) => {
    const d = dragRef.current;
    if (!d || !boxRef.current) return;
    const rect = boxRef.current.getBoundingClientRect();
    const shift = Math.round(((d.x - e.clientX) / rect.width) * d.count);
    let ns = Math.max(0, Math.min(n - d.count, d.start + shift));
    setView([ns, ns + d.count]);
  };
  const endDrag = () => { dragRef.current = null; setDragging(false); };
  const reset = () => setView([0, n]);

  // сетка: ~5 ценовых уровней и ~6 дат
  const priceTicks = Array.from({ length: 5 }, (_, i) => yMin + ((yMax - yMin) * i) / 4);
  const dateIdx = Array.from({ length: Math.min(6, m) }, (_, i) =>
    Math.floor((i * (m - 1)) / Math.max(1, Math.min(6, m) - 1)));

  const last = candles[n - 1];
  const gridLines = priceTicks.map((p, i) => (
    <g key={`g${i}`}>
      <line x1={PAD_L} x2={W - PAD_R} y1={y(p)} y2={y(p)}
            style={{ stroke: 'var(--border)' }} strokeWidth={1} />
      <text x={W - PAD_R + 6} y={y(p) + 4} fontSize={11} style={{ fill: 'var(--muted)' }}>{fmt(p)}</text>
    </g>
  ));

  const dateLabels = dateIdx.map((i) => (
    <text key={`d${i}`} x={PAD_L + step * i + step / 2} y={H - 8}
          fontSize={11} style={{ fill: 'var(--muted)' }} textAnchor="middle">
      {vis[i].ts.slice(5, 10)}
    </text>
  ));

  const bodies = vis.map((c, i) => {
    const up = c.close >= c.open;
    const color = up ? 'var(--green)' : 'var(--red)';
    const cx = PAD_L + step * i + step / 2;
    const yO = y(c.open); const yC = y(c.close);
    const top = Math.min(yO, yC);
    const h = Math.max(1, Math.abs(yC - yO));
    const volH = Math.max(1, (c.volume / maxVol) * (VOL_H - 6));
    const title = `${c.ts.slice(0, 10)}  O ${fmt(c.open)}  H ${fmt(c.high)}  L ${fmt(c.low)}  C ${fmt(c.close)}  V ${Math.round(c.volume).toLocaleString('ru-RU')}`;
    return (
      <g key={i}>
        <title>{title}</title>
        <line x1={cx} x2={cx} y1={y(c.high)} y2={y(c.low)}
              style={{ stroke: color }} strokeWidth={1} />
        <rect x={cx - bw / 2} y={top} width={bw} height={h} style={{ fill: color }} />
        <rect x={cx - bw / 2} y={volY(c.volume)} width={bw} height={volH}
              style={{ fill: color }} opacity={0.35} />
      </g>
    );
  });

  const ly = y(last.close);
  const lastVisible = last.close >= yMin && last.close <= yMax;
  const zoomed = e0 - s0 < n;
  return (
    <div ref={boxRef}
         style={{ position: 'relative', userSelect: 'none' }}>
      {/* подсказка и кнопка сброса */}
      <div style={{ position: 'absolute', top: 4, left: 8, fontSize: 11, color: 'var(--muted)',
                    pointerEvents: 'none' }}>
        колесо — приблизить · мышь зажать — сдвинуть{zoomed &&
          <> · показано {s0 + 1}–{e0} из {n}</>}{fut && fc &&
          <> · справа 3 свечи-призрака — прогноз на 3 дня, пишется в журнал и сверяется с фактом{calib && (calib.n ?? 0) >= 10 && ` · калибровка ×${calib.band_mult.toFixed(2)}`}</>}
      </div>
      {zoomed && (
        <button onClick={reset} title="Показать все 60 свечей"
                style={{ position: 'absolute', top: 2, right: 8, fontSize: 11,
                         background: 'var(--border)', color: 'var(--text)', border: 'none',
                         borderRadius: 4, padding: '2px 8px', cursor: 'pointer' }}>
          ⟲ вся история
        </button>
      )}
      <svg viewBox={`0 0 ${W} ${H}`}
           style={{ width: '100%', height: 'auto', display: 'block',
                    cursor: dragging ? 'grabbing' : 'grab' }}
           onMouseDown={onMouseDown} onMouseMove={onMouseMove}
           onMouseUp={endDrag} onMouseLeave={endDrag}
           onDoubleClick={reset}>
        {gridLines}
        {bodies}
        {fut && fc && (() => {
          const x0 = PAD_L + step * (m - 1) + step / 2;
          const y0 = y(candles[n - 1].close);
          const fpts = fc.points;
          const fUp = fpts.map((p, j) => `${PAD_L + step * (m + j) + step / 2},${y(p.upper)}`);
          const fDn = fpts.map((p, j) => `${PAD_L + step * (m + j) + step / 2},${y(p.lower)}`).reverse();
          const lastF = fpts[fpts.length - 1];
          const color = fc.trend === 'up' ? 'var(--green)'
            : fc.trend === 'down' ? 'var(--red)' : '#3b82f6';
          return (
            <g>
              {/* фоновая заливка ±1σ — обычный размах колебаний вокруг дрейфа */}
              <polygon points={`${x0},${y0} ${fUp.join(' ')} ${fDn.join(' ')}`}
                       fill={color} opacity={0.1} />
              {/* прогнозные свечи-призраки: открытие = центр прошлого дня, закрытие = центр тренда */}
              {fpts.map((p, j) => {
                const open = j === 0 ? last.close : fpts[j - 1].center;
                const cx = PAD_L + step * (m + j) + step / 2;
                const yO = y(open); const yC = y(p.center);
                const top = Math.min(yO, yC);
                const h = Math.max(1, Math.abs(yC - yO));
                const day = j + 1;
                const dir = p.center >= open ? 'вверх' : 'вниз';
                return (
                  <g key={j}>
                    <title>{`Прогноз, день ${day}: открытие ~${fmt(open)} → закрытие ~${fmt(p.center)} (${dir}), коридор [${fmt(p.lower)} … ${fmt(p.upper)}] (±1σ).${why ? `\n\nПОЧЕМУ:\n${why}` : ''}`}</title>
                    <line x1={cx} x2={cx} y1={y(p.upper)} y2={y(p.lower)}
                          stroke={color} strokeDasharray="3 2" strokeWidth={1} />
                    <rect x={cx - bw / 2} y={top} width={bw} height={h}
                          fill={color} fillOpacity={0.25} stroke={color}
                          strokeDasharray="2 2" strokeWidth={1} rx={1} />
                  </g>
                );
              })}
              <text x={PAD_L + step * (m + 2) + step / 2 + 4} y={y(lastF.center) + 3}
                    fontSize={10} fill={color} fontWeight={600}>
                {fmt(lastF.center)}
              </text>
            </g>
          );
        })()}
        {lastVisible && (
          <>
            <line x1={PAD_L} x2={W - PAD_R} y1={ly} y2={ly}
                  stroke="#f59e0b" strokeWidth={1} strokeDasharray="4 3" />
            <rect x={W - PAD_R + 2} y={ly - 9} width={PAD_R - 4} height={18}
                  fill="#f59e0b" rx={3} />
            <text x={W - PAD_R + 6} y={ly + 4} fontSize={11} fill="#111" fontWeight={600}>
              {fmt(last.close)}
            </text>
          </>
        )}
        {dateLabels}
      </svg>
    </div>
  );
}
