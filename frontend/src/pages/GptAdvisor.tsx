// Вкладка «🧠 GPT» — прозрачность работы платного советника (запрос владельца
// 28.12: «хочу видеть, что ответы GPT действительно забираются и анализируются»).
// Три блока: статус подключения, ЖИВАЯ лента событий (вопрос → ответ забран →
// разобран) и полный журнал вопросов-ответов (advisor_qa — он же учебник
// локальной модели).
import { useCallback, useEffect, useState } from 'react';
import { api } from '../api';

interface AdvStatus {
  available: boolean; browser_open: boolean; logged_in: boolean;
  error: string | null; weight: number; enabled: boolean;
}
interface Ev { ts: string; kind: string; text?: string; chars?: number; how?: string; }
interface Qa { ts: string; ticker: string; question: string; answer: string;
  verdict: string | null; confidence: number | null; }

const kindBadge = (k: string) => {
  if (k === 'ask') return { t: '❓ вопрос отправлен', c: 'hold' };
  if (k === 'answer') return { t: '✅ ответ забран', c: 'buy' };
  return { t: '⛔ ошибка', c: 'block' };
};
const verdictRu = (v: string | null) =>
  v === 'BUY' ? 'КУПИТЬ' : v === 'SELL' ? 'ПРОДАТЬ' : v === 'HOLD' ? 'ДЕРЖАТЬ' : '—';

export default function GptAdvisorPage() {
  const [st, setSt] = useState<AdvStatus | null>(null);
  const [evs, setEvs] = useState<Ev[]>([]);
  const [qa, setQa] = useState<Qa[]>([]);
  const [open, setOpen] = useState<number | null>(null); // какой ответ развёрнут
  const [busy, setBusy] = useState('');
  const [msg, setMsg] = useState('');
  const [err, setErr] = useState('');

  const reload = useCallback(async () => {
    try {
      const [s, e, q] = await Promise.all([
        api.get<AdvStatus>('/api/advisor/status'),
        api.get<{ items: Ev[] }>('/api/advisor/events'),
        api.get<{ items: Qa[] }>('/api/advisor/history?limit=200&full=1'),
      ]);
      setSt(s); setEvs(e.items || []); setQa(q.items || []);
    } catch (e2) { setErr((e2 as Error).message); }
  }, []);

  useEffect(() => { reload(); }, [reload]);
  // живая лента: статус и события обновляются каждые 3 с
  useEffect(() => {
    const id = setInterval(reload, 3000);
    return () => clearInterval(id);
  }, [reload]);

  const act = async (key: string, fn: () => Promise<unknown>, ok: string) => {
    setBusy(key); setErr(''); setMsg('');
    try { await fn(); setMsg(ok); await reload(); }
    catch (e2) { setErr((e2 as Error).message); }
    finally { setBusy(''); }
  };

  const connected = !!st?.logged_in;
  return (
    <div>
      {/* ===== Статус подключения ===== */}
      <div className="panel">
        <h2>🧠 Платный GPT-советник (getmerlin.in)</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Итоговое решение — <b>три равных голоса (1:1:1)</b>: ① математический
          анализ (тех-карта), ② ситуация на рынке и новости, ③ совет GPT —
          он видит оба пункта выше и решает, как быть. Каждый вопрос и ответ
          пишутся в журнал ниже — он же «учебник» для локальной модели.
        </p>
        <p style={{ marginTop: 4 }}>
          {st?.enabled ? '' : <span className="badge block">GPT_ADVISOR_ENABLED выключен в настройках. </span>}
          {connected
            ? <span className="badge buy">✅ Подключён и залогинен — отвечает на вопросы автопилота</span>
            : st?.browser_open
              ? <span className="badge hold">🪟 Окно открыто — войди в нём, затем нажми «Я вошёл»</span>
              : <span className="badge block">⚫ Не подключён</span>}
          {st?.error && <span className="badge block" style={{ marginLeft: 8 }}>ошибка: {st.error}</span>}
        </p>
        <div className="row" style={{ flexWrap: 'wrap' }}>
          {!connected && (
            <button className="primary" disabled={busy !== ''}
                    onClick={() => act('login', () => api.post('/api/advisor/login', {}),
                      'Окно GPT открывается (до минуты) — войди в нём, если спросит вход.')}>
              {busy === 'login' ? '⏳ открываю окно…' : '🔌 Подключить GPT'}
            </button>
          )}
          {!connected && st?.browser_open && (
            <button className="primary" disabled={busy !== ''}
                    onClick={() => act('confirm', () => api.post('/api/advisor/confirm', {}),
                      'Принято — GPT считается подключённым.')}>
              {busy === 'confirm' ? '…' : '✅ Я вошёл'}
            </button>
          )}
          {st?.browser_open && (
            <button className="secondary" disabled={busy !== ''}
                    onClick={() => act('stop', () => api.post('/api/advisor/stop', {}),
                      'Окно GPT закрыто.')}>
              {busy === 'stop' ? '…' : '⏹ Закрыть окно'}
            </button>
          )}
          <button className="secondary" disabled={busy !== ''}
                  onClick={() => act('probe', async () => {
                    const res = await api.post<{ answer?: string }>('/api/advisor/ask',
                      { ticker: 'SBER', action: 'HOLD', question: 'Проверка связи: ответь одной строкой «связь есть».' });
                    const ans = String(res?.answer || '');
                    if (ans.toLowerCase().includes('связь есть')) {
                      setMsg('Связь есть — GPT отвечает нормально.');
                    } else {
                      setErr(`GPT ответил мусором («${ans.slice(0, 60)}») — окно браузера показывает не чат. Проверь окно Merlin: вход слетел, капча или страница не прогрузилась. Нажми «Подключить GPT» и войди заново; ответ не будет использован.`);
                    }
                  }, '')}>
            {busy === 'probe' ? '⏳ жду ответ…' : '📡 Проверка связи'}
          </button>
        </div>
        {msg && <p className="muted" style={{ marginTop: 8 }}>{msg}</p>}
        {err && <p className="badge block" style={{ marginTop: 8 }}>{err}</p>}
      </div>

      {/* ===== Живая лента: забираются ли ответы прямо сейчас ===== */}
      <div className="panel">
        <h2>⚡ Что происходит с GPT прямо сейчас</h2>
        {!evs.length && <p className="muted">Событий ещё не было — задай вопрос или включи автоторговлю: каждый вопрос-ответ появится здесь в момент, когда он происходит.</p>}
        {evs.map((e, i) => {
          const b = kindBadge(e.kind);
          return (
            <div key={i} className="row" style={{ gap: 8, alignItems: 'baseline', marginTop: 4, flexWrap: 'wrap' }}>
              <b style={{ fontSize: 12, color: 'var(--muted)' }}>{e.ts}</b>
              <span className={`badge ${b.c}`}>{b.t}</span>
              {e.how && <span className="muted" style={{ fontSize: 12 }}>{e.how}</span>}
              {e.chars != null && <span className="muted" style={{ fontSize: 12 }}>{e.chars} символов</span>}
              {e.text && <span className="muted" style={{ fontSize: 12, flex: 1, minWidth: 200 }}
                               title={e.text}>«{e.text.length > 120 ? e.text.slice(0, 120) + '…' : e.text}»</span>}
            </div>
          );
        })}
      </div>

      {/* ===== Полный журнал вопросов-ответов ===== */}
      <div className="panel">
        <h2>📚 Журнал вопросов-ответов ({qa.length})</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Всё, что GPT ответил автопилоту и тебе. Вердикт и уверенность приложение
          вытаскивает из ответа и использует в решениях (60% веса) + учит на них локальную модель.
        </p>
        {!qa.length && <p className="muted">Журнал пуст — подключи GPT и задай вопрос (или включи автоторговлю).</p>}
        {qa.map((q, i) => {
          const isOpen = open === i;
          return (
            <div key={i} style={{ borderTop: i ? '1px solid var(--border)' : 'none', padding: '10px 0' }}>
              <div className="row" style={{ flexWrap: 'wrap', gap: 8, alignItems: 'center' }}>
                <b>{q.ticker || '—'}</b>
                <span className="muted" style={{ fontSize: 12 }}>{String(q.ts).replace('T', ' ').slice(0, 16)}</span>
                <span className={`badge ${q.verdict === 'BUY' ? 'buy' : q.verdict === 'SELL' ? 'sell' : 'hold'}`}>
                  {verdictRu(q.verdict)}{q.confidence != null ? ` · ${q.confidence}%` : ''}
                </span>
                {q.verdict == null && <span className="badge block">вердикт не разобран</span>}
                <button className="theme-btn" style={{ marginLeft: 'auto' }}
                        onClick={() => setOpen(isOpen ? null : i)}>
                  {isOpen ? '▲ свернуть' : '▼ весь ответ'}
                </button>
              </div>
              <p className="muted" style={{ fontSize: 12, margin: '6px 0 0', whiteSpace: 'pre-wrap' }}>
                <b style={{ color: 'var(--text)' }}>Вопрос:</b> {q.question.length > 300 && !isOpen
                  ? q.question.slice(0, 300) + '…' : q.question}
              </p>
              <p style={{ fontSize: 13, margin: '6px 0 0', whiteSpace: 'pre-wrap' }}>
                <b>Ответ GPT:</b> {isOpen ? q.answer
                  : q.answer.length > 220 ? q.answer.slice(0, 220) + '…' : q.answer}
              </p>
            </div>
          );
        })}
      </div>
    </div>
  );
}
