// Общий прогнозный движок фронтенда: тот же алгоритм, что forecast_cone в
// app/depth.py (регрессия по последним N закрытиям + коридор ±1σ).
// Используется свечным графиком (свечи-призраки) и журналом прогнозов.
import type { Candle } from './components/CandleChart';

export interface FPoint { date?: string; center: number; upper: number; lower: number }

export interface ShortFc {
  points: FPoint[];
  trend: 'up' | 'down' | 'flat';
  base_price: number;
  fit_days: number;
}

export interface Calib { band_mult: number; drift_scale: number }

// dates для точек: ISO-дата прогнозного дня (для журнала прогнозов)
export function shortForecast(
  candles: Candle[],
  fitDays = 60,
  horizon = 3,
  calib?: Calib | null,
  withDates = false,
): ShortFc | null {
  const closes = candles.map((c) => c.close);
  if (closes.length < 30) return null;
  const k = Math.min(fitDays, closes.length);
  const yv = closes.slice(-k);
  let sx = 0, sy = 0, sxy = 0, sxx = 0;
  for (let i = 0; i < k; i++) { sx += i; sy += yv[i]; sxy += i * yv[i]; sxx += i * i; }
  const den = k * sxx - sx * sx;
  if (!den) return null;
  let slope = (k * sxy - sx * sy) / den;
  const inter = (sy - slope * sx) / k;
  slope *= calib?.drift_scale ?? 1.0;   // самокоррекция: гасим дрейф, если не угадывали
  let sum = 0, sum2 = 0;
  for (let i = 1; i < k; i++) { const r = yv[i] / yv[i - 1] - 1; sum += r; sum2 += r * r; }
  const m2 = k - 1;
  const mean = sum / m2;
  const vol = Math.sqrt(Math.max(0, sum2 / m2 - mean * mean));
  const bandMult = calib?.band_mult ?? 1.0;
  const price = yv[k - 1];
  const baseDate = new Date(candles[candles.length - 1].ts.slice(0, 10));
  const points: FPoint[] = [];
  for (let t = 1; t <= horizon; t++) {
    const c = inter + slope * (k - 1 + t);
    const w = price * vol * Math.sqrt(t) * bandMult;
    const d = new Date(baseDate.getTime() + t * 86400000);
    points.push({
      ...(withDates ? { date: d.toISOString().slice(0, 10) } : {}),
      center: c, upper: c + w, lower: c - w,
    });
  }
  const chg = (points[points.length - 1].center - price) / price;
  const band = (points[points.length - 1].upper - points[points.length - 1].lower) / 2 / price;
  const trend = chg > 0.35 * band ? 'up' : chg < -0.35 * band ? 'down' : 'flat';
  return { points, trend, base_price: price, fit_days: k };
}

// проговорка тренда человеческим языком
export function trendWord(t: 'up' | 'down' | 'flat'): string {
  return t === 'up' ? 'вверх' : t === 'down' ? 'вниз' : 'боковик';
}
