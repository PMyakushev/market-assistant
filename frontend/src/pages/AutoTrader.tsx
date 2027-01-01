// Отдельная вкладка автотрейдера (localhost:5174/autotreader — можно в закладки).
// Здесь живёт всё по автопилоту: тумблеры, журнал прогонов (советы + что
// исполнено и почему отклонено) и журнал сделок с чистым итогом (− комиссия).
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';
import { ensureInstruments, tickerHint } from '../tickers';

interface RiskProfile {
  level: number; title: string; short: string; desc: string;
  conf_min_shift: number; max_positions: number | null;
  max_sells_per_run: number; max_buys_per_run: number;
  share_cap_single: number; share_cap_two: number; share_cap_many: number;
  ev_gate: boolean; ev_min_pct: number; ev_conf_floor: number;
  gpt_veto: boolean; late_session_block: boolean;
  sold_cooldown_hours: number; risk_per_trade_mult: number;
}
interface AgentStatus {
  enabled: boolean; interval_min: number; adaptive: boolean;
  effective_interval_min: number; running: boolean; auto: boolean;
  last_run: string | null; last_error: string | null;
  // торговые режимы (волна 25)
  mode: string; mode_title: string; mode_desc: string;
  mode_conf_min: number; mode_max_holding_hours: number;
  modes: Record<string, { title: string; desc: string; conf_min: number;
    session_interval: number; max_holding_hours: number }>;
  // шкала рисков (слайдер 0..100, 31.12)
  risk_level?: number; risk?: RiskProfile;
  // ХОД ПРОГОНА (01.01): этапы воронки с процентом готовности
  progress?: { ts: string; percent: number; running: boolean;
    stages: { key: string; title: string; status: string; note: string;
              started: string | null; done: string | null }[] };
}
interface Advice { ticker?: string; kind?: string; action?: string; confidence?: number;
  stop_loss_price?: number | null; take_profit_price?: number | null;
  advice_source?: string; reason?: string; error?: string; skipped?: string; }
interface Exec { [k: string]: unknown; }
interface HistoryEntry {
  ts: string; trigger: string; cash?: number | null; market_trend?: string | null;
  mode?: string; error?: string; advice?: Advice[]; executions?: Exec[];
  ver?: string; scan?: { scanned?: number; fit?: number; skipped?: number; source?: string };
  // ВОРОНКА ПРОГОНА (01.01): судьба каждого кандидата — до анализа дошло
  // или отсеяно (чёрный список, отложено, не по карману). v30.33.2: cut с
  // причинами и snoozed до 40 — воронка раскрывается до каждой бумаги.
  pool?: { analyzed?: string[]; snoozed?: string[]; cut?: { ticker: string; reason: string }[] };
  decisions?: { ticker: string; decision: string }[];
}
interface Trade { ts: string; ticker: string; action: string; lots: number;
  lot_size: number | null; price: number; commission: number | null;
  pnl: number | null; source: string | null; reason: string | null; }
interface ActEvent { ts: string; kind: string; text: string; }
interface TradesResp {
  trades: Trade[];
  summary: { trades: number; buys: number; sells: number; commissions: number;
    realized_pnl: number; net_pnl: number; unrealized_pnl: number;
    open_positions: number; portfolio_value: number; available_cash: number;
    total_result: number;
    journal_mismatch?: { ticker: string; journal_lots: number; broker_lots: number }[] };
}
// ВАЛЮТНЫЕ ЦЕПОЧКИ (01.01): EV = (1 + ход бумаги в её валюте) × (1 + ход
// пары к рублю) − издержки круга. status no_pair = USD/EUR-валюты, чьи
// биржевые пары на MOEX не торгуются (с 06.2024)
interface CcyPair { ticker: string; rate: number; chg_7d: number | null;
  chg_30d: number | null; atr_pct: number | null; move_3d: number | null; }
interface CcyExample { ticker: string; name: string; paper_move_3d: number;
  pair_move_3d: number | null; ev_pct: number | null; }
interface CcyChain { currency: string; pair: string | null; status: string;
  note?: string; papers: number; ev_pct: number | null;
  round_trip_costs_pct?: number; verdict?: string | null; examples: CcyExample[]; }
interface CcyResp { pairs: CcyPair[]; chains: CcyChain[];
  costs_pct: { convert: number; trade: number; round_trip: number }; note: string; }

const pct = (v: number | null | undefined, digits = 2) =>
  v == null ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(digits)}%`;

const actionBadge = (a?: string) =>
  a === 'BUY' ? 'buy' : a === 'SELL' ? 'sell' : 'hold';

// Чёрный список автопилота (волна 29): добавление только автоматическое
// (отказ брокера / квал-флаг), удаление — только вручную отсюда
interface BlacklistEntry { ticker: string; reason: string; until_ts: number; expires_in_days: number; }
const actionRu = (a?: string, kind?: string) => {
  if (a === 'BUY') return 'КУПИТЬ';
  if (a === 'SELL') return kind === 'have' ? 'ПРОДАТЬ' : 'НЕ ПОКУПАТЬ';
  return kind === 'have' ? 'ДЕРЖАТЬ' : 'ЖДАТЬ';
};

const fmtExec = (x: Exec): string => {
  if (x.error) return `⛔ ошибка: ${x.error}`;
  if (x.skipped) return `⏭ скип: ${x.skipped}`;
  const orders = (x.orders as Array<Record<string, unknown>>) || [];
  const parts = orders.map((o) => {
    const t = String(o.type || '');
    if (t.endsWith('_rejected')) return `заявка отклонена брокером (${t})`;
    if (t.endsWith('_unfilled')) return `заявка не исполнилась — отменена, в журнал сделок не писалась (сделки не было)`;
    return `${t}: ${o.lots} лот × ${o.price ?? '—'} ₽ — ${String(o.status || '').replace('EXECUTION_REPORT_STATUS_', '')}`;
  });
  return parts.length ? parts.join('; ') : JSON.stringify(x).slice(0, 160);
};

export default function AutoTrader() {
  const [st, setSt] = useState<AgentStatus | null>(null);
  const [history, setHistory] = useState<HistoryEntry[]>([]);
  const [trades, setTrades] = useState<TradesResp | null>(null);
  const [acts, setActs] = useState<ActEvent[]>([]);
  // ВОРОНКА (v30.33.2): раскрытая ступень — клик по строке показывает
  // тикеры этой ступени с причинами
  const [funnelOpen, setFunnelOpen] = useState<number | null>(null);
  const [blacklist, setBlacklist] = useState<BlacklistEntry[]>([]);
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const [now, setNow] = useState(Date.now());
  // РАЗБОР ЖУРНАЛОВ МОДЕЛЬЮ (30.12, владелец: «сделай кнопку попросить
  // модель или GPT разобрать журнал действий и журнал прогонов»)
  const [review, setReview] = useState<{ runs?: string; activity?: string }>({});
  // ШКАЛА РИСКОВ (31.12): draft = локальное положение ползунка, пока палец
  // не отпущен (commit на pointerup/keyup — не дёргаем бэкенд на каждый чих)
  const [riskDraft, setRiskDraft] = useState<number | null>(null);
  // ТОНКАЯ ПОДСТРОЙКА ЛИМИТОВ (под слайдером): значения из /api/settings
  const [limOpen, setLimOpen] = useState(false);
  const [lim, setLim] = useState<Record<string, string>>({});
  const [limLoaded, setLimLoaded] = useState(false);
  // ВАЛЮТНЫЕ ЦЕПОЧКИ (01.01): пары и валютные бумаги. Тянем лениво — по
  // кнопке: анализ ходит за свечами по ~14 парам, на старте вкладки не нужен
  const [progOpen, setProgOpen] = useState(true);
  const [ccyOpen, setCcyOpen] = useState(false);
  const [ccy, setCcy] = useState<CcyResp | null>(null);
  const [ccyErr, setCcyErr] = useState('');

  const loadCcy = useCallback(() => {
    setCcyErr('');
    api.get<CcyResp>('/api/currency/chains')
      .then(setCcy)
      .catch((e) => setCcyErr((e as Error).message));
  }, []);

  useEffect(() => { if (ccyOpen && !ccy && !ccyErr) loadCcy(); },
            [ccyOpen, ccy, ccyErr, loadCcy]);

  const loadLimits = useCallback(() => {
    api.get<Record<string, unknown>>('/api/settings')
      .then((s) => setLim({
        min_confidence: String(s.min_confidence ?? ''),
        min_risk_reward: String(s.min_risk_reward ?? ''),
        max_risk_per_trade_rub: String(s.max_risk_per_trade_rub ?? ''),
        max_issuer_percent: String(s.max_issuer_percent ?? ''),
        daily_max_loss_percent: String(s.daily_max_loss_percent ?? ''),
      }))
      .then(() => setLimLoaded(true))
      .catch(() => { /* настройки не критичны — можно повторить */ });
  }, []);

  useEffect(() => { if (limOpen && !limLoaded) loadLimits(); }, [limOpen, limLoaded, loadLimits]);

  const saveLimit = (key: string) =>
    act(`lim-${key}`, async () => {
      await api.post('/api/settings', { [key]: Number(lim[key]) });
      loadLimits();
    }, 'Лимит сохранён — действует сразу и переживает рестарт (пишется в .env).');

  // Отпустили ползунок — сдвигаем шкалу рисков на бэкенде
  const commitRisk = () => {
    if (riskDraft == null || !st || riskDraft === st.risk_level) { setRiskDraft(null); return; }
    act('risk', () => api.post('/api/agent/risk', { level: riskDraft }),
      `Шкала рисков → ${riskDraft}/100.`);
    setRiskDraft(null);
  };

  const reload = useCallback(async () => {
    try {
      const [s, h, t] = await Promise.all([
        api.get<AgentStatus>('/api/agent/status'),
        api.get<{ items: HistoryEntry[] }>('/api/agent/history?limit=25'),
        api.get<TradesResp>('/api/agent/trades'),
      ]);
      setSt(s); setHistory(h.items || []); setTrades({ ...t, trades: (t as { trades?: Trade[]; items?: Trade[] }).items || t.trades || [] });
      // ЧЁРНЫЙ СПИСОК — отдельно от общего Promise.all: если бэкенд ещё не
      // обновлён (нет /api/agent/blacklist → 404), страница не должна
      // оставаться пустой («NOT FOUND всё», урок 30.12)
      api.get<{ items: BlacklistEntry[] }>('/api/agent/blacklist')
        .then((b) => setBlacklist(b.items || []))
        .catch(() => setBlacklist([]));
    } catch (e) { setErr((e as Error).message); }
  }, []);

  useEffect(() => { reload(); }, [reload]);
  // СПРАВОЧНИК ТИКЕРОВ (v30.33.4): подсказки «что это за бумага» при наведении
  useEffect(() => { ensureInstruments(); }, []);
  // ЖИВОЙ ПУЛЬС: обновляем каждые 15 с — вкладка сама показывает, что
  // автоторговля дышит (прогон идёт / сколько до следующего / что сделал)
  useEffect(() => {
    const id = setInterval(reload, 15000);
    const tick = setInterval(() => setNow(Date.now()), 1000);
    return () => { clearInterval(id); clearInterval(tick); };
  }, [reload]);
  // ЛЕНТА ДЕЙСТВИЙ: чаще остальных (5 с) — видно каждый шаг агента в моменте
  useEffect(() => {
    const pull = () => api.get<{ items: ActEvent[] }>('/api/agent/activity?limit=40')
      .then((r) => setActs(r.items || []))
      .catch(() => { /* лента не критична — молча ждём следующего тика */ });
    pull();
    const id = setInterval(pull, 5000);
    return () => clearInterval(id);
  }, []);

  // минуты до следующего прогона (по последнему прогону и интервалу)
  const nextIn = (() => {
    if (!st?.last_run) return null;
    const last = new Date(st.last_run.replace(' ', 'T')).getTime();
    if (isNaN(last)) return null;
    const mins = st.effective_interval_min - (now - last) / 60000;
    return mins > 0 ? Math.ceil(mins) : 0;
  })();
  const alive = !!(st?.auto || st?.enabled);

  const act = async (key: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(key); setErr(''); setMsg('');
    try { await fn(); setMsg(ok); await reload(); }
    catch (e) { setErr((e as Error).message); }
    finally { setBusy(''); }
  };

  // Переключение торгового режима (волна 25); спиннер — только на нажатой кнопке
  const switchMode = (m: string) =>
    act(`mode-${m}`, () => api.post('/api/agent/mode', { mode: m }),
      st?.modes[m] ? `Режим «${st.modes[m].title}» включён.` : 'Режим переключён.');

  // ГЛАВНЫЙ ТУМБЛЕР (30.12, владелец: «таймер по факту не нужен»): включение
  // автоторговли само поднимает расписание прогонов (адаптивный интервал —
  // на сессии 5 мин, ночью реже), выключение гасит всё целиком.
  const toggleAuto = () => {
    const on = !st?.auto;
    act('auto', async () => {
      await api.post('/api/agent/schedule', { enabled: on, interval_min: 0 });
      await api.post('/api/agent/auto', { enabled: on });
    }, on ? 'Автоторговля включена: агент сам сканирует рынок, спрашивает GPT и исполняет советы.'
          : 'Автоторговля выключена: агент спит до следующего включения или ручного прогона.');
  };

  // Ручное снятие с ручника (единственный способ убрать из чёрного списка)
  const unblock = (t: string) =>
    act(`unblock-${t}`, () => api.post('/api/agent/blacklist/remove', { ticker: t }),
      `${t} разблокирован — агент снова может её анализировать и покупать.`);

  // РАЗБОР ЖУРНАЛА ЛОКАЛЬНОЙ МОДЕЛЬЮ (Ollama): runs = журнал прогонов,
  // activity = лента действий. Разбор занимает 1-2 минуты, ответ остаётся на экране.
  const reviewJournal = (source: 'runs' | 'activity') =>
    act(`review-${source}`, async () => {
      const r = await api.post<{ text: string; source: string }>(
        '/api/agent/journal-review', { source });
      setReview((prev) => ({ ...prev, [source]: r.text }));
    }, source === 'runs'
      ? 'Модель разобрала журнал прогонов — разбор под панелью.'
      : 'Модель разобрала журнал действий — разбор под панелью.');

  return (
    <div>
      {/* ===== ЧЁРНЫЙ СПИСОК (волна 29) — наверху страницы: попали
           автоматически — убирает владелец; из анализа исключены ===== */}
      <div className="panel">
        <h2>🚫 Чёрный список <span className="muted" style={{ fontSize: 13, fontWeight: 400 }}>(брокер не даёт купить — из анализа исключены)</span></h2>
        {!blacklist.length && (
          <p className="muted" style={{ marginTop: 0 }}>Пусто — брокер пока ни в чём не отказал. Бумага попадает сюда <b>сама</b> при отказе брокера (например «Only for qualified investors» у EVRZ) или запрете API-торговли, из анализа исключается; убирается <b>только вручную</b> — и сразу включается обратно в анализ.</p>
        )}
        {blacklist.map((b) => (
          <div key={b.ticker} className="row" style={{ borderTop: '1px solid var(--border)', padding: '8px 0', flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
            <span className="badge block">{b.ticker}</span>
            <span style={{ flex: 1, minWidth: 200, fontSize: 13 }}>{b.reason}</span>
            <span className="muted" style={{ fontSize: 12 }}>ещё {b.expires_in_days} дн</span>
            <button className="secondary" disabled={busy !== ''}
                    onClick={() => unblock(b.ticker)}
                    title="Убрать из чёрного списка — бумага снова попадёт в анализ">
              ✕ Разблокировать
            </button>
          </div>
        ))}
      </div>

      {/* ===== ЖИВОЙ ПУЛЬС: работает она или умерла — видно сразу ===== */}
      <div className="panel">
        <h2 style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <span style={{ fontSize: 28, lineHeight: 1 }}>{alive ? '🟢' : '🔴'}</span>
          {alive ? 'АВТОТОРГОВЛЯ ЖИВАЯ — работает фоном' : 'АВТОТОРГОВЛЯ СТОИТ — тумблеры выключены'}
        </h2>
        <p className="muted" style={{ marginTop: 0 }}>
          {st?.running && <>⏳ <b>Прогон идёт прямо сейчас</b> — сканирует счёт, рынок, новости (до пары минут), потом появится в журнале ниже. </>}
          {!st?.running && nextIn != null && alive && <>⏱ Следующий прогон через ~<b>{nextIn} мин</b> (интервал {st?.effective_interval_min} мин — на сессии чаще, ночью реже). </>}
          {st?.last_run && <>Последний прогон: <b>{st.last_run}</b>. </>}
          {!st?.last_run && <>Прогонов ещё не было — нажми «⟳ Прогон сейчас» и через пару минут журнал оживёт. </>}
          {st?.auto ? <>⚡ Автоторговля <b>вкл</b>: советы сами превращаются в ордера. </> : <>🛑 Автоторговля выкл: агент спит — запусти её кнопкой ниже. </>}
        </p>
        {/* ===== ХОД ПРОГОНА ПО ЭТАПАМ (01.01, владелец: «этап такой-то,
             готовность 50% из 100% — чтобы было видно, что работает, а не
             висит») — раскрывающаяся линейка этапов воронки ===== */}
        {st?.progress && !!st.progress.stages.length && (() => {
          const pr = st.progress;
          const dur = (s: { started: string | null; done: string | null }) => {
            if (!s.started) return null;
            const end = s.done ? Date.parse(s.done) : now;
            const sec = Math.max(0, Math.round((end - Date.parse(s.started)) / 1000));
            return sec < 60 ? `${sec} с` : `${Math.floor(sec / 60)} мин ${sec % 60} с`;
          };
          const icon = (s: string) =>
            s === 'done' ? '✅' : s === 'run' ? '⏳' : s === 'error' ? '⛔' : '·';
          const cls = (s: string) =>
            s === 'done' ? 'buy' : s === 'run' ? 'hold' : s === 'error' ? 'block' : 'hold';
          return (
            <div style={{ borderTop: '1px solid var(--border)', marginTop: 10, paddingTop: 10 }}>
              <div className="row" style={{ gap: 10, alignItems: 'baseline', flexWrap: 'wrap' }}>
                <b style={{ cursor: 'pointer' }} onClick={() => setProgOpen(!progOpen)}>
                  ⚙ Ход прогона {progOpen ? '▾' : '▸'}
                </b>
                <span className={`badge ${pr.running ? 'hold' : 'buy'}`}>
                  {pr.running ? '⏳ идёт' : pr.percent >= 100 ? '✅ завершён' : 'ожидание'}
                </span>
                <span style={{ fontSize: 13 }}>готовность <b>{pr.percent}%</b> из 100%</span>
                <span className="muted" style={{ fontSize: 12 }}>
                  обновляется каждые 15 с · начат {pr.ts.slice(11) || '—'}
                </span>
              </div>
              <div style={{ height: 6, background: 'var(--border, rgba(127,127,127,.25))',
                            borderRadius: 4, margin: '8px 0', overflow: 'hidden' }}>
                <div style={{ height: '100%', width: `${pr.percent}%`,
                              background: 'var(--green, #2e9e5b)', transition: 'width .5s' }} />
              </div>
              {progOpen && pr.stages.map((s) => {
                const d = dur(s);
                return (
                  <div key={s.key} className="row" style={{ gap: 8, marginTop: 3, alignItems: 'baseline' }}>
                    <span className={`badge ${cls(s.status)}`}>{icon(s.status)}</span>
                    <b style={{ fontSize: 13, minWidth: 150 }}>{s.title}</b>
                    {s.status === 'run' && <span className="muted" style={{ fontSize: 12 }}>идёт{d ? `, ${d}` : '…'}</span>}
                    {s.status === 'done' && d && <span className="muted" style={{ fontSize: 12 }}>{d}</span>}
                    {s.note && <span className="muted" style={{ fontSize: 12, flex: 1 }}>{s.note}</span>}
                  </div>
                );
              })}
            </div>
          );
        })()}
        {/* ===== РЕЖИМЫ ТОРГОВЛИ (волна 25 → 30): спиннер только на нажатой ===== */}
        {st?.modes && (
          <div style={{ margin: '10px 0 4px' }}>
            <div className="muted" style={{ fontSize: 13, marginBottom: 6 }}>
              1️⃣ Выбери режим — 2️⃣ включи автоторговлю — дальше всё само:{' '}
              прогон каждые <b>{st.modes[st.mode]?.session_interval ?? '—'} мин</b> во время торгов,
              анализ, вопрос платному GPT по каждой бумаге, покупка/продажа по сигналам.
              Сейчас режим: <b>{st.mode_title}</b> · порог уверенности <b>{st.mode_conf_min}</b> ·
              позиция не дольше <b>{Math.round(st.mode_max_holding_hours / 24)} сут</b>.
            </div>
            <div className="row" style={{ flexWrap: 'wrap', gap: 8 }}>
              {Object.entries(st.modes).map(([key, m]) => (
                <button key={key}
                        className={st.mode === key ? 'primary' : 'secondary'}
                        disabled={busy !== '' || st.mode === key}
                        style={{ flex: '1 1 200px', textAlign: 'left' }}
                        title={m.desc}
                        onClick={() => switchMode(key)}>
                  {busy === `mode-${key}` ? '⏳…' : m.title}
                  <span className="muted" style={{ display: 'block', fontSize: 11, whiteSpace: 'normal' }}>
                    порог {m.conf_min} · до {Math.round(m.max_holding_hours / 24)} сут · прогон {m.session_interval} мин
                  </span>
                </button>
              ))}
            </div>
          </div>
        )}
        {/* ===== ШКАЛА РИСКОВ (слайдер 31.12): 0 = жёсткие рамки,
             50 = баланс («как было»), 100 = пофиг на риске, без лимитов ===== */}
        {st?.risk && (() => {
          const shown = riskDraft ?? st.risk_level ?? 50;
          const rp = riskDraft != null ? null : st.risk;   // живой профиль — только не во время перетаскивания
          const zoneKey = shown <= 29 ? 'strict' : shown <= 69 ? 'balanced' : shown <= 84 ? 'brave' : 'wild';
          const confEff = (st.mode_conf_min ?? 60) + (riskDraft != null ? (shown <= 29 ? 12 : shown <= 69 ? 0 : -12) : rp!.conf_min_shift);
          return (
            <div style={{ margin: '12px 0 2px', borderTop: '1px solid var(--border)', paddingTop: 12 }}>
              <div style={{ display: 'flex', gap: 10, alignItems: 'baseline', flexWrap: 'wrap' }}>
                <b style={{ fontSize: 15 }}>🎚 Шкала рисков</b>
                <span className={`badge ${zoneKey === 'strict' ? 'hold' : zoneKey === 'wild' ? 'sell' : 'buy'}`}>
                  {shown <= 29 ? '🛡 Строгий' : shown <= 69 ? '⚖️ Баланс' : shown <= 84 ? '🎲 Смелый' : '🔥 Без рамок'}
                </span>
                <span className="muted" style={{ fontSize: 12 }}>{shown}/100 — {shown <= 29 ? 'жёсткие рамки' : shown <= 69 ? 'как было' : shown <= 84 ? 'предохранители снимаются' : 'пофиг на риске'}</span>
              </div>
              <input type="range" min={0} max={100} step={1} value={shown} disabled={busy !== ''}
                     aria-label="Шкала рисков автоторговли"
                     style={{ width: '100%', margin: '8px 0 0' }}
                     onChange={(e) => setRiskDraft(Number(e.target.value))}
                     onPointerUp={commitRisk} onKeyUp={commitRisk} onBlur={commitRisk} />
              <div style={{ display: 'flex', justifyContent: 'space-between', fontSize: 11, color: 'var(--muted)' }}>
                <span>🛡 минимум: жёсткие рамки</span><span>⚖️ середина: баланс</span><span>🔥 максимум: без лимитов</span>
              </div>
              <div style={{ background: 'var(--bg-soft, rgba(127,127,127,.08))', borderRadius: 8, padding: '8px 12px', margin: '8px 0', fontSize: 13 }}>
                <b>Что значит «середина»:</b> сегодняшнее поведение автопилота — все предохранители на местах.
                Влево — торговля с самыми жёсткими рамками (меньше сделок, больше запас). Вправо — «вообще пофиг
                на риске»: ни лимитов, ни ограничений (остаются только физические: часы биржи, чёрный список
                брокерских отказов, запрет шорта).{rp ? '' : ' Отпусти ползунок — покажу точные параметры.'}
                {rp && <div style={{ marginTop: 4, color: 'var(--muted)' }}>{rp.desc}</div>}
              </div>
              {/* ЭФФЕКТИВНЫЕ ПАРАМЕТРЫ при текущем уровне */}
              <div className="row" style={{ flexWrap: 'wrap', gap: 6, fontSize: 12 }}>
                <span className="badge hold">порог уверенности {Math.max(40, confEff)}{(riskDraft == null && rp && rp.conf_min_shift) ? ` (${rp.conf_min_shift > 0 ? '+' : ''}${rp.conf_min_shift} к режиму)` : ''}</span>
                <span className="badge hold">позиций ≤ {(riskDraft == null && rp?.max_positions != null) ? rp.max_positions : (shown >= 70 ? 'без лимита' : shown <= 29 ? 3 : 5)}</span>
                <span className="badge hold">покупок ≤ {(riskDraft == null && rp) ? rp.max_buys_per_run : (shown <= 29 ? 4 : shown <= 69 ? 6 : 30)} за прогон</span>
                <span className="badge hold">риск/сделка ×{(riskDraft == null && rp) ? rp.risk_per_trade_mult : (shown <= 29 ? 0.6 : shown <= 69 ? 1 : 3)}</span>
                <span className={`badge ${zoneKey === 'wild' || zoneKey === 'brave' && shown >= 80 ? 'sell' : 'buy'}`}>EV-гейт {(riskDraft == null ? rp?.ev_gate : shown < 80) === false ? 'выкл' : 'вкл'}</span>
                <span className={`badge ${(riskDraft == null ? rp?.gpt_veto : shown < 85) ? 'buy' : 'sell'}`}>GPT-вето {(riskDraft == null ? rp?.gpt_veto : shown < 85) ? 'вкл' : 'выкл'}</span>
                <span className={`badge ${(riskDraft == null ? rp?.late_session_block : shown < 70) ? 'buy' : 'sell'}`}>вечерние покупки {(riskDraft == null ? rp?.late_session_block : shown < 70) ? 'закрыты' : 'открыты'}</span>
                <span className="badge hold">перемотка после продажи {(riskDraft == null && rp) ? rp.sold_cooldown_hours : (shown <= 29 ? 8 : shown <= 69 ? 4 : 0)} ч</span>
              </div>
              {/* ===== ТОНКАЯ ПОДСТРОЙКА ЛИМИТОВ (снизу, под слайдером) ===== */}
              <div style={{ marginTop: 8 }}>
                <button className="secondary" style={{ padding: '4px 12px', fontSize: 13 }}
                        onClick={() => setLimOpen((v) => !v)}
                        title="Точные числовые лимиты: что каждый значит и на что влияет. Действуют на ручные сделки (кабина) и как база для шкалы рисков.">
                  ⚙️ Подстройка лимитов {limOpen ? '▲' : '▼'}
                </button>
                {limOpen && (
                  <div style={{ marginTop: 8 }}>
                    {([
                      { key: 'min_confidence', label: 'Порог уверенности (ручной анализ)', desc: 'Минимальная уверенность модели (0–100), при которой кнопки КУПИТЬ/ПРОДАТЬ в кабине проходят риск-фильтр. Ниже порога — ордер отклоняется. Не влияет на автоторговлю напрямую (у неё свой порог от режима + шкалы рисков).' },
                      { key: 'min_risk_reward', label: 'Минимум «прибыль/риск»', desc: 'Во сколько раз расстояние до тейка должно быть больше расстояния до стопа. 1.5 = потенциальная прибыль в полтора раза больше возможного убытка. Меньше — сделка отклоняется.' },
                      { key: 'max_risk_per_trade_rub', label: 'Риск на сделку, ₽', desc: 'Сколько рублей можно потерять на одной сделке при срабатывании стопа (цена × лоты × лот × (цена − стоп)). Для автоторговли умножается на шкалу рисков (×0.6 строгий … ×3 без рамок). Размер позиции считается от этого числа.' },
                      { key: 'max_issuer_percent', label: 'Лимит эмитента, % портфеля', desc: 'Больше этого процента портфеля в одной бумаге быть не может: докупка заблокируется. Защита от «всё в одной акции».' },
                      { key: 'daily_max_loss_percent', label: 'Стоп по дневной просадке, %', desc: 'Если счёт за день просел на столько процентов — новые покупки до завтра блокируются. Продажи не блокируются (защита убытка важнее).' },
                    ] as { key: string; label: string; desc: string }[]).map((f) => (
                      <div key={f.key} style={{ display: 'flex', gap: 10, alignItems: 'center', padding: '6px 0', borderTop: '1px solid var(--border)', flexWrap: 'wrap' }}>
                        <span style={{ flex: '0 0 240px', fontSize: 13 }} title={f.desc}><b>{f.label}</b></span>
                        <input value={lim[f.key] ?? ''} onChange={(e) => setLim((p) => ({ ...p, [f.key]: e.target.value }))}
                               inputMode="decimal" style={{ width: 90, padding: '4px 8px' }} title={f.desc} />
                        <button className="secondary" style={{ padding: '3px 10px' }} disabled={busy !== '' || !lim[f.key]}
                                title={f.desc}
                                onClick={() => saveLimit(f.key)}>
                          {busy === `lim-${f.key}` ? '⏳' : '✓ Сохранить'}
                        </button>
                        <span className="muted" style={{ flex: 1, minWidth: 200, fontSize: 12 }}>{f.desc}</span>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          );
        })()}
        {/* ПОЧЕМУ НЕТ СДЕЛОК: разбор последнего прогона человеческим языком */}
        {(() => {
          const last = history[0];
          const lines: string[] = [];
          // ВОРОНКА ПРОГОНА (01.01, владелец: «сделай нормальную воронку, чтобы
          // только достойный доходил до финала»): ступени от полного скана
          // биржи до исполненных заявок — видно, где и кого отсеяло.
          // v30.33.2 (владелец: «хочу больше позиций»): ступень кликается —
          // раскрывается список тикеров с причинами (до 40 на ступень).
          type FunRow = { t: string; sub: string };
          type FunStage = { label: string; n: number; hint?: string; kind?: 'pass' | 'cut'; rows?: FunRow[] };
          let funnel: FunStage[] = [];
          if (last) {
            const scan = last.scan || {};
            const dec = last.decisions || [];
            const adv = last.advice || [];
            const up = (s?: string) => (s || '').toUpperCase();
            const execs = last.executions || [];
            const cut = dec.filter((d) => d.decision && !d.decision.startsWith('кандидат'));
            const cuts: Record<string, number> = {};
            for (const d of cut) {
              // группируем по первому слову причины («чёрный список: …» → «чёрный список»)
              const key = d.decision.split(':')[0].split('(')[0].trim();
              cuts[key] = (cuts[key] || 0) + 1;
            }
            const cutDesc = Object.entries(cuts).map(([k, v]) => `${k} ${v}`).join(', ');
            const buys = adv.filter((a) => up(a.action) === 'BUY');
            const gptNo = adv.filter((a) => up(a.action) !== 'BUY' && (a.reason || '').includes('GPT')).length;
            const lowConf = adv.filter((a) => up(a.action) !== 'BUY' && a.confidence != null && a.confidence < (last.mode === 'day' ? 60 : last.mode === 'week' ? 65 : 70)).length;
            const filled = execs.filter((x) => x.orders).length;
            const confTxt = (a: Advice) =>
              `${a.action || '—'}${a.confidence != null ? ` · ${a.confidence}%` : ''}${a.reason ? ` · ${String(a.reason).slice(0, 90)}` : ''}`;
            funnel = [
              { label: '🔍 Скан биржи', n: scan.scanned ?? 0, hint: String(scan.source || 'полный список бумаг') },
              { label: '👝 По карману (лот ≤ касса)', n: scan.fit ?? 0, kind: 'pass' },
              { label: '🚫 Отсеяно до анализа', n: cut.length, kind: 'cut', hint: cutDesc || 'никого — все дошли',
                rows: (last.pool?.cut || []).map((c) => ({ t: c.ticker, sub: c.reason })) },
              { label: '🧪 Анализ (модель + GPT)', n: (last.pool?.analyzed || []).length, kind: 'pass',
                rows: (last.pool?.analyzed || []).map((t) => {
                  const a = adv.find((x) => x.ticker === t && x.kind === 'buy');
                  return { t, sub: a ? confTxt(a) : 'модель + GPT' };
                }) },
              { label: '📈 Совет КУПИТЬ', n: buys.length, kind: 'pass',
                hint: gptNo ? `GPT отклонил ${gptNo}, слабая уверенность ${lowConf}` : lowConf ? `слабая уверенность: ${lowConf}` : undefined,
                rows: buys.map((a) => ({ t: a.ticker || '?', sub: confTxt(a) })) },
              { label: '💼 Позиции под наблюдением', n: adv.filter((a) => a.kind === 'have').length, kind: 'pass',
                rows: adv.filter((a) => a.kind === 'have').map((a) => ({ t: a.ticker || '?', sub: confTxt(a) })) },
              { label: '✅ Исполнено заявок', n: filled, kind: filled ? 'pass' : 'cut',
                rows: execs.filter((x) => x.orders).map((x) => ({ t: String(x.ticker || '?'), sub: 'ордер отправлен' })) },
            ];
          }
          if (!last) {
            lines.push('Прогонов ещё не было — нажми «⟳ Прогон сейчас», и через пару минут здесь появится разбор.');
          } else {
            const adv = last.advice || [];
            const up = (s?: string) => (s || '').toUpperCase();
            const holds = adv.filter((a) => up(a.action) === 'HOLD').length;
            const buys = adv.filter((a) => up(a.action) === 'BUY').length;
            const sells = adv.filter((a) => up(a.action) === 'SELL').length;
            const llmDown = adv.some((a) => (a.reason || '').includes('LLM недоступна'));
            const execs = last.executions || [];
            const skipped = execs.filter((x) => x.skipped).length;
            const errors = execs.filter((x) => x.error).length;
            const done = execs.filter((x) => x.orders).length;
            if (adv.length === 0) lines.push('Прогон не посчитал ни одной бумаги (нет данных по счёту/пулу) — смотри журнал ниже.');
            if (llmDown) lines.push('🧠 Локальная модель (Ollama) не запущена на этом ПК — решения принимает только техника (Ollama можно не запускать: есть платный GPT, но технику он не заменяет полностью).');
            if (adv.length > 0 && holds === adv.length) lines.push(`⚖️ Все ${adv.length} бумаг — ДЕРЖАТЬ: модель не видит повода ни покупать, ни продавать. Отсутствие сделок — это её решение, а не поломка.`);
            if (buys) lines.push(`📈 Сигналов «покупать»: ${buys} — по ним видно ниже, что их отсеяло (слабая уверенность, лимиты, GPT против).`);
            if (sells) lines.push(`📉 Сигналов «продавать»: ${sells} — их судьба в журнале ниже.`);
            if (skipped) lines.push(`🛡 Предохранители отсеяли ${skipped} попытк(и) — причины рядом с каждой в журнале прогона.`);
            if (errors) lines.push(`⚠️ Заявок с ошибкой: ${errors} (рынок закрыт, бумага не торгуется API и т.п.) — текст ошибки в журнале.`);
            if (done) lines.push(`✅ Исполненных заявок в последнем прогоне: ${done} — сделки в журнале сделок ниже.`);
          }
          const fMax = Math.max(1, ...funnel.map((f) => f.n));
          return (
            <div style={{ background: 'var(--bg, rgba(127,127,127,.08))', borderRadius: 8,
                          padding: '8px 12px', margin: '8px 0', fontSize: 13 }}>
              <b>{last ? `Что произошло в прогоне ${last.ts}:` : 'Статус:'}</b>
              {!!funnel.length && (
                <div style={{ margin: '8px 0 4px' }}>
                  {funnel.map((f, i) => (
                    <div key={i}>
                      <div style={{ display: 'flex', alignItems: 'center', gap: 8, margin: '3px 0',
                                    cursor: f.rows?.length ? 'pointer' : 'default' }}
                           title={f.hint}
                           onClick={() => f.rows?.length && setFunnelOpen(funnelOpen === i ? null : i)}>
                        <span style={{ flex: '0 0 210px', whiteSpace: 'nowrap' }}>
                          {f.rows?.length ? (funnelOpen === i ? '▾ ' : '▸ ') : ''}{f.label}
                        </span>
                        <div style={{ flex: 1, minWidth: 60, height: 14, borderRadius: 7,
                                      background: 'var(--bg-soft, rgba(127,127,127,.15))', overflow: 'hidden' }}>
                          <div style={{ width: `${Math.max(f.n ? 4 : 0, (f.n / fMax) * 100)}%`, height: '100%',
                                        background: f.kind === 'cut' ? 'var(--red, #c00)' : 'var(--green, #2a0)',
                                        opacity: f.n ? 0.85 : 0, borderRadius: 7 }} />
                        </div>
                        <b style={{ flex: '0 0 44px', textAlign: 'right' }}>{f.n}</b>
                      </div>
                      {/* РАСКРЫТАЯ СТУПЕНЬ (v30.33.2): каждый тикер ступени с причиной.
                          Причины переносятся по словам (владелец: «одной строкой всё»).
                          БАГ «0 отдельной строкой» (v30.33.5): f.rows?.length при
                          ПУСТОМ списке = 0, и React рендерил эту цифру текстом —
                          поэтому у «Совет КУПИТЬ/Позиции/Исполнено» вылезал ноль.
                          Нужен строгий boolean, не число. */}
                      {!!f.rows?.length && funnelOpen === i && (
                        <div style={{ margin: '2px 0 6px 218px', fontSize: 12, lineHeight: 1.5 }}>
                          {f.rows.slice(0, 40).map((r, j) => (
                            <div key={j} style={{ display: 'flex', gap: 8, alignItems: 'baseline' }}>
                              <b style={{ flex: '0 0 64px' }}
                                 title={tickerHint(r.t) || undefined}>{r.t}</b>
                              <span className="muted" style={{ flex: 1, minWidth: 0,
                                                               overflowWrap: 'anywhere' }}>
                                {r.sub}
                              </span>
                            </div>
                          ))}
                          {f.rows.length > 40 && (
                            <span className="muted">…и ещё {f.rows.length - 40}</span>
                          )}
                        </div>
                      )}
                    </div>
                  ))}
                  <div className="muted" style={{ fontSize: 12, marginTop: 4 }}>
                    Воронка: от всех бумаг биржи до исполнения. Красная полоса — отсеяно.
                    Кликай по ступеням со стрелкой ▸ — раскроются тикеры и причины
                    (чёрный список, отложено, GPT против, уверенность).
                  </div>
                </div>
              )}
              {lines.map((l, i) => <div key={i} style={{ marginTop: 2 }}>{l}</div>)}
            </div>
          );
        })()}
        {st?.last_error && (
          <p className="badge block">ошибка последнего прогона: {st.last_error}</p>
        )}
        <div className="row" style={{ flexWrap: 'wrap' }}>
          <button className={st?.auto ? 'secondary' : 'primary'}
                  style={{ flex: '1 1 260px', padding: '10px 16px', fontSize: 15 }}
                  disabled={busy !== ''}
                  title="⚡ АВТОТОРГОВЛЯ — главный тумблер. ВКЛЮЧАЕШЬ — и агент сам делает всё: сканирует рынок по расписанию (на сессии раз в 5 минут, ночью реже), считает стратегии, спрашивает платный GPT по каждой бумаге и сам покупает/продаёт по сигналам. ВЫКЛЮЧАЕШЬ — агент спит, деньги не трогает. Отдельной кнопки «таймер» больше нет: расписание включается вместе с автоторговлей."
                  onClick={toggleAuto}>
            {busy === 'auto' ? '⏳ переключаю…' : st?.auto ? '🛑 Выключить автоторговлю' : '⚡ Включить автоторговлю'}
          </button>
          <button className="secondary" disabled={busy !== ''}
                  title="⟳ ПРОГОН СЕЙЧАС — разовая проверка «здесь и сейчас»: агент смотрит счёт, стратегии, новости и выдаёт советы. Если автоторговля включена — совет сразу станет ордером; если выключена — просто появится в журнале."
                  onClick={() => act('run', () => api.post('/api/agent/run', {}), 'Прогон запущен — результат появится в журнале ниже (1–2 мин).')}>
            {busy === 'run' ? '⏳ Прогон идёт...' : '⟳ Прогон сейчас'}
          </button>
          <button className="secondary" disabled={busy !== ''}
                  title="⚡ БОЛЬШОЙ ПРОГОН — полный скан ВСЕЙ биржи с нуля (минуя кэш выборки, до 10–15 минут). Нажимай, когда изменились условия: убрал бумагу из чёрного списка, дал доступ в кабинете Инвестора, сменился режим — и не хочешь ждать плановой пересборки раз в 2 часа."
                  onClick={() => act('full', () => api.post('/api/agent/full-scan', {}), '⚡ Большой прогон запущен: полный скан всей биржи с нуля — займёт 10–15 минут, результат в журнале прогонов.')}>
            {busy === 'full' ? '⏳ Скан всей биржи…' : '⚡ Большой прогон'}
          </button>
          <button className="secondary" disabled={busy !== ''}
                  title="🗑 ОЧИСТИТЬ ЖУРНАЛ ПРОГОНОВ — очистить панель «📓 Журнал прогонов». Ничего не теряется: записи уходят в вечный архив data/agent_log_archive.jsonl, сделки в базе и деньги на счёте не трогаются."
                  onClick={() => { if (window.confirm('Очистить журнал прогонов? (Записи сохранятся в архиве, сделки в базе останутся.)')) {
                    act('clear', () => api.post('/api/agent/history-clear', {}), 'Журнал прогонов очищен (копия — в архиве).');
                  } }}>
            🗑 Очистить журнал прогонов
          </button>
        </div>
        <p className="muted" style={{ fontSize: 12, margin: '8px 0 0' }}>
          💡 Схема простая: <b>режим</b> задаёт «как агрессивно» (порог уверенности, срок позиции, частота прогонов),
          <b> шкала рисков</b> — насколько свободны предохранители (слева жёсткие рамки, справа без лимитов, середина — баланс),
          <b> автоторговля</b> включает цикл целиком — анализ → вопрос GPT → сделка. Отдельный таймер не нужен:
          расписание уже внутри. Наведи курсор на кнопку — подсказка расскажет подробности.
        </p>
        {msg && <p className="muted" style={{ marginTop: 8 }}>{msg}</p>}
        {err && <p className="badge block" style={{ marginTop: 8 }}>{err}</p>}
      </div>

      {/* ===== ЖУРНАЛ ДЕЙСТВИЙ: что агент делает прямо сейчас, шаг за шагом ===== */}
      <div className="panel">
        <h2>📜 Журнал действий <span className="muted" style={{ fontSize: 13, fontWeight: 400 }}>(обновляется сам, каждые 5 с)</span>
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  disabled={busy !== ''}
                  title="Попросить локальную модель (Ollama) разобрать журнал действий: где агент топтался, какие идеи отверг и справедливо ли, что поправить. Занимает 1–2 минуты."
                  onClick={() => reviewJournal('activity')}>
            {busy === 'review-activity' ? '⏳ читаю журнал…' : '🧠 Разобрать моделью'}
          </button>
        </h2>
        {review.activity && (
          <div style={{ background: 'var(--bg-soft, rgba(127,127,127,.08))', border: '1px solid var(--border)',
                        borderRadius: 8, padding: '10px 12px', margin: '8px 0', fontSize: 13,
                        whiteSpace: 'pre-wrap', lineHeight: 1.5 }}>
            <b>🧠 Разбор модели (журнал действий):</b>
            {'\n'}{review.activity}
          </div>
        )}
        {!acts.length && (
          <p className="muted">Пока пусто. Включи автоторговлю (или нажми «⟳ Прогон сейчас») — и здесь построчно появится, что агент делает и чего ждёт.</p>
        )}
        {acts.map((e, i) => (
          <div key={i} style={{ display: 'flex', gap: 10, alignItems: 'baseline',
                                padding: '3px 0', fontSize: 13,
                                borderTop: i ? '1px solid var(--border)' : 'none' }}>
            <span className="muted" style={{ whiteSpace: 'nowrap', fontSize: 12 }}>{e.ts.slice(11)}</span>
            <span style={{ flex: 1 }}>
              {e.kind === 'run' && '🔍 '}
              {e.kind === 'done' && '📊 '}
              {e.kind === 'wait' && '⏳ '}
              {e.kind === 'wake' && '👆 '}
              {e.kind === 'exec' && '✅ '}
              {e.kind === 'skip' && '🛡 '}
              {e.kind === 'error' && '⛔ '}
              {e.kind === 'switch' && '🔌 '}
              {e.kind === 'start' && '▶ '}
              {e.kind === 'stop' && '😴 '}
              {e.text}
            </span>
          </div>
        ))}
      </div>

      {/* ===== Итог счёта ===== */}
      {trades && (
        <div className="panel">
          <h2>💰 Итог автоторговли</h2>
          {/* СВЕРКА ЖУРНАЛА СО СЧЁТОМ (30.12, «покупок 10, а продаж 7 — где
              ещё 3?»): журнал знает позиции, которых на счёте нет — это следы
              сделок старого счёта (токен менялся) или фантомных заявок. */}
          {!!trades.summary.journal_mismatch?.length && (
            <div style={{ background: 'rgba(255,170,0,.12)', border: '1px solid rgba(255,170,0,.4)',
                          borderRadius: 8, padding: '8px 12px', marginBottom: 10, fontSize: 13 }}>
              <b>⚠️ Журнал расходится со счётом брокера:</b>
              {trades.summary.journal_mismatch.map((mm) => (
                <div key={mm.ticker} style={{ marginTop: 2 }}>
                  <b>{mm.ticker}</b> — по журналу открыто {mm.journal_lots} лот(ов),
                  на счёте {mm.broker_lots}. Это следы сделок со <i>старого счёта</i> (токен менялся)
                  либо заявок, которые биржа не исполнила — не текущие позиции, а хвост истории.
                </div>
              ))}
              <button className="secondary" style={{ marginTop: 6 }} disabled={busy !== ''}
                      title="Добавить компенсирующие записи SELL с пометкой phantom (pnl не пишется — точность и налоги не задеты). История сделок сохраняется, сверка с брокером сойдётся."
                      onClick={() => act('phantoms', () => api.post('/api/agent/trades/close-phantoms', {}),
                        'Фантомы закрыты — сверка журнала с брокером сойдётся.')}>
                {busy === 'phantoms' ? '⏳ закрываю…' : '🧹 Зачистить фантомы'}
              </button>
            </div>
          )}
          <div className="row" style={{ flexWrap: 'wrap', gap: 14 }}>
            <span>Портфель: <b>{trades.summary.portfolio_value?.toFixed(2)} ₽</b></span>
            <span>Свободно: <b>{trades.summary.available_cash?.toFixed(2)} ₽</b></span>
            <span>Позиций: <b>{trades.summary.open_positions}</b></span>
            <span>Сделок: <b>{trades.summary.trades}</b> (покупок {trades.summary.buys}, продаж {trades.summary.sells})</span>
            <span>Комиссий: <b style={{ color: 'var(--red)' }}>−{trades.summary.commissions?.toFixed(2)} ₽</b></span>
            <span>Чистыми (− комиссия): <b style={{ color: (trades.summary.net_pnl ?? 0) < 0 ? 'var(--red)' : 'var(--green)' }}>
              {trades.summary.net_pnl?.toFixed(2)} ₽</b></span>
            <span>Плавающий PnL: <b style={{ color: (trades.summary.unrealized_pnl ?? 0) < 0 ? 'var(--red)' : 'var(--green)' }}>
              {trades.summary.unrealized_pnl?.toFixed(2)} ₽</b></span>
            <span>Всего: <b style={{ color: (trades.summary.total_result ?? 0) < 0 ? 'var(--red)' : 'var(--green)' }}>
              {trades.summary.total_result?.toFixed(2)} ₽</b></span>
          </div>
        </div>
      )}

      {/* ===== Валютные пары и валютные бумаги (01.01) ===== */}
      <div className="panel">
        <h2>💱 Валютные цепочки
          <span className="muted" style={{ fontWeight: 400, fontSize: 12, marginLeft: 10 }}>
            RUB → валюта → бумага → валюта → RUB · издержки круга
            {ccy ? ` ${ccy.costs_pct.round_trip.toFixed(2)}%` : ''}
          </span>
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  onClick={() => setCcyOpen(!ccyOpen)}>
            {ccyOpen ? '▲ Скрыть' : '▼ Показать'}
          </button>
          {ccyOpen && (
            <button className="secondary" style={{ float: 'right', padding: '2px 10px', marginRight: 8 }}
                    title="Пересчитать ходы и EV по свежим свечам"
                    onClick={loadCcy}>
              ⟳
            </button>
          )}
        </h2>
        {ccyOpen && (
          ccyErr ? <p className="muted">Не удалось загрузить: {ccyErr}</p>
          : !ccy ? <p className="muted">⏳ считаю пары и цепочки…</p>
          : (
            <>
              <div style={{ overflowX: 'auto' }}>
                <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
                  <thead><tr style={{ textAlign: 'left', color: 'var(--muted, #888)' }}>
                    <th>Пара</th><th>Курс</th><th>7 дней</th><th>30 дней</th>
                    <th title="Средний дневной размах за 14 дней">ATR/день</th>
                    <th title="Центральная оценка хода конуса на 3 дня">Прогноз 3д</th>
                  </tr></thead>
                  <tbody>
                    {ccy.pairs.map((p) => (
                      <tr key={p.ticker} style={{ borderTop: '1px solid var(--border)' }}>
                        <td><b>{p.ticker}</b></td>
                        <td>{p.rate}</td>
                        <td style={{ color: (p.chg_7d ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }}>{pct(p.chg_7d)}</td>
                        <td style={{ color: (p.chg_30d ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }}>{pct(p.chg_30d)}</td>
                        <td className="muted">{p.atr_pct != null ? `${p.atr_pct.toFixed(2)}%` : '—'}</td>
                        <td style={{ color: (p.move_3d ?? 0) >= 0 ? 'var(--green)' : 'var(--red)' }}>{pct(p.move_3d)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <div style={{ marginTop: 12 }}>
                {ccy.chains.map((ch) => (
                  <div key={ch.currency} style={{ borderTop: '1px solid var(--border)', padding: '8px 0' }}>
                    <div className="row" style={{ flexWrap: 'wrap', gap: 10, alignItems: 'baseline' }}>
                      <b>{ch.currency.toUpperCase()}</b>
                      {ch.status === 'ok'
                        ? <>
                            <span className="badge hold">пара {ch.pair}</span>
                            <span className="muted">валютных бумаг: {ch.papers}</span>
                            <span>EV лучших: <b style={{ color: (ch.ev_pct ?? 0) > 0 ? 'var(--green)' : 'var(--red)' }}>{pct(ch.ev_pct)}</b></span>
                            {ch.verdict && <span className="muted" style={{ fontSize: 12 }}>{ch.verdict}</span>}
                          </>
                        : <span className="badge block">пара {ch.pair ?? '—'} не торгуется</span>}
                    </div>
                    {ch.status !== 'ok' && <div className="muted" style={{ fontSize: 12, marginTop: 2 }}>{ch.note}</div>}
                    {/* ВАРИАНТ НА ВЫБОР (01.01, владелец: «не рублёвую — дай
                        на выбор вариант: купить валюту, затем вложиться») */}
                    {ch.status === 'ok' && ch.examples.length > 0 && (
                      <div style={{ background: 'rgba(46,158,91,.1)', border: '1px solid rgba(46,158,91,.35)',
                                    borderRadius: 8, padding: '6px 10px', margin: '4px 0', fontSize: 12 }}>
                        💡 <b>Вариант:</b> 1) купить <b>{ch.pair}</b> → 2) вложиться в{' '}
                        <b>{ch.examples.map((e) => e.ticker).join(', ')}</b> → 3) продать и вернуться в рубли.
                        Полный круг издержек {ccy.costs_pct.round_trip.toFixed(2)}% — EV выше со знаком «+»,
                        иначе ход съестся комиссиями.
                      </div>
                    )}
                    {ch.examples.map((ex) => (
                      <div key={ex.ticker} className="row" style={{ gap: 8, marginTop: 3, alignItems: 'baseline' }}>
                        <span className="badge hold" title={tickerHint(ex.ticker) || undefined}>{ex.ticker}</span>
                        <span className="muted" style={{ fontSize: 12, flex: 1 }}>{ex.name}</span>
                        <span className="muted" style={{ fontSize: 12 }}>бумага {pct(ex.paper_move_3d)} · пара {pct(ex.pair_move_3d)} ·
                          EV <b style={{ color: (ex.ev_pct ?? 0) > 0 ? 'var(--green)' : 'var(--red)' }}>{pct(ex.ev_pct)}</b></span>
                      </div>
                    ))}
                  </div>
                ))}
              </div>
              <p className="muted" style={{ fontSize: 12, marginTop: 8 }}>{ccy.note}</p>
            </>
          )
        )}
      </div>

      {/* ===== Журнал прогонов ===== */}
      <div className="panel">
        <h2>📓 Журнал прогонов (последние {history.length})
          <button className="secondary" style={{ float: 'right', padding: '2px 10px' }}
                  disabled={busy !== ''}
                  title="Попросить локальную модель (Ollama) разобрать журнал прогонов: почему не покупал, какие предохранители срабатывают, что поправить в правилах. Занимает 1–2 минуты."
                  onClick={() => reviewJournal('runs')}>
            {busy === 'review-runs' ? '⏳ читаю журнал…' : '🧠 Разобрать моделью'}
          </button>
        </h2>
        {review.runs && (
          <div style={{ background: 'var(--bg-soft, rgba(127,127,127,.08))', border: '1px solid var(--border)',
                        borderRadius: 8, padding: '10px 12px', margin: '8px 0', fontSize: 13,
                        whiteSpace: 'pre-wrap', lineHeight: 1.5 }}>
            <b>🧠 Разбор модели (журнал прогонов):</b>
            {'\n'}{review.runs}
          </div>
        )}
        {!history.length && <p className="muted">Прогонов ещё не было — нажми «⟳ Прогон сейчас».</p>}
        {history.map((e, i) => (
          <div key={i} style={{ borderTop: i ? '1px solid var(--border)' : 'none', padding: '10px 0' }}>
            <div className="row" style={{ flexWrap: 'wrap', gap: 10, alignItems: 'center' }}>
              <b>{e.ts}</b>
              <span className="badge hold">{e.trigger === 'auto' ? '🤖 авто' : e.trigger === 'manual' ? '✋ вручную' : '⏱ таймер'}</span>
              {e.ver && <span className="badge hold" title="Версия кода, которым сделан этот прогон. Если не совпадает с шапкой — бэкенд работает по старому коду, нажми «⤓ Обновить»">{e.ver}</span>}
              {e.cash != null && <span className="muted">касса {e.cash} ₽</span>}
              {e.market_trend && <span className="muted">рынок: {e.market_trend}</span>}
              {e.mode && st?.modes[e.mode] && (
                <span className="badge hold">{st.modes[e.mode].title}</span>
              )}
              {e.error && <span className="badge block">ошибка: {e.error}</span>}
            </div>
            {(e.advice || []).map((a, j) => (
              <div key={j} className="row" style={{ gap: 8, marginTop: 4, alignItems: 'baseline' }}>
                <span className={`badge ${actionBadge(a.action)}`}
                      title={tickerHint(a.ticker || '') || undefined}>{actionRu(a.action, a.kind)} {a.ticker}</span>
                {a.confidence != null && <span className="muted" style={{ fontSize: 12 }}>уверенность {a.confidence}</span>}
                {a.stop_loss_price != null && <span className="muted" style={{ fontSize: 12 }}>стоп {a.stop_loss_price}</span>}
                {a.take_profit_price != null && <span className="muted" style={{ fontSize: 12 }}>тейк {a.take_profit_price}</span>}
                {a.advice_source && <span className="muted" style={{ fontSize: 12 }}>решение: {a.advice_source === 'gpt' ? 'GPT' : a.advice_source === 'llm' ? 'модель' : 'техника'}</span>}
                {a.reason && <span className="muted" style={{ fontSize: 12, flex: 1 }}>{String(a.reason).slice(0, 140)}</span>}
                {a.error && <span className="badge block">совет не удался</span>}
              </div>
            ))}
            {(e.executions || []).length > 0 && (
              <div style={{ marginTop: 6, fontSize: 12 }}>
                {(e.executions || []).map((x, j) => (
                  <div key={j} className="muted" style={{ marginTop: 2 }}
                       title={tickerHint(String(x.ticker || '')) || undefined}>
                    ▸ <b>{String(x.ticker || '')} {String(x.action || '')}</b>: {fmtExec(x)}
                  </div>
                ))}
              </div>
            )}
          </div>
        ))}
      </div>

      {/* ===== Журнал сделок ===== */}
      {trades && (
        <div className="panel">
          <h2>🧾 Сделки агента</h2>
          {!trades.trades.length && <p className="muted">Сделок пока нет.</p>}
          {!!trades.trades.length && (
            <table style={{ width: '100%', fontSize: 13, borderCollapse: 'collapse' }}>
              <thead>
                <tr style={{ textAlign: 'left', color: 'var(--muted)' }}>
                  <th style={{ padding: '4px 8px' }}>когда</th>
                  <th>бумага</th>
                  <th>действие</th>
                  <th>лотов</th>
                  <th>цена</th>
                  <th>комиссия</th>
                  <th>PnL</th>
                  <th>почему</th>
                </tr>
              </thead>
              <tbody>
                {trades.trades.map((t, i) => (
                  <tr key={i} style={{ borderTop: '1px solid var(--border)' }}>
                    <td style={{ padding: '4px 8px' }}>{String(t.ts).replace('T', ' ').slice(0, 16)}</td>
                    <td><b>{t.ticker}</b></td>
                    <td className={`badge ${t.action === 'BUY' ? 'buy' : 'sell'}`}>{t.action === 'BUY' ? 'покупка' : 'продажа'}</td>
                    <td>{t.lots}</td>
                    <td>{t.price?.toFixed?.(2) ?? t.price}</td>
                    <td>{t.commission != null ? t.commission.toFixed(2) : '—'}</td>
                    <td style={{ color: (t.pnl ?? 0) < 0 ? 'var(--red)' : (t.pnl ?? 0) > 0 ? 'var(--green)' : undefined }}>
                      {t.pnl != null ? t.pnl.toFixed(2) : '—'}
                    </td>
                    <td className="muted" style={{ fontSize: 12, maxWidth: 340, overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}
                        title={t.reason || ''}>
                      {t.source || ''}{t.reason ? `: ${t.reason}` : ''}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </div>
  );
}
