import { useEffect, useState } from 'react';
import { api } from '../api';

interface TaxYear {
  year: string;
  sells: number;
  realized_pnl: number;
  tax: number;
  net_after_tax: number;
}

interface TaxData {
  years: TaxYear[];
  total: { realized_pnl: number; tax: number; net_after_tax: number };
  rate_note: string;
  current_rate: number;
}

interface Est {
  gain_rub: number;
  annual_base: number;
  rate: number;
  tax: number;
  net_after_tax: number;
}

export default function TaxesPage() {
  const [data, setData] = useState<TaxData | null>(null);
  const [est, setEst] = useState<Est | null>(null);
  const [gain, setGain] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const load = () => {
    api.get<TaxData>('/api/tax').then(setData).catch((e) => setError((e as Error).message));
  };
  useEffect(load, []);

  const estimate = async () => {
    const g = Number(gain.replace(',', '.'));
    if (!g) { setError('Введите сумму прибыли в рублях'); return; }
    setBusy(true); setError('');
    try {
      setEst(await api.post<Est>('/api/tax/estimate', { gain_rub: g }));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const money = (v: number | null | undefined) =>
    v == null ? '—' : `${v.toLocaleString('ru-RU', { maximumFractionDigits: 2 })} ₽`;

  return (
    <>
      <div className="panel">
        <h2>🧾 Налоги (НДФЛ с торговли)</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          {data?.rate_note || 'Загрузка...'}
        </p>
        {data && data.total && (
          <div className="kv">
            <span className="k">Реализовано за всё время</span>
            <span>{money(data.total.realized_pnl)}</span>
            <span className="k">НДФЛ (оценка)</span>
            <span>{money(data.total.tax)}</span>
            <span className="k">Останется на руки</span>
            <span>{money(data.total.net_after_tax)}</span>
          </div>
        )}
        {data && data.years.length > 0 && (
          <table style={{ marginTop: 12, width: '100%' }}>
            <thead>
              <tr>
                <th>Год</th><th>Закрытых продаж</th><th>Реализованный PnL</th>
                <th>НДФЛ</th><th>Чистыми</th>
              </tr>
            </thead>
            <tbody>
              {data.years.map((y) => (
                <tr key={y.year}>
                  <td>{y.year}</td>
                  <td>{y.sells}</td>
                  <td style={{ color: y.realized_pnl >= 0 ? 'var(--ok, #4caf50)' : 'var(--err, #ff5252)' }}>
                    {money(y.realized_pnl)}
                  </td>
                  <td>{money(y.tax)}</td>
                  <td>{money(y.net_after_tax)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        {data && data.years.length === 0 && (
          <p className="muted">Закрытых продаж пока нет — налог начислять не с чего.</p>
        )}
        <p className="muted" style={{ marginTop: 10 }}>
          Прибыль считается по журналам приложения: продажа против средней цены
          покупки. Прогрессия: 13% до 2.4 млн ₽ прибыли в год, далее 15/18/20/22%.
          Удерживает сам брокер — вкладка показывает, сколько останется на руки
          и сколько налога уже «сидит» в результате.
        </p>
      </div>

      <div className="panel">
        <h2>Калькулятор сделки: сколько останется после налога</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Введите ожидаемую прибыль сделки — покажет НДФЛ и чистыми.
          Автопилот уже считает так же: чистый ход = апсайд − две комиссии − НДФЛ
          (см. profit_score в журнале автоторговли).
        </p>
        <div className="row">
          <input
            className="grow"
            placeholder="Ожидаемая прибыль, ₽ (например 500)"
            value={gain}
            onChange={(e) => setGain(e.target.value)}
          />
          <button className="primary" onClick={estimate} disabled={busy}>
            {busy ? 'Считаю...' : 'Рассчитать'}
          </button>
        </div>
        {est && (
          <div className="kv" style={{ marginTop: 10 }}>
            <span className="k">Прибыль</span><span>{money(est.gain_rub)}</span>
            <span className="k">Ставка</span><span>{Math.round(est.rate * 100)}%</span>
            <span className="k">НДФЛ</span><span>−{money(est.tax)}</span>
            <span className="k">Чистыми</span><span><b>{money(est.net_after_tax)}</b></span>
            <span className="k">Учтено уже заработанного в этом году</span>
            <span>{money(est.annual_base)}</span>
          </div>
        )}
      </div>
      {error && <div className="error">{error}</div>}
    </>
  );
}
