// Отдельная вкладка автотрейдера (localhost:5174/autotreader — можно в закладки).
// Здесь живёт всё по автопилоту: тумблеры, журнал прогонов (советы + что
// исполнено и почему отклонено) и журнал сделок с чистым итогом (− комиссия).
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';

interface AgentStatus {
  enabled: boolean; interval_min: number; adaptive: boolean;
  effective_interval_min: number; running: boolean; auto: boolean;
  last_run: string | null; last_error: string | null;
  // торговые режимы (волна 25)
  mode: string; mode_title: string; mode_desc: string;
  mode_conf_min: number; mode_max_holding_hours: number;
  modes: Record<string, { title: string; desc: string; conf_min: number;
    session_interval: number; max_holding_hours: number }>;
}
interface Advice { ticker?: string; kind?: string; action?: string; confidence?: number;
  stop_loss_price?: number | null; take_profit_price?: number | null;
  advice_source?: string; reason?: string; error?: string; skipped?: string; }
interface Exec { [k: string]: unknown; }
interface HistoryEntry {
  ts: string; trigger: string; cash?: number | null; market_trend?: string | null;
  mode?: string; error?: string; advice?: Advice[]; executions?: Exec[];
  ver?: string; scan?: { scanned?: number; fit?: number; skipped?: number };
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
  const [blacklist, setBlacklist] = useState<BlacklistEntry[]>([]);
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');
  const [now, setNow] = useState(Date.now());
  // РАЗБОР ЖУРНАЛОВ МОДЕЛЬЮ (30.12, владелец: «сделай кнопку попросить
  // модель или GPT разобрать журнал действий и журнал прогонов»)
  const [review, setReview] = useState<{ runs?: string; activity?: string }>({});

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
        {/* ПОЧЕМУ НЕТ СДЕЛОК: разбор последнего прогона человеческим языком */}
        {(() => {
          const last = history[0];
          const lines: string[] = [];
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
          return (
            <div style={{ background: 'var(--bg, rgba(127,127,127,.08))', borderRadius: 8,
                          padding: '8px 12px', margin: '8px 0', fontSize: 13 }}>
              <b>{last ? `Что произошло в прогоне ${last.ts}:` : 'Статус:'}</b>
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
                <span className={`badge ${actionBadge(a.action)}`}>{actionRu(a.action, a.kind)} {a.ticker}</span>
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
                  <div key={j} className="muted" style={{ marginTop: 2 }}>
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
