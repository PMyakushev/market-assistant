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
interface GptNewsResp {
  answer: string; count: number; tone: number; direction: string;
  keywords_added: string[]; keywords_all: string[];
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

  // GPT-разбор новостей: форма запроса → полный промпт → ответ + самообучение поиска
  const [gptQ, setGptQ] = useState('');
  const [gptResp, setGptResp] = useState<GptNewsResp | null>(null);
  const [gptLoading, setGptLoading] = useState(false);
  const [gptKw, setGptKw] = useState<string[]>([]);
  const loadGptKw = (d: string) => {
    api.get<{ keywords: Record<string, string[]> }>('/api/news/gpt-keywords')
      .then((r) => setGptKw(r.keywords?.[d] || []))
      .catch(() => setGptKw([]));
  };
  useEffect(() => { loadGptKw(direction); }, [direction]);
  const askGpt = () => {
    setGptLoading(true); setGptResp(null); setError('');
    api.post<GptNewsResp>('/api/news/gpt-analyze',
                          { direction, question: gptQ.trim() })
      .then((r) => { setGptResp(r); setGptKw(r.keywords_all || []); })
      .catch((e) => setError((e as Error).message))
      .finally(() => setGptLoading(false));
  };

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

  // 🧠 Экспертное мнение GPT: «новости → что заденет на бирже» (31.12).
  // Сводим свежие деловые новости в компактный формат и просим GPT выдать
  // списком: новость → акции (со знаком) | валютные пары/сырьё | суть.
  const [gptImpact, setGptImpact] = useState<{ answer: string; followup: string } | null>(null);
  const [gptImpactBusy, setGptImpactBusy] = useState(false);
  const askGptImpact = () => {
    setGptImpactBusy(true); setGptImpact(null); setError('');
    api.post<{ ok: boolean; answer?: string; followup?: string;
                error?: string; count?: number }>('/api/news/gpt-impact')
      .then((r) => setGptImpact({
        answer: r.answer || r.error || 'пустой ответ GPT',
        followup: r.followup || '' }))
      .catch((e) => { setError((e as Error).message); setGptImpact(null); })
      .finally(() => setGptImpactBusy(false));
  };

  // 🧹 Прогон ВСЕХ новостей через GPT (владелец 31.12): каждой новости —
  // тикер(ы) и настроение (+/−/нейтрально), «ПУСТО» → убираем из ленты.
  const [gptClassifyBusy, setGptClassifyBusy] = useState(false);
  const [gptClassifyMsg, setGptClassifyMsg] = useState('');
  const runGptClassify = () => {
    setGptClassifyBusy(true); setGptClassifyMsg(''); setError('');
    api.post<{ ok: boolean; total?: number; classified?: number; empty?: number;
                error?: string }>('/api/news/gpt-classify')
      .then((r) => {
        if (r.ok) {
          setGptClassifyMsg(
            `Готово: GPT разметил ${r.classified} из ${r.total}, пустых убрано из ленты: ${r.empty}.`);
        } else setError(r.error || 'GPT не ответил');
      })
      .catch((e) => setError((e as Error).message))
      .finally(() => { setGptClassifyBusy(false); load(); });
  };

  // 📅 Итог дня через GPT (владелец 31.12): ВСЕ новости, накопленные за
  // день → GPT, обзор фактов + его мнение по всему дню.
  const [gptDay, setGptDay] = useState<{ count: number; answer: string } | null>(null);
  const [gptDayBusy, setGptDayBusy] = useState(false);
  const askGptDay = () => {
    setGptDayBusy(true); setGptDay(null); setError('');
    api.post<{ ok: boolean; count?: number; answer?: string; error?: string }>(
      '/api/news/gpt-day')
      .then((r) => {
        if (r.ok) setGptDay({ count: r.count ?? 0, answer: r.answer || '' });
        else setError(r.error || 'GPT не ответил');
      })
      .catch((e) => setError((e as Error).message))
      .finally(() => setGptDayBusy(false));
  };

  // 📈 Все новости → GPT → влияние на тикеры (владелец 31.12: «прям кнопка,
  // отправить все новости в GPT… влияние на тикеры, красные вниз, зелёные
  // вверх»; «одни и те же новости не выводились в GPT — один прогон кусок,
  // новый прогон — новый кусок»). В GPT уходит только неразмеченный кусок,
  // разметка пишется в базу, таблица собирается по всей разметке за 24 ч.
  type TickRow = { ticker: string; dir: 'up' | 'down' | 'flat';
                   strength: number; pos: number; neg: number;
                   news: number; note: string };
  const [gptTick, setGptTick] = useState<{ sent: number; classified: number;
                                           empty: number; rows: TickRow[] } | null>(null);
  const [gptTickBusy, setGptTickBusy] = useState(false);
  const askGptTickers = () => {
    setGptTickBusy(true); setGptTick(null); setError('');
    api.post<{ ok: boolean; sent?: number; classified?: number; empty?: number;
                rows?: TickRow[]; error?: string }>(
      '/api/news/gpt-tickers')
      .then((r) => {
        if (r.ok) setGptTick({ sent: r.sent ?? 0, classified: r.classified ?? 0,
                               empty: r.empty ?? 0, rows: r.rows || [] });
        else setError(r.error || 'GPT не ответил');
      })
      .catch((e) => setError((e as Error).message))
      .finally(() => setGptTickBusy(false));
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
              {reviewLoading ? '🤖 Модель думает…' : '🤖 Полный разбор моделью'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Пересчитать тон новостей за 24 ч и горячие слова по каждой открытой позиции (без LLM — мгновенно)"
                    onClick={loadImpact} disabled={impactLoading}>
              {impactLoading ? '…' : '↻'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Собрать свежие деловые новости (вес ≥3/10, до 25 штук) в компактный формат и спросить у GPT экспертное мнение списком: новость → затронутые акции (со знаком) | валютные пары/сырьё | почему. Занимает до пары минут — GPT печатает в своём окне."
                    onClick={askGptImpact} disabled={gptImpactBusy}>
              {gptImpactBusy ? '🧠 GPT читает новости…' : '🧠 На что влияют новости?'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Прогнать ВСЕ накопленные новости через GPT по одной: каждая получит тикер(ы), настроение (+/−/нейтрально) и суть; непривязанные («ПУСТО») исчезнут из ленты. Кроме кнопки — авто-прогон каждые 4 часа."
                    onClick={runGptClassify} disabled={gptClassifyBusy}>
              {gptClassifyBusy ? '🧹 GPT размечает все новости…' : '🧹 Прогнать все через GPT'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Отправить GPT ВСЕ свежие новости (только ещё не разобранные — без повторов) и получить влияние на тикеры: направление (↑ зелёный / ↓ красный), сила 1–5 и почему. Непривязанные новости уходят в мусорку. Разметка попадает и в подборку, и в автопилот. Печатает несколько минут."
                    onClick={askGptTickers} disabled={gptTickBusy}>
              {gptTickBusy ? '📈 GPT разбирает все новости…' : '📈 Все новости → тикеры ↑↓'}
            </button>
            <button className="secondary" style={{ padding: '2px 10px', marginRight: 6 }}
                    title="Отправить GPT ВСЕ новости, накопленные за сегодня, и получить обзор всего дня: факты, главное, его мнение и чего ждать завтра. Печатает несколько минут."
                    onClick={askGptDay} disabled={gptDayBusy}>
              {gptDayBusy ? '📅 GPT подводит итог дня…' : '📅 Итог дня через GPT'}
            </button>
          </span>
        </h2>
        <p className="muted" style={{ marginTop: 0, fontSize: 12 }}>
          По каждой открытой позиции: тон новостей за 24 ч и «горячие слова» —
          события, которые двигают цену. Привязка умная: новость ловится по
          названию компании, бренду и фамилии первого лица (полный вес), по
          отрасли («нефть упала» → всем нефтяникам, ≳ 60%) и по макро
          («ЦБ поднял ставку» → весь рынок, банкам ≳ 70%). Тревожные позиции —
          первыми. Наведи на слово — увидишь новость и тип привязки.
        </p>
        {gptImpactBusy && (
          <p className="muted" style={{ fontSize: 13 }}>
            🧠 Собираю свежие деловые новости и отправляю GPT списком — до пары минут…
          </p>
        )}
        {gptClassifyBusy && (
          <p className="muted" style={{ fontSize: 13 }}>
            🧹 Отправляю все свежие новости GPT по одной строке — размечу тикеры и
            настроение, пустые уберу. До нескольких минут…
          </p>
        )}
        {gptClassifyMsg && (
          <p className="badge ok" style={{ fontSize: 13, whiteSpace: 'normal' }}>
            {gptClassifyMsg}
          </p>
        )}
        {gptDayBusy && (
          <p className="muted" style={{ fontSize: 13 }}>
            📅 Отправляю GPT все новости за день — обзор и мнение по всему дню…
          </p>
        )}
        {gptDay !== null && (
          <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                        padding: '10px 14px', marginBottom: 10,
                        whiteSpace: 'pre-wrap', fontSize: 13, lineHeight: 1.5 }}>
            <b>📅 Итог дня от GPT ({gptDay.count} новостей)</b>
            {"\n"}
            {gptDay.answer}
          </div>
        )}
        {gptTickBusy && (
          <p className="muted" style={{ fontSize: 13 }}>
            📈 Отправляю GPT все новости за сутки — жду влияние на тикеры…
          </p>
        )}
        {gptTick !== null && (
          <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                        padding: '10px 14px', marginBottom: 10 }}>
            <b>📈 Влияние новостей на тикеры — разметка GPT за 24 ч</b>
            <span className="muted" style={{ marginLeft: 8, fontSize: 12 }}>
              в GPT ушло новых: {gptTick.sent}, размечено: {gptTick.classified},
              {' '}в мусорку: {gptTick.empty} (непривязанные из ленты убраны)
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
        {gptImpact !== null && (
          <>
            <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                          padding: '10px 14px', marginBottom: 10,
                          whiteSpace: 'pre-wrap', fontSize: 13, lineHeight: 1.5 }}>
              <b>🧠 Мнение GPT по новостям (открытый вопрос, без подсказок)</b>
              {"\n"}
              {gptImpact.answer}
            </div>
            {gptImpact.followup && (
              <div style={{ border: '1px dashed var(--border)', borderRadius: 8,
                            padding: '10px 14px', marginBottom: 10,
                            whiteSpace: 'pre-wrap', fontSize: 13, lineHeight: 1.5,
                            background: 'var(--bg-soft, rgba(127,127,127,.06))' }}>
                <b>🔁 Уточняющие вопросы, рождённые его же ответом</b>
                {"\n"}
                {gptImpact.followup}
              </div>
            )}
          </>
        )}
        {impact !== null && impact.length === 0 && (
          <p className="muted">Открытых позиций нет — влиять не на что.</p>
        )}
        {(impact ?? []).map((p) => (
          <div key={p.ticker}
               style={{ border: '1px solid var(--border)', borderRadius: 8,
                        padding: '8px 12px', marginBottom: 8 }}>
            <div>
              <b>{p.ticker}</b>
              <span className="muted" style={{ marginLeft: 6 }}>
                {p.lots} лот(ов) · PnL {p.pnl ?? '—'} ₽ · тон новостей {p.tone > 0 ? `+${p.tone}` : p.tone}
              </span>
            </div>
            <div style={{ margin: '4px 0' }}>{p.impact}</div>
            {!!p.hot_words.length && (
              <div>
                {p.hot_words.map((h, i) => (
                  <span key={i}
                        className={`badge ${h.tone > 0 ? 'ok' : 'block'}`}
                        style={{ marginRight: 4, fontSize: 11 }}
                        title={h.via && h.via !== 'company'
                      ? `${h.title} — привязка: ${h.via}`
                      : h.title}>
                    {h.via && h.via !== 'company' ? `≳ ` : ''}
                    {h.tone > 0 ? '+' : ''}{h.word} ({h.tone > 0 ? '+' : ''}{h.tone})
                  </span>
                ))}
              </div>
            )}
          </div>
        ))}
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

        {/* ===== GPT-разбор новостей: форма запроса → ответ → самообучение поиска ===== */}
        <div style={{ border: '1px solid var(--border)', borderRadius: 8,
                      padding: '10px 12px', margin: '12px 0 4px' }}>
          <b>🧠 GPT-разбор новостей</b>
          <p className="muted" style={{ fontSize: 12, margin: '4px 0 8px' }}>
            Соберём полный промпт (направление «{DIRECTION_LABELS[direction] ?? direction}»,
            фон, механика влияния, свежие заголовки + твой вопрос) и отправим платному GPT.
            Ответ запишется в обучающий журнал — локальная модель учится на разборах GPT.
            Ключевые слова, которые GPT подсветит, автоматически добавятся в поиск новостей.
          </p>
          <div className="row" style={{ flexWrap: 'wrap' }}>
            <input
              style={{ flex: 1, minWidth: 260 }}
              placeholder="свой вопрос, напр. «что ждёт рубль на неделе?» (можно пусто)"
              value={gptQ}
              onChange={(e) => setGptQ(e.target.value)}
              onKeyDown={(e) => { if (e.key === 'Enter' && !gptLoading) askGpt(); }}
            />
            <button className="primary" onClick={askGpt} disabled={gptLoading}
                    title="Полный промпт уйдёт платному GPT (через вкладку «🧠 GPT»); ответ появится здесь и в журнале обучения. До ~2 минут.">
              {gptLoading ? '🧠 GPT анализирует (до 2 мин)…' : '🧠 Анализ через GPT'}
            </button>
          </div>
          {!!gptKw.length && (
            <div style={{ marginTop: 6, fontSize: 12 }}>
              <span className="muted">Ключевые слова в поиске (добавил GPT): </span>
              {gptKw.map((w, i) => <span key={i} className="badge" style={{ marginRight: 4, fontSize: 11 }}>🏷 {w}</span>)}
            </div>
          )}
          {gptResp && (
            <div style={{ marginTop: 8, whiteSpace: 'pre-wrap', fontSize: 13,
                          background: 'var(--bg, rgba(127,127,127,.08))',
                          borderRadius: 8, padding: '8px 12px' }}>
              {gptResp.answer}
              {!!gptResp.keywords_added?.length && (
                <div style={{ marginTop: 8 }}>
                  <b style={{ fontSize: 12 }}>🆕 Новые слова в поиске: </b>
                  {gptResp.keywords_added.map((w, i) => (
                    <span key={i} className="badge ok" style={{ marginRight: 4, fontSize: 11 }}>{w}</span>
                  ))}
                </div>
              )}
            </div>
          )}
        </div>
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
              ? <p className="muted">Новостей по направлению за 24 ч нет</p>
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
                            {n.source} · {n.ts.slice(11, 16)}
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
        <h2>Все новости</h2>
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
                    <div className="news-meta">{n.ts.slice(11, 16)}</div>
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
