import { useEffect, useState } from 'react';
import { api } from './api';
import Dashboard from './pages/Dashboard';
import News from './pages/News';
import Settings from './pages/Settings';
import AutoTrader from './pages/AutoTrader';
import GptAdvisorPage from './pages/GptAdvisor';
import TaxesPage from './pages/Taxes';
import Glossary from './pages/Glossary';
import MarketClock from './MarketClock';

type Tab = 'dashboard' | 'autotreader' | 'gpt' | 'news' | 'taxes' | 'settings' | 'glossary';
type Theme = 'dark' | 'dim' | 'ozon';

// ВЕРСИЯ НА ЭКРАНЕ (30.12, владелец: «я всё обновил, всё равно крутится»):
// по бейджу в шапке мгновенно видно, новая ли страница. Если бейдж не тот —
// Ctrl+F5 не помогло бы молча; значит фронтенд не перечитал код.
// 31.12 (владелец видел «v30.30.0» при бэкенде v30.31.1): константа вечно
// отставала — теперь версия берётся ЖИВАЯ из /api/health бэкенда
// («v30.31.1 (31.12 …)» → «v30.31.1 · 31.12»), константа — только фолбэк,
// если бэкенд ещё не поднялся.
const APP_VERSION = 'v30.31.1 · 31.12';

const TABS: { id: Tab; label: string; title: string }[] = [
  { id: 'dashboard', label: 'Анализ', title: 'Главная рабочая вкладка: график, кнопки КУПИТЬ/ДЕРЖАТЬ/ПРОДАТЬ с разбором модели, портфель, подборка, автопилот, сделки, аналитика' },
  { id: 'autotreader', label: '🤖 Автотрейдер', title: 'Отдельная вкладка автопилота: живой пульс (работает/стоит, когда следующий прогон), тумблеры (сохраняются между сессиями), журнал прогонов с причинами «почему не купил» и журнал сделок. Адрес: localhost:5174/autotreader — можно в закладки' },
  { id: 'gpt', label: '🧠 GPT', title: 'Прозрачность GPT-советника: статус подключения, живая лента «вопрос отправлен → ответ забран → разобран» и полный журнал вопросов-ответов. Адрес: localhost:5174/gpt' },
  { id: 'news', label: 'Новости', title: 'Новости одним циклом: пул копится → кнопка «Разобрать свежие новости» (или авто каждые 3 ч) → GPT определяет тикер и знак по каждой → мусор стирается из ленты и памяти → направления показывают только размеченное' },
  { id: 'taxes', label: '🧾 Налоги', title: 'НДФЛ с торговли: реализованная прибыль по годам, налог и «чистыми», калькулятор сделки. Автопилот вычитает налог из ожидаемой прибыли наравне с комиссией. Адрес: localhost:5174/taxes' },
  { id: 'settings', label: 'Настройки', title: 'Токен T-Invest, локальная LLM (Ollama) с выбором модели, встроенные промпты анализа, накопление данных, риск-лимиты и Git-синк журналов' },
  { id: 'glossary', label: '📖 Шпаргалка', title: 'Что значит каждая цифра в анализе — по-человечески: техскор, ATR, Хёрст, VWAP, EV, уверенность. Для тех, кто не силён в математике' },
];

// адрес вкладки: /autotreader, /news, /settings — deep link и закладки
const TAB_PATHS: Record<Tab, string> = {
  dashboard: '/', autotreader: '/autotreader', gpt: '/gpt', news: '/news',
  taxes: '/taxes', settings: '/settings', glossary: '/glossary',
};
const tabFromPath = (): Tab => {
  const p = window.location.pathname.replace(/\/+$/, '').toLowerCase();
  if (p.startsWith('/auto')) return 'autotreader';
  if (p.startsWith('/gpt')) return 'gpt';
  if (p.startsWith('/news')) return 'news';
  if (p.startsWith('/taxes')) return 'taxes';
  if (p.startsWith('/settings')) return 'settings';
  if (p.startsWith('/glossary')) return 'glossary';
  return 'dashboard';
};

const THEMES: { id: Theme; label: string; title: string }[] = [
  { id: 'dark', label: '🌙 Тёмная', title: 'Тёмная тема — комфортно вечером и ночью' },
  { id: 'dim', label: '🌤 Туманная', title: 'Мягкая светло-серо-голубая тема — без резкого белого' },
  { id: 'ozon', label: '🛒 Ozon', title: 'Светлая тема в фирменном стиле Ozon (синий #005bff)' },
];

export default function App() {
  const [tab, setTab] = useState<Tab>('dashboard');
  const [theme, setTheme] = useState<Theme>(() =>
    (localStorage.getItem('ma-theme') as Theme) || 'dark');
  const [appStopping, setAppStopping] = useState(false);
  // ВЕРСИЯ С ГИТА (30.12, владелец: «сверху отображается версия программы,
  // такой синхрон»): бейдж показывает последний коммит бэкенда с GitHub.
  // После «⤓ Обновить» (pull + самоперезапуск) хеш меняется — сразу видно,
  // что новая версия реально залита и работает.
  const [gitVer, setGitVer] = useState<string | null>(null);
  const [apiVer, setApiVer] = useState<string | null>(null);
  const [updBusy, setUpdBusy] = useState(false);
  const [updMsg, setUpdMsg] = useState('');

  useEffect(() => {
    const pullVer = () => api.get<{ last_commit?: string }>('/api/git/status')
      .then((r) => {
        const m = (r.last_commit || '').split(' ');
        setGitVer(m.length >= 4 ? `${m[0]} · ${m[1]} ${m[2]}` : null);
      })
      .catch(() => setGitVer(null));
    pullVer();
    const id = setInterval(pullVer, 30000);
    return () => clearInterval(id);
  }, []);

  // Живая версия бэкенда (31.12): /api/health → «v30.31.1 (31.12 …)»,
  // показываем «v30.31.1 · 31.12». Полетит вместе с «⤓ Обновить».
  useEffect(() => {
    const pullApiVer = () => api.get<{ version?: string }>('/api/health')
      .then((r) => {
        const v = r.version || '';
        const m = v.match(/^(v[\d.]+)\s*\((\d{2}\.\d{2})/);
        setApiVer(m ? `${m[1]} · ${m[2]}` : (v.split(' (')[0] || null));
      })
      .catch(() => setApiVer(null));
    pullApiVer();
    const id = setInterval(pullApiVer, 30000);
    return () => clearInterval(id);
  }, []);

  // Кнопка «⤓ Обновить»: git pull (код + журналы) и самоперезапуск бэкенда.
  // Батники больше не нужны — всё из шапки. Фронт vite перечитает сам.
  const updateApp = async () => {
    if (!window.confirm('Обновиться с GitHub и перезапустить бэкенд? '
      + 'Страница переподключится сама через несколько секунд.')) return;
    setUpdBusy(true); setUpdMsg('тяну гит и перезапускаю бэкенд…');
    try {
      const r = await api.post<{ message?: string }>('/api/git/pull-restart');
      setUpdMsg(r?.message || 'обновляюсь…');
      setTimeout(() => window.location.reload(), 8000);
    } catch (e) {
      setUpdMsg(`обновление: ${(e as Error).message}`);
      setUpdBusy(false);
    }
  };

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('ma-theme', theme);
  }, [theme]);

  // синхронизация вкладки с адресом: открытие localhost:5174/autotreader
  // сразу включает нужную вкладку; кнопки «назад/вперёд» работают
  useEffect(() => { setTab(tabFromPath()); }, []);
  useEffect(() => {
    const onPop = () => setTab(tabFromPath());
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);
  const go = (t: Tab) => {
    setTab(t);
    if (window.location.pathname !== TAB_PATHS[t]) {
      window.history.pushState({}, '', TAB_PATHS[t]);
    }
  };

  // Кнопка «Стоп» — аккуратно остановить приложение (бэкенд завершит процесс).
  // Запуск обратно — ЗАПУСК.bat в корне проекта.
  const stopApp = async () => {
    if (!window.confirm(
      'Остановить приложение? Бэкенд и фронтенд закроются (окно браузера останется, '
      + 'но данные отвечать перестанут). Запустить снова — ЗАПУСК.bat в папке проекта.')) return;
    setAppStopping(true);
    try { await api.post('/api/shutdown'); } catch { /* процесс уже гаснет */ }
  };

  return (
    <div className="app">
      <header className="header">
        <h1>Market Assistant</h1>
        <span className="muted" title="Версия — живая с бэкенда (/api/health); хеш и время — последний коммит с GitHub. Если после «⤓ Обновить» версия/хеш не поменялись — страница старая, жми Ctrl+F5"
              style={{ fontSize: 11, opacity: 0.7, whiteSpace: 'nowrap' }}>
          {apiVer || APP_VERSION}{gitVer ? ` · ${gitVer}` : ''}
        </span>
        <nav>
          {TABS.map((t) => (
            <button
              key={t.id}
              className={tab === t.id ? 'tab active' : 'tab'}
              title={t.title}
              onClick={() => go(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
        <MarketClock />
        <div className="theme-switch">
          {THEMES.map((t) => (
            <button key={t.id}
                    className={theme === t.id ? 'theme-btn active' : 'theme-btn'}
                    onClick={() => setTheme(t.id)} title={t.title}>
              {t.label}
            </button>
          ))}
          <button className="theme-btn" onClick={updateApp} disabled={updBusy}
                  title="⤓ ОБНОВИТЬ — забрать с GitHub свежий код и журналы и перезапустить бэкенд. Батники не нужны: всё из шапки. После обновления хеш версии в шапке меняется — значит новая версия работает. Страница переподключится сама.">
            {updBusy ? '⏳ обновляюсь…' : '⤓ Обновить'}
          </button>
          <button className="theme-btn stop"
                  onClick={stopApp} disabled={appStopping}
                  title={appStopping ? 'Приложение останавливается...' : 'Остановить приложение (бэкенд+фронтенд). Запуск обратно — ЗАПУСК.bat в папке проекта'}>
            {appStopping ? '⏹ Останавливаюсь...' : '⏹ Стоп'}
          </button>
        </div>
      </header>
      {updMsg && (
        <div className="muted" style={{ fontSize: 12, padding: '2px 16px' }}>{updMsg}</div>
      )}
      <main className="main">
        {tab === 'dashboard' && <Dashboard />}
        {tab === 'autotreader' && <AutoTrader />}
        {tab === 'gpt' && <GptAdvisorPage />}
        {tab === 'news' && <News />}
        {tab === 'taxes' && <TaxesPage />}
        {tab === 'glossary' && <Glossary />}
        {tab === 'settings' && <Settings />}
      </main>
    </div>
  );
}
