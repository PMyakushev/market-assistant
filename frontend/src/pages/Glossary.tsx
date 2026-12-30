import { useEffect, useState } from 'react';
import { api } from '../api';

type Item = { term: string; what: string; read: string };

/** 📖 Шпаргалка «для чайника»: что значит каждая цифра в анализе.
 *  Владелец 30.12: «я не так силен в математике — распиши, что цифра означает». */
export default function Glossary() {
  const [items, setItems] = useState<Item[]>([]);
  const [q, setQ] = useState('');

  useEffect(() => {
    api.get<{ items: Item[] }>('/api/glossary')
      .then((r) => setItems(r.items ?? [])).catch(() => {});
  }, []);

  const shown = items.filter((i) =>
    (i.term + i.what + i.read).toLowerCase().includes(q.toLowerCase()));

  return (
    <div className="panel">
      <h2>📖 Шпаргалка: что значит каждая цифра</h2>
      <p className="muted" style={{ fontSize: 13 }}>
        Каждая цифра из анализа — по-человечески: что это такое и как её читать.
        Эти же объяснения модель учитывает сама — они встроены в её промпт.
      </p>
      <input
        value={q}
        onChange={(e) => setQ(e.target.value)}
        placeholder="Поиск: например, ATR или EV…"
        style={{ width: '100%', maxWidth: 420, marginBottom: 12 }}
      />
      {!shown.length && !items.length && <p className="muted">Загружаю…</p>}
      {shown.map((i) => (
        <div key={i.term} style={{ borderTop: '1px solid var(--border)', padding: '10px 0' }}>
          <b style={{ fontSize: 14 }}>{i.term}</b>
          <div style={{ fontSize: 13, marginTop: 2 }}>{i.what}</div>
          <div style={{ fontSize: 13, marginTop: 4, color: 'var(--accent, #4da3ff)' }}>
            👉 {i.read}
          </div>
        </div>
      ))}
    </div>
  );
}
