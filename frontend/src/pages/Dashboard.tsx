import { useCallback, useEffect, useMemo, useState } from 'react';
import type { CSSProperties } from 'react';
import CandleChart from '../components/CandleChart';
import DepthCharts from '../components/DepthCharts';
import { shortForecast } from '../forecast';
import {
  api, AdvisorAnswer, AdvisorStatus, AnalyzeResponse, CandlesResponse, Health,
  LlmStats, NewsItem, ScoreCard, WatchlistScoreResponse,
} from '../api';

// Классы активов как в терминале: чипы переключают подборку бумаг
const CLASSES: Record<string, string[]> = {
  'Акции': ['SBER', 'GAZP', 'LKOH', 'GMKN', 'YDEX', 'ROSN', 'NVTK', 'MTSS', 'TATN', 'VTBR', 'OZON', 'AFLT'],
  'Фьючерсы': ['IMOEXF', 'SiM7', 'BRM6', 'GDZ6'],
  'Валюты': ['USD000UTSTOM', 'CNYRUB_TOM'],
  'Индексы': ['IMOEX', 'RTSI'],
};

// Расшифровка тикеров для подсказки при наведении: что это за бумага
const TICKER_NAMES: Record<string, string> = {
  // Акции
  SBER: 'Сбербанк — крупнейший банк России',
  GAZP: 'Газпром — газовый монополист',
  LKOH: 'Лукойл — нефтяная компания',
  GMKN: 'Норникель — металлы и добыча (никель, палладий)',
  YDEX: 'Яндекс — технологический холдинг',
  ROSN: 'Роснефть — государственная нефтяная компания',
  NVTK: 'НОВАТЭК — производство сжиженного газа (СПГ)',
  MTSS: 'МТС — телеком-оператор',
  TATN: 'Татнефть — нефтяная компания Татарстана',
  VTBR: 'ВТБ — государственный банк',
  OZON: 'Ozon — маркетплейс',
  AFLT: 'Аэрофлот — авиаперевозчик',
  // Фьючерсы (краткие)
  IMOEXF: 'Фьючерс на индекс МосБиржи',
  SiM7: 'Фьючерс на курс доллар/рубль',
  BRM6: 'Фьючерс на нефть Brent',
  GDZ6: 'Фьючерс на золото',
  // Валюты
  USD000UTSTOM: 'Доллар США к рублю (срочный рынок)',
  CNYRUB_TOM: 'Юань к рублю (срочный рынок)',
  // Индексы
  IMOEX: 'Индекс МосБиржи — 50 крупнейших акций России',
  RTSI: 'Индекс РТС — то же, в долларах',
};

interface PortfolioPosition {
  ticker: string; name: string; lots: number | string;
  current_price: number; value_rub: number; unrealized_pnl_rub: number;
}
// Бумага из полного справочника биржи (/api/instruments/all)
interface InstrItem {
  ticker: string; name: string; lot: number;
  class_code: string; instrument_type: string;
}
interface Portfolio {
  demo: boolean; total_rub: number; available_cash_rub: number;
  positions: PortfolioPosition[];
}
// Ориентировочная выручка от роста: прогноз на 3 дня по позициям (/api/portfolio/growth)
interface GrowthPos { "change_3d_%": number; expected_profit_rub: number; center_3d: number }
interface GrowthResp {
  positions: Record<string, GrowthPos>;
  expected_profit_total: number;
}

// Журнал прогнозов: прогноз → факт → точность → самокоррекция
interface FcVerdict {
  date: string; center: number; upper: number; lower: number;
  actual?: number; in_corridor?: boolean; dir_ok?: boolean;
  "dev_%": number; expired?: boolean;
}
interface FcJournalRow {
  id: number; ticker: string; created_at: string; base_date: string;
  base_price: number; horizon_days: number; trend: string; source: string;
  points: FcVerdict[] | null; verdicts: FcVerdict[] | null;
  revisions: number; status: string;
}
interface FcCalib { band_mult: number; drift_scale: number; n: number }
interface FcAccuracy {
  points_total: number; "hit_rate_%": number | null; "dir_rate_%": number | null;
  calibration: { global: FcCalib; tickers: Record<string, FcCalib> };
  correction_note?: string | null;
}
interface SwingSig { strategy: string; action: string; confidence: number; reasons: string[] }
interface SwingBt {
  strategy: string; "total_return_%": number | null;
  "alpha_vs_risk_free_%": number | null; trades: number | null;
  "win_rate_%": number | null; "max_drawdown_%": number | null;
  avg_hold_bars: number | null; exit_reasons: Record<string, number>;
}
interface SwingResp {
  ticker: string; vote: 'BUY' | 'SELL' | 'HOLD'; score: number; agree: number;
  signals: SwingSig[]; backtests: SwingBt[]; "fee_%": number;
  error?: string;
}
interface SwingAcc {
  total: { n: number; win: number; loss: number; "win_rate_%": number | null };
  pending: number;
  weeks: { week: string; n: number; win: number; loss: number;
           "win_rate_%": number; "avg_chg_%": number }[];
}
const SWING_LABELS: Record<string, string> = {
  swing_zscore: 'Z-score провала',
  swing_pullback: 'Отскок в растущем',
  swing_breakout: 'Пробой с объёмом',
};
// простые объяснения «наверх» блоков (просьба владельца 30.12: понятным языком)
const PLAIN_BOX: CSSProperties = {
  border: '1px solid var(--border)', borderRadius: 8, padding: '8px 12px',
  margin: '6px 0 10px', background: 'var(--bg-soft, rgba(127,127,127,.08))',
  fontSize: 13, lineHeight: 1.5,
};
// модели торговли (стили): свинг / моментум / позиционная / долгосрочная
interface StyleBt { trades: number; open?: boolean; "win_rate_%": number | null;
  "total_return_%": number | null; "avg_trade_%": number | null }
interface StyleCard {
  id: string; name: string; horizon: string; entry_rule: string; exit_rule: string;
  action: 'BUY' | 'WAIT' | 'EXIT'; confidence: number; reasons: string[];
  backtest: StyleBt;
}
interface StylesResp { items: StyleCard[]; error?: string }

// Локальное время МСК для мини-новостей
function hhmm(ts: string): string {
  try { return new Date(ts).toLocaleTimeString('ru-RU', { hour: '2-digit', minute: '2-digit' }); }
  catch { return ''; }
}

export default function Dashboard() {
  const [ticker, setTicker] = useState('OZON');
  const [health, setHealth] = useState<Health | null>(null);
  const [data, setData] = useState<CandlesResponse | null>(null);
  const [decision, setDecision] = useState<AnalyzeResponse | null>(null);
  // платный GPT-советник (getmerlin.in): вопрос/ответ на карточке анализа
  const [gptBusy, setGptBusy] = useState(false);
  const [gptMsg, setGptMsg] = useState('');
  const [gptAnswer, setGptAnswer] = useState<AdvisorAnswer | null>(null);
  const [loading, setLoading] = useState(false);
  const [analyzing, setAnalyzing] = useState(false);
  const [error, setError] = useState('');
  // Вкладки, чтобы не листать длинную простыню панелей
  const [tab, setTab] = useState('main');
  const [watchlist, setWatchlist] = useState<ScoreCard[]>([]);
  const [wlLoading, setWlLoading] = useState(false);
  const [depth, setDepth] = useState<any | null>(null);
  const [depthLoading, setDepthLoading] = useState(false);
  // GPT-мнение по 3-летней истории (кнопка на «Аналитике»)
  const [gptHist, setGptHist] = useState<{ answer: string; verdict?: string | null;
    confidence?: number | null; saved?: boolean } | null>(null);
  const [gptHistBusy, setGptHistBusy] = useState(false);
  const [llmStats, setLlmStats] = useState<LlmStats | null>(null);
  const [news, setNews] = useState<NewsItem[]>([]);
  const [newsLoading, setNewsLoading] = useState(false);
  const [assetClass, setAssetClass] = useState('Акции');
  const [portfolio, setPortfolio] = useState<Portfolio | null>(null);
  const [growth, setGrowth] = useState<GrowthResp | null>(null);
  const [pfLoading, setPfLoading] = useState(false);
  // журнал прогнозов: точность по факту + текущая калибровка
  const [fcAcc, setFcAcc] = useState<FcAccuracy | null>(null);
  const [fcHist, setFcHist] = useState<FcJournalRow[]>([]);
  const [fjBusy, setFjBusy] = useState(false);

  const loadFcJournal = useCallback(() => {
    api.get<FcAccuracy>('/api/forecast/accuracy').then(setFcAcc).catch(() => setFcAcc(null));
    api.get<{ forecasts: FcJournalRow[] }>('/api/forecast/history?limit=40')
      .then((r) => setFcHist(r.forecasts || []))
      .catch(() => setFcHist([]));
  }, []);

  useEffect(() => { loadFcJournal(); }, [loadFcJournal]);

  // калибровка прогноза текущего тикера (личная, если накопилось ≥10 фактов)
  const calib = useMemo(() => {
    const c = fcAcc?.calibration;
    return c ? (c.tickers[ticker] ?? c.global) : null;
  }, [fcAcc, ticker]);

  // каждый прогноз свечей-призраков пишется в журнал — потом сверится с фактом
  useEffect(() => {
    if (!data?.candles?.length) return;
    const fc = shortForecast(data.candles, 60, 3, calib, true);
    if (!fc) return;
    // дешёвые бумаги (<10 ₽): 2 знака схлопывают коридор в ноль — берём 4
    const nd = fc.base_price >= 10 ? 100 : 10000;
    const px = (v: number) => Math.round(v * nd) / nd;
    api.post('/api/forecast/record', {
      ticker,
      base_price: px(fc.base_price),
      trend: fc.trend,
      fit_days: fc.fit_days,
      horizon_days: 3,
      source: 'dashboard',
      points: fc.points.map((p) => ({
        date: p.date,
        center: px(p.center),
        upper: px(p.upper),
        lower: px(p.lower),
      })),
    }).catch(() => {});
  }, [data, ticker, calib]);

  const verifyForecasts = useCallback(() => {
    setFjBusy(true);
    api.post('/api/forecast/verify', {})
      .catch(() => {})
      .finally(() => { loadFcJournal(); setFjBusy(false); });
  }, [loadFcJournal]);

  useEffect(() => {
    api.get<Health>('/api/health').then(setHealth).catch(() => {});
    api.get<{ llm: LlmStats }>('/api/stats')
      .then((r) => setLlmStats(r.llm))
      .catch(() => setLlmStats(null));
  }, []);

  // Скоринг-карточки ватчлиста: быстрый взгляд, где что сильного — без LLM.
  const loadWatchlist = useCallback(() => {
    setWlLoading(true);
    api.get<WatchlistScoreResponse>('/api/watchlist-score')
      .then((r) => setWatchlist(r.scores))
      .catch(() => setWatchlist([]))
      .finally(() => setWlLoading(false));
  }, []);

  // Живые новости в кабину: сразу видно, что происходит на рынке
  const loadNews = useCallback(() => {
    setNewsLoading(true);
    api.get<{ news: NewsItem[] }>('/api/news?limit=12')
      .then((r) => setNews(r.news || []))
      .catch(() => setNews([]))
      .finally(() => setNewsLoading(false));
  }, []);

  useEffect(() => { loadWatchlist(); loadNews(); }, [loadWatchlist, loadNews]);

  const load = useCallback(async (t: string, days: number) => {
    setLoading(true); setError(''); setData(null);
    try {
      const resp = await api.get<CandlesResponse>(`/api/candles/${t}?days=${days}`);
      setData(resp);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setLoading(false);
    }
  }, []);

  // Период графика: 2 месяца / год / 3 года (в 3-годах — наложение лет для сезонности)
  const PERIODS: [string, number, string][] = [
    ['2М', 60, '2 месяца — дневные свечи, прогнозный конус на 3 дня'],
    ['1Г', 365, 'Год — видна динамика и уровни за 12 месяцев'],
    ['3Г', 1150, '3 года, наложение лет: каждый год своей линией поверх остальных — сезонность видна сразу'],
  ];
  const [period, setPeriod] = useState('2М');
  const days = PERIODS.find((p) => p[0] === period)![1];

  useEffect(() => { load(ticker, days); setDecision(null); setDepth(null); }, [ticker, days, load]);

  // Реальный счёт T-Invest: позиции + свободные деньги
  const loadPortfolio = useCallback(() => {
    setPfLoading(true);
    api.get<Portfolio>('/api/portfolio')
      .then(setPortfolio)
      .catch(() => setPortfolio(null))
      .finally(() => setPfLoading(false));
    // ориентировочная выручка от роста (прогноз на 3 дня по каждой позиции)
    api.get<GrowthResp>('/api/portfolio/growth')
      .then(setGrowth)
      .catch(() => setGrowth(null));
  }, []);

  useEffect(() => { loadPortfolio(); }, [loadPortfolio]);
  // счёт должен обновляться сам (просьба владельца 28.12: «счёт как будто
  // не обновляется, а автопилот пишет что купил») — каждые 45 с + после
  // каждого фокуса на вкладке
  useEffect(() => {
    const id = setInterval(loadPortfolio, 45000);
    const onVis = () => { if (document.visibilityState === 'visible') loadPortfolio(); };
    document.addEventListener('visibilitychange', onVis);
    return () => { clearInterval(id); document.removeEventListener('visibilitychange', onVis); };
  }, [loadPortfolio]);

  // ===== Подборка «что купить на сумму» (тех + ансамбль + новости) =====
  interface RecPick {
    ticker: string; score?: number; verdict?: string;
    ensemble_vote?: string; ensemble_score?: number; news_tone?: number;
    price: number; lot: number; lot_cost: number; rank?: number;
    lots_fit?: number; source?: string; error?: string;
    instrument_type?: string;
  }
  interface RecResponse {
    cash: number; market_trend?: string; universe?: string;
    picks: RecPick[]; skipped: RecPick[]; skipped_count: number;
    scanned?: number;
  }
  const [rec, setRec] = useState<RecResponse | null>(null);
  const [recLoading, setRecLoading] = useState(false);
  const [recError, setRecError] = useState('');
  const [recUniverse, setRecUniverse] = useState<'watch' | 'all'>('all');
  const [recClass, setRecClass] = useState<string>('all');
  // GPT-согласование подборки (владелец 30.12: «должен делать большую подборку,
  // затем отправлять её в GPT для полноты данных»): после скана топ-6 влезающих
  // бумаг автоматически уходят в GPT — вердикты дорисовываются на карточках.
  interface RecGptItem { ticker: string; verdict?: string | null; confidence?: number | null;
    answer?: string; error?: string; }
  const [recGpt, setRecGpt] = useState<Record<string, RecGptItem>>({});
  const [recGptBusy, setRecGptBusy] = useState(false);
  const [recGptNote, setRecGptNote] = useState('');

  const availCash = portfolio ? Math.floor(portfolio.available_cash_rub) : 0;

  const gptCheckPicks = useCallback((tickers: string[]) => {
    setRecGptBusy(true); setRecGpt({}); setRecGptNote('');
    api.post<{ items: RecGptItem[] }>('/api/model-portfolio/gpt-check', { tickers })
      .then((r) => {
        const map: Record<string, RecGptItem> = {};
        for (const it of (r.items || [])) map[it.ticker] = it;
        setRecGpt(map);
        const bad = (r.items || []).filter((i) => i.error).length;
        if (bad) setRecGptNote(`GPT ответил не по всем: ${bad} из ${(r.items || []).length}`);
      })
      .catch((e) => setRecGptNote(`GPT не ответил: ${(e as Error).message}`))
      .finally(() => setRecGptBusy(false));
  }, []);

  const loadRecommend = useCallback((amount: number, universe: 'watch' | 'all') => {
    setRecLoading(true); setRecError('');
    api.get<RecResponse>(`/api/recommend?cash=${encodeURIComponent(amount)}&universe=${universe}`)
      .then((r) => {
        setRec(r);
        // большая подборка → сразу в GPT (топ-6 влезающих в кассу)
        const tops = (r.picks || []).slice(0, 6).map((p) => p.ticker);
        if (tops.length) gptCheckPicks(tops);
      })
      .catch((e) => { setRec(null); setRecError((e as Error).message || 'скан не прошёл'); })
      .finally(() => setRecLoading(false));
  }, [gptCheckPicks]);

  const CLASS_LABELS: Record<string, string> = {
    all: 'Все', share: 'Акции', etf: 'Фонды', currency: 'Валюты', future: 'Фьючерсы',
  };
  const recPicksFiltered = rec
    ? rec.picks.filter((p) => recClass === 'all' || p.instrument_type === recClass)
    : [];

  const toneLabel = (t: number | undefined) => {
    if (t == null || t === 0) return { txt: 'новости нейтральные', cls: 'hold' };
    if (t > 0) return { txt: 'новости хорошие', cls: 'buy' };
    return { txt: 'новости плохие', cls: 'sell' };
  };

  // ===== Автопилот: таймер сам сканирует счёт и пишет советы =====
  interface AgentAdvice {
    ticker: string; kind: string; price?: number; score?: number;
    ensemble_vote?: string; news_tone?: number; action?: string;
    confidence?: number; reason?: string; stop_loss_price?: number | null;
    take_profit_price?: number | null; advice_source?: string; error?: string;
    position?: { lots?: number; pnl?: number };
  }
  interface AgentEntry {
    ts: string; trigger?: string; cash?: number | null;
    market_trend?: string | null; advice: AgentAdvice[]; error?: string;
    executions?: { ticker?: string; action?: string; error?: string;
                   orders?: { type?: string; error?: string }[] }[];
  }
  interface AgentStatus {
    enabled: boolean; interval_min: number; adaptive?: boolean;
    effective_interval_min?: number; running: boolean; auto: boolean;
    last_run: string | null; last_error: string | null;
  }
  const [agentSt, setAgentSt] = useState<AgentStatus | null>(null);
  const [agentHist, setAgentHist] = useState<AgentEntry[]>([]);
  const [agentBusy, setAgentBusy] = useState(false);
  const [execMsg, setExecMsg] = useState('');
  // РУЧНИК: сколько лотов покупать — вводится пользователем в карточке вердикта
  const [manualLots, setManualLots] = useState(1);
  // РУЧНИК в шапке: быстрая сделка по выбранной бумаге без запуска анализа
  const [quickLots, setQuickLots] = useState(1);
  const [quickMsg, setQuickMsg] = useState('');
  // блокировка кнопок на время запроса: урок 28.12 — 4 клика подряд за 30 с
  // послали 4 одинаковые покупки SBER (кнопка не «висела», а ждала ответа)
  const [quickBusy, setQuickBusy] = useState(false);
  // ПОЛНЫЙ справочник биржи для шапки: все бумаги всех классов с описаниями
  const [allInstr, setAllInstr] = useState<Record<string, InstrItem[]> | null>(null);
  const [chipFilter, setChipFilter] = useState('');
  // список чипов свёрнут по умолчанию (30 шт) — раскрывается кнопкой «Ещё N»
  const [chipsOpen, setChipsOpen] = useState(false);

  useEffect(() => {
    api.get<Record<string, InstrItem[]>>('/api/instruments/all')
      .then(setAllInstr)
      .catch(() => setAllInstr(null));
  }, []);

  // Описание выбранной бумаги: из полного справочника или из локальной шпаргалки
  const tickerName = useMemo(() => {
    if (allInstr) {
      for (const items of Object.values(allInstr)) {
        const hit = items.find((i) => i.ticker?.toUpperCase() === ticker.toUpperCase());
        if (hit) return hit.name || TICKER_NAMES[ticker] || '';
      }
    }
    return TICKER_NAMES[ticker] || '';
  }, [allInstr, ticker]);

  // название бумаги по тикеру (для подписей в новостях)
  const tickerNameOf = useCallback((t: string): string => {
    if (allInstr) {
      for (const items of Object.values(allInstr)) {
        const hit = items.find((i) => i.ticker?.toUpperCase() === t.toUpperCase());
        if (hit) return hit.name || TICKER_NAMES[t] || '';
      }
    }
    return TICKER_NAMES[t] || '';
  }, [allInstr]);

  // Расшифровка PnL для плитки «Мои финансы»: что в плюс, что в минус и почему
  const pnlBreakdown = useMemo(() => {
    if (!portfolio?.positions?.length) return '';
    const fmtR = (v: number) => new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(v);
    const pos = portfolio.positions
      .map((p) => ({ t: p.ticker, pnl: Number(p.unrealized_pnl_rub) || 0 }))
      .sort((a, b) => b.pnl - a.pnl);
    const plus = pos.filter((p) => p.pnl > 0);
    const minus = pos.filter((p) => p.pnl < 0);
    const sum = (arr: typeof pos) => arr.reduce((s, p) => s + p.pnl, 0);
    const line = (p: { t: string; pnl: number }) => `${p.t} ${p.pnl >= 0 ? '+' : ''}${fmtR(p.pnl)} ₽`;
    const parts = [
      `Итог: ${sum(pos) >= 0 ? '+' : ''}${fmtR(sum(pos))} ₽ — нереализованный PnL, то есть разница между ценой покупки и текущей ценой по всем открытым бумагам (без учёта комиссий).`,
    ];
    if (plus.length) {
      parts.push(`▲ В плюс (${plus.length} шт, +${fmtR(sum(plus))} ₽): ${plus.slice(0, 6).map(line).join(', ')}${plus.length > 6 ? ` …и ещё ${plus.length - 6}` : ''}. Почему плюс: цена выросла с момента покупки — бумага зарабатывает.`);
    }
    if (minus.length) {
      parts.push(`▼ В минус (${minus.length} шт, −${fmtR(Math.abs(sum(minus)))} ₽): ${minus.slice(0, 6).map(line).join(', ')}${minus.length > 6 ? ` …и ещё ${minus.length - 6}` : ''}. Почему минус: цена просела ниже покупки — либо рынок шатает весь сектор, либо бумага отстаёт; проверь её новости и вердикт модели.`);
    }
    if (!plus.length && !minus.length) parts.push('Все позиции около нуля.');
    return parts.join('\n');
  }, [portfolio]);

  // Расшифровка «выручки от роста за 3 дня»: вклад каждой бумаги (+/−) и почему
  const growthBreakdown = useMemo(() => {
    if (!growth?.positions) return '';
    const fmtR = (v: number) => new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(v);
    const rows = Object.entries(growth.positions)
      .map(([t, g]) => ({ t, prof: Number(g.expected_profit_rub) || 0, chg: Number(g['change_3d_%']) || 0 }))
      .sort((a, b) => b.prof - a.prof);
    if (!rows.length) return '';
    const plus = rows.filter((r) => r.prof > 0);
    const minus = rows.filter((r) => r.prof < 0);
    const line = (r: { t: string; prof: number; chg: number }) =>
      `${r.t} ${r.prof >= 0 ? '+' : ''}${fmtR(r.prof)} ₽ (прогноз ${r.chg >= 0 ? '+' : ''}${r.chg.toFixed(1)}% на 3 дня)`;
    const parts = [
      'Как считается: по каждой бумаге берётся прогнозный конус на 3 дня (регрессия по 60 дням, ±1σ, калибровка журналом) — если цена дойдёт до центра прогноза, счёт получит столько. Это оценка инерции рынка, НЕ гарантия.',
    ];
    if (plus.length) {
      parts.push(`▲ Тянут вверх (${plus.length} шт, +${fmtR(plus.reduce((s, r) => s + r.prof, 0))} ₽): ${plus.slice(0, 6).map(line).join(', ')}${plus.length > 6 ? ` …и ещё ${plus.length - 6}` : ''}.`);
    }
    if (minus.length) {
      parts.push(`▼ Тянут вниз (${minus.length} шт, −${fmtR(Math.abs(minus.reduce((s, r) => s + r.prof, 0)))} ₽): ${minus.slice(0, 6).map(line).join(', ')}${minus.length > 6 ? ` …и ещё ${minus.length - 6}` : ''}. Прогноз вниз — инерция бумаги отрицательная; держать ли — решает вердикт «ДЕРЖАТЬ/ПРОДАТЬ».`);
    }
    return parts.join('\n');
  }, [growth]);

  const executeAdvice = async (tk: string, act: string, lots?: number) => {
    const n = lots && lots > 0 ? lots : 1;
    if (!window.confirm(
      act === 'BUY'
        ? `Купить ${n} лот(ов) ${tk} по текущей цене (и поставить стоп из совета)?`
        : `Продать ${lots ? `${n} лот(ов)` : 'всю позицию'} ${tk} по рынку?`)) return;
    setExecMsg(`исполняю ${act} ${tk}…`);
    try {
      const r = await api.post<{ orders: { type: string; error?: string; status?: string }[] }>(
        '/api/agent/execute', { ticker: tk, action: act, lots: lots ?? undefined });
      const err = r.orders.find((o) => o.error);
      setExecMsg(err ? `⚠ ${err.error}` : `✓ ${act} ${tk}: ордер отправлен (${r.orders.length} шт)`);
      setTimeout(loadAgent, 1000);
    } catch (e) {
      setExecMsg(`⚠ ${(e as Error).message}`);
    }
  };

  // РУЧНИК в шапке: купить/продать выбранное число лотов без запуска анализа.
  // Отличия от «Исполнить» на вердикте: стоп-лосс НЕ ставится (нет совета),
  // повторная покупка разрешена (осознанное усреднение), продажа — частичная.
  const quickTrade = async (act: 'BUY' | 'SELL') => {
    if (quickBusy) return;
    const n = Math.max(1, quickLots || 1);
    if (!window.confirm(
      act === 'BUY'
        ? `Купить ${n} лот(ов) ${ticker} по текущей цене БЕЗ разбора моделью?\n\nСтоп-лосс автоматически НЕ поставится. Если бумага уже в портфеле — это усреднение (докупка).`
        : `Продать ${n} лот(ов) ${ticker} по рынку?\n\nЕсли на счёте меньше ${n} лот(ов) — продастся сколько есть; всю позицию можно продать кнопкой «Продать всё».`)) return;
    setQuickBusy(true);
    setQuickMsg(`отправляю ${act === 'BUY' ? 'покупку' : 'продажу'} ${n} лот(ов) ${ticker}… (кнопки заблокированы до ответа брокера)`);
    try {
      const r = await api.post<{ orders: { type: string; error?: string; status?: string }[] }>(
        '/api/agent/execute', { ticker, action: act, lots: n });
      const rejected = r.orders.find((o) => (o.type || '').endsWith('_rejected'));
      const err = r.orders.find((o) => o.error);
      setQuickMsg(err ? `⚠ ${err.error}`
        : rejected ? `⚠ Брокер отклонил заявку ${ticker} (${rejected.status || 'REJECTED'}) — сделки не было`
        : `✓ ${act === 'BUY' ? 'Куплено' : 'Продано'} ${n} лот(ов) ${ticker} — ордер отправлен`);
      setTimeout(loadPortfolio, 1000);
      setTimeout(loadAgent, 1000);
    } catch (e) {
      setQuickMsg(`⚠ ${(e as Error).message}`);
    } finally {
      setQuickBusy(false);
    }
  };

  // Продать ВСЮ позицию выбранной бумаги (сколько есть на счёте)
  const quickSellAll = async () => {
    if (quickBusy) return;
    if (!window.confirm(`Продать ВСЮ позицию ${ticker} по рынку (сколько есть на счёте)?`)) return;
    setQuickBusy(true);
    setQuickMsg(`отправляю продажу всей позиции ${ticker}… (кнопки заблокированы до ответа брокера)`);
    try {
      const r = await api.post<{ orders: { type: string; error?: string; status?: string }[] }>(
        '/api/agent/execute', { ticker, action: 'SELL' });
      const rejected = r.orders.find((o) => (o.type || '').endsWith('_rejected'));
      const err = r.orders.find((o) => o.error);
      setQuickMsg(err ? `⚠ ${err.error}`
        : rejected ? `⚠ Брокер отклонил заявку ${ticker} (${rejected.status || 'REJECTED'}) — сделки не было`
        : `✓ Позиция ${ticker} продана — ордер отправлен`);
      setTimeout(loadPortfolio, 1000);
    } catch (e) {
      setQuickMsg(`⚠ ${(e as Error).message}`);
    } finally {
      setQuickBusy(false);
    }
  };

  const toggleAgentAuto = async () => {
    if (!agentSt) return;
    const on = !agentSt.auto;
    if (on && !window.confirm(
      'Включить АВТОТОРГОВЛЮ? Агент будет сам исполнять свои советы (покупать и продавать) '
      + 'каждые 5 минут.\n\n⚠ Чтобы заявки шли на РЕАЛЬНЫЙ счёт, сначала поставьте галочку '
      + '«Разрешить реальные ордера» во вкладке «Настройки» (сейчас она снята — сделки будут '
      + 'блокироваться предохранителем и видны в журнале как ⚠).\n\nПродолжить?')) return;
    setAgentBusy(true);
    try {
      const s = await api.post<AgentStatus>('/api/agent/auto', { enabled: on });
      setAgentSt(s);
    } finally {
      setAgentBusy(false);
    }
  };

  // ===== Портфель от модели (правая панель) =====
  interface ModelPfItem {
    ticker: string; rank: number; score?: number; weight_pct: number;
    amount_rub: number; price?: number; lot_cost: number; lots: number;
  }
  interface ModelPf {
    total_cash: number; items: ModelPfItem[]; cash_left: number;
    market_trend?: string | null;
  }
  const [modelPf, setModelPf] = useState<ModelPf | null>(null);
  const [mpLoading, setMpLoading] = useState(false);

  const loadModelPf = useCallback(() => {
    setMpLoading(true);
    api.get<ModelPf>('/api/model-portfolio?months=2')
      .then(setModelPf).catch(() => setModelPf(null)).finally(() => setMpLoading(false));
  }, []);

  useEffect(() => { loadModelPf(); }, [loadModelPf]);

  // GPT-согласование подборки: топ-3 бумаги идут через тот же вопрос, что и
  // у автопилота (тех-карта + новости + сезонность) — вердикт на каждую
  interface MpGptItem { ticker: string; verdict?: string | null; confidence?: number | null;
    answer?: string; error?: string; }
  const [mpGpt, setMpGpt] = useState<Record<string, MpGptItem>>({});
  const [mpGptBusy, setMpGptBusy] = useState(false);

  const agreeGpt = async () => {
    if (!modelPf || !modelPf.items.length) return;
    setMpGptBusy(true);
    try {
      const r = await api.post<{ items: MpGptItem[] }>('/api/model-portfolio/gpt-check',
        { tickers: modelPf.items.slice(0, 3).map((i) => i.ticker) });
      const map: Record<string, MpGptItem> = {};
      for (const it of (r.items || [])) map[it.ticker] = it;
      setMpGpt(map);
    } catch (e) { setError((e as Error).message); }
    finally { setMpGptBusy(false); }
  };

  // ===== Прогноз на 5 и 15 дней =====
  interface ForecastItem {
    ticker: string; rank?: number; price?: number; score?: number;
    news_tone?: number; change_pct_5d?: number; change_pct_15d?: number;
    comment?: string; advice_source?: string; error?: string;
  }
  interface ForecastResp { market_trend?: string | null; items: ForecastItem[]; }
  const [forecast, setForecast] = useState<ForecastResp | null>(null);
  const [fcLoading, setFcLoading] = useState(false);

  const loadForecast = useCallback(() => {
    setFcLoading(true);
    api.get<ForecastResp>('/api/forecast?top=5')
      .then(setForecast).catch(() => setForecast(null)).finally(() => setFcLoading(false));
  }, []);

  const pctBadge = (v: number | undefined) => {
    if (v == null) return <span className="badge hold">—</span>;
    const cls = v >= 1 ? 'buy' : v <= -1 ? 'sell' : 'hold';
    return <span className={`badge ${cls}`}>{v > 0 ? '+' : ''}{v}%</span>;
  };

  // ===== Журнал сделок агента: купили/продали/заработали/комиссия =====
  interface TradeRow {
    ts: string; ticker: string; action: string; lots: number; lot_size: number;
    price: number; commission: number; pnl: number | null; source: string;
    order_id?: string | null; reason?: string;
  }
  interface TradesResp {
    items: TradeRow[];
    summary: { trades: number; buys: number; sells: number; commissions: number;
               realized_pnl: number; unrealized_pnl: number | null;
               open_positions: number | null;
               net_pnl?: number | null; total_result?: number | null;
               portfolio_value?: number | null; available_cash?: number | null;
               day_pnl?: number; day_commission?: number;
               period_pnl?: number; period_commission?: number; period_trades?: number;
               mode?: string; mode_title?: string;
               position_plans?: { ticker: string; days_in: number; hold_days: number;
                 days_left: number; mode: string; mode_title: string;
                 commission_by_ticker: number; unrealized: number | null; qty: number | null }[] };
  }
  const [trades, setTrades] = useState<TradesResp | null>(null);
  const [trLoading, setTrLoading] = useState(false);
  // Период для плитки «Выбранные дни» (владелец: «выбираю подряд дни и
  // смотрю выручку/комиссию») — календарик: от и до, по умолчанию 3 дня.
  const [pfRange, setPfRange] = useState<{ from: string; to: string }>(() => {
    const d = (n: number) => { const t = new Date(Date.now() - n * 86400000); return t.toISOString().slice(0, 10); };
    return { from: d(2), to: d(0) };
  });

  const loadTrades = useCallback((range?: { from: string; to: string }) => {
    setTrLoading(true);
    const r = range ?? pfRange;
    const qs = new URLSearchParams({ limit: '50', from_: r.from, to: r.to });
    api.get<TradesResp>(`/api/agent/trades?${qs}`)
      .then(setTrades).catch(() => setTrades(null)).finally(() => setTrLoading(false));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pfRange]);

  useEffect(() => { loadTrades(); }, [loadTrades]);

  const money = (v: number | null | undefined, sign = false) =>
    v == null ? '—' : `${sign && v > 0 ? '+' : ''}${new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 2 }).format(v)} ₽`;

  // Обзор журнала: Ollama разбирает наши сделки (fallback — техника).
  // Разборы ХРАНЯТСЯ в БД: при загрузке показываем последний сохранённый.
  const [journalReview, setJournalReview] = useState<{ text: string; source: string } | null>(null);
  const [jrLoading, setJrLoading] = useState(false);

  const loadJournalReview = useCallback(() => {
    setJrLoading(true);
    api.post<{ text: string; source: string }>('/api/agent/journal-review', {})
      .then(setJournalReview)
      .catch((e) => setJournalReview({ text: (e as Error).message, source: 'error' }))
      .finally(() => setJrLoading(false));
  }, []);

  useEffect(() => {
    // последний сохранённый разбор — чтобы ответ модели не пропадал с экраном
    api.get<{ review: { text: string; source: string; ts: string } | null }>(
      '/api/agent/journal-review')
      .then((r) => { if (r.review) setJournalReview(r.review); })
      .catch(() => {});
  }, []);

  const loadAgent = useCallback(() => {
    api.get<AgentStatus>('/api/agent/status')
      .then((s) => setAgentSt(s))
      .catch(() => setAgentSt(null));
    api.get<{ items: AgentEntry[] }>('/api/agent/history?limit=20')
      .then((r) => setAgentHist(r.items)).catch(() => setAgentHist([]));
  }, []);

  useEffect(() => { loadAgent(); }, [loadAgent]);

  const runAgent = async () => {
    setAgentBusy(true);
    try {
      await api.post('/api/agent/run', {});
      setTimeout(loadAgent, 2500);   // прогон фоновый — обновим статус чуть позже
    } finally {
      setAgentBusy(false);
    }
  };

  const toggleAgent = async () => {
    if (!agentSt) return;
    setAgentBusy(true);
    try {
      const s = await api.post<AgentStatus>('/api/agent/schedule', {
        enabled: !agentSt.enabled,
        interval_min: 0, // 0 = агент сам выбирает интервал по активности рынка
      });
      setAgentSt(s);
      if (s.enabled) setTimeout(loadAgent, 4000);
    } finally {
      setAgentBusy(false);
    }
  };

  const actionBadge = (a: string | undefined) =>
    a === 'BUY' ? 'buy' : a === 'SELL' ? 'sell' : 'hold';
  const actionText = (a: string | undefined, kind: string) => {
    if (a === 'BUY') return 'КУПИТЬ';
    if (a === 'SELL') return kind === 'have' ? 'ПРОДАТЬ' : 'НЕ ПОКУПАТЬ';
    return kind === 'have' ? 'ДЕРЖАТЬ' : 'ЖДАТЬ';
  };

  const analyze = async () => {
    setAnalyzing(true); setError(''); setDecision(null);
    try {
      const resp = await api.post<AnalyzeResponse>('/api/analyze', { ticker });
      setDecision(resp);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setAnalyzing(false);
    }
  };

  // ===== Платный GPT-советник (getmerlin.in): один из трёх равных голосов =====
  const askGpt = async () => {
    setGptBusy(true); setGptMsg(''); setGptAnswer(null);
    try {
      const resp = await api.post<AdvisorAnswer>('/api/advisor/ask', {
        ticker, action: action || 'HOLD',
      });
      setGptAnswer(resp);
    } catch (e) {
      setGptMsg((e as Error).message);
    } finally {
      setGptBusy(false);
    }
  };
  const connectGpt = async () => {
    setGptBusy(true); setGptMsg(''); setGptAnswer(null);
    try {
      const st = await api.post<AdvisorStatus>('/api/advisor/login');
      // запуск теперь в фоне (Cloudflare до минуты): окно появится через 5–30 с
      setGptMsg(st.logged_in
        ? '✅ GPT подключён — можно спрашивать.'
        : 'Открываю окно Chrome с Merlin (5–30 с, Cloudflare проверяет)… Войди в нём руками и нажми «✅ Я вошёл».');
    } catch (e) {
      setGptMsg((e as Error).message);
    } finally {
      setGptBusy(false);
    }
  };
  const confirmGpt = async () => {
    setGptBusy(true); setGptMsg('');
    try {
      const st = await api.post<AdvisorStatus>('/api/advisor/confirm');
      setGptMsg(st.logged_in
        ? '✅ GPT готов — можно спрашивать.'
        : (st.error || 'Вход не подтверждён — проверь окно браузера.'));
    } catch (e) {
      setGptMsg((e as Error).message);
    } finally {
      setGptBusy(false);
    }
  };
  // «Забрать ответ»: если авто-ловушка не дождалась (GPT думал дольше таймаута) —
  // читаем последнюю реплику из окна; ответ всё равно сохраняется в журнал
  const fetchGpt = async () => {
    setGptBusy(true); setGptMsg('');
    try {
      const r = await api.post<{ answer: string; verdict?: string | null;
        confidence?: number | null; saved: boolean }>(
        '/api/advisor/fetch-answer', { ticker });
      setGptAnswer({
        ticker, action: 'HOLD', price: null,
        local: { verdict: null, confidence: null },
        gpt: { verdict: r.verdict ?? null, confidence: r.confidence ?? null },
        final: { verdict: r.verdict ?? null, confidence: r.confidence ?? null, agreement: null },
        question: '', answer: r.answer, source: 'fetch',
      });
      setGptMsg(r.saved
        ? '📥 Ответ забран из окна GPT и сохранён в журнал мнений.'
        : '📥 Ответ забран из окна GPT (вердикт не распознан — в журнал не записан).');
    } catch (e) {
      setGptMsg((e as Error).message);
    } finally {
      setGptBusy(false);
    }
  };

  // Глубокий анализ: история ~3 года, сезонность, выбросы, коридор
  const runDepth = async () => {
    setDepthLoading(true); setError(''); setDepth(null); setGptHist(null);
    try {
      const resp = await api.get<any>(
        `/api/depth/${encodeURIComponent(ticker)}?days=1095&narrative=true`);
      setDepth(resp);
      setTab('analytics'); // история живёт на вкладке «Аналитика» — сразу её открыть
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setDepthLoading(false);
    }
  };

  const action = decision?.decision?.action?.toUpperCase() ?? '';

  // Мнение GPT по 3-летней истории: история+выбросы+новости → структура
  const askGptHistory = async () => {
    if (!depth) return;
    setGptHistBusy(true); setError(''); setGptHist(null);
    try {
      const r = await api.post<any>(
        `/api/depth/${encodeURIComponent(ticker)}/gpt-history`, {});
      setGptHist(r);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setGptHistBusy(false);
    }
  };
  // «Почему» для подсказки на графике: вердикт модели + риск-фильтр + техскоринг + новости
  const chartWhy = useMemo(() => {
    const parts: string[] = [];
    if (decision && decision.ticker === ticker) {
      const d = decision.decision;
      parts.push(`Разбор модели: ${d.action}${d.confidence_score != null ? ` (уверенность ${d.confidence_score}/100)` : ''}. ${d.reason || ''}`);
      parts.push(decision.risk_ok
        ? 'Риск-фильтр: решение допущено ✓'
        : `Риск-фильтр ЗАПРЕТИЛ: ${(decision.risk_reasons || []).join('; ')}`);
    } else {
      parts.push('Полный разбор ещё не запускался для этой бумаги — нажми КУПИТЬ / ДЕРЖАТЬ / ПРОДАТЬ выше.');
    }
    const card = watchlist.find((w) => w.ticker === ticker);
    if (card?.score != null) parts.push(`Техскоринг ${card.score}/100 — ${card.verdict}`);
    if (news.length) {
      parts.push(`Свежие новости: ${news.slice(0, 3).map((nn) => nn.title).join(' | ')}`);
    }
    return parts.join('\n');
  }, [decision, ticker, watchlist, news]);

  const verdictText = action === 'BUY' ? 'МОДЕЛЬ СОВЕТУЕТ ПОКУПАТЬ'
    : action === 'SELL' ? 'МОДЕЛЬ СОВЕТУЕТ ПРОДАВАТЬ' : 'МОДЕЛЬ СОВЕТУЕТ ЖДАТЬ';
  const verdictClass = action === 'BUY' ? 'buy' : action === 'SELL' ? 'sell' : 'hold';
  const confidence = decision?.decision?.confidence_score;

  const scoreClass = (s: number | null | undefined) =>
    s == null ? 'hold' : s >= 65 ? 'buy' : s <= 35 ? 'sell' : 'hold';

  const toneMark = (t: string) => {
    const low = t.toLowerCase();
    if (/(выросл|рост|прибыл|рекорд|дивиденд|купил|поддержк|снизил ставк)/.test(low)) return 'tone-pos';
    if (/(упал|паден|обвал|убыток|штраф|санкц|дефолт|банкрот|авари|иск к)/.test(low)) return 'tone-neg';
    return 'tone-neutral';
  };

  const last = data?.last;

  // ===== свинг-режим 1–3 дня: сигналы + мини-бэктесты трёх свинг-стратегий =====
  const [swing, setSwing] = useState<SwingResp | null>(null);
  const [swingLoading, setSwingLoading] = useState(false);
  const [swingAcc, setSwingAcc] = useState<SwingAcc | null>(null);
  const loadSwing = useCallback(() => {
    setSwingLoading(true);
    api.get<SwingResp>(`/api/swing?ticker=${encodeURIComponent(ticker)}`)
      .then(setSwing)
      .catch(() => setSwing(null))
      .finally(() => setSwingLoading(false));
    api.get<SwingAcc>('/api/swing/accuracy')
      .then(setSwingAcc)
      .catch(() => setSwingAcc(null));
  }, [ticker]);
  useEffect(() => { loadSwing(); }, [loadSwing]);   // пересчитать при смене бумаги

  // ===== модели торговли (стили): свинг / моментум / позиционная / долгосрочная =====
  const [styles, setStyles] = useState<StylesResp | null>(null);
  const [stylesLoading, setStylesLoading] = useState(false);
  const loadStyles = useCallback(() => {
    setStylesLoading(true);
    api.get<StylesResp>(`/api/styles?ticker=${encodeURIComponent(ticker)}`)
      .then(setStyles)
      .catch(() => setStyles(null))
      .finally(() => setStylesLoading(false));
  }, [ticker]);
  useEffect(() => { loadStyles(); }, [loadStyles]);   // пересчитать при смене бумаги

  // человеческий вывод по свингу: сигнал + согласие + что говорит история
  const swingConclusion = useMemo(() => {
    if (!swing || swing.error) return null;
    const withTrades = swing.backtests.filter((b) => (b.trades ?? 0) >= 5);
    const best = withTrades.length
      ? withTrades.reduce((a, b) => ((b['total_return_%'] ?? -999) > (a['total_return_%'] ?? -999) ? b : a))
      : null;
    const parts: string[] = [];
    if (swing.vote === 'BUY') parts.push('сигнал — покупка аномального провала, ставка на отскок к средней');
    else if (swing.vote === 'SELL') parts.push('сигнал — колебание отработано, нового входа сейчас нет');
    else parts.push('сигнал — цена внутри коридора, ждать');
    parts.push(`согласие стратегий ${Math.round(swing.agree * 100)}% — ${swing.agree >= 0.5 ? 'высокое' : 'низкое (1 голос из 3)'}`);
    if (best) {
      const wr = best['win_rate_%'] ?? 0;
      parts.push(`история: лучшая стратегия «${SWING_LABELS[best.strategy] ?? best.strategy}» даёт ${best['total_return_%']}% с винрейтом ${wr}% — преимущество ${wr >= 50 ? 'видно, но α к LQDT всё равно отрицательная' : 'НЕ видно (винрейт ниже монеты)'}`);
    } else {
      parts.push('история: сделок мало (<5) — преимущество на этой бумаге НЕ доказано, сигнал без размера');
    }
    return parts.join('. ') + '.';
  }, [swing]);

  return (
    <>
      {error && <div className="error">{error}</div>}

      {/* ===== Вкладки: главная / подборка / автопилот / сделки / аналитика / помощь ===== */}
      <div className="tabs" role="tablist">
        {([['main', '🏠 Главная', 'График, цена и вердикт модели по выбранной бумаге: кнопки КУПИТЬ/ДЕРЖАТЬ/ПРОДАТЬ запускают полный разбор, справа — портфель, прогноз и новости'],
           ['picks', '💡 Подборка', 'Модель раскладывает свободные деньги счёта по бумагам: сколько лотов какой бумаги стоит купить по анализу рынка'],
           ['agent', '🤖 Автопилот', 'Пульт автоторговли: включить/выключить самостоятельные сделки агента, журнал его советов и карточки с кнопкой «Исполнить»'],
           ['trades', '💸 Сделки', 'Журнал всех сделок агента: что куплено/продано, комиссии, прибыль/убыток + выводы по автоторговле'],
           ['analytics', '🔬 Аналитика', 'Ватчлист с техскорингом 0..100 (без LLM) и «История 3 года»: сезонность, выбросы, прогнозный конус, расчёт прибыли'],
           ['help', '❓ Как пользоваться', 'Короткая инструкция по каждой вкладке — что нажимать и что означают результаты']] as [string, string, string][])
          .map(([k, label, tt]) => (
          <button key={k} role="tab" aria-selected={tab === k}
                  className={tab === k ? 'tab active' : 'tab'}
                  title={tt}
                  onClick={() => setTab(k)}>{label}</button>
        ))}
      </div>

      {/* ===== 1. Полоса бумаги: классы активов + чипы-тикеры (весь справочник биржи) ===== */}
      <div className="panel ticker-bar">
        <div className="ticker-chips">
          {(allInstr ? Object.keys(allInstr) : Object.keys(CLASSES)).map((c) => (
            <button key={c} className={c === assetClass ? 'chip active' : 'chip'}
                    title={`Показать список бумаг класса «${c}»`}
                    onClick={() => { setAssetClass(c); setChipFilter(''); }}>{c}</button>
          ))}
        </div>
        <div className="row" style={{ marginTop: 6 }}>
          <input
            style={{ maxWidth: 320 }}
            placeholder="Фильтр по тикеру или названию (напр. «лукойл» или «золото»)"
            value={chipFilter}
            onChange={(e) => setChipFilter(e.target.value)}
          />
          <span className="muted" style={{ fontSize: 12 }}>
            {(() => {
              const src = allInstr?.[assetClass];
              const fl = chipFilter.trim().toLowerCase();
              const list = !src ? CLASSES[assetClass]
                : fl ? src.filter((i) => (i.ticker + ' ' + i.name).toLowerCase().includes(fl)) : src;
              const total = src ? src.length : CLASSES[assetClass].length;
              return `${list.length} из ${total} бумаг класса «${assetClass}»`;
            })()}
          </span>
        </div>
        <div className="ticker-chips" style={{ marginTop: 6 }}>
          {(() => {
            const src = allInstr?.[assetClass];
            const fl = chipFilter.trim().toLowerCase();
            const list: (string | InstrItem)[] = !src ? CLASSES[assetClass]
              : fl ? src.filter((i) => (i.ticker + ' ' + i.name).toLowerCase().includes(fl)) : src;
            // список длинный — по умолчанию свёрнут: видны первые 30, остальное по кнопке
            const CHIPS_VISIBLE = 30;
            const open = chipsOpen || fl.length > 0;
            const shown = open ? list : list.slice(0, CHIPS_VISIBLE);
            return (<>
              {shown.map((it) => {
                const t = typeof it === 'string' ? it : it.ticker;
                const nm = typeof it === 'string'
                  ? (TICKER_NAMES[t] ?? allInstr?.[assetClass]?.find((x) => x.ticker === t)?.name ?? 'бумага с биржи')
                  : it.name;
                return (
                  <button key={t} className={t === ticker ? 'chip active class-chip' : 'chip class-chip'}
                          title={`${t} — ${nm}. Нажми, чтобы открыть: цена, свечи, новости, история 3 года и вердикт модели`}
                          onClick={() => setTicker(t)}>{t}</button>
                );
              })}
              {list.length > CHIPS_VISIBLE && (
                <button className="chip chips-toggle"
                        title={open ? 'Свернуть список бумаг' : 'Показать все бумаги класса'}
                        onClick={() => setChipsOpen(!open)}>
                  {open ? '▲ Свернуть' : `▼ Ещё ${list.length - CHIPS_VISIBLE}`}
                </button>
              )}
            </>);
          })()}
        </div>
        <div className="row" style={{ marginTop: 10 }}>
          <input
            className="grow"
            placeholder="Любая другая бумага: введите тикер и нажмите Enter (напр. LKOH)"
            onKeyDown={(e) => {
              if (e.key === 'Enter') setTicker((e.target as HTMLInputElement).value.toUpperCase());
            }}
          />
          <span className="price-big">{last ? last.close : loading ? '…' : '—'}</span>
          {health && (health.demo_mode
            ? <span className="badge demo">DEMO · токен не задан</span>
            : <span className="badge ok">реальные данные</span>)}
        </div>
        {tickerName && (
          <p className="muted" style={{ margin: '4px 0 0', fontSize: 13 }}>
            <b>{ticker}</b> — {tickerName}
          </p>
        )}
        {/* ===== РУЧНИК: купить/продать выбранное число лотов без анализа ===== */}
        {(() => {
          const info = allInstr ? Object.values(allInstr).flat()
            .find((i) => i.ticker?.toUpperCase() === ticker.toUpperCase()) : null;
          const held = portfolio?.positions
            .find((p) => p.ticker.toUpperCase() === ticker.toUpperCase());
          const lotCost = last && info ? last.close * info.lot : null;
          return (
            <div className="manual-panel">
              <div className="manual-head">
                <span className="manual-title">✋ Ручник</span>
                <span className="manual-sub">быстрая сделка без разбора моделью — стоп не ставится</span>
                <span className="manual-badges">
                  <span className="badge flat" title="Выбранная бумага">{ticker}</span>
                  {info && (
                    <span className="badge flat" title="Размер лота: сколько акций/единиц в одном лоте этой бумаги">
                      1 лот = {info.lot} шт{lotCost ? ` ≈ ${new Intl.NumberFormat('ru-RU').format(Math.round(lotCost * 100) / 100)} ₽` : ''}
                    </span>
                  )}
                  {held && (
                    <span className="badge ok" title="Сколько лотов этой бумаги сейчас на счёте">
                      в портфеле {held.lots} лот(ов)
                    </span>
                  )}
                </span>
              </div>
              <div className="manual-body">
                <div className="manual-stepper" title="Сколько лотов купить или продать. 1 лот — минимальная единица сделки; у разных бумаг в лоте разное число штук (см. бейдж «1 лот = N шт»).">
                  <button className="step-btn" onClick={() => setQuickLots(Math.max(1, quickLots - 1))} title="Минус лот">−</button>
                  <input type="number" min={1} max={100000} value={quickLots}
                         onFocus={(e) => e.target.select()}
                         onClick={(e) => (e.target as HTMLInputElement).select()}
                         onChange={(e) => setQuickLots(Math.max(1, parseInt(e.target.value || '1', 10) || 1))} />
                  <button className="step-btn" onClick={() => setQuickLots(quickLots + 1)} title="Плюс лот">+</button>
                  <span className="manual-sum">
                    {lotCost ? <>≈ {new Intl.NumberFormat('ru-RU').format(Math.round(lotCost * Math.max(1, quickLots) * 100) / 100)} ₽</> : '—'}
                  </span>
                </div>
                <div className="manual-actions">
                  <button className="manual-btn buy"
                          onClick={() => quickTrade('BUY')} disabled={quickBusy}
                          title={`Купить ${quickLots} лот(ов) ${ticker} лимитной заявкой по текущей цене. Без стоп-лосса! Повторная покупка = усреднение позиции.`}>
                    {quickBusy ? '… жду брокера' : `▲ Купить ${quickLots} лот(ов)`}
                  </button>
                  <button className="manual-btn sell"
                          onClick={() => quickTrade('SELL')} disabled={quickBusy}
                          title={`Продать ${quickLots} лот(ов) ${ticker} по рынку. Если на счёте меньше — заявка не пройдёт; для продажи всей позиции есть «Продать всё».`}>
                    {quickBusy ? '… жду брокера' : `▼ Продать ${quickLots} лот(ов)`}
                  </button>
                  {held && Number(held.lots) > 0 && (
                    <button className="manual-btn sell-all"
                            onClick={quickSellAll} disabled={quickBusy}
                            title={`Продать ВСЮ позицию ${ticker} (${held.lots} лот(ов)) по рынку — то же, что «Продать» на вердикте модели.`}>
                      ✖ Всё ({held.lots})
                    </button>
                  )}
                </div>
              </div>
              <div className="manual-foot">
                для боевого счёта нужна галочка «Разрешить реальные ордера» в Настройках (DEMO — не нужно)
              </div>
              {quickMsg && <p className="manual-msg">{quickMsg}</p>}
            </div>
          );
        })()}
        <p className="muted" style={{ margin: '6px 0 0', fontSize: 12 }}>
          <b>Тикер</b> — короткое «имя» бумаги на бирже: SBER — Сбербанк, LKOH —
          Лукойл, GAZP — Газпром, HYDR — РусГидро. Кнопки выше — готовый список
          ликвидных бумаг. Если нужной в списке нет — введи её тикер в это поле
          и нажми Enter: загрузится такой же анализ (цена, свечи, история 3 года,
          вердикт). Найти тикер: приложение Т-Банка или сайт МосБиржи — например,
          «Магнит» = MGNT, «Полюс» = PLZL. Не знаешь тикер — просто пользуйся
          кнопками списка, поле необязательное.
        </p>
        <div style={{ marginTop: 6 }}>
          <button className="secondary" onClick={runDepth} disabled={depthLoading}
                  title="Собрать 3 года истории бумаги: сезонность по месяцам, дни-выбросы, коридор цен, прогнозный конус «куда пойдёт» и расчёт «а если бы купил 100 000 ₽». Первый раз 10–40 секунд (тянется история с биржи), повторно в течение часа — мгновенно (результат кэшируется, обновляется раз в час).">
            {depthLoading ? 'Считаю историю… (до 40 с, кэшируется на час)' : '📅 История 3 года'}
          </button>
        </div>
        {last && (
          <div className="muted" style={{ marginTop: 6, fontSize: 13 }}>
            SMA10 {last.sma_10 ?? '—'} · EMA10 {last.ema_10 ?? '—'} · RSI14 {last.rsi_14 ?? '—'}
            {data && <> · источник: {data.source}</>}
          </div>
        )}
      </div>

      {tab === 'main' && (<>
      {/* ===== 1б. Мой счёт: реальный портфель T-Invest ===== */}
      <div className="panel">
        <h2>💳 Мой счёт
          <span className="muted"> — позиции с реального счёта T-Invest. Клик по бумаге — график.</span>
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  title="Обновить портфель с реального счёта T-Invest: открытые позиции, PnL по каждой, свободные деньги"
                  onClick={loadPortfolio} disabled={pfLoading}>{pfLoading ? '…' : '↻'}</button>
        </h2>
        {!portfolio && !pfLoading && (
          <p className="muted">Счёт не загрузился — проверьте токен во вкладке «Настройки».</p>
        )}
        {portfolio && (
          <div className="stat-row">
            <div className="stat-tile"
                 title={`Всего на счёте: стоимость всех позиций + свободные деньги (реальный счёт T-Invest).${pnlBreakdown ? `\n\n${pnlBreakdown}` : ''}`}>
              <div className="stat-value">
                {new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(portfolio.total_rub)} ₽
              </div>
              <div className="stat-label">Мои финансы · всего на счёте</div>
            </div>
            <div className="stat-tile"
                 title="Свободные деньги, на которые можно покупать — не считая открытых позиций">
              <div className="stat-value ok">
                {new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(portfolio.available_cash_rub)} ₽
              </div>
              <div className="stat-label">Свободно · можно купить</div>
            </div>
            <div className="stat-tile"
                 title={`ТЕКУЩАЯ выручка или убыток от купленных акций, разделённый честно на 2 части:
1) РЫНОК — разница между текущей ценой и чистой ценой покупки (FIFO, без комиссий). Ровно это изменение счёта от движения цен.
2) КОМИССИЯ — 0.3% с покупки, уже уплаченная и зашитая брокером в среднюю цену позиции. Она уже вышла из счёта.
Рынок + комиссия = убыток по позициям «как его показывает средняя цена».${pnlBreakdown ? `\n\n${pnlBreakdown}` : ''}`}>
              {(() => {
                const curPnl = portfolio.positions
                  .reduce((s, p) => s + (Number(p.unrealized_pnl_rub) || 0), 0);
                const curComm = portfolio.positions
                  .reduce((s, p) => s + (Number((p as any).commission_rub) || 0), 0);
                return (
                  <>
                    <div className={`stat-value ${curPnl >= 0 ? 'buy' : 'sell'}`}>
                      {curPnl >= 0 ? '+' : ''}
                      {new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(curPnl)} ₽
                    </div>
                    <div className="stat-label">Сейчас по купленным акциям {curPnl >= 0 ? '· выручка (рынок)' : '· убыток (рынок)'}</div>
                    <div className="stat-label" style={{ marginTop: 4, color: 'var(--red, #d6395e)' }}>
                      − комиссия покупок: {curComm >= 0 ? '' : '−'}{new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Math.abs(curComm))} ₽ (уже уплачена)
                    </div>
                  </>
                );
              })()}
            </div>
            <div className="stat-tile"
                 title={`Прибыль или убыток ЗА ДЕНЬ по журналу сделок: реализованный PnL (закрытые сделки) и уплаченная комиссия отдельно. Плавающий PnL открытых бумаг — в соседней плитке «Сейчас по купленным акциям».`}>
              {(() => {
                const p = trades?.summary.day_pnl ?? 0;
                const c = trades?.summary.day_commission ?? 0;
                return (
                  <>
                    <div className={`stat-value ${p >= 0 ? 'buy' : 'sell'}`}>
                      {p >= 0 ? '+' : ''}{money(p, true)}
                    </div>
                    <div className="stat-label">{p >= 0 ? 'Прибыль' : 'Убыток'} за день</div>
                    <div className="stat-label" style={{ marginTop: 4, color: 'var(--red, #d6395e)' }}>
                      − комиссия: {new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(c)} ₽
                    </div>
                  </>
                );
              })()}
            </div>
            <div className="stat-tile"
                 title={`СЧЁТЧИК ПОЗИЦИЙ ПО МОДЕЛИ АВТОПИЛОТА (сейчас: ${trades?.summary.mode_title ?? 'день'}). Для каждой купленной бумаги: сколько дней уже держим, сколько осталось ждать по правилам модели (лимит удержания), комиссия, которую эта бумага уже съела, и плавающий PnL. Полный список позиций со счётчиками — во вкладке «Сделки и заработок».`}>
              {(() => {
                const plans = trades?.summary.position_plans ?? [];
                if (plans.length === 0) return (
                  <>
                    <div className="stat-value muted">0</div>
                    <div className="stat-label">позиций открыто — счётчиков планов нет</div>
                  </>
                );
                const worst = plans.reduce((a, b) => ((b.unrealized ?? 0) < (a.unrealized ?? 0) ? b : a));
                const totalComm = plans.reduce((s, p) => s + (p.commission_by_ticker ?? 0), 0);
                return (
                  <>
                    <div className="stat-value">{plans.length}</div>
                    <div className="stat-label">
                      {worst.ticker}: в позиции {worst.days_in} дн · ждать ещё {worst.days_left} дн
                      <span className="muted"> (лимит {worst.hold_days})</span>
                    </div>
                    <div className="stat-label" style={{ marginTop: 4, color: 'var(--red, #d6395e)' }}>
                      − комиссий по позициям: {new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(totalComm)} ₽
                    </div>
                  </>
                );
              })()}
            </div>
            <div className="stat-tile"
                 title={`Ориентировочная выручка от роста: сколько ₽ добавит счёту, если каждая бумага дойдёт до центра своего прогноза на 3 дня (прогнозный конус, ±1σ). Оценка по инерции рынка, НЕ гарантия. Записывается в журнал прогнозов и сверяется с фактом.${growthBreakdown ? `\n\n${growthBreakdown}` : ''}`}>
              {growth ? (
                <>
                  <div className={`stat-value ${growth.expected_profit_total >= 0 ? 'buy' : 'sell'}`}>
                    {growth.expected_profit_total >= 0 ? '+' : ''}
                    {new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(growth.expected_profit_total)} ₽
                  </div>
                  <div className="stat-label">Ориент. выручка от роста · 3 дня</div>
                </>
              ) : (
                <>
                  <div className="stat-value muted">…</div>
                  <div className="stat-label">Ориент. выручка от роста · 3 дня</div>
                </>
              )}
            </div>
            <div className={`stat-tile stat-tile-wide ${(trades?.summary.net_pnl ?? 0) >= 0 ? 'is-win' : 'is-loss'}`}
                 title={`Честный итог автоторговли ЧИСТЫМИ: реализованный PnL закрытых сделок МИНУС комиссии (0.3% с оборота). Без вычета комиссии цифра обманчиво красива.${trades && trades.summary.trades > 0 ? `\n\nПлавающий PnL открытых позиций: ${money(trades.summary.unrealized_pnl, true)}.\nВесь итог по счёту (реализовано чистыми + плавающий): ${money(trades.summary.total_result, true)}.` : ''}`}>
              {trades && trades.summary.trades > 0 ? (
                <div className="wide-lines">
                  <div className="wide-line">
                    <span>1. Заработано на закрытых сделках</span>
                    <b className={(trades.summary.realized_pnl ?? 0) >= 0 ? 'tone-pos' : 'tone-neg'}>
                      {money(trades.summary.realized_pnl, true)}
                    </b>
                  </div>
                  <div className="wide-line">
                    <span>2. Уплачено комиссий за всё время</span>
                    <b style={{ color: 'var(--red, #d6395e)' }}>
                      −{new Intl.NumberFormat('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).format(Math.abs(trades.summary.commissions ?? 0))} ₽
                    </b>
                  </div>
                  <div className="wide-line">
                    <span>3. Итого чистыми (1 − 2)</span>
                    <b className={(trades.summary.net_pnl ?? 0) >= 0 ? 'tone-pos' : 'tone-neg'}>
                      {money(trades.summary.net_pnl, true)}
                    </b>
                  </div>
                  <div className="wide-line">
                    <span>4. Позиций открыто · всего сделок</span>
                    <b>{trades.summary.open_positions ?? 0} · {trades.summary.trades} ({trades.summary.buys} покупок / {trades.summary.sells} продаж)</b>
                  </div>
                </div>
              ) : (
                <>
                  <div className="stat-value muted">—</div>
                  <div className="stat-label">Итог сделок · чистыми (− комиссия)</div>
                </>
              )}
            </div>
            <div className="stat-tile"
                 title="Сколько бумаг открыто на счёте. Клик по карточке ниже — график и анализ">
              <div className="stat-value">{portfolio.positions.length}</div>
              <div className="stat-label">позиций открыто{portfolio.demo ? ' · DEMO' : ''}</div>
            </div>
          </div>
        )}
        {portfolio && portfolio.positions.length > 0 && (
          <div className="pf-grid">
            {portfolio.positions.map((p) => (
              <div key={p.ticker}
                   className={`score-card pos-card ${p.ticker === ticker ? 'selected' : ''}`}
                   onClick={() => setTicker(p.ticker)}
                   title={`${p.name}. Нажми — покажу график, прогноз и полный анализ`}>
                <div className="pos-head">
                  <b>{p.ticker || '?'}</b>
                  <span className={`badge ${(p.unrealized_pnl_rub ?? 0) >= 0 ? 'buy' : 'sell'}`}
                        title="Текущий результат позиции: прибыль (+) или убыток (−) по сравнению с ценой покупки">
                    {(p.unrealized_pnl_rub ?? 0) >= 0 ? '+' : ''}
                    {new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 }).format(p.unrealized_pnl_rub)} ₽
                  </span>
                </div>
                <div className="pos-name">{p.name}</div>
                <div className="pos-line">
                  <span>{p.lots} лот(ов)</span>
                  <span>цена {p.current_price}</span>
                  <span>оценка {new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(p.value_rub)} ₽</span>
                </div>
                {growth?.positions[p.ticker] && (() => {
                  const g = growth.positions[p.ticker];
                  return (
                    <div className="pos-growth"
                         title={`Прогноз на 3 дня: цена ${p.current_price} → центр ${g.center_3d} (${g["change_3d_%"] > 0 ? '+' : ''}${g["change_3d_%"]}%). Если дойдёт до центра — эта позиция добавит ~${new Intl.NumberFormat('ru-RU').format(Math.round(g.expected_profit_rub))} ₽. Оценка по инерции, НЕ гарантия; прогноз пишется в журнал и сверяется с фактом.`}>
                      📈 рост за 3 дня: <b style={{ color: g.expected_profit_rub >= 0 ? 'var(--green)' : 'var(--red)' }}>
                        {g.expected_profit_rub >= 0 ? '+' : ''}{new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 0 }).format(g.expected_profit_rub)} ₽
                      </b>
                      <span className="muted">
                        {' '}({g["change_3d_%"] > 0 ? '+' : ''}{g["change_3d_%"]}% → цель {g.center_3d})
                      </span>
                    </div>
                  );
                })()}
              </div>
            ))}
          </div>
        )}
      </div>
      </>)}

      {tab === 'picks' && (<>
      {/* ===== 1в. Советы под сумму: тех + ансамбль + новости ===== */}
      <div className="panel">
        <h2>💡 Что купить на мою сумму
          <span className="muted"> — техсостояние + стратегии + свежие новости. Клик по карточке — график.</span>
        </h2>
        <div className="row" style={{ marginTop: 6 }}>
          <span className="badge ok">
            расчёт от свободных: {new Intl.NumberFormat('ru-RU').format(availCash)} ₽
          </span>
          <button className="secondary" onClick={() => { setRecUniverse('watch'); loadRecommend(availCash, 'watch'); }}
                  disabled={recLoading || !portfolio}
                  title="Только ватчлист + голубой список (~20 бумаг) — быстро">
            {recUniverse === 'watch' ? '▸ ' : ''}Ватчлист
          </button>
          <button className="secondary" onClick={() => { setRecUniverse('all'); loadRecommend(availCash, 'all'); }}
                  disabled={recLoading || !portfolio}
                  title="Вся торгуемая биржа из T-Invest: акции + фонды + валюты + фьючерсы. Первый скан занимает до минуты, потом мгновенно из кэша (15 мин)">
            {recUniverse === 'all' ? '▸ ' : ''}Вся биржа
          </button>
          <button className="primary" onClick={() => loadRecommend(availCash, recUniverse)}
                  disabled={recLoading || !portfolio}
                  title="Модель проанализирует выбранный набор бумаг и новости, затем раскладывает свободные деньги: сколько лотов какой бумаги купить. Каждый совет проверяет риск-фильтр (уверенность, стоп, Risk/Reward, лимиты).">
            {recLoading ? '⏳ Анализирую…' : 'Подобрать'}
          </button>
          {rec && !recLoading && (
            <span className="muted" style={{ fontSize: 13 }}>
              рынок: {rec.market_trend === 'down' ? '📉 падает' : rec.market_trend === 'up' ? '📈 растёт' : '➖ боковик'}
              {' '}· просмотрено: {rec.scanned ?? '—'} · влезает: {recPicksFiltered.length}
              {' '}· дороже кассы: {rec.skipped_count}
              {recUniverse === 'all' && ' · вселенная: вся биржа'}
            </span>
          )}
          {recGptBusy && <span className="badge hold">🧠 GPT согласует топ-6…</span>}
        </div>
        {rec && !recLoading && rec.picks.length > 0 && (
          <div className="row" style={{ marginTop: 6 }}>
            {['all', 'share', 'etf', 'currency', 'future'].map((c) => {
              const n = c === 'all'
                ? rec.picks.length
                : rec.picks.filter((p) => p.instrument_type === c).length;
              if (c !== 'all' && n === 0) return null;
              return (
                <button key={c}
                        className={recClass === c ? 'primary' : 'secondary'}
                        style={{ padding: '4px 12px', fontSize: 13 }}
                        onClick={() => setRecClass(c)}>
                  {CLASS_LABELS[c]} ({n})
                </button>
              );
            })}
          </div>
        )}
        {!recGptBusy && recGptNote && (
          <p className="muted" style={{ marginTop: 8 }}>🧠 {recGptNote}</p>
        )}
        {!rec && !recLoading && (
          <p className="muted" style={{ marginTop: 10 }}>
            Нажми «Подобрать» — я просканирую выбранный набор бумаг от суммы свободных
            денег на счёте: техскоринг, голоса стратегий и тональность новостей за 24 ч,
            затем покажу, во что эта сумма влезает. «Вся биржа» — все торгуемые классы
            (акции, фонды, валюты, фьючерсы); первый скан до минуты.
          </p>
        )}
        {!recLoading && recError && (
          <p className="badge sell" style={{ marginTop: 10 }}>
            Скан не прошёл: {recError} — попробуй ещё раз или проверь токен/связь.
          </p>
        )}
        {rec && !recLoading && recPicksFiltered.length === 0 && rec.picks.length > 0 && recClass !== 'all' && (
          <p className="muted" style={{ marginTop: 10 }}>
            В классе «{CLASS_LABELS[recClass]}» ничего не влезает — переключись на другой класс.
          </p>
        )}
        {rec && !recLoading && rec.picks.length === 0 && (
          <p className="muted" style={{ marginTop: 10 }}>
            На такую сумму целых лотов нет — самая дешёвая бумага из пула:
            {' '}{rec.skipped[0] ? `${rec.skipped[0].ticker} (~${new Intl.NumberFormat('ru-RU').format(rec.skipped[0].lot_cost)} ₽)` : '—'}.
          </p>
        )}
        {rec && !recLoading && recPicksFiltered.length > 0 && (
          <div className="pf-grid" style={{ marginTop: 12 }}>
            {recPicksFiltered.map((p) => {
              const tl = toneLabel(p.news_tone);
              const g = recGpt[p.ticker];
              const gcls = g?.verdict === 'BUY' ? 'buy' : g?.verdict === 'SELL' ? 'sell' : 'hold';
              return (
                <div key={p.ticker} className="score-card"
                     onClick={() => setTicker(p.ticker)} title="Показать график и анализ">
                  <div className="row" style={{ justifyContent: 'space-between' }}>
                    <b>{p.ticker}</b>
                    <span className={`badge ${scoreClass(p.score)}`}>{p.rank} б.</span>
                  </div>
                  {p.instrument_type && (
                    <div className="muted" style={{ fontSize: 11 }}>
                      {{ share: 'акция', etf: 'фонд', currency: 'валюта', future: 'фьючерс' }[p.instrument_type] ?? p.instrument_type}
                    </div>
                  )}
                  <div className="muted" style={{ fontSize: 12 }}>
                    техника {p.score} · стратегии: {p.ensemble_vote}
                    {' '}({p.ensemble_score != null && p.ensemble_score > 0 ? '+' : ''}{p.ensemble_score})
                  </div>
                  <div className={`badge ${tl.cls}`} style={{ fontSize: 11, marginTop: 4 }}>
                    {tl.txt}
                  </div>
                  <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                    лот {p.lot_cost} ₽ · влезает {p.lots_fit} лот(ов)
                  </div>
                  {g && !g.error && (
                    <div className={`badge ${gcls}`} style={{ fontSize: 11, marginTop: 4 }}
                         title={g.answer || 'Вердикт GPT-советника по этой бумаге'}>
                      🧠 GPT: {g.verdict ?? '—'}{g.confidence != null ? ` · ${g.confidence}%` : ''}
                    </div>
                  )}
                  {g?.error && (
                    <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                      🧠 GPT не ответил по этой бумаге
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        )}
        {rec && !recLoading && rec.picks.length > 0 && rec.skipped.length > 0 && (
          <p className="muted" style={{ marginTop: 10, fontSize: 13 }}>
            Дороже кассы: {rec.skipped.map((s) => `${s.ticker} (${new Intl.NumberFormat('ru-RU').format(s.lot_cost)} ₽)`).join(', ')}
          </p>
        )}
      </div>
<div className="panel signal-panel">
            <h2>Что делать? — спроси модель</h2>
            <div className="signal-buttons">
              <button className={`sig-btn buy ${action === 'BUY' ? 'lit' : ''}`}
                      onClick={analyze} disabled={analyzing}
                      title="Полный разбор бумаги моделью с вопросом «стоит ли покупать»: свечи и индикаторы (RSI, SMA, Калман, Боллинджер), 5 стратегий голосованием, новости с горячими словами, дивиденды, режим рынка. Ответ: вердикт с полосой уверенности, стоп и тейк. Вердикт проверяет риск-фильтр — опасное решение он ЗАПРЕТИТ и объяснит почему. Модель может ответить и «не покупать». Занимает до минуты.">
                <span className="sig-icon">▲</span>КУПИТЬ
              </button>
              <button className={`sig-btn hold ${action === 'HOLD' ? 'lit' : ''}`}
                      onClick={analyze} disabled={analyzing}
                      title="Тот же полный разбор моделью, но с вопросом «держать ли текущую позицию»: стоит ли сидеть в бумаге или пора фиксировать. Ответ: вердикт + уверенность + обновлённые стоп/тейк. Занимает до минуты.">
                <span className="sig-icon">◆</span>ДЕРЖАТЬ
              </button>
              <button className={`sig-btn sell ${action === 'SELL' ? 'lit' : ''}`}
                      onClick={analyze} disabled={analyzing}
                      title="Полный разбор с вопросом «продавать ли»: модель оценит тренд, новости и риски падения. Если решит продавать — покажет уверенность и обоснование; продажу исполняет кнопка «✓ Исполнить» на вердикте. Занимает до минуты.">
                <span className="sig-icon">▼</span>ПРОДАТЬ
              </button>
            </div>
            {analyzing && <p className="muted">⏳ Модель смотрит свечи, новости, режим рынка и риск-правила…</p>}
            {!analyzing && !decision && (
              <div className="muted" style={{ marginTop: 10, fontSize: 13, lineHeight: 1.55 }}>
                <b>Как это работает:</b> выбери бумагу (поле с тикером выше) и нажми кнопку
                с тем действием, которое собираешься сделать — <b>▲ КУПИТЬ</b>, <b>◆ ДЕРЖАТЬ</b> или
                <b> ▼ ПРОДАТЬ</b>. Модель сама проанализирует свечи, объёмы, новости и режим
                рынка и ответит: стоит ли это делать, с какой уверенностью, где поставить
                стоп-лосс и тейк-профит и какие главные риски. Если решение опасное —
                риск-фильтр <b>ЗАПРЕТИТ</b> покупку и объяснит почему.
              </div>
            )}
            {decision && !analyzing && (
              <div className={`verdict ${verdictClass}`}>
                <div className="verdict-head">
                  <span className="verdict-title">{verdictText}</span>
                  {decision.risk_ok
                    ? <span className="badge ok">риск-фильтр: пропущено</span>
                    : <span className="badge block">риск-фильтр: ЗАПРЕЩЕНО</span>}
                </div>
                {typeof confidence === 'number' && (
                  <div className="conf-bar" title={`Уверенность модели: ${confidence}/100`}>
                    <div className={`conf-fill ${verdictClass}`} style={{ width: `${Math.max(0, Math.min(100, confidence))}%` }} />
                    <span className="conf-num">{confidence}/100</span>
                  </div>
                )}
                <div className="kv verdict-kv">
                  <span className="k">Цена</span><span>{decision.price}</span>
                  <span className="k">Лотов</span><span>{decision.decision.quantity_lots ?? '—'}</span>
                  <span className="k">Стоп-лосс / Тейк</span>
                  <span>{decision.decision.stop_loss_price ?? '—'} / {decision.decision.take_profit_price ?? '—'}</span>
                  <span className="k">Risk/Reward</span><span>{decision.decision.risk_reward_ratio ?? '—'}</span>
                  <span className="k">Фаза</span><span>{decision.phase}</span>
                </div>
                {!!decision.hot_words?.length && (
                  <div style={{ margin: '6px 0' }}>
                    <span className="muted" style={{ fontSize: 12 }}>🔥 Горячие слова: </span>
                    {decision.hot_words.map((h, i) => (
                      <span key={i}
                            className={`badge ${h.tone > 0 ? 'ok' : 'block'}`}
                            style={{ marginRight: 4 }}
                            title={h.title}>{h.tone > 0 ? '+' : ''}{h.word} ({h.tone > 0 ? '+' : ''}{h.tone})</span>
                    ))}
                  </div>
                )}
                <p className="reason">{decision.decision.reason || '—'}</p>
                {decision.risk_reasons.length > 0 && (
                  <ul className="risk-reasons">
                    {decision.risk_reasons.map((r, i) => <li key={i}>{r}</li>)}
                  </ul>
                )}
                {decision.risk_ok && action !== '' && action !== 'HOLD' && (
                  <div className="row" style={{ marginTop: 12, flexWrap: 'wrap' }}>
                    {action === 'BUY' && (
                      <input type="number" min={1} max={100000}
                             style={{ width: 90 }}
                             value={manualLots}
                             title="Сколько лотов купить. 1 лот — минимальная единица сделки (у разных бумаг в лоте разное число акций, см. «лот» в разборе). Больше, чем хватает свободных денег, купить не дадут."
                             onChange={(e) => setManualLots(Math.max(1, parseInt(e.target.value || '1', 10) || 1))} />
                    )}
                    <button className="primary"
                            onClick={() => executeAdvice(ticker, action, action === 'BUY' ? manualLots : undefined)}
                            title={action === 'BUY'
                              ? `Отправить на биржу реальный ордер: купить ${manualLots} лот(ов) ${ticker} лимитной заявкой по рынку + стоп-лосс из совета. Спросит подтверждение.`
                              : `Отправить на биржу реальный ордер: продать всю позицию ${ticker} по рынку. Спросит подтверждение.`}>
                      {action === 'BUY' ? `✓ Купить ${manualLots} лот(ов) ${ticker}` : `✓ Продать ${ticker}`}
                    </button>
                    <span className="muted" style={{ fontSize: 12 }}>
                      реальный ордер: {action === 'BUY' ? `${manualLots} лот(ов) лимитной заявкой` : 'вся позиция по рынку'} + стоп из совета — то же, что кнопка
                      «Исполнить» во вкладке «Автопилот»
                    </span>
                  </div>
                )}
                {execMsg && <p className="muted" style={{ marginTop: 6 }}>{execMsg}</p>}
              </div>
            )}

            {/* ===== Платный GPT-советник: голос №3 из трёх ===== */}
            <div className="gpt-row" style={{ marginTop: 14, paddingTop: 12, borderTop: '1px solid var(--border)' }}>
              <div className="row" style={{ flexWrap: 'wrap', alignItems: 'center' }}>
                <span className="muted" style={{ fontSize: 13 }}>🧠 Платный GPT (вес 60%):</span>
                <button className="secondary" onClick={connectGpt} disabled={gptBusy}
                        title="Открыть окно Chrome с getmerlin.in (подключение и подтверждение входа также живут в Настройках). Войди руками и нажми «✅ Я вошёл» — никаких таймеров, момент входа регулируешь ты.">
                  {gptBusy ? '...' : '🔌 Подключить GPT'}
                </button>
                <button className="secondary" onClick={confirmGpt} disabled={gptBusy}
                        title="Я закончил авторизацию в открытом окне — проверить и разрешить вопросы.">
                  {gptBusy ? '...' : '✅ Я вошёл'}
                </button>
                <button className="primary" onClick={askGpt} disabled={gptBusy}
                        title="Задать платному GPT тот же вопрос: стоит ли покупать/продавать {ticker} сейчас. Его ответ имеет вес 60% против 40% у локальной модели, сохраняется в журнал и подмешивается в промпт локальной модели — она учится. Занимает до 4 минут.">
                  {gptBusy ? '⏳ GPT думает (до 4 мин)...' : `💬 Спросить GPT про ${ticker}`}
                </button>
                <button className="secondary" onClick={fetchGpt} disabled={gptBusy}
                        title="Прочитать последнюю реплику из окна GPT по {ticker}. Если авто-ловушка не дождалась (GPT думал дольше таймаута) — забери ответ этой кнопкой; он сохранится в журнал мнений.">
                  {gptBusy ? '...' : '📥 Забрать ответ'}
                </button>
              </div>
              {gptMsg && <p className="muted" style={{ marginTop: 6, fontSize: 13 }}>{gptMsg}</p>}
              {gptAnswer && gptAnswer.final.verdict != null && (
                <div className="gpt-answer" style={{ marginTop: 10 }}>
                  <div className="row" style={{ flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
                    <span className="muted" style={{ fontSize: 13 }}>Итог:</span>
                    <b>{gptAnswer.final.verdict}</b>
                    <span className="muted" style={{ fontSize: 13 }}>уверенность (0.4×локал + 0.6×GPT):</span>
                    <div className="conf-bar" style={{ flex: '0 0 160px' }}
                         title={`Локальная: ${gptAnswer.local.verdict ?? '—'} ${gptAnswer.local.confidence ?? '—'}/100; GPT: ${gptAnswer.gpt.verdict ?? '—'} ${gptAnswer.gpt.confidence ?? '—'}/100`}>
                      <div className={`conf-fill ${gptAnswer.final.verdict === 'BUY' ? 'buy' : gptAnswer.final.verdict === 'SELL' ? 'sell' : 'hold'}`}
                           style={{ width: `${Math.max(0, Math.min(100, gptAnswer.final.confidence ?? 0))}%` }} />
                      <span className="conf-num">{gptAnswer.final.confidence ?? '—'}/100</span>
                    </div>
                    <span className={`badge ${gptAnswer.final.agreement ? 'ok' : 'block'}`}>
                      {gptAnswer.final.agreement ? 'модели согласны' : 'модели расходятся'}
                    </span>
                  </div>
                  <pre className="reason" style={{ whiteSpace: 'pre-wrap', marginTop: 8, fontSize: 13 }}>{gptAnswer.answer}</pre>
                </div>
              )}
            </div>
          </div>

          
      </>)}

      {tab === 'agent' && (<>
      {/* ===== 1г. Автопилот: таймер сам сканирует счёт и пишет советы ===== */}
      <div className="panel">
        <div className="pult">
          <div>
            <div className={`pult-lamp ${agentSt?.auto ? 'on' : ''}`}>
              {agentSt?.auto ? '🟢 АВТОТОРГОВЛЯ ВКЛЮЧЕНА' : 'Автоторговля выключена'}
            </div>
            <div className="muted" style={{ marginTop: 4, fontSize: 13 }}>
              таймер: {agentSt?.enabled
                ? `вкл — агент проверяет счёт каждые ~${agentSt.effective_interval_min ?? '?'} мин`
                : 'выкл'}
              {agentSt?.last_run && <> · последняя проверка {agentSt.last_run}</>}
              {agentSt?.running && ' · ⏳ идёт проверка…'}
            </div>
            <div className="muted" style={{ marginTop: 2, fontSize: 13 }}>
              Результат: <b style={{ color: (trades?.summary.realized_pnl ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }}>
                {money(trades?.summary.realized_pnl, true)}</b> реализовано
              {' · '}<b style={{ color: (trades?.summary.unrealized_pnl ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }}>
                {money(trades?.summary.unrealized_pnl, true)}</b> в позициях
            </div>
          </div>
          <div className="pult-actions">
            <button className="primary pult-main" onClick={toggleAgentAuto} disabled={agentBusy || !agentSt}
                    title="Агент сам исполняет советы ордерами: покупка + обязательный стоп, максимум 1 покупка за прогон, не больше 5 позиций">
              {agentSt?.auto ? '⏹ Выключить автоторговлю' : '🤖 Включить автоторговлю'}
            </button>
            <button className="secondary" onClick={toggleAgent} disabled={agentBusy || !agentSt}
                    title="Без автоторговли: агент только советует; частоту прогонов выбирает сам (~5 мин на сессии, вечером и в выходные реже)">
              {agentSt?.enabled ? '⏹ Таймер' : '▶ Таймер'}
            </button>
            <button className="secondary" onClick={runAgent} disabled={agentBusy}
                    title="Один прогон прямо сейчас, не дожидаясь таймера — сразу увидеть свежие советы">
              {agentBusy ? '…' : '🔄 Проверить сейчас'}
            </button>
          </div>
        </div>
        {!agentSt?.auto && (
          <p className="muted" style={{ margin: '10px 0 0', fontSize: 12 }}>
            Сейчас агент только СОВЕТУЕТ (советы — карточками ниже, кнопка «Исполнить» — вручную).
            С автоторговлей он сам покупает по совету и сразу ставит стоп; продаёт сам только по уверенному сигналу.
          </p>
        )}
        {execMsg && <p className="muted" style={{ marginTop: 8, fontSize: 13 }}>{execMsg}</p>}
        {agentSt?.last_error && (
          <p className="muted" style={{ marginTop: 8, fontSize: 13, color: '#c0392b' }}>
            ошибка прогона: {agentSt.last_error}
          </p>
        )}
        {agentHist.length === 0 && (
          <p className="muted" style={{ marginTop: 10 }}>
            Прогоняет весь цикл: счёт → подборка под свободные деньги → совет по каждому
            кандидату и позиции (что купить, что продать, стоп и тейк). Совет виден здесь
            после прогона — включите таймер или нажмите «Прогнать сейчас».
          </p>
        )}
        {agentHist.length > 0 && (
          <h3 className="agent-log-h">📋 Журнал действий агента — что советовала и что сделала
            <button className="secondary" style={{ marginLeft: 12, padding: '2px 10px', fontSize: 12 }}
                    title="Удалить записи журнала прогонов агента. Сами сделки останутся — они на вкладке «Сделки»."
                    onClick={async () => {
                      if (!window.confirm('Очистить журнал прогонов? Сделки на вкладке «Сделки» останутся.')) return;
                      await api.post('/api/agent/history-clear', {});
                      loadAgent();
                    }}>🧹 Очистить</button>
          </h3>
        )}
        <div className="agent-log">
          {agentHist.map((e) => (
            <div key={e.ts} className="agent-log-entry">
              <div className="agent-log-head">
                <span className="agent-log-ts">{e.ts}</span>
                <span className="muted">{e.trigger === 'auto' ? '🤖 автоторговля' : e.trigger === 'timer' ? '⏱ таймер' : '⚡ вручную'}</span>
                {e.cash != null && <span className="muted">свободно {new Intl.NumberFormat('ru-RU').format(e.cash)} ₽</span>}
                {e.error && <span className="badge sell">⚠ {e.error}</span>}
              </div>
              {/* сделки: главное, что нужно мониторить */}
              {e.executions && e.executions.length > 0 && (
                <div className="agent-exec">
                  {e.executions.map((x, j) => (
                    <div key={j} className="agent-exec-row">
                      {x.error
                        ? <span>⚠ {x.ticker} {x.action}: <span className="agent-exec-err">{x.error}</span></span>
                        : <span>✓ <b>{x.action === 'BUY' ? 'КУПЛЕНО' : 'ПРОДАНО'}</b> {x.ticker} — {x.orders?.map((o) => `${o.type}${o.error ? ` ⚠ ${o.error}` : ''}`).join(', ')}</span>}
                    </div>
                  ))}
                </div>
              )}
              {/* советы прогона */}
              <div className="agent-adv-line">
                {e.advice.length === 0 && !e.error && <span className="muted">советов нет</span>}
                {e.advice.slice(0, 6).map((a, i) => (
                  <span key={`${a.ticker}-${i}`} className="agent-adv-item"
                        onClick={() => setTicker(a.ticker)} title={a.reason || ''}>
                    <b>{a.ticker}</b>
                    <span className={`badge ${actionBadge(a.action)}`}>{a.action || '?'}</span>
                  </span>
                ))}
              </div>
            </div>
          ))}
        </div>
        {/* карточки последнего прогона с кнопкой «Исполнить» */}
        {agentHist.slice(0, 1).map((e) => (
          e.advice.length > 0 && (
            <div key={`cards-${e.ts}`} className="pf-grid" style={{ marginTop: 12 }}>
              {e.advice.map((a, i) => (
                <div key={`${a.ticker}-${i}`} className="score-card"
                     onClick={() => setTicker(a.ticker)} title="Показать график и анализ">
                  <div className="row" style={{ justifyContent: 'space-between' }}>
                    <b>{a.ticker}</b>
                    <span className={`badge ${actionBadge(a.action)}`}>
                      {actionText(a.action, a.kind)}
                    </span>
                  </div>
                  {a.reason && (
                    <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>{a.reason}</div>
                  )}
                  <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                    цена {a.price ?? '—'} ₽
                    {a.position && <> · в портфеле {a.position.lots} лот(ов), PnL {a.position.pnl} ₽</>}
                    {a.stop_loss_price != null && <> · стоп {a.stop_loss_price}</>}
                    {a.take_profit_price != null && <> · тейк {a.take_profit_price}</>}
                    {' '}· {a.advice_source === 'llm' ? '🧠 модель' : '⚙️ техника'}
                    {a.confidence != null && <> · уверенность {a.confidence}</>}
                  </div>
                  {a.error && <div className="muted" style={{ fontSize: 11 }}>⚠ {a.error}</div>}
                  {!a.error && (a.action === 'BUY' || (a.action === 'SELL' && a.kind === 'have')) && (
                    <button className="primary"
                            style={{ marginTop: 6, padding: '4px 12px', fontSize: 13 }}
                            title={a.action === 'BUY'
                              ? `Отправить реальный ордер: купить 1 лот ${a.ticker} по текущей цене и сразу поставить стоп-заявку из совета. Требует включённого «Разрешить реальные ордера» в Настройках.`
                              : `Отправить реальный ордер: продать ВСЮ позицию ${a.ticker} по рынку. Требует «Разрешить реальные ордера» в Настройках.`}
                            onClick={(ev) => { ev.stopPropagation(); executeAdvice(a.ticker, a.action!); }}>
                      {a.action === 'BUY' ? '✓ Исполнить (купить)' : '✓ Исполнить (продать)'}
                    </button>
                  )}
                </div>
              ))}
            </div>
          )
        ))}
      </div>
      </>)}

      {tab === 'trades' && (<>
      {/* ===== 1д. Сделки агента: полный расчёт ===== */}
      <div className="panel">
        <h2>💸 Сделки и заработок
          <span className="muted"> — что агент купил/продал, комиссия и результат</span>
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  title="Обновить журнал сделок: покупки/продажи, комиссии 0,3%, реализованный PnL и PnL открытых позиций"
                  onClick={() => loadTrades()} disabled={trLoading}>{trLoading ? '…' : '↻'}</button>
        </h2>
        {trades && (
          <div className="pf-line">
            <span className="badge ok">сделок: {trades.summary.trades}</span>
            <span className="muted">куплено {trades.summary.buys} · продано {trades.summary.sells}</span>
            <span className={`badge ${(trades.summary.realized_pnl ?? 0) >= 0 ? 'buy' : 'sell'}`}>
              реализовано: {money(trades.summary.realized_pnl, true)}
            </span>
            <span className={`badge ${(trades.summary.net_pnl ?? 0) >= 0 ? 'buy' : 'sell'}`}
                  title="Честный итог: реализованный PnL минус все комиссии журнала">
              чистыми: {money(trades.summary.net_pnl, true)}
            </span>
            <span className={`badge ${(trades.summary.unrealized_pnl ?? 0) >= 0 ? 'buy' : 'sell'}`}>
              в позициях: {money(trades.summary.unrealized_pnl, true)}
            </span>
            <span className="muted">комиссии ≈ {money(trades.summary.commissions)} (0.3%)</span>
          </div>
        )}
        {/* Выбор периода календариком: подряд дни — выручка и комиссия (владелец 30.12) */}
        <div className="row" style={{ marginTop: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <span style={{ fontSize: 13, fontWeight: 600 }}>📅 Выбери дни подряд:</span>
          <input type="date" value={pfRange.from} className="form-input"
                 style={{ padding: '4px 8px', fontSize: 13 }}
                 title="Начало периода (включительно) — выручка и комиссия считаются по закрытым сделкам из журнала"
                 onChange={(e) => setPfRange({ ...pfRange, from: e.target.value })} />
          <span className="muted">→</span>
          <input type="date" value={pfRange.to} className="form-input"
                 style={{ padding: '4px 8px', fontSize: 13 }}
                 title="Конец периода (включительно)"
                 onChange={(e) => setPfRange({ ...pfRange, to: e.target.value })} />
          {trades && (
            <span className="muted" style={{ fontSize: 13 }}>
              за период: <b className={(trades.summary.period_pnl ?? 0) >= 0 ? 'tone-pos' : 'tone-neg'}>
                {money(trades.summary.period_pnl, true)}</b> выручка ·
              <b style={{ color: 'var(--red, #d6395e)' }}> −{money(trades.summary.period_commission)}</b> комиссия ·
              {' '}{trades.summary.period_trades ?? 0} сделок
            </span>
          )}
        </div>
        {trades && trades.summary.trades > 0 && (() => {
          const closed = trades.items.filter((t) => t.pnl != null);
          const wins = closed.filter((t) => (t.pnl ?? 0) > 0).length;
          const losses = closed.filter((t) => (t.pnl ?? 0) < 0).length;
          const wr = closed.length ? Math.round(wins / closed.length * 100) : null;
          const rp = trades.summary.realized_pnl ?? 0;
          const up = trades.summary.unrealized_pnl;
          const comm = trades.summary.commissions ?? 0;
          const out: string[] = [];
          out.push(rp > 0
            ? `Автоторговля в плюсе: закрытые сделки дали ${money(rp, true)}.`
            : rp < 0
              ? `Автоторговля пока в минусе: закрытые сделки дали ${money(rp, true)}. Если минус растёт — уменьши частоту покупок или подними требование к уверенности в Настройках.`
              : 'Реализованный PnL пока нулевой: продажи ещё не закрывали прибыль/убыток.');
          if (wr != null && closed.length >= 3)
            out.push(`Винрейт закрытых сделок ${wr}% (${wins} в плюс / ${losses} в минус). ${wr >= 60 ? 'Хороший уровень — модель попадает чаще, чем ошибается.' : wr >= 45 ? 'На грани: комиссия может съедать плюс. Смотри среднюю прибыль сделки.' : 'Меньше половины сделок в плюс — стоит ослабить активность и пересмотреть правила.'}`);
          if (up != null && up < 0)
            out.push(`Открытые позиции в минусе ${money(up, true)} — проверь, что у каждой есть стоп (стопы ставятся автоматически при автопокупке).`);
          if (rp > 0 && comm > rp * 0.5)
            out.push(`Комиссии (${money(comm)}) съели больше половины прибыли — частая торговля становится дорогой. Меньше сделок с большей уверенностью.`);
          return (
            <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                          padding: '10px 14px', margin: '10px 0' }}>
              <b>Выводы по автоторговле:</b>
              <ul style={{ margin: '6px 0 0', paddingLeft: 20, lineHeight: 1.5, fontSize: 13 }}>
                {out.map((s, i) => <li key={i}>{s}</li>)}
              </ul>
            </div>
          );
        })()}
        {!trades && !trLoading && (
          <p className="muted">Сделок пока нет — журнал заполнится после первого исполнения
            (автоторговля или кнопка «✓ Исполнить» на совете).</p>
        )}
        {trades && trades.items.length === 0 && (
          <p className="muted">Сделок ещё не было — см. журнал советов в панели «Автопилот».</p>
        )}
        {trades && trades.items.length > 0 && (
          <div className="agent-log" style={{ maxHeight: 260 }}>
            {trades.items.map((t) => (
              <div key={t.ts + t.ticker + t.action} className="agent-log-entry">
                <div className="agent-exec-row" style={{ display: 'flex', gap: 12, flexWrap: 'wrap' }}>
                  <span className="agent-log-ts">{t.ts}</span>
                  <span><b>{t.ticker}</b></span>
                  <span className={`badge ${t.action === 'BUY' ? 'buy' : 'sell'}`}>
                    {t.action === 'BUY' ? 'КУПЛЕНО' : 'ПРОДАНО'}
                  </span>
                  <span>{t.lots} лот × {t.price} ₽</span>
                  <span className="muted">объём {money(t.price * t.lots * t.lot_size)}</span>
                  <span className="muted">комиссия −{money(t.commission)}</span>
                  {t.pnl != null
                    ? <span className={`badge ${(t.pnl ?? 0) >= 0 ? 'buy' : 'sell'}`}>PnL {money(t.pnl, true)}</span>
                    : t.action === 'BUY' && <span className="muted">позиция открыта</span>}
                  <span className="muted">{t.source === 'auto' ? '🤖 авто' : '✋ вручную'}</span>
                </div>
              </div>
            ))}
          </div>
        )}

        {/* Обзор журнала: Ollama читает наши сделки и советует */}
        <h3 className="agent-log-h">🧠 Обзор журнала моделью (Ollama)</h3>
        <div className="row">
          <button className="primary" onClick={loadJournalReview} disabled={jrLoading}
                  title="Модель прочитает журнал ваших сделок и даст советы: что в торговле работает, что повторять, что остановить. Занимает до минуты.">
            {jrLoading ? '⏳ Модель читает журнал…' : 'Попросить модель разобрать журнал'}
          </button>
          {journalReview && (
            <span className="muted" style={{ fontSize: 13 }}>
              {journalReview.source === 'llm' ? '🧠 разбор модели' : journalReview.source === 'error' ? '⚠ ошибка' : '⚙️ техсводка (Ollama недоступна)'}
            </span>
          )}
        </div>
        {journalReview && (
          <pre className="journal-review"
               title={(journalReview as { ts?: string }).ts
                 ? `Разбор от ${(journalReview as { ts?: string }).ts} (сохранён в БД)`
                 : 'Разбор сохраняется в БД — переживает перезагрузку страницы'}>
            {journalReview.text}
          </pre>
        )}
        {!journalReview && !jrLoading && (
          <p className="muted" style={{ fontSize: 13 }}>
            Журнал наполняется сделками здесь (авто и вручную). Установите Ollama на этот ПК —
            и модель будет разбирать журнал: как торгует агент, что удачно, что поправить.
          </p>
        )}
      </div>

      </>)}

      {tab === 'main' && (<>
      {/* ===== 2. Кабина: сигнал слева, новости справа ===== */}
      <div className="cockpit">
        <div className="cockpit-main">
          {/* ===== Свинг-режим 1–3 дня: колебания + мини-бэктесты ===== */}
          <div className="panel swing-panel">
            <h2>⟲ Свинг 1–3 дня: <b>{ticker}</b>
              <span className="muted"> — ставка на возврат колебания; выход по time-stop / стопу / тейку</span>
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Пересчитать свинг-сигналы и бэктесты по текущей бумаге (комиссия 0.05% — активный тариф, time-stop 3 дня, стоп −2%, тейк +3%)"
                      onClick={loadSwing} disabled={swingLoading}>{swingLoading ? '…' : '↻'}</button>
            </h2>
            <div style={PLAIN_BOX}>
              <b>Простыми словами:</b> бумага ходит качелями — упала заметно ниже
              своей средней цены за последние дни, и чаще всего отскакивает обратно.
              Этот блок ищет именно такой провал: три правила проверяют, не случился
              ли он сейчас, а мини-бэктест показывает, сколько каждое правило
              зарабатывало бы на истории этой бумаги. Вход — сегодня, выход —
              максимум через 3 дня, либо раньше по стопу −2% / тейку +3%.
              Подробнее — «📖 Что это за анализ» внизу блока.
            </div>
            {swingLoading && !swing && <p className="muted">Считаю свинг-сигналы и бэктесты…</p>}
            {swing && !swing.error && (
              <>
                <div className="swing-verdict">
                  <span className="muted">Общий свинг-вердикт по <b>{ticker}</b>:</span>{' '}
                  <span className={`badge ${swing.vote === 'BUY' ? 'buy' : swing.vote === 'SELL' ? 'sell' : 'hold'}`}>
                    {swing.vote === 'BUY' ? 'ВХОД В КОЛЕБАНИЕ' : swing.vote === 'SELL' ? 'КОЛЕБАНИЕ ОТРАБОТАЛО' : 'ЖДАТЬ КОЛЕБАНИЕ'}
                  </span>
                  <span className="muted" style={{ fontSize: 12 }}> · score {swing.score} · согласны {Math.round(swing.agree * 100)}% · комиссия {swing['fee_%']}%</span>
                </div>
                {swingConclusion && (
                  <p className="swing-conclusion">
                    <b>🔎 Вывод:</b> {swingConclusion}
                  </p>
                )}
                <div className="swing-sig">
                  {swing.signals.map((s) => (
                    <div key={s.strategy} className={`swing-sig-item ${s.action.toLowerCase()}`} title={s.reasons.join('; ')}>
                      <div className="swing-sig-name">{SWING_LABELS[s.strategy] ?? s.strategy}</div>
                      <div className="swing-sig-act">
                        <span className={`badge ${s.action === 'BUY' ? 'buy' : s.action === 'SELL' ? 'sell' : 'hold'}`}>{s.action}</span>
                        <span className="muted"> {s.confidence}</span>
                      </div>
                      <div className="swing-sig-reason">{s.reasons[0] ?? '—'}</div>
                    </div>
                  ))}
                </div>
                <p className="muted" style={{ margin: '8px 0 0', fontSize: 12 }}>
                  Горизонт 1–3 дня — это time-stop модели: качели обычно отыгрываются за 1–3 сессии,
                  поэтому дольше не держим. Каждый вердикт дня пишется в журнал свинг-сигналов и через
                  3 торговых дня сверяется с фактом (см. «живые сигналы» под стрелкой) — так модель
                  сама видит, попадает она или нет.
                </p>
                <details style={{ marginTop: 10 }}>
                  <summary style={{ cursor: 'pointer', fontWeight: 600 }}>
                    📖 Расчёты: бэктест 180 дней, живые сигналы и расшифровка всех слов
                  </summary>
                  <table className="deals swing-bt" style={{ marginTop: 10 }}>
                    <thead>
                      <tr>
                        <th>Бэктест {ticker} · 180 дней</th><th>Доход</th><th>α к LQDT</th>
                        <th>Сделок</th><th>Винрейт</th><th>Просадка</th><th>Выходы</th>
                      </tr>
                    </thead>
                    <tbody>
                      {swing.backtests.map((b) => (
                        <tr key={b.strategy} title={SWING_LABELS[b.strategy] ?? b.strategy}>
                          <td>{SWING_LABELS[b.strategy] ?? b.strategy}</td>
                          <td className={(b['total_return_%'] ?? 0) > 0 ? 'tone-pos' : 'tone-neg'}>
                            {b['total_return_%'] == null ? '—' : `${b['total_return_%'] > 0 ? '+' : ''}${b['total_return_%']}%`}
                          </td>
                          <td className={(b['alpha_vs_risk_free_%'] ?? 0) > 0 ? 'tone-pos' : 'tone-neg'}>
                            {b['alpha_vs_risk_free_%'] == null ? '—' : `${b['alpha_vs_risk_free_%'] > 0 ? '+' : ''}${b['alpha_vs_risk_free_%']}%`}
                          </td>
                          <td>{b.trades ?? '—'}</td>
                          <td>{b['win_rate_%'] == null ? '—' : `${b['win_rate_%']}%`}</td>
                          <td className="tone-neg">{b['max_drawdown_%'] == null ? '—' : `${b['max_drawdown_%']}%`}</td>
                          <td className="muted" style={{ fontSize: 11 }}>
                            {b.exit_reasons?.take ?? 0}тейк/{b.exit_reasons?.stop ?? 0}стоп/{b.exit_reasons?.time ?? 0}t/{b.exit_reasons?.signal ?? 0}с
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="muted" style={{ margin: '8px 0 0', fontSize: 12 }}>
                    Свинг-режим — это ставка на <b>математические колебания</b>: покупаем аномальный
                    провал, выходим на возврате к средней либо по time-stop 3 дня / стопу −2% / тейку +3%.
                    Это НЕ общий ансамбль: на растущем тренде свинг честно ждёт отката, а не советует
                    продавать позицию. Бэктест — по истории 180 дней с комиссией {swing['fee_%']}% (активный тариф).
                  </p>
                  {swingAcc && swingAcc.total.n > 0 && (
                    <div className="swing-acc">
                      <span className="muted">🧾 Живые сигналы:</span>{' '}
                      <span className="tone-pos">{swingAcc.total.win} верных</span> ·{' '}
                      <span className="tone-neg">{swingAcc.total.loss} неверных</span> ·{' '}
                      <b>винрейт {swingAcc.total['win_rate_%']}%</b>
                      {swingAcc.pending > 0 && <span className="muted"> · ждут сверки: {swingAcc.pending}</span>}
                      <span className="muted" style={{ fontSize: 11 }}> (вход на след. открытии, выход через 3 дня; вердикт дня пишется в журнал автоматически)</span>
                      {swingAcc.weeks.length > 0 && (
                        <div className="swing-acc-weeks">
                          {swingAcc.weeks.slice(-4).map((w) => (
                            <span key={w.week} className="bucket-line" style={{ fontSize: 12 }}>
                              <span>{w.week}</span>
                              <span className={w['win_rate_%'] >= 50 ? 'tone-pos' : 'tone-neg'}>
                                {w.win}/{w.n} · {w['win_rate_%']}% · ср. движение {w['avg_chg_%']}%
                              </span>
                            </span>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                  {swingAcc && swingAcc.total.n === 0 && (
                    <p className="muted" style={{ margin: '6px 0 0', fontSize: 12 }}>
                      🧾 Живые сигналы: сверённых пока нет{swingAcc.pending > 0
                        ? ` — в журнале ${swingAcc.pending} сигнал(а/ов), первый вердикт появится через 3 торговых дня`
                        : ' — каждый вердикт ВХОД/ВЫХОД дня записывается в журнал автоматически'}. Недельный винрейт появится здесь.
                    </p>
                  )}
                </details>
              </>
            )}
            {swing?.error && <p className="muted">{swing.error}</p>}
            <details style={{ marginTop: 10 }}>
              <summary style={{ cursor: 'pointer', fontWeight: 600 }}>
                📖 Что это за анализ и что значат все слова (расшифровка простым языком)
              </summary>
              <div className="muted" style={{ fontSize: 13, lineHeight: 1.55, marginTop: 8 }}>
                <p style={{ margin: '0 0 8px' }}>
                  <b>Свинг 1–3 дня — что это.</b> Это ставка не на «куда бумага пойдёт в целом»,
                  а на <b>обычные качели цены</b>: уходит вниз — вернётся к средней, пробила потолок —
                  ещё пару дней ползёт вверх. Вход today, выход максимум через 3 дня (time-stop) —
                  либо раньше, по стопу −2% или тейку +3%. Бэктест на истории 180 дней с комиссией
                  показывает, окупалась бы такая игра на <b>этой</b> бумаге.
                </p>
                <p style={{ margin: '0 0 8px' }}>
                  <b>1. «Z-score провала» — ловим аномальный провал.</b> Z (сигма) — это то,
                  <b>насколько сильно цена отклонилась от своей средней</b> за последние 20 дней,
                  измерено в «ширинах» обычных колебаний. Z = 0 — цена ровно на средней;
                  Z = −1 — на одно обычное колебание ниже; <b>Z = −2 — провал, который случается
                  редко</b> (примерно 2–3% дней). Правило: Z ≤ −1.5 → «провал аномальный, покупаем
                  возврат к средней» (КУПИТЬ); Z ≥ 0 → «цена уже вернулась, качель отработана»
                  (ПРОДАТЬ/не входить). Чем глубже провал (−2σ, −3σ), тем выше уверенность.
                </p>
                <p style={{ margin: '0 0 8px' }}>
                  <b>2. «Отскок в растущем» (RSI) — провал покупаем только в бумаге с ростом.</b>
                  RSI — «градусник перекупленности» от 0 до 100: сколько из последних 14 дней цена
                  росла. RSI &lt; 30–35 — бумага <b>перепродана</b> (падала сильнее обычного, вероятен
                  отскок); RSI &gt; 60–70 — <b>перекуплена</b> (разогналась, импульс выдыхается).
                  Стратегия требует ещё и долгий тренд вверх (цена выше средней за 100 дней):
                  «перепроданность в растущей бумаге» — это скидка, «перепроданность в падающей» —
                  падающий нож, его не ловим.
                </p>
                <p style={{ margin: '0 0 8px' }}>
                  <b>3. «Пробой с объёмом» — покупаем выход за потолок.</b> Если закрытие сегодня
                  выше максимума последних 20 дней <b>и</b> объём торгов в ≥1.5 раза выше среднего —
                  пробой настоящий: за ценой пришли большие деньги, движение обычно продолжается
                  2–3 сессии. Пробой на маленьком объёме часто «ложный» — цена откатывается назад.
                  Выход: закрытие ниже средней за 20 дней — пробой не удержался.
                </p>
                <p style={{ margin: '0 0 8px' }}>
                  <b>Что значит вердикт сверху.</b> Три стратегии голосуют, их голоса сходятся в
                  общий: <b>ВХОД В КОЛЕБАНИЕ</b> — большинство за покупку; <b>КОЛЕБАНИЕ ОТРАБОТАЛО</b> —
                  нового входа сейчас нет; <b>ЖДАТЬ КОЛЕБАНИЕ</b> — цена посреди качели, интереснее
                  дождаться края. «Согласие» — сколько стратегий голосуют вместе; 1 голос из 3 —
                  слабый сигнал.
                </p>
                <p style={{ margin: 0 }}>
                  <b>Что значит таблица бэктеста.</b> <b>Доход</b> — сколько % принесла бы стратегия
                  за 180 дней на этой бумаге. <b>α к LQDT</b> — то же, но минус то, что дала бы
                  просто денежная LQDT (плюс = умнее «денег под подушкой», минус = игра не окупает
                  даже её). <b>Сделок</b> — сколько раз стратегия сработала; при &lt;5 преимущество
                  не доказано. <b>Винрейт</b> — % прибыльных сделок. <b>Просадка</b> — худшая серия
                  убытков подряд. <b>Выходы</b> — чем закрывались сделки: тейк / стоп / время (t) /
                  по сигналу (с).
                </p>
              </div>
            </details>
          </div>

          {/* ===== Модели торговли: 4 стиля с разными горизонтами и своим анализом ===== */}
          <div className="panel">
            <h2>🎯 Модели торговли: <b>{ticker}</b>
              <span className="muted"> — от качелей на 3 дня до большого тренда на год</span>
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Пересчитать сигналы всех моделей и бэктест их правил по этой бумаге"
                      onClick={loadStyles} disabled={stylesLoading}>{stylesLoading ? '…' : '↻'}</button>
            </h2>
            <div style={PLAIN_BOX}>
              <b>Простыми словами:</b> это 4 разных «характера» торговли на выбор —
              качели на 3 дня, погоня за импульсом на пару недель, спокойная позиция
              на месяц-полтора и большой тренд на год. Каждая модель говорит свой
              сигнал (купить/ждать/выходить) и честно показывает, сколько её правило
              зарабатывало на истории именно этой бумаги. «Купить» у всех сразу —
              не гарантия, это просто совпадение стилей.
            </div>
            {!styles && !stylesLoading && <p className="muted">Сигналы моделей не считались — нажми «↻».</p>}
            {styles?.error && <p className="muted">{styles.error}</p>}
            {styles && !styles.error && (() => {
              const buys = styles.items.filter((s) => s.action === 'BUY');
              const exits = styles.items.filter((s) => s.action === 'EXIT');
              const best = styles.items
                .filter((s) => (s.backtest.trades ?? 0) >= 3 && s.backtest['total_return_%'] != null)
                .sort((a, b) => (b.backtest['total_return_%'] ?? -999) - (a.backtest['total_return_%'] ?? -999))[0];
              return (
              <>
                {/* Вывод на цифрах тикера — то, что видно без раскрытия */}
                <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: '10px 14px', margin: '8px 0' }}>
                  <div style={{ fontSize: 14 }}>
                    <b>Вывод по {ticker}:</b>{' '}
                    {buys.length > 0
                      ? <b className="tone-pos">{buys.length} из {styles.items.length} моделей говорят «купить/держать»</b>
                      : exits.length > 0
                        ? <b className="tone-neg">входить сейчас не стоит — {exits.length} модель(и) дают «выход»</b>
                        : <b>все модели в режиме «ждать» — интересного входа нет</b>}
                    {' · по истории правил на этой бумаге '}
                    {best && best.backtest['total_return_%'] != null
                      ? <>лучшая «{best.name}» дала бы <b className={(best.backtest['total_return_%'] ?? 0) >= 0 ? 'tone-pos' : 'tone-neg'}>{best.backtest['total_return_%']! > 0 ? '+' : ''}{best.backtest['total_return_%']}%</b>
                          {best.backtest['win_rate_%'] != null && <> с винрейтом {best.backtest['win_rate_%']}% ({best.backtest.trades} сделок)</>}</>
                      : <>сделок мало — преимущество не доказано</>}
                  </div>
                  <div className="row" style={{ flexWrap: 'wrap', gap: 8, marginTop: 8 }}>
                    {styles.items.map((s) => (
                      <span key={s.id} className="muted" style={{ fontSize: 12 }}>
                        {s.name}: <b className={s.action === 'BUY' ? 'tone-pos' : s.action === 'EXIT' ? 'tone-neg' : ''}>
                          {s.action === 'BUY' ? 'ВХОД' : s.action === 'EXIT' ? 'ВЫХОД' : 'ЖДАТЬ'}</b> ({s.horizon})
                      </span>
                    ))}
                  </div>
                </div>
                <details style={{ marginTop: 4 }}>
                  <summary style={{ cursor: 'pointer', fontWeight: 600 }}>
                    📖 Разбор каждой модели: правила входа/выхода, уверенность и бэктест её правил
                  </summary>
                  <div className="row" style={{ flexWrap: 'wrap', gap: 10, alignItems: 'stretch', marginTop: 10 }}>
                    {styles.items.map((s) => (
                      <div key={s.id} className="swing-sig-item" style={{ flex: '1 1 260px', minWidth: 250 }}
                           title={`${s.name}. Вход: ${s.entry_rule}. Выход: ${s.exit_rule}`}>
                        <div className="swing-sig-name" style={{ display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap' }}>
                          <b>{s.name}</b>
                          <span className="muted" style={{ fontSize: 11 }}>⏱ {s.horizon}</span>
                        </div>
                        <div className="swing-sig-act" style={{ marginTop: 4 }}>
                          <span className={`badge ${s.action === 'BUY' ? 'buy' : s.action === 'EXIT' ? 'sell' : 'hold'}`}>
                            {s.action === 'BUY' ? 'ВХОД СЕЙЧАС' : s.action === 'EXIT' ? 'ВЫХОД' : 'ЖДАТЬ'}
                          </span>
                          <span className="muted" style={{ fontSize: 12 }}> уверенность {s.confidence}</span>
                        </div>
                        <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>Вход: {s.entry_rule}</div>
                        <div className="muted" style={{ fontSize: 12 }}>Выход: {s.exit_rule}</div>
                        {s.reasons.length > 0 && (
                          <div style={{ fontSize: 12, marginTop: 4 }}>Сейчас: {s.reasons[0]}</div>
                        )}
                        <div className="muted" style={{ fontSize: 11, marginTop: 4, borderTop: '1px solid var(--border)', paddingTop: 4 }}>
                          📊 История её правил: сделок {s.backtest.trades}{s.backtest.open && ' (последняя ещё открыта)'}
                          {s.backtest['win_rate_%'] != null && <> · винрейт <b className={s.backtest['win_rate_%']! >= 50 ? 'tone-pos' : 'tone-neg'}>{s.backtest['win_rate_%']}%</b></>}
                          {s.backtest['total_return_%'] != null && <> · итог <b className={s.backtest['total_return_%']! >= 0 ? 'tone-pos' : 'tone-neg'}>{s.backtest['total_return_%']! > 0 ? '+' : ''}{s.backtest['total_return_%']}%</b></>}
                          {s.backtest['avg_trade_%'] != null && <> · средняя {s.backtest['avg_trade_%']! > 0 ? '+' : ''}{s.backtest['avg_trade_%']}%</>}
                        </div>
                      </div>
                    ))}
                  </div>
                  <p className="muted" style={{ margin: '8px 0 0', fontSize: 12 }}>
                    Четыре популярные модели: <b>Свинг</b> — качели 1–3 дня (аномальный провал → возврат к средней);
                    <b> Моментум</b> — покупка силы на 1–2 недели (тренд ускоряется с объёмом); <b>Позиционная</b> —
                    тренд-следование на 1–3 месяца (цена над SMA50&gt;SMA200 у годового максимума); <b>Долгосрочная</b> —
                    большой тренд над SMA200 на 6–12 месяцев. У каждой свой вход, свой выход (стоп/тейк/срок) и
                    бэктест ИМЕННО её правил на истории этой бумаги — сравнивай итоги и выбирай, чей стиль тебе ближе.
                  </p>
                </details>
              </>
              );
            })()}
          </div>

          <div className="panel">
            <h2>График {period === '3Г' ? '3 года — сезонность' : period === '1Г' ? 'год' : '60 дней'}
              <span className="period-btns">
                {PERIODS.map(([label, , tt]) => (
                  <button key={label} className={period === label ? 'period-btn active' : 'period-btn'}
                          title={tt}
                          onClick={() => setPeriod(label)}>{label}</button>
                ))}
              </span>
              <a
                href={`https://www.tbank.ru/terminal/`}
                target="_blank" rel="noreferrer"
                className="muted"
                style={{ float: 'right', fontSize: 12, textDecoration: 'none' }}
                title={`Открыть ${ticker} в терминале Т-Банка`}
              >↗ Терминал Т-Банка: {ticker}</a>
            </h2>
            {loading
              ? <p className="muted">Загрузка свечей…</p>
              : <div className="chart-box">
                  <CandleChart candles={data?.candles ?? []} why={chartWhy} calib={calib}
                               season={period === '3Г'} />
                </div>}
            <p className="muted" style={{ marginTop: 6, fontSize: 12 }}>
              {period === '3Г'
                ? <>Что на графике: <b>{ticker}</b> за 3 года — каждый столбик = один месяц (средняя цена), видно <b>сезонность</b>: какие месяцы бумага любит, какие ненавидит.</>
                : period === '1Г'
                  ? <>Что на графике: <b>{ticker}</b> за год — каждая свеча = 1 торговый день (тело: открытие → закрытие; фитили: максимум и минимум дня; зелёная — день вверх, красная — вниз).</>
                  : <>Что на графике: <b>{ticker}</b> за последние 60 торговых дней (~3 месяца) — каждая свеча = 1 торговый день (тело: открытие → закрытие; фитили: максимум/минимум; зелёная — день вверх, красная — вниз). Пунктирная линия вправо и заливка — <b>прогнозный конус</b>: куда цена может пойти ближайшие 3 дня (центральный сценарий и размах ±1σ).</>}
              {' '}Свечи идут из InvestAPI Т-Инвестиций — того же источника, что и в терминале.
              Если график «завис»: Ctrl+F5 (кэш браузера) или рынок закрыт — новая свеча
              появится с открытием торгов.
            </p>
          </div>
        </div>

        <div className="cockpit-side">
          <div className="panel">
            <h2>📦 Портфель от модели
              <span className="muted"> — раскладка свободных денег по анализу рынка за 2 месяца</span>
              <button className="secondary" style={{ float: 'right', padding: '2px 10px', marginLeft: 6 }}
                      title="Согласовать топ-3 бумаги подборки с платным GPT: тот же вопрос, что и у автопилота (тех-карта + новости + сезонность). Занимает 1–3 минуты."
                      onClick={agreeGpt} disabled={mpGptBusy || !modelPf?.items.length}>
                {mpGptBusy ? '⏳ спрашиваю GPT…' : '🧠 Согласовать с GPT'}
              </button>
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Пересобрать модельную раскладку портфеля: куда распределить свободные деньги по текущему состоянию рынка и новостям"
                      onClick={loadModelPf} disabled={mpLoading}>{mpLoading ? '…' : '↻'}</button>
            </h2>
            {modelPf && modelPf.market_trend && (
              <p className="muted" style={{ marginTop: 2, fontSize: 13 }}>
                рынок: {modelPf.market_trend === 'down' ? '📉 падает' : modelPf.market_trend === 'up' ? '📈 растёт' : '➖ боковик'}
              </p>
            )}
            {!modelPf && !mpLoading && (
              <p className="muted">Не удалось построить — проверьте счёт и нажмите ↻.</p>
            )}
            {modelPf && modelPf.items.length === 0 && (
              <p className="muted">Свободных денег нет или пул пуст — модельный портфель не из чего собрать.</p>
            )}
            {modelPf && modelPf.items.length > 0 && (
              <div>
                {modelPf.items.map((it) => (
                  <div key={it.ticker} className="bucket-line"
                       onClick={() => setTicker(it.ticker)}
                       style={{ cursor: 'pointer' }} title="Показать график и анализ">
                    <span><b>{it.ticker}</b> <span className="muted">{it.weight_pct}%</span>
                      {mpGpt[it.ticker] && (
                        <span className={`badge ${actionBadge(mpGpt[it.ticker].verdict ?? undefined)}`}
                              style={{ marginLeft: 6, fontSize: 11 }}
                              title={mpGpt[it.ticker].answer || mpGpt[it.ticker].error || undefined}>
                          🧠 {mpGpt[it.ticker].error
                                ? 'ошибка'
                                : `${actionText(mpGpt[it.ticker].verdict ?? 'HOLD', 'buy')}${mpGpt[it.ticker].confidence != null ? ` ${mpGpt[it.ticker].confidence}%` : ''}`}
                        </span>
                      )}
                    </span>
                    <span className="muted" style={{ fontSize: 12 }}>
                      {it.lots > 0
                        ? `${it.lots} лот · ${new Intl.NumberFormat('ru-RU').format(Math.round(it.lots * it.lot_cost))} ₽`
                        : `лот ${new Intl.NumberFormat('ru-RU').format(it.lot_cost)} ₽ — не влезает`}
                    </span>
                  </div>
                ))}
                <p className="muted" style={{ marginBottom: 0, fontSize: 12 }}>
                  свободно после раскладки: {new Intl.NumberFormat('ru-RU').format(Math.round(modelPf.cash_left))} ₽
                  {' '}· веса пропорциональны рангу, потолок 35% на бумагу
                </p>
              </div>
            )}
          </div>

          <div className="panel">
            <h2>🔮 Прогноз: 5 и 15 дней
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Построить/обновить прогноз модели: ожидаемое движение цены через 5 и 15 торговых дней по ватчлисту. Это оценка, не гарантия."
                      onClick={loadForecast} disabled={fcLoading}>
                {fcLoading ? '⏳' : forecast ? '↻' : 'Построить'}
              </button>
            </h2>
            {forecast && forecast.market_trend && (
              <p className="muted" style={{ marginTop: 2, fontSize: 13 }}>
                рынок: {forecast.market_trend === 'down' ? '📉 падает' : forecast.market_trend === 'up' ? '📈 растёт' : '➖ боковик'}
                {' '}· источник: {forecast.items.some((i) => i.advice_source === 'llm') ? '🧠 модель' : '⚙️ техника'}
              </p>
            )}
            {!forecast && !fcLoading && (
              <p className="muted">Модель смотрит моментум, стратегии и новости топ-5 бумаг
                и оценивает, что вырастет через 5 и 15 торговых дней.</p>
            )}
            {forecast && forecast.items.length === 0 && (
              <p className="muted">Пул пуст — прогноз не из чего строить.</p>
            )}
            {forecast && forecast.items.map((f) => (
              <div key={f.ticker} className="bucket-line"
                   onClick={() => setTicker(f.ticker)}
                   style={{ cursor: 'pointer' }} title="Показать график и анализ">
                <span style={{ minWidth: 64 }}><b>{f.ticker}</b></span>
                <span style={{ display: 'flex', gap: 4, alignItems: 'center' }}>
                  <span className="muted" style={{ fontSize: 11 }}>5д</span>{pctBadge(f.change_pct_5d)}
                  <span className="muted" style={{ fontSize: 11 }}>15д</span>{pctBadge(f.change_pct_15d)}
                </span>
              </div>
            ))}
            {forecast && forecast.items.some((f) => f.comment) && (
              <p className="muted" style={{ marginBottom: 0, fontSize: 12 }}>
                {forecast.items.filter((f) => f.comment).map((f) => `${f.ticker}: ${f.comment}`).join(' · ')}
              </p>
            )}
          </div>

          <div className="panel">
            <h2>📰 Новости рынка
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Обновить свежие новости: по текущей бумаге (с привязкой компания/отрасль/макро) и общий фон рынка"
                      onClick={loadNews} disabled={newsLoading}>{newsLoading ? '…' : '↻'}</button>
            </h2>
            {news.length === 0 && !newsLoading && <p className="muted">Ленты молчат — обновите.</p>}
            <ul className="news-mini">
              {news.map((n, i) => (
                <li key={i}>
                  <span className={`tone-dot ${toneMark(n.title)}`}>●</span>
                  <a href={n.link} target="_blank" rel="noreferrer">{n.title}</a>
                  {!!n.tickers?.length && (
                    <span className="news-tags">
                      {n.tickers.map((t) => (
                        <span key={t.ticker}
                              className={`news-tag ${t.tone > 0 ? 'up' : t.tone < 0 ? 'down' : 'flat'}`}
                              title={`${t.ticker}${tickerNameOf(t.ticker) ? ' — ' + tickerNameOf(t.ticker) : ''}: новость упоминает компанию напрямую. Тон заголовка: ${t.tone > 0 ? 'позитив' : t.tone < 0 ? 'негатив' : 'нейтрально'}`}>
                          {t.ticker} {t.tone > 0 ? '▲' : t.tone < 0 ? '▼' : '●'}
                        </span>
                      ))}
                    </span>
                  )}
                  <span className="news-mini-meta">{n.source} · {hhmm(n.ts)}</span>
                </li>
              ))}
            </ul>
            {news.length > 0 && (
              <p className="muted" style={{ marginBottom: 0 }}>
                Полный разбор и макро-выжимка — вкладка «Новости» →
              </p>
            )}
          </div>

          <div className="panel">
            <h2>🎯 Точность модели</h2>
            <div style={PLAIN_BOX}>
              <b>Простыми словами:</b> это счётчик честности — каждое «куплю/продам»
              потом сверяется с реальной ценой. Проценты показывают, как часто
              прогноз попадал: направление угадано хуже монеты (50%) — модель
              уловила суть, хуже монеты — ей пока нельзя верить на слово.
            </div>
            {/* Точность журнала прогнозов — данные уже пишутся постоянно */}
            {fcAcc && fcAcc.points_total > 0 && (
              <div style={{ marginBottom: llmStats?.evaluated ? 12 : 0 }}>
                <div className="winrate-line">
                  <span className={`badge ${fcAcc["hit_rate_%"] != null && fcAcc["hit_rate_%"] >= 60 ? 'buy' : 'sell'}`}
                        title="Доля прогнозных точек, где факт попал в коридор ±1σ. Математически ожидаемо ~68% — если меньше, коридор расширяется сам.">
                    {fcAcc["hit_rate_%"]}%
                  </span>
                  <span className="muted">прогноз в коридоре · {fcAcc.points_total} точек проверено</span>
                </div>
                <div className="winrate-line">
                  <span className={`badge ${fcAcc["dir_rate_%"] != null && fcAcc["dir_rate_%"] >= 50 ? 'buy' : 'sell'}`}
                        title="Доля точек, где направление угадано. Монета = 50%; если хуже — дрейф тренда гасится сам.">
                    {fcAcc["dir_rate_%"]}%
                  </span>
                  <span className="muted">направление · монета = 50%</span>
                </div>
                {fcAcc.correction_note && (
                  <p className="muted" style={{ fontSize: 12, margin: '4px 0 0' }}>⚙️ Самокоррекция: {fcAcc.correction_note}</p>
                )}
              </div>
            )}
            {/* Винрейт советов модели — копится отдельно */}
            {!llmStats || !llmStats.evaluated ? (
              <p className="muted" style={{ marginBottom: 0 }}>Винрейт советов (КУПИТЬ/ПРОДАТЬ → сверка со свечами) накопится
                после нескольких сигналов — сейчас сверённых советов ещё нет. Точность
                прогнозов выше уже считается по журналу.</p>
            ) : (
              <div>
                <div className="winrate-line">
                  <span className={`badge ${llmStats.win_rate != null && llmStats.win_rate >= 50 ? 'buy' : 'sell'}`}>
                    {llmStats.win_rate ?? '—'}%
                  </span>
                  <span className="muted">винрейт советов · {llmStats.wins} WIN / {llmStats.losses} LOSS</span>
                </div>
                {llmStats.by_score_bucket.map((b) => (
                  <div key={b.score_bucket} className="bucket-line">
                    <span className="muted">{b.score_bucket}</span>
                    <span><b>{b.win_rate}%</b> ({b.wins}/{b.evaluated})</span>
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="panel">
            <h2>📓 Журнал прогнозов
              <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                      title="Сверить все открытые прогнозы с фактическими свечами: пришла свеча за прогнозный день — ставим вердикт (попали ли в коридор, угадали ли направление). Также сверка идёт автоматически каждые 30 минут."
                      onClick={verifyForecasts} disabled={fjBusy}>{fjBusy ? '⏳' : '↻ сверить'}</button>
            </h2>
            <div style={PLAIN_BOX}>
              <b>Простыми словами:</b> дневник прогнозов. Каждый прогноз (конус
              «куда пойдёт», свечи-призраки, мнение GPT) записывается в базу, а через
              1–3 дня сверяется с реальной ценой: попали или нет. Копилка ошибок
              нужна для самообучения — если коридор постоянно узкий, он сам
              расширяется, если направление постоянно мимо — модель калибруется.
            </div>
            {!fcAcc || fcAcc.points_total === 0 ? (
              <p className="muted">Журнал копится сам: каждый прогноз (свечи-призраки,
                конус «Куда пойдёт», выручка позиций) записывается в базу, а через
                1–3 дня сверяется с реальной ценой. Чем больше проверено — тем точнее
                калибровка коридора и тренда.</p>
            ) : (
              <div>
                <div className="winrate-line">
                  <span className={`badge ${fcAcc["hit_rate_%"] != null && fcAcc["hit_rate_%"] >= 60 ? 'buy' : 'sell'}`}
                        title="Доля прогнозных точек, где факт попал в коридор ±1σ. Математически ожидаемо ~68% — если меньше, коридор расширяется сам.">
                    {fcAcc["hit_rate_%"]}%
                  </span>
                  <span className="muted">в коридоре · {fcAcc.points_total} точек проверено</span>
                </div>
                <div className="winrate-line">
                  <span className={`badge ${fcAcc["dir_rate_%"] != null && fcAcc["dir_rate_%"] >= 50 ? 'buy' : 'sell'}`}
                        title="Доля точек, где направление (вверх/вниз относительно цены на момент прогноза) угадано. Монета = 50%; если хуже — дрейф тренда гасится сам.">
                    {fcAcc["dir_rate_%"]}%
                  </span>
                  <span className="muted">направление · монета = 50%</span>
                </div>
                {fcAcc.correction_note && (
                  <p className="muted" style={{ fontSize: 12, marginTop: 4 }}
                     title="Автокоррекция: множители вычислены по проверенным фактам и применяются ко всем новым прогнозам этого тикера">
                    ⚙️ Самокоррекция: {fcAcc.correction_note}
                  </p>
                )}
                <div style={{ marginTop: 8 }}>
                  {fcHist.filter((f) => f.verdicts && f.verdicts.some((v) => v.actual != null)).slice(0, 8).map((f) => {
                    const vs = (f.verdicts || []).filter((v) => v.actual != null);
                    const hits = vs.filter((v) => v.in_corridor).length;
                    const dirs = vs.filter((v) => v.dir_ok).length;
                    const last = vs[vs.length - 1];
                    return (
                      <div key={f.id} className="bucket-line"
                           title={`Прогноз от ${f.base_date} (${f.trend === 'up' ? 'вверх' : f.trend === 'down' ? 'вниз' : 'боковик'}, ${f.source}):\n` +
                             vs.map((v) => `${v.date}: ждали ${v.center}, факт ${v.actual} (${v["dev_%"] > 0 ? '+' : ''}${v["dev_%"]}%), ${v.in_corridor ? 'в коридоре ✓' : 'вне коридора ✗'}`).join('\n')}>
                        <span style={{ minWidth: 52 }}><b>{f.ticker}</b> <span className="muted" style={{ fontSize: 11 }}>{f.base_date.slice(5)}</span></span>
                        <span style={{ fontSize: 12 }}>
                          {f.status === 'done' ? '✔' : '⏳'} {hits}/{vs.length} кор · {dirs}/{vs.length} напр
                          {last && <span className="muted"> · факт {last.actual} ({last["dev_%"] > 0 ? '+' : ''}{last["dev_%"]}%)</span>}
                        </span>
                      </div>
                    );
                  })}
                </div>
              </div>
            )}
          </div>
        </div>
      </div>

      </>)}

      {tab === 'analytics' && (<>
      {/* ===== 3. Ватчлист ===== */}
      <div className="panel">
        <h2>Бумаги ватчлиста
          <span className="muted"> — техсостояние 0..100 без LLM (≥65 сильна, ≤35 слаба). Клик — открыть график.</span>
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  title="Пересчитать техскоринг всех бумаг ватчлиста (тренд, RSI, моментум, Боллинджер, просадка). Без LLM — быстро."
                  onClick={loadWatchlist} disabled={wlLoading}>{wlLoading ? '…' : '↻'}</button>
        </h2>
        {watchlist.length === 0 && !wlLoading && <p className="muted">Нет данных (настройте WATCHLIST в .env)</p>}
        <div className="score-grid">
          {watchlist.map((c) => (
            <div key={c.ticker}
                 className={`score-card ${c.ticker === ticker ? 'selected' : ''}`}
                 onClick={() => setTicker(c.ticker)}
                 title="Показать график и анализ">
              <div className="row" style={{ justifyContent: 'space-between' }}>
                <b>{c.ticker}</b>
                <span className={`badge ${scoreClass(c.score)}`}>{c.score ?? '—'}</span>
              </div>
              <div className="muted" style={{ fontSize: 12 }}>
                {c.error ? c.error : c.verdict}
              </div>
              {!c.error && c.components && (
                <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
                  тренд {c.components.trend} · RSI {c.components.rsi}
                  {' '}({typeof c.rsi_14 === 'number' ? c.rsi_14.toFixed(0) : '—'}) · имп {c.components.momentum} · вол {c["volatility_annual_%"] ?? '—'}%
                </div>
              )}
              {!c.error && c.ensemble_vote && (
                <div className="muted" style={{ fontSize: 11 }}>
                  ансамбль: {c.ensemble_vote} ({c.ensemble_score ?? '—'})
                </div>
              )}
            </div>
          ))}
        </div>
      </div>

      {/* ===== 4. Глубокая история (по кнопке) ===== */}
      {depth && (
        <div className="panel">
          <h2>История за 3 года: {depth.ticker}
            <span className="muted"> — сезонность, выбросы, коридор (это картина прошлого, не прогноз)</span>
          </h2>
          {depth.error ? <p className="error">{depth.error}</p> : (
            <>
              {depth.history_verdict && (
                <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                              background: 'var(--panel2, transparent)',
                              padding: '10px 14px', marginBottom: 12 }}>
                  <b>🧭 Итого простыми словами — история за 3 года:</b>
                  <p style={{ margin: '6px 0 0', lineHeight: 1.55 }}>{depth.history_verdict}</p>
                </div>
              )}
              <p>{depth.narrative}</p>
              {!!depth.series?.length && (
                <DepthCharts series={depth.series}
                             rangeLow={depth.range_3y.low}
                             rangeHigh={depth.range_3y.high}
                             outliers={depth.outliers ?? []}
                             seasonality={depth.seasonality}
                             currentMonth={new Date().getMonth() + 1}
                             price={depth.price}
                             forecast={depth.forecast ?? null} />
              )}
              {depth.forecast && (() => {
                const fc = depth.forecast;
                const p30 = fc.points[fc.points.length - 1];
                const arrow = fc.trend === 'up' ? '↗ РОСТ'
                  : fc.trend === 'down' ? '↘ ПАДЕНИЕ' : '→ БОКОВИК';
                const cls = fc.trend === 'up' ? 'buy' : fc.trend === 'down' ? 'sell' : 'hold';
                return (
                  <div className={`verdict ${cls}`} style={{ marginTop: 12 }}>
                    <div className="verdict-head">
                      <span className="verdict-title">Куда пойдёт (оценка)</span>
                      <span className={`badge ${cls}`} style={{ fontSize: 14 }}>{arrow}</span>
                      <span className="muted">регрессия по последним {fc.fit_days} торговым дням</span>
                    </div>
                    <div className="kv">
                      <span className="k">Через неделю</span>
                      <span>{fc["change_5d_%"] > 0 ? '+' : ''}{fc["change_5d_%"]}% ({(depth.price * fc["change_5d_%"] / 100).toFixed(1)} ₽)</span>
                      <span className="k">Через месяц</span>
                      <span>центр {p30.center} ₽ ({fc["change_30d_%"] > 0 ? '+' : ''}{fc["change_30d_%"]}%), обычный размах ±{fc["band_30d_%"]}%</span>
                      <span className="k">Коридор месяца (±1σ)</span>
                      <span>{p30.lower} … {p30.upper} ₽</span>
                    </div>
                    <div className="row" style={{ marginTop: 10, gap: 8 }}>
                      <button className="primary" onClick={() => { analyze(); window.scrollTo({ top: 0, behavior: 'smooth' }); }}
                              title="Запустить полный анализ текущей бумаги: техсостояние, горячие новости, финанализ → вердикт модели и проверка риск-фильтром. Разбор появится наверху страницы — там будет видно, ПОЧЕМУ цена идёт в эту сторону."
                              disabled={analyzing}>
                        {analyzing ? '🧠 Модель считает…' : '🧠 Почему? Полный разбор: новости + финанализ'}
                      </button>
                      <span className="muted" style={{ fontSize: 12 }}>
                        разбор появится наверху — горячие новости, техскор, стоп/тейк и вердикт риск-фильтра
                      </span>
                    </div>
                    <p className="muted" style={{ margin: '8px 0 0', fontSize: 12 }}>
                      Это оценка по инерции рынка (тренд + волатильность), НЕ гарантия:
                      новость, отчёт компании или решение ЦБ могут пробить конус в любую
                      сторону. Используй как ориентир, а стоп — как страховку.
                    </p>
                  </div>
                );
              })()}
              <div className="kv">
                <span className="k">Коридор 3 года</span>
                <span>{depth.range_3y.low} … {depth.range_3y.high} (цена на {depth["range_3y"]["position_%"]}% коридора)</span>
                <span className="k">За период / вол. / макс. просадка</span>
                <span>{depth["total_return_%"]}% · {depth["vol_annual_%"]}% · {depth["max_dd_%"]}% · тренд: {depth.kalman_trend}</span>
              </div>
              {depth.what_if?.length > 0 && (
                <>
                  <h3 style={{ margin: '14px 0 6px' }}>💰 А если бы купил? (расчёт прибыли по истории, вложение 100 000 ₽)</h3>
                  <table className="deals" style={{ maxWidth: 720 }}>
                    <thead>
                      <tr>
                        <th>Вход</th><th>Дата</th><th>Цена входа</th>
                        <th>Стало бы сейчас</th><th>Прибыль</th><th>%</th><th>В год (CAGR)</th>
                      </tr>
                    </thead>
                    <tbody>
                      {depth.what_if.map((r: any) => (
                        <tr key={r.label}>
                          <td>{r.label}</td>
                          <td className="muted">{r.date}</td>
                          <td>{r.entry_price} ₽</td>
                          <td>{new Intl.NumberFormat('ru-RU').format(r.value)} ₽</td>
                          <td style={{ color: r.pnl >= 0 ? 'var(--green)' : 'var(--red)' }}>
                            {r.pnl >= 0 ? '+' : ''}{new Intl.NumberFormat('ru-RU').format(r.pnl)} ₽
                          </td>
                          <td style={{ color: r["pnl_%"] >= 0 ? 'var(--green)' : 'var(--red)' }}>
                            {r["pnl_%"] > 0 ? '+' : ''}{r["pnl_%"]}%
                          </td>
                          <td className="muted">{r["cagr_%"] != null ? `${r["cagr_%"] > 0 ? '+' : ''}${r["cagr_%"]}%` : '—'}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                  <p className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                    Buy&amp;hold по цене закрытия, комиссия 0,3% учтена при покупке;
                    дивиденды не включены. Момент входа сильно меняет результат —
                    поэтому стоп-лосс обязателен.
                  </p>
                </>
              )}
              {!!depth.conclusions?.length && (
                <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                              padding: '10px 14px', margin: '12px 0' }}>
                  <b>Выводы из истории:</b>
                  <ul style={{ margin: '6px 0 0', paddingLeft: 20, lineHeight: 1.5 }}>
                    {depth.conclusions.map((c: string, i: number) => <li key={i}>{c}</li>)}
                  </ul>
                </div>
              )}
              <h3 style={{ margin: '14px 0 6px' }}>Сезонность по месяцам (средняя доходность за годы наблюдений)</h3>
              <div className="score-grid">
                {depth.seasonality.map((m: any) => (
                  <div key={m.month} className="score-card">
                    <div className="row" style={{ justifyContent: 'space-between' }}>
                      <b>{m.month} мес.</b>
                      <span className={`badge ${m["avg_%"] == null ? 'hold' : m["avg_%"] > 0 ? 'buy' : 'sell'}`}>
                        {m["avg_%"] == null ? '—' : `${m["avg_%"] > 0 ? '+' : ''}${m["avg_%"]}%`}
                      </span>
                    </div>
                    <div className="muted" style={{ fontSize: 11 }}>
                      {m.years ? `лет ${m.years} · медиана ${m["median_%"]}% · плюс был в ${m["win_rate_%"]}%` : 'нет данных'}
                    </div>
                  </div>
                ))}
              </div>
              {depth.outliers?.length > 0 && (
                <>
                  <h3 style={{ margin: '14px 0 6px' }}>Крупные дневные выбросы (|z|&gt;3) — сверка резких дней</h3>
                  <p className="muted" style={{ margin: '4px 0 8px', fontSize: 13 }}>
                    <b>Простыми словами:</b> выброс — день, когда бумага сдвинулась
                    настолько резко, что такое случается реже чем в 1 случае из
                    ~700 торговых дней (z&gt;3 — отклонение дальше трёх сигм от
                    обычного хода). Почти всегда причина внешняя и видна в новостях:
                    отчёт, санкции, решение ЦБ, паника рынка. Проверь даты выбросов
                    против новостной ленты — так видно, чего боится (или радуется)
                    именно эта бумага.
                  </p>
                  <ul>{depth.outliers.map((o: any, i: number) =>
                    <li key={i}>{o.date}: {o["move_%"] > 0 ? '+' : ''}{o["move_%"]}% (z={o.z}) — {o["move_%"] > 0 ? 'резкий рост' : 'резкое падение'}</li>)}</ul>
                </>
              )}
              <div className="row" style={{ marginTop: 14, alignItems: 'flex-start' }}>
                <button className="primary" onClick={askGptHistory}
                        disabled={gptHistBusy || !depth}
                        title="Отдать GPT всю историю за 3 года (коридор, сезонность, выбросы, года, конус) + свежие новости и макро. GPT ответит структурированно в форме, которую локальная модель умеет читать (падает в обучалку advisor_qa). До 3 минут.">
                  {gptHistBusy ? '⏳ GPT думает (до 3 мин)...' : '🧠 Мнение GPT по истории за 3 года'}
                </button>
                <span className="muted" style={{ fontSize: 12 }}>
                  история + выбросы + новости → GPT отвечает структурированно, ответ учит локальную модель
                </span>
              </div>
              {gptHist && (
                <div style={{ marginTop: 10, border: '1px solid var(--border)', borderRadius: 8, padding: '10px 14px' }}>
                  <p style={{ margin: 0 }}>
                    <b>GPT по истории {depth?.ticker}: {gptHist.verdict || '—'}</b>
                    {gptHist.confidence != null && <> · уверенность {gptHist.confidence}%</>}
                    {gptHist.saved && <span className="muted"> · записан в обучалку</span>}
                  </p>
                  <pre className="reason" style={{ whiteSpace: 'pre-wrap', fontSize: 13 }}>{gptHist.answer}</pre>
                </div>
              )}
              {depth.years?.length > 0 && (
                <p className="muted" style={{ marginTop: 8 }}>
                  По годам: {depth.years.map((y: any) => `${y.year}: ${y["return_%"] > 0 ? '+' : ''}${y["return_%"]}%`).join(' · ')}
                </p>
              )}
            </>
          )}
        </div>
      )}
      </>)}

      {/* ===== Помощь: короткая инструкция по каждой вкладке ===== */}
      {tab === 'help' && (
        <div className="panel">
          <h2>❓ Как пользоваться — за 2 минуты</h2>
          <p className="muted">Здесь агент помогает торговать на реальном счёте T-Invest.
            Начинайте с вкладки «🏠 Главная», остальное — по необходимости.</p>
          <div className="kv">
            <span className="k">🏠 Главная</span>
            <span>Ваш счёт, свечи и кнопки <b>КУПИТЬ / ДЕРЖАТЬ / ПРОДАТЬ</b>: нажмите — модель
              проанализирует бумагу (техника + стратегии + новости) и выдаст вердикт с полосой
              уверенности. Клик по любой карточке бумаги — открыть её график.
              <br/><b>✋ Ручник</b> (в шапке, под списком бумаг): введите число лотов и купите/продайте
              БЕЗ разбора моделью — для LQDT, валют, усреднения позиции. Продажа частично — тем же
              вводом лотов, вся позиция — кнопкой «Всё».
              <br/><b>Список бумаг</b> в шапке — весь справочник биржи (акции, фьючерсы, валюты,
              индексы) с поиском; по умолчанию свёрнут — кнопка «▼ Ещё N».</span>
            <span className="k">📈 График</span>
            <span>Периоды <b>2М / 1Г / 3Г</b> над графиком. В «3Г» годы наложены друг на друга
              (текущий год — яркая линия, прошлые — приглушённые): совпадают подъёмы/провалы в
              одни месяцы — сезонность живая. Наведите на линию — цена и дата.</span>
            <span className="k">📰 Новости</span>
            <span>Лента с биржи + международные (CNBC, MarketWatch, FXStreet). Рядом с новостью —
              бейдж бумаги с <b>стрелкой</b>: ▲ зелёная — позитив для бумаги, ▼ красная — негатив.
              Новости про курс доллара/юаня/нефть привязываются к торгуемым валютам и фьючерсам.</span>
            <span className="k">💡 Подборка</span>
            <span>Кнопка <b>«Подобрать»</b> сканирует весь пул от суммы <b>свободных денег</b> на счёте
              (вводить сумму не нужно) и показывает, что влезает в кассу: техскоринг + голоса
              стратегий + тональность новостей.</span>
            <span className="k">🤖 Автопилот</span>
            <span>Задайте интервал (мин) и нажмите <b>«Включить таймер»</b> — агент сам прогоняет
              счёт и рынок и пишет советы в журнал. <b>«Автоторговля»</b> — уже исполняет советы
              сама (макс. 1 покупка за прогон, ≤3 сделок в день, стоп-лосс ставится автоматически).
              <br/><b>Защита от комиссионного черна</b>: агент НЕ покупает кассовые фонды и валюты
              (LQDT, TMON, CNYRUB_TOM… — комиссия 0,6% туда-обратно съест весь смысл); сделка с
              ожидаемой доходностью ниже ~1,1% (комиссия + спред) не открывается; бумага, которую
              брокер не даёт торговать (30052), уходит в чёрный список на 7 дней, а не дёргается
              каждый прогон. Итог автоторговли считайте по плитке <b>«Итог сделок · чистыми»</b> —
              там PnL минус комиссии.
              <br/><b>Симбиоз с платным GPT</b>: если GPT подключён (Настройки), перед КАЖДОЙ
              сделкой автопилот задаёт ему полный вопрос (цена, динамика, позиция, новости).
              GPT против сделки — сделка отменяется; GPT за — уверенность пересчитывается
              (0.6 GPT + 0.4 локальная модель). Все ответы GPT оседают в журнале, и локальная
              модель учится на них в следующих промптах.
              <br/>⚠ Перед автоторговлей включите <b>«Разрешить реальные ордера»</b> во вкладке
              «Настройки» (блок «Токен T-Invest», галочка ALLOW_REAL_ORDERS) — иначе заявки будут
              блокироваться предохранителем (в журнале это ⚠).</span>
            <span className="k">💸 Сделки</span>
            <span>Полный расчёт: что куплено/продано, объём, комиссия 0,3%, реализованный PnL,
              итог <b>чистыми (минус комиссия)</b> и результат в позициях. Кнопка «Попросить
              модель разобрать журнал» — модель подскажет, как поправить торговлю.</span>
            <span className="k">🔬 Аналитика</span>
            <span>Ватчлист с техскорингом 0..100 (≥65 сильна, ≤35 слаба) и «История за 3 года»
              (кнопка 📅 на главной): сезонность, выбросы, коридор. Это картина прошлого, не прогноз.</span>
            <span className="k">⚙️ Настройки</span>
            <span>Токен T-Invest, галочка <b>«Разрешить реальные ордера»</b> (для ручника,
              «Исполнить» и автоторговли на боевом счёте), движок анализа (Ollama на этом ПК или
              Claude API) и проверка связи. Всё сохраняется в .env.
              <br/><b>🧠 Платный GPT</b>: «Подключить GPT» → войди в открывшемся окне →
              «✅ Я вошёл» (без таймеров — темп задаёшь ты). Там же можно задать GPT
              свободный вопрос. Окно держится открытым, пока работает приложение.</span>
          </div>
          <h3 style={{ margin: '14px 0 6px' }}>Три правила</h3>
          <ul>
            <li>Расчёт всегда идёт от <b>свободных денег счёта</b> — сумму вводить нигде не нужно.</li>
            <li>Модель только советует; решение — за вами. Кнопка «✓ Исполнить» на совете
              отправляет реальный ордер (если разрешены реальные ордера).</li>
            <li>Жёлтые ⚠ в журнале — это сработавший предохранитель или ошибка цены, не поломка.</li>
          </ul>
        </div>
      )}
    </>
  );
}
