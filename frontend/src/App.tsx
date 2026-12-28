import { useEffect, useState } from 'react';
import { api } from './api';
import Dashboard from './pages/Dashboard';
import News from './pages/News';
import Settings from './pages/Settings';

type Tab = 'dashboard' | 'news' | 'settings';
type Theme = 'dark' | 'dim' | 'ozon';

const TABS: { id: Tab; label: string; title: string }[] = [
  { id: 'dashboard', label: 'Анализ', title: 'Главная рабочая вкладка: график, кнопки КУПИТЬ/ДЕРЖАТЬ/ПРОДАТЬ с разбором модели, портфель, подборка, автопилот, сделки, аналитика' },
  { id: 'news', label: 'Новости', title: 'Новости: влияние на твои позиции, разбор позиций моделью, направления (макро/нефтегаз/банки…) и все ленты блоками' },
  { id: 'settings', label: 'Настройки', title: 'Токен T-Invest, локальная LLM (Ollama) с выбором модели, встроенные промпты анализа, накопление данных и риск-лимиты' },
];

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

  useEffect(() => {
    document.documentElement.setAttribute('data-theme', theme);
    localStorage.setItem('ma-theme', theme);
  }, [theme]);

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
        <nav>
          {TABS.map((t) => (
            <button
              key={t.id}
              className={tab === t.id ? 'tab active' : 'tab'}
              title={t.title}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>
        <div className="theme-switch">
          {THEMES.map((t) => (
            <button key={t.id}
                    className={theme === t.id ? 'theme-btn active' : 'theme-btn'}
                    onClick={() => setTheme(t.id)} title={t.title}>
              {t.label}
            </button>
          ))}
          <button className="theme-btn stop"
                  onClick={stopApp} disabled={appStopping}
                  title={appStopping ? 'Приложение останавливается...' : 'Остановить приложение (бэкенд+фронтенд). Запуск обратно — ЗАПУСК.bat в папке проекта'}>
            {appStopping ? '⏹ Останавливаюсь...' : '⏹ Стоп'}
          </button>
        </div>
      </header>
      <main className="main">
        {tab === 'dashboard' && <Dashboard />}
        {tab === 'news' && <News />}
        {tab === 'settings' && <Settings />}
      </main>
    </div>
  );
}
