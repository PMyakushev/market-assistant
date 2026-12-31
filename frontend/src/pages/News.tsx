import { useEffect, useState } from 'react';
import { api, NewsItem } from '../api';

interface TickerDigest { ticker: string; hours: number; tone: number; digest: string }

interface ImpactWord { word: string; tone: number; title: string; source: string; via?: string }
interface ImpactItem {
  ticker: string; name: string; lots: number; pnl: number;
  tone: number; hot_score: number; impact: string; hot_words: ImpactWord[];
}
interface AdviceItem {
  ticker: string; action?: string; confidence?: number; reason?: string;
  stop_loss_price?: number | null; take_profit_price?: number | null;
  hot_words?: string[]; hot_score?: number; advice_source?: string; error?: string;
}

interface DirectionItem {
  ts: string; source: string; title: string; link: string;
  theme: string; impact: string; tone: number;
  impact_kind?: string;
  gpt_tickers?: string; gpt_sentiment?: string; gpt_note?: string;
  affects?: { companies: string[]; sectors: string[]; macro: boolean };
}

// Кого задевает новость: «→ Сбербанк (SBER) · весь рынок»
function affectsLabel(a?: { companies: string[]; sectors: string[]; macro: boolean }): string {
  if (!a) return '';
  const parts: string[] = [];
  if (a.companies.length) parts.push(a.companies.join(', '));
  if (a.sectors.length) parts.push(`отрасль: ${a.sectors.join(', ')}`);
  if (a.macro) parts.push('весь рынок');
  return parts.join(' · ');
}
interface DirectionResp {
  direction: string; hours: number; count: number; tone: number;
  impact?: string; themes?: Record<string, number>; items: DirectionItem[];
}
interface DirectionSummary {
  summary: string; count: number; tone?: number;
  direction?: string; themes?: Record<string, number>;
}
function toneClass(tone: number) {
  return tone > 0 ? 'tone-pos' : tone < 0 ? 'tone-neg' : 'tone-neutral';
}
function toneLabel(tone: number) {
  return tone > 0 ? `позитив (+${tone})` : tone < 0 ? `негатив (${tone})` : 'нейтрально';
}

// Группировка новостей блоками: по источнику (все новости) или по теме (направление)
function groupBy<T>(items: T[], key: (t: T) => string): [string, T[]][] {
  const m = new Map<string, T[]>();
  for (const it of items) {
    const k = key(it) || 'Прочее';
    if (!m.has(k)) m.set(k, []);
    m.get(k)!.push(it);
  }
  return [...m.entries()].sort((a, b) => b[1].length - a[1].length);
}

// Чёткая структура по дате и времени (владелец 31.12): ts приходит в UTC —
// показываем ЛОКАЛЬНОЕ время «ДД.ММ ЧЧ:ММ» (дата — если не сегодня)
function fmtTs(ts: string): string {
  const d = new Date(ts);
  if (isNaN(d.getTime())) return (ts || '').slice(11, 16);
  const now = new Date();
  const hm = `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
  if (d.toDateString() === now.toDateString()) return hm;
  return `${String(d.getDate()).padStart(2, '0')}.${String(d.getMonth() + 1).padStart(2, '0')} ${hm}`;
}

const DIRECTIONS = ['econ', 'валюта', 'нефтегаз', 'банки', 'металлы', 'тех',
  'ритейл', 'энергетика', 'облигации'];
const DIRECTION_LABELS: Record<string, string> = {
  econ: 'Макроэкономика (всё)',
  валюта: 'Валюта (USD/RUB)',
  нефтегаз: 'Нефтегаз',
  банки: 'Банки',
  металлы: 'Металлы и добыча',
  тех: 'Технологии',
  ритейл: 'Ритейл',
  энергетика: 'Энергетика',
  облигации: 'Облигации (ОФЗ)',
};

export default function News() {
  const [items, setItems] = useState<NewsItem[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState('');
  const [ticker, setTicker] = useState('');
  const [digest, setDigest] = useState<TickerDigest | null>(null);
  const [digestLoading, setDigestLoading] = useState(false);

  // Фильтр по направлению: выбираем — новости перестраиваются
  const [direction, setDirection] = useState('econ');
  const [dirResp, setDirResp] = useState<DirectionResp | null>(null);
  const [dirLoading, setDirLoading] = useState(false);
  const [dirSummary, setDirSummary] = useState<DirectionSummary | null>(null);
  const [summaryLoading, setSummaryLoading] = useState(false);

  // Влияние новостей на открытые позиции портфеля
  const [impact, setImpact] = useState<ImpactItem[] | null>(null);
  const [impactLoading, setImpactLoading] = useState(false);

  const loadImpact = () => {
    setImpactLoading(true);
    api.get<{ positions: ImpactItem[] }>('/api/news-impact?hours=24')
      .then((r) => setImpact(r.positions))
      .catch(() => setImpact(null))
      .finally(() => setImpactLoading(false));
  };
  useEffect(loadImpact, []);

  // Полный разбор позиций моделью (держать/продавать)
  const [review, setReview] = useState<AdviceItem[] | null>(null);
  const [reviewLoading, setReviewLoading] = useState(false);
  const loadReview = () => {
    setReviewLoading(true); setReview(null);
    api.post<{ review: AdviceItem[] }>('/api/positions-review')
      .then((r) => setReview(r.review))
      .catch((e) => setError((e as Error).message))
      .finally(() => setReviewLoading(false));
  };

  // 🧠 ЕДИНСТВЕННАЯ GPT-кнопка — «Разобрать свежие новости» (v30.28,
  // владелец: «одну кнопку, разбор свежих новостей, и всё, больше кнопок не
  // надо»; «каждые 3 часа мы прогоняем все новости, которые собрал, через
  // GPT; новости, которые не влияют, авто удаляются из ленты и памяти»).
  // Конвейер: неразмеченный кусок → GPT (сам определяет тикеры) → привязанные
  // в БД (питают таблицу, направления и автопилот), «ПУСТО» стирается.
  type TickRow = { ticker: string; dir: 'up' | 'down' | 'flat';
                   strength: number; pos: number; neg: number;
                   news: number; note: string };
  const [gptTick, setGptTick] = useState<{ sent: number; classified: number;
                                           empty: number; purged: number;
                                           rows: TickRow[] } | null>(null);
  const [gptTickBusy, setGptTickBusy] = useState(false);
  const askGptTickers = () => {
    setGptTickBusy(true); setGptTick(null); setError('');
    api.post<{ ok: boolean; sent?: number; classified?: number; empty?: number;
                purged?: number; rows?: TickRow[]; error?: string }>(
      '/api/news/gpt-tickers')
      .then((r) => {
        if (r.ok) setGptTick({ sent: r.sent ?? 0, classified: r.classified ?? 0,
                               empty: r.empty ?? 0, purged: r.purged ?? 0,
                               rows: r.rows || [] });
        else setError(r.error || 'GPT не ответил');
      })
      .catch((e) => setError((e as Error).message))
      .finally(() => {
        setGptTickBusy(false);
        // лента, направления и влияние обновятся по свежей разметке
        load(); loadDirection(direction); loadImpact();
      });
  };

  const load = () => {
    setLoading(true); setError('');
    api.get<{ count: number; news: NewsItem[] }>('/api/news?limit=30')
      .then((r) => setItems(r.news))
      .catch((e) => setError((e as Error).message))
      .finally(() => setLoading(false));
  };
  useEffect(load, []);

  const loadDigest = () => {
    const t = ticker.trim().toUpperCase();
    if (!t) return;
    setDigestLoading(true); setDigest(null);
    api.get<TickerDigest>(`/api/news/${t}?hours=24`)
      .then(setDigest)
      .catch((e) => setError((e as Error).message))
      .finally(() => setDigestLoading(false));
  };

  const loadDirection = (d: string) => {
    setDirLoading(true); setDirResp(null); setDirSummary(null); setError('');
    api.get<DirectionResp>(`/api/news/direction/${encodeURIComponent(d)}?hours=24`)
      .then(setDirResp)
      .catch((e) => setError((e as Error).message))
      .finally(() => setDirLoading(false));
  };
  useEffect(() => { loadDirection(direction); }, [direction]);   // выбор направления → новости перестраиваются

  const loadSummary = () => {
    setSummaryLoading(true); setDirSummary(null);
    api.post<DirectionSummary>(
      `/api/news/direction/${encodeURIComponent(direction)}/summary`)
      .then(setDirSummary)
      .catch((e) => setError((e as Error).message))
      .finally(() => setSummaryLoading(false));
  };

  return (
    <>
      <div className="panel">
        <h2>🧭 Как новости влияют на твои позиции
          <span style={{ float: 'right' }}>
            <button className="primary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Горизонтальный анализ: модель пройдёт по КАЖДОЙ открытой позиции и вынесет вердикт — держать / докупать / продавать, с уверенностью, стопом и тейком по каждой. Занимает до минуты на бумагу."
                    onClick={loadReview} disabled={reviewLoading}>
              {reviewLoading ? '🤖 Модель дум…' : '🤖 Полный разбор моделью'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Пересчитать тон новостей за 24 ч и горячие слова по каждой открытой позиции (без LLM — мгновенно)"
                    onClick={loadImpact} disabled={impactLoading}>
              {impactLoading ? '…' : '↻'}
            </button>
          </span>
        </h2>
        <p className="muted" style={{ marginTop: 0, fontSize: 12 }}>
          Одной строкой по каждой открытой позиции: тон новостей за 24 ч
          (▲ позитив / ▼ негатив). Наведи на тикер — увидишь «горячие слова»:
          события, которые двигают цену (привязка по компании, отрасли и макро).
        </p>
        {impact !== null && impact.length === 0 && (
          <p className="muted">Открытых позиций нет — влиять не на что.</p>
        )}
        {!!(impact ?? []).length && (
          <p style={{ fontSize: 15, lineHeight: 2 }}>
            {(impact ?? []).map((p) => {
              const arrow = p.tone > 0 ? '▲' : p.tone < 0 ? '▼' : '•';
              const col = p.tone > 0 ? '#2e9e5b' : p.tone < 0 ? '#d64545' : 'var(--muted, #888)';
              const hot = p.hot_words.slice(0, 3)
                .map((h) => `${h.tone > 0 ? '+' : ''}${h.word} (${h.tone})`).join(', ');
              return (
                <span key={p.ticker} style={{ marginRight: 14, whiteSpace: 'nowrap' }}
                      title={hot ? `горячие слова: ${hot}` : (p.impact || '')}>
                  <b>{p.ticker}</b>{' '}
                  <span style={{ color: col }}>{arrow}{p.tone > 0 ? `+${p.tone}` : p.tone}</span>
                </span>
              );
            })}
          </p>
        )}
        {impactLoading && <p className="muted">Считаю влияние…</p>}
        {impact === null && !impactLoading && (
          <p className="muted">Не удалось получить позиции (счёт недоступен?).</p>
        )}
        {reviewLoading && (
          <p className="muted">🤖 Модель разбирает каждую позицию по очереди —
            это занимает до минуты на бумагу…</p>
        )}
        {!!review?.length && (
          <div style={{ marginTop: 10 }}>
            <b>Вердикты модели по позициям:</b>
            {review.map((r) => (
              <div key={r.ticker}
                   style={{ border: '1px solid var(--border)', borderRadius: 8,
                            padding: '8px 12px', margin: '8px 0' }}>
                <div>
                  <b>{r.ticker}</b>
                  <span style={{ marginLeft: 8 }}>
                    {r.action === 'SELL' ? '▼ ПРОДАВАТЬ'
                      : r.action === 'BUY' ? '▲ ДОКУПАТЬ'
                      : r.action === 'HOLD' ? '◆ ДЕРЖАТЬ' : (r.action ?? '—')}
                  </span>
                  {typeof r.confidence === 'number' &&
                    <span className="muted" style={{ marginLeft: 8 }}>
                      уверенность {r.confidence}/100
                    </span>}
                  {r.advice_source === 'tech' &&
                    <span className="muted" style={{ marginLeft: 8 }}>(LLM недоступна — техника)</span>}
                </div>
                {r.reason && <p style={{ margin: '4px 0' }} className="muted">{r.reason}</p>}
                {(r.stop_loss_price != null || r.take_profit_price != null) && (
                  <div className="muted" style={{ fontSize: 12 }}>
                    Стоп: {r.stop_loss_price ?? '—'} · Тейк: {r.take_profit_price ?? '—'}
                  </div>
                )}
                {!!r.hot_words?.length && (
                  <div style={{ marginTop: 4 }}>
                    {r.hot_words.map((w, i) => (
                      <span key={i} className="badge" style={{ marginRight: 4, fontSize: 11 }}>
                        🔥 {w}
                      </span>
                    ))}
                  </div>
                )}
                {r.error && <div className="error">{r.error}</div>}
              </div>
            ))}
          </div>
        )}
      </div>

      <div className="panel">
        <h2>Направление: выберите — и новости перестроятся</h2>
        <div className="row">
          <select value={direction} onChange={(e) => setDirection(e.target.value)}>
            {DIRECTIONS.map((d) =>
              <option key={d} value={d}>{DIRECTION_LABELS[d] ?? d}</option>)}
          </select>
          <button className="primary" onClick={loadSummary} disabled={summaryLoading || dirLoading}
                  title="Плоский обзор: модель сделает короткую выжимку по выбранному направлению (макро, нефтегаз, банки…) — главные события и как они влияют на рынок. Занимает ~1 минуту.">
            {summaryLoading ? 'Модель думает (~1 мин)...' : 'Сухой обзор от LLM'}
          </button>
        </div>
        <p className="muted" style={{ fontSize: 12, margin: '6px 0 0' }}>
          Здесь — всё, что прошло через GPT (кнопка «🧠 Разобрать свежие
          новости» в «Корзине» ниже или авто-прогон каждые 3 ч): тикер(ы),
          знак и суть каждой новости — и свежие, и из копилки за 48 ч.
          Выбрали направление — список перестроился. Разметка питает
          и подборку «Анализа», и автопилот.
        </p>
        {error && <div className="error">{error}</div>}
        {dirResp && (
          <div style={{ marginTop: 12 }}>
            <p>
              <b>{DIRECTION_LABELS[dirResp.direction] ?? dirResp.direction}</b> — {dirResp.count} новостей,
              фон: <span className={toneClass(dirResp.tone)}>{toneLabel(dirResp.tone)}</span>
              {dirResp.themes && (
                <span className="muted"> · темы: {Object.entries(dirResp.themes).map(([t, n]) => `${t} (${n})`).join(', ')}</span>
              )}
            </p>
            {dirResp.impact && <p className="muted">{dirResp.impact}</p>}
            {dirSummary && (
              <div style={{ border: '1px solid var(--border)', borderRadius: 8, padding: 12, marginBottom: 12 }}>
                <b>Сухой обзор:</b>
                <p style={{ margin: '8px 0 0' }}>{dirSummary.summary}</p>
              </div>
            )}
            {dirResp.items.length === 0
              ? <p className="muted">Размеченных GPT новостей по направлению
                  за 24 ч нет — нажми «🧠 Разобрать свежие новости» выше или
                  жди авто-прогон (каждые 3 ч)</p>
              : groupBy(dirResp.items, (n) => n.theme).map(([theme, news]) => (
                <div key={theme} style={{ marginBottom: 14 }}>
                  <h3 style={{ margin: '10px 0 4px', fontSize: 14 }}>
                    {theme} <span className="muted">({news.length})</span>
                  </h3>
                  <ul className="news-list">
                    {news.map((n, i) => {
                      const aff = affectsLabel(n.affects);
                      const imp = Number(n.impact ?? 0);
                      const kindRu: Record<string, string> = {
                        macro: 'макро', exchange: 'биржа',
                        company: 'компания', noise: 'шум' };
                      return (
                        <li key={i}>
                          <a href={n.link} target="_blank" rel="noreferrer">{n.title}</a>
                          <div className="news-meta">
                            {n.source} · {fmtTs(n.ts)}
                            {' '}<span className={toneClass(n.tone)}>{n.tone > 0 ? '▲' : n.tone < 0 ? '▼' : '—'}</span>
                            {imp > 0 && (
                              <span title={`Вес новости ${imp}/10 (${kindRu[n.impact_kind ?? ''] ?? n.impact_kind}) — влияет на рынок/биржу/компанию`}>
                                {' '}· ⚡{imp} {kindRu[n.impact_kind ?? ''] ?? n.impact_kind}
                              </span>
                            )}
                          </div>
                          {aff && (
                            <div className="muted" style={{ fontSize: 11, marginTop: 2 }}
                                 title="Автоматическая привязка: какие тикеры упоминаются прямо, какие отрасли задевает, касается ли весь рынок. Клик по тикеру — смотреть его график во вкладке «Анализ».">
                              → затрагивает: {aff}
                            </div>
                          )}
                          {n.gpt_sentiment && (
                            <div className="news-meta" style={{ fontSize: 11, marginTop: 2 }}
                                 title={`Вердикт GPT${n.gpt_note ? `: ${n.gpt_note}` : ''}`}>
                              {n.gpt_sentiment === 'pos' ? '🟢' : n.gpt_sentiment === 'neg' ? '🔴' : '⚪'}
                              {n.gpt_tickers && n.gpt_tickers !== '-' && (
                                <> → {n.gpt_tickers}</>
                              )}
                              {n.gpt_note ? ` · ${n.gpt_note}` : ''}
                            </div>
                          )}
                        </li>
                      );
                    })}
                  </ul>
                </div>
              ))}
          </div>
        )}
        {dirLoading && <p className="muted">Загрузка направления...</p>}
      </div>

      <div className="panel">
        <h2>🗑 Корзина: все новости → прогон GPT
          <span style={{ float: 'right' }}>
            <button className="primary" style={{ padding: '2px 10px' }}
                    title="ЕДИНСТВЕННАЯ GPT-кнопка: отправить GPT все ещё не разобранные новости пула (без повторов). По каждой GPT сам определяет ТИКЕР(ы) MOEX и знак (+/−/0/ПУСТО). Привязанные уходят в «Направление» и в автопилот; пустые стираются из ленты и памяти. Кроме кнопки — авто-прогон каждые 3 часа."
                    onClick={askGptTickers} disabled={gptTickBusy}>
              {gptTickBusy ? '🧠 GPT разбирает свежие новости…' : '🧠 Разобрать свежие новости'}
            </button>
          </span>
        </h2>
        <p className="muted" style={{ marginTop: 0, fontSize: 12 }}>
          Пул-накопитель: сюда стекают свежие новости всех лент; раз в 3 часа
          (или кнопкой) они прогоняются через GPT — размеченные уходят в блок
          «Направление», мусор стирается. После прогона пул копится заново.
        </p>
        {gptTickBusy && (
          <p className="muted" style={{ fontSize: 13 }}>
            🧠 Отправляю GPT свежие новости пула — по каждой он определит тикеры
            и знак, пустые сотру из ленты. До нескольких минут…
          </p>
        )}
        {gptTick !== null && (
          <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                        padding: '10px 14px', marginBottom: 10 }}>
            <b>📈 На какие тикеры влияют новости — разметка GPT за 24 ч</b>
            <span className="muted" style={{ marginLeft: 8, fontSize: 12 }}>
              в GPT ушло новых: {gptTick.sent}, размечено: {gptTick.classified},
              {' '}мусора стёрто из ленты и памяти: {gptTick.purged}
            </span>
            {gptTick.rows.length === 0 && (
              <p className="muted" style={{ fontSize: 13 }}>
                Разметки за сутки ещё нет — запусти прогон ещё раз через пару минут.
              </p>
            )}
            {gptTick.rows.map((r) => {
              const col = r.dir === 'up' ? '#2e9e5b'
                : r.dir === 'down' ? '#d64545' : 'var(--muted, #888)';
              const arrow = r.dir === 'up' ? '↑' : r.dir === 'down' ? '↓' : '•';
              const bar = '●'.repeat(r.strength) + '○'.repeat(5 - r.strength);
              return (
                <div key={r.ticker}
                     style={{ display: 'flex', gap: 10, alignItems: 'baseline',
                              padding: '5px 0', borderBottom: '1px dashed var(--border)',
                              fontSize: 13 }}>
                  <span style={{ color: col, fontWeight: 700, fontSize: 15,
                                 width: 16, textAlign: 'center' }}>{arrow}</span>
                  <b style={{ minWidth: 60 }}>{r.ticker}</b>
                  <span style={{ color: col, letterSpacing: 1, fontSize: 11,
                                 minWidth: 60 }}>{bar}</span>
                  <span className="muted" style={{ fontSize: 11,
                                                   whiteSpace: 'nowrap' }}>
                    {r.pos > 0 ? `▲${r.pos} ` : ''}{r.neg > 0 ? `▼${r.neg} ` : ''}
                    ({r.news} нов.)
                  </span>
                  <span style={{ flex: 1, minWidth: 0 }}>{r.note}</span>
                </div>
              );
            })}
          </div>
        )}
        <div className="row">
          <button className="secondary" onClick={load}
                  title="Загрузить свежие новости всех лент, сгруппированные блоками по источникам">Обновить</button>
          <input
            placeholder="дайджест по тикеру, напр. SBER"
            value={ticker}
            onChange={(e) => setTicker(e.target.value)}
            onKeyDown={(e) => { if (e.key === 'Enter') loadDigest(); }}
          />
          <button className="primary" onClick={loadDigest} disabled={digestLoading}
                  title="Собрать новости по введённому тикеру за 24 часа: общий тон (−2…+2) и список событий с типом привязки — компания / отрасль / макро.">
            {digestLoading ? 'Сбор...' : 'Дайджест за 24ч'}
          </button>
        </div>
        {digest && (
          <div style={{ marginTop: 12 }}>
            <p>
              <b>{digest.ticker}</b> — фон: <span className={toneClass(digest.tone)}>{toneLabel(digest.tone)}</span>
            </p>
            <pre style={{ whiteSpace: 'pre-wrap', fontFamily: 'inherit', margin: 0 }}>{digest.digest}</pre>
          </div>
        )}
        {loading ? <p className="muted">Загрузка...</p> : (
          groupBy(items, (n) => n.source).map(([source, news]) => (
            <div key={source} style={{ marginBottom: 14 }}>
              <h3 style={{ margin: '10px 0 4px', fontSize: 14 }}>
                {source} <span className="muted">({news.length})</span>
              </h3>
              <ul className="news-list">
                {news.map((n, i) => (
                  <li key={i}>
                    <a href={n.link} target="_blank" rel="noreferrer">{n.title}</a>
                    {n.gpt_sentiment && (
                      <div className="news-meta"
                           title={`Вердикт GPT${n.gpt_note ? `: ${n.gpt_note}` : ''}`}>
                        {n.gpt_sentiment === 'pos' ? '🟢 положительно'
                          : n.gpt_sentiment === 'neg' ? '🔴 отрицательно'
                          : n.gpt_sentiment === 'empty' ? '🗑 пустая' : '⚪ нейтрально'}
                        {n.gpt_tickers && n.gpt_tickers !== '-' && (
                          <> → {n.gpt_tickers}</>
                        )}
                        {n.gpt_note ? ` · ${n.gpt_note}` : ''}
                      </div>
                    )}
                    <div className="news-meta">{fmtTs(n.ts)}</div>
                  </li>
                ))}
              </ul>
            </div>
          ))
        )}
      </div>
    </>
  );
}
