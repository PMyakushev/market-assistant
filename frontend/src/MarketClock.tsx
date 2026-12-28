// Часы биржи в шапке: живое время МСК + статус (открыта/перерыв/вечерняя/закрыта).
// Клик → выпадающий календарь текущего месяца: наводишь на день — видишь
// расписание торгов этого дня. Просьба владельца 28.12 («в заголовке страницы,
// выпадающий список с текущим месяцем, наводишь на день — получаешь время работы»).
//
// ЧЕСТНОЕ ОГРАНИЧЕНИЕ: производственный календарь Мосбиржи (праздники) не
// подтягивается — в праздничный будний день статус покажет «открыта».
import { useEffect, useMemo, useState } from 'react';

const MONTHS = ['январь', 'февраль', 'март', 'апрель', 'май', 'июнь',
  'июль', 'август', 'сентябрь', 'октябрь', 'ноябрь', 'декабрь'];

// Расписание торгов акциями Мосбиржи для одного дня недели (0=пн … 6=вс)
function dayHours(wd: number): string {
  if (wd >= 5) return 'Выходной — биржа закрыта (сб/вс).';
  return 'Торговый день: открывающий аукцион 09:50, основная сессия 10:00–18:40 МСК, '
    + 'вечерняя сессия 19:05–23:50 МСК (акции).';
}

function status(hm: number, wd: number): { dot: string; text: string } {
  if (wd >= 5) return { dot: '🔴', text: 'выходной — закрыта' };
  if (hm >= 950 && hm < 1000) return { dot: '🟡', text: 'открывающий аукцион' };
  if (hm >= 1000 && hm < 1840) return { dot: '🟢', text: 'открыта — основная сессия' };
  if (hm >= 1840 && hm < 1905) return { dot: '🟡', text: 'перерыв между сессиями' };
  if (hm >= 1905 && hm < 2350) return { dot: '🌆', text: 'вечерняя сессия' };
  return { dot: '🔴', text: hm < 950 ? 'закрыта — до открытия' : 'закрыта — ночь' };
}

// Текущее время МСК без зависимости от часового пояса ПК
function msk(): { wd: number; hm: number; y: number; m: number; d: number; clock: string } {
  const parts = new Intl.DateTimeFormat('ru-RU', {
    timeZone: 'Europe/Moscow', hour12: false,
    year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', weekday: 'short',
  }).formatToParts(new Date());
  const g = (t: string) => parts.find((x) => x.type === t)?.value || '';
  const wdMap: Record<string, number> = {
    пн: 0, вт: 1, ср: 2, чт: 3, пт: 4, сб: 5, вс: 6,
  };
  return {
    wd: wdMap[g('weekday')] ?? 0,
    hm: Number(g('hour')) * 100 + Number(g('minute')),
    y: Number(g('year')), m: Number(g('month')), d: Number(g('day')),
    clock: `${g('hour')}:${g('minute')}`,
  };
}

// день недели (0=пн) конкретной даты
const wdOf = (y: number, m: number, d: number): number =>
  (new Date(Date.UTC(y, m - 1, d)).getUTCDay() + 6) % 7;

export default function MarketClock() {
  const [t, setT] = useState(msk);
  const [open, setOpen] = useState(false);
  const [sel, setSel] = useState<{ d: number; wd: number } | null>(null);
  // просматриваемый месяц календаря (по умолчанию — текущий МСК)
  const [view, setView] = useState({ y: t.y, m: t.m });

  useEffect(() => {
    const id = setInterval(() => setT(msk()), 15000);
    return () => clearInterval(id);
  }, []);
  useEffect(() => { setView({ y: t.y, m: t.m }); }, [t.y, t.m]);

  const s = status(t.hm, t.wd);
  const grid = useMemo(() => {
    const days = new Date(Date.UTC(view.y, view.m, 0)).getUTCDate(); // дней в месяце
    const offset = wdOf(view.y, view.m, 1);                          // пустых клеток до 1-го
    return { days, offset };
  }, [view]);

  const detail = sel
    ? `${sel.d} ${MONTHS[view.m - 1]}: ${dayHours(sel.wd)}`
    : `Сегодня, ${t.d} ${MONTHS[view.m - 1]}: ${dayHours(t.wd)}`;

  return (
    <div style={{ position: 'relative', marginRight: 10 }}>
      <button className="theme-btn" onClick={() => setOpen(!open)}
              title="Время МСК и расписание Мосбиржи. Клик — календарь месяца: наведи на день, чтобы увидеть часы торгов. В праздники по производственному календарю статус может не совпадать.">
        {s.dot} {t.clock} МСК · {s.text}
      </button>
      {open && (
        <div style={{ position: 'absolute', right: 0, top: 'calc(100% + 6px)', zIndex: 50,
                      background: 'var(--panel, #1c1f26)', border: '1px solid var(--border)',
                      borderRadius: 10, padding: '10px 12px', minWidth: 300, boxShadow: '0 8px 24px rgba(0,0,0,.35)' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, marginBottom: 6 }}>
            <button className="theme-btn" style={{ padding: '0 8px' }}
                    onClick={() => setView(view.m === 1 ? { y: view.y - 1, m: 12 } : { ...view, m: view.m - 1 })}>‹</button>
            <b style={{ flex: 1, textAlign: 'center' }}>{MONTHS[view.m - 1]} {view.y}</b>
            <button className="theme-btn" style={{ padding: '0 8px' }}
                    onClick={() => setView(view.m === 12 ? { y: view.y + 1, m: 1 } : { ...view, m: view.m + 1 })}>›</button>
          </div>
          <div style={{ display: 'grid', gridTemplateColumns: 'repeat(7, 1fr)', gap: 2, textAlign: 'center' }}>
            {['пн', 'вт', 'ср', 'чт', 'пт', 'сб', 'вс'].map((w) => (
              <div key={w} className="muted" style={{ fontSize: 11 }}>{w}</div>
            ))}
            {Array.from({ length: grid.offset }).map((_, i) => <div key={`e${i}`} />)}
            {Array.from({ length: grid.days }, (_, i) => i + 1).map((d) => {
              const wd = wdOf(view.y, view.m, d);
              const isToday = d === t.d && view.m === t.m && view.y === t.y;
              const weekend = wd >= 5;
              return (
                <div key={d}
                     onMouseEnter={() => setSel({ d, wd })}
                     onMouseLeave={() => setSel(null)}
                     style={{
                       padding: '3px 0', fontSize: 12, borderRadius: 6, cursor: 'default',
                       background: isToday ? 'var(--accent, #2f81f7)' : weekend ? 'rgba(255,99,99,.12)' : 'transparent',
                       color: isToday ? '#fff' : weekend ? 'var(--red, #e5484d)' : 'inherit',
                       fontWeight: isToday ? 700 : 400,
                     }}>
                  {d}
                </div>
              );
            })}
          </div>
          <div className="muted" style={{ fontSize: 12, marginTop: 8, borderTop: '1px solid var(--border)', paddingTop: 6 }}>
            {detail}
          </div>
          <div className="muted" style={{ fontSize: 11, marginTop: 4 }}>
            Праздники по календарю Мосбиржи не учтены — в праздничный будний день статус может врать.
          </div>
        </div>
      )}
    </div>
  );
}
