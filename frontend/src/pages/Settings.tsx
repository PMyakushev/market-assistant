import { useEffect, useRef, useState } from 'react';
import { api, AdvisorAnswer, AdvisorStatus, Settings } from '../api';

interface CollectStatus {
  interval_min: number;
  watchlist: string[];
  collecting_now: boolean;
  last_run: string | null;
  runs: number;
  last_stats: Record<string, number>;
  db: { candles: number; news: number; deals: number };
  market_candles?: { tickers: number; rows: number; last_date: string };
}

interface BackfillStatus {
  running: boolean; total: number; done: number; candles: number;
  failed: number; current: string; started: string; finished: string;
  errors?: string[]; skipped_done?: number;
}

interface Stats {
  decisions: number;
  evaluated: number;
  wins: number;
  losses: number;
  win_rate: number | null;
  avg_pnl_percent: number | null;
}

interface GitStatus {
  ok: boolean;
  repo_dir?: string;
  branch?: string;
  ahead?: number | null;
  behind?: number | null;
  last_commit?: string;
  dirty?: string[];
  error?: string;
}

// MAX «от своего имени» (PyMax): состояние канала
interface MaxUserStatus {
  installed: boolean;
  phone_set: boolean;
  session: boolean;
  self_chat_id?: number | null;
  enabled: boolean;
  journal_hours: number;
}

// Счета токена T-Invest (касса считалась не с того счёта — урок 31.12)
interface TAccount {
  id: string;
  type: string;
  name: string;
}

export default function SettingsPage() {
  const [settings, setSettings] = useState<Settings | null>(null);
  const [collect, setCollect] = useState<CollectStatus | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [backfill, setBackfill] = useState<BackfillStatus | null>(null);
  // Git-синк: журналы автоторговли едут через GitHub между ПК
  const [gitSt, setGitSt] = useState<GitStatus | null>(null);
  const [gitLog, setGitLog] = useState('');
  const [token, setToken] = useState('');
  const [ollamaUrl, setOllamaUrl] = useState('');
  const [llmModel, setLlmModel] = useState('');
  const [llmEngine, setLlmEngine] = useState('ollama');
  // 31.12 (владелец: «грузи на 70% — чтобы решения принимались быстро»)
  const [llmCpuPercent, setLlmCpuPercent] = useState(70);
  const [llmKeepAliveMin, setLlmKeepAliveMin] = useState(30);
  const [claudeKey, setClaudeKey] = useState('');
  const [merlinLogin, setMerlinLogin] = useState('');
  const [merlinPassword, setMerlinPassword] = useState('');
  // MAX «от своего имени» (PyMax): телефон + журнал
  const [maxPhone, setMaxPhone] = useState('');
  // пароль двойной аутентификации MAX (если включён) — только в .env
  const [max2fa, setMax2fa] = useState('');
  const [maxUserSt, setMaxUserSt] = useState<MaxUserStatus | null>(null);
  // Счета T-Invest: закрепить правильный (30049 и «другая сумма»)
  const [tAccounts, setTAccounts] = useState<TAccount[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [showToken, setShowToken] = useState(false);
  const [risk, setRisk] = useState({
    max_risk_per_trade_rub: 15000, max_issuer_percent: 20,
    daily_max_loss_percent: 3, min_confidence: 75, min_risk_reward: 1.5,
  });
  const [message, setMessage] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState('');
  // Платный GPT-советник: подключение + подтверждение входа + свободный вопрос
  const [gptSt, setGptSt] = useState<AdvisorStatus | null>(null);
  const [gptQ, setGptQ] = useState('');
  const [gptAns, setGptAns] = useState<AdvisorAnswer | null>(null);

  const loadGpt = () => {
    api.get<AdvisorStatus>('/api/advisor/status').then(setGptSt).catch(() => {});
  };

  useEffect(() => {
    api.get<Settings>('/api/settings').then((s) => {
      setSettings(s);
      setOllamaUrl(s.ollama_url);
      setLlmModel(s.llm_model);
      setLlmEngine(s.llm_engine || 'ollama');
      setLlmCpuPercent(s.llm_cpu_percent ?? 70);
      setLlmKeepAliveMin(s.llm_keep_alive_min ?? 30);
      setRisk({
        max_risk_per_trade_rub: s.max_risk_per_trade_rub,
        max_issuer_percent: s.max_issuer_percent,
        daily_max_loss_percent: s.daily_max_loss_percent,
        min_confidence: s.min_confidence,
        min_risk_reward: s.min_risk_reward,
      });
    }).catch((e) => setError((e as Error).message));
    api.get<CollectStatus>('/api/collect/status').then(setCollect).catch(() => {});
    api.get<Stats>('/api/stats').then(setStats).catch(() => {});
    loadModels();
    loadGpt();
    loadGit();
  }, []);

  // ===== Git-синк: статус / пул / пуш =====
  const loadGit = () => {
    api.get<GitStatus>('/api/git/status').then(setGitSt).catch(() => {});
  };
  const gitPull = async () => {
    setBusy('git-pull'); setMessage(''); setError(''); setGitLog('');
    try {
      const r = await api.post<{ ok: boolean; log: string }>('/api/git/pull', {});
      setGitLog(r.log || 'готово');
      setMessage('Пул с гита выполнен — журналы и разборы обновлены.');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); loadGit(); }
  };
  const gitPush = async () => {
    setBusy('git-push'); setMessage(''); setError(''); setGitLog('');
    try {
      const r = await api.post<{ ok: boolean; log: string }>('/api/git/push', {});
      setGitLog(r.log || 'готово');
      setMessage('Пуш на гит выполнен — журналы автоторговли отправлены.');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); loadGit(); }
  };

  const loadModels = () => {
    api.get<{ ok: boolean; models: string[]; error?: string }>('/api/settings/llm-models')
      .then((r) => { setModels(r.models); if (!r.ok) setError(r.error ?? ''); })
      .catch(() => {});
  };

  const collectNow = async () => {
    setBusy('collect');
    try {
      await api.post('/api/collect/run');
      setCollect(await api.get<CollectStatus>('/api/collect/status'));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  // ===== Заливка истории 3 года по всей бирже (v30.9) =====
  const loadBackfill = () => {
    api.get<BackfillStatus>('/api/candles/backfill').then(setBackfill).catch(() => {});
  };
  const backfillStart = async () => {
    setBusy('backfill');
    try {
      await api.post('/api/candles/backfill/start');
      setMessage('Заливка истории запущена — идёт фоном, можно закрыть вкладку. Прогресс — в этой карточке.');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
      loadBackfill();
    }
  };
  const backfillStop = async () => {
    try { await api.post('/api/candles/backfill/stop'); } catch { /* уже стоит */ }
    loadBackfill();
  };
  useEffect(() => {
    loadBackfill();
    // пока заливка идёт — опрашиваем прогресс каждые 5 с
    const id = setInterval(() => {
      api.get<BackfillStatus>('/api/candles/backfill')
        .then((b) => { setBackfill(b); return b; })
        .catch(() => null);
    }, 5000);
    return () => clearInterval(id);
  }, []);

  const save = async () => {
    setBusy('save'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', {
        ollama_url: ollamaUrl, llm_model: llmModel,
        llm_engine: llmEngine,
        llm_cpu_percent: llmCpuPercent,
        llm_keep_alive_min: llmKeepAliveMin,
        anthropic_api_key: claudeKey || undefined,
        merlin_login: merlinLogin || undefined,
        merlin_password: merlinPassword || undefined,
      });
      setSettings(updated);
      setClaudeKey('');
      setMerlinLogin('');
      setMerlinPassword('');
      setMessage('Настройки LLM сохранены. Перезапуск не нужен.');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  const saveToken = async () => {
    if (!token.trim()) { setError('Введите токен'); return; }
    setBusy('token'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', {
        t_invest_token: token,
      });
      setSettings(updated);
      setToken('');
      setMessage('Токен заменён. Перезапуск не нужен — проверьте кнопкой «Проверить токен».');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  // Разрешить реальные ордера — предохранитель для ручника/автопилота/советов
  const saveRealOrders = async (on: boolean) => {
    if (on && !window.confirm(
      'Разрешить РЕАЛЬНЫЕ ордера на биржу? Приложение сможет отправлять заявки '
      + 'на твой счёт T-Invest: ручник в шапке, кнопка «Исполнить» на советах и '
      + 'автоторговля. Отключить можно в любой момент снятием галочки.\n\nПродолжить?')) return;
    setBusy('real'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', {
        allow_real_orders: on,
      });
      setSettings(updated);
      setMessage(on
        ? 'Реальные ордера разрешены — заявки идут на биржу. Требуется только для боевого счёта (DEMO/песочница работают и без галочки).'
        : 'Реальные ордера выключены — заявки блокируются предохранителем.');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  const saveRisk = async () => {
    setBusy('risk'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', risk);
      setSettings(updated);
      setMessage('Риск-лимиты сохранены и применены сразу (перезапуск не нужен).');
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  const test = async (which: 'ollama' | 'tinkoff' | 'max') => {
    setBusy(which); setError(''); setMessage('');
    try {
      const r = await api.post<Record<string, unknown>>(`/api/settings/test-${which}`);
      if (r.ok) {
        setMessage(which === 'ollama'
          ? `Ollama отвечает. Модели: ${(r.models as string[]).join(', ') || '(нет)'}`
          : which === 'max'
            ? `MAX отвечает: бот «${String(r.bot)}» — токен рабочий`
            : `T-Invest: ${r.instrument} — счёт боевой`);
        if (which === 'ollama') loadModels();
      } else {
        setError(String(r.error));
      }
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy('');
    }
  };

  // ===== MAX «от своего имени» (PyMax): сделки + журнал в свой чат/канал =====
  const maxUserRefresh = async () => {
    try {
      setMaxUserSt(await api.get<MaxUserStatus>('/api/settings/max-user-status'));
    } catch { /* бэкенд старой версии — просто не показываем блок статуса */ }
  };
  useEffect(() => { maxUserRefresh(); }, []);
  const maxUserSavePhone = async () => {
    setBusy('mu-phone'); setMessage(''); setError('');
    try {
      // телефон и пароль 2FA сохраняются одной кнопкой (пустой пароль не
      // затирает сохранённый — write-only)
      const updated = await api.post<Settings>('/api/settings', {
        max_user_phone: maxPhone.trim(),
        max_2fa_password: max2fa.trim() || undefined,
      });
      setSettings(updated); setMaxPhone(''); setMax2fa('');
      await maxUserRefresh();
      setMessage('Телефон (и пароль 2FA, если введён) сохранён. Если сессии ещё нет — нажми «Войти (SMS)».');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const maxUserToggle = async (on: boolean) => {
    setBusy('mu-toggle'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', { max_self_enabled: on });
      setSettings(updated);
      await maxUserRefresh();
      setMessage(on ? 'Уведомления «от своего имени» включены.' : 'Канал «от своего имени» выключен.');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const maxUserTest = async () => {
    setBusy('mu-test'); setMessage(''); setError('');
    try {
      const r = await api.post<{ ok: boolean; error?: string }>('/api/settings/test-max-user', {});
      if (r.ok) setMessage('Тест отправлен от твоего имени — гляди в MAX.');
      else setError(r.error || 'Не удалось отправить');
      await maxUserRefresh();
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const maxUserJournal = async (hours: number) => {
    setBusy('mu-journal'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', { max_journal_hours: hours });
      setSettings(updated);
      await maxUserRefresh();
      setMessage(hours > 0 ? `Журнал в MAX будет приходить раз в ${hours} ч.` : 'Журнал в MAX выключен (события сделок остаются).');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };

  // --- Вход через приложение (31.12, вместо МАКС_ВХОД.bat): телефон → SMS → код здесь же ---
  // 31.12 вечер («код из смс сразу окно для 2аф»): статус «2fa» = MAX запросил
  // пароль двойной аутентификации — поле пароля в этом же окне.
  type MaxLoginSt = { status: 'idle' | 'connecting' | 'sms' | '2fa' | 'ok' | 'error'; phone?: string; error?: string; chat_id?: number | null };
  const [maxLogin, setMaxLogin] = useState<MaxLoginSt | null>(null);
  const [maxCode, setMaxCode] = useState('');
  const [max2faLogin, setMax2faLogin] = useState('');
  // ошибка входа показывается ПРЯМО ЗДЕСЬ, в панели MAX: владелец смотрит на
  // панель, а не наверх страницы («нажимаю — ничего не происходит», 31.12)
  const [maxLoginMsg, setMaxLoginMsg] = useState('');

  const loginErrText = (e: unknown): string => {
    const m = (e as Error).message || String(e);
    return /404|Not Found/i.test(m)
      ? 'Бэкенд ещё старый — нажми «⤓ Обновить» в шапке, подожди 5 секунд и попробуй снова.'
      : m;
  };
  const maxLoginPoll = async () => {
    try { setMaxLogin(await api.get<MaxLoginSt>('/api/settings/max-user-login')); } catch { /* старый бэкенд */ }
  };
  // код уже отправляли в этот вход? MAX переспрашивает код только когда
  // отклонил введённый; первое «sms» после «Войти» — обычное ожидание SMS,
  // и вешать на него «код не подошёл» нельзя (владелец 31.12: пугает)
  const codeSubmitted = useRef(false);
  useEffect(() => {
    // статус входа подтягиваем СРАЗУ при открытии Настроек: если вход уже
    // идёт (владелец перезагрузил страницу), поле кода появляется без
    // повторного «Войти (SMS)» — тот отвечает «вход уже идёт»
    maxLoginPoll();
  }, []);
  useEffect(() => {
    if (maxLogin && (maxLogin.status === 'connecting' || maxLogin.status === 'sms' || maxLogin.status === '2fa')) {
      // MAX отклонил введённый код и переспросил → чистим поле под новый
      if (maxLogin.status === 'sms') {
        setMaxCode('');
        setMaxLoginMsg(codeSubmitted.current
          ? '❌ Код не подошёл — введи код из САМОЙ СВЕЖЕЙ SMS.'
          : '📱 Ждём SMS с кодом — введи его в поле ниже.');
        codeSubmitted.current = false;
      }
      if (maxLogin.status === '2fa') {
        setMax2faLogin('');
        setMaxLoginMsg('🔒 Аккаунт MAX защищён паролем (2FA) — введи его в поле ниже.');
      }
      const id = setInterval(maxLoginPoll, 2000);
      return () => clearInterval(id);
    }
    if (maxLogin?.status === 'ok') {
      setMaxCode('');
      setMax2faLogin('');
      setMaxLoginMsg('');
      maxUserRefresh();
      setMessage('MAX подключён прямо из приложения — МАКС_ВХОД.bat больше не нужен.');
    }
  }, [maxLogin?.status]);

  const maxLoginStart = async () => {
    setBusy('mu-login'); setMessage(''); setError(''); setMaxLoginMsg('');
    try {
      // пустое поле = берём сохранённый телефон (бэкенд подставит сам)
      const r = await api.post<{ ok: boolean; error?: string }>(
        '/api/settings/max-user-login/start', { phone: maxPhone.trim() });
      if (r.ok) {
        setMaxLogin({ status: 'connecting' });
        setMaxLoginMsg('📱 SMS с кодом отправлена — введи код в поле ниже.');
      } else {
        setMaxLoginMsg(r.error || 'Не удалось запустить вход');
        setError(r.error || 'Не удалось запустить вход');
        // «вход уже идёт» — подтянуть реальный статус, чтобы ПОЛЕ КОДА
        // появилось (владелец жаловался: «а куда вводить — нету»)
        maxLoginPoll();
      }
    } catch (e) {
      setMaxLoginMsg(loginErrText(e));
      setError(loginErrText(e));
    } finally { setBusy(''); }
  };
  const maxLoginSubmit = async () => {
    setBusy('mu-code'); setMessage(''); setError(''); setMaxLoginMsg('');
    try {
      const r = await api.post<{ ok: boolean; error?: string }>(
        '/api/settings/max-user-login/code', { code: maxCode.trim() });
      if (r.ok) {
        setMaxLoginMsg('✓ Код принят — жду подтверждения MAX…');
        codeSubmitted.current = true;
      }
      else { setMaxLoginMsg(r.error || 'Код не принят'); setError(r.error || 'Код не принят'); }
    } catch (e) {
      setMaxLoginMsg(loginErrText(e));
      setError(loginErrText(e));
    } finally { setBusy(''); }
  };
  // пароль 2FA: MAX запросил его сам (статус «2fa») → ввод из окна
  const maxLoginSubmit2fa = async () => {
    setBusy('mu-2fa'); setMessage(''); setError(''); setMaxLoginMsg('');
    try {
      const r = await api.post<{ ok: boolean; error?: string }>(
        '/api/settings/max-user-login/password', { password: max2faLogin });
      if (r.ok) {
        setMaxLoginMsg('✓ Пароль 2FA принят — жду подтверждения MAX…');
      }
      else { setMaxLoginMsg(r.error || 'Пароль 2FA не принят'); setError(r.error || 'Пароль 2FA не принят'); }
    } catch (e) {
      setMaxLoginMsg(loginErrText(e));
      setError(loginErrText(e));
    } finally { setBusy(''); }
  };

  // ===== Счета токена T-Invest: закрепить правильный =====
  const loadTAccounts = async () => {
    setBusy('t-accounts'); setMessage(''); setError('');
    try {
      const r = await api.get<{ ok: boolean; accounts?: TAccount[]; error?: string }>(
        '/api/settings/tinkoff-accounts');
      if (r.ok && r.accounts) {
        setTAccounts(r.accounts);
        setMessage(`Счетов у токена: ${r.accounts.length}. Если касса в приложении не сходится — закрепи тот, что видишь в Т-Инвестициях.`);
      } else setError(r.error || 'Не удалось получить счета');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const pickAccount = async (id: string) => {
    setBusy('t-pick'); setMessage(''); setError('');
    try {
      const updated = await api.post<Settings>('/api/settings', { t_invest_account_id: id });
      setSettings(updated); setTAccounts([]);
      setMessage(id ? `Счёт закреплён (${id}): касса, позиции и ордера теперь строго по нему.` : 'Закрепление снято — снова берётся первый счёт токена.');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };

  // ===== Платный GPT: подключение, «Я вошёл», свободный вопрос =====
  const gptConnect = async () => {
    setBusy('gpt-connect'); setError(''); setGptAns(null);
    try {
      const st = await api.post<AdvisorStatus>('/api/advisor/login');
      setGptSt(st);
      if (!st.logged_in) {
        setMessage('Открываю окно Chrome с GPT (5–30 с, Cloudflare проверяет)… '
          + 'Войди в нём (подписка Merlin), затем нажми «✅ Я вошёл». '
          + 'Окно можно оставить открытым — сессия сохранится.');
      }
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const gptConfirm = async () => {
    setBusy('gpt-confirm'); setError('');
    try {
      const st = await api.post<AdvisorStatus>('/api/advisor/confirm');
      setGptSt(st);
      setMessage(st.logged_in
        ? '✅ GPT готов — можно спрашивать (кнопка «💬 Задать вопрос» ниже или на карточке анализа).'
        : (st.error || 'Вход не подтверждён — проверь окно браузера.'));
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const gptStop = async () => {
    setBusy('gpt-stop'); setError('');
    try {
      const st = await api.post<AdvisorStatus>('/api/advisor/stop');
      setGptSt(st);
      setMessage('Окно GPT закрыто. Следующий вопрос снова откроет его.');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  const gptAsk = async () => {
    if (!gptQ.trim()) { setError('Напиши вопрос для GPT'); return; }
    setBusy('gpt-ask'); setError(''); setGptAns(null);
    try {
      // свой вопрос — без привязки к бумаге/сделке; ответ всё равно идёт в обучалку
      const r = await api.post<AdvisorAnswer>('/api/advisor/ask', {
        ticker: 'ОБЩИЙ', action: 'HOLD', question: gptQ.trim(),
      });
      setGptAns(r);
      setGptQ('');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };
  // «Забрать ответ»: авто-ловушка не дождалась (GPT думал дольше таймаута) —
  // читаем последнюю реплику из окна руками; она всё равно падает в журнал
  const gptFetch = async () => {
    setBusy('gpt-fetch'); setError('');
    try {
      const r = await api.post<{ answer: string; verdict?: string | null;
        confidence?: number | null; saved: boolean }>(
        '/api/advisor/fetch-answer', {});
      setGptAns({
        ticker: 'ОБЩИЙ', action: 'HOLD', price: null,
        local: { verdict: null, confidence: null },
        gpt: { verdict: r.verdict ?? null, confidence: r.confidence ?? null },
        final: { verdict: r.verdict ?? null, confidence: r.confidence ?? null, agreement: null },
        question: '', answer: r.answer, source: 'fetch',
      });
      setMessage(r.saved
        ? '📥 Ответ забран из окна GPT и сохранён в журнал мнений.'
        : '📥 Ответ забран из окна GPT (вердикт не распознан — в журнал не записан).');
    } catch (e) { setError((e as Error).message); }
    finally { setBusy(''); }
  };

  if (!settings) return <div className="panel">{error || 'Загрузка...'}</div>;

  return (
    <>
      <div className="panel">
        <h2>Токен T-Invest</h2>
        <p className="muted">
          Токен хранится в .env (в git не попадает). Чтобы заменить: введите новый
          токен и нажмите «Заменить токен» — перезапуск не нужен. Взять новый:
          T-Invest → Настройки → API-токены (tinkoffinvest token).
        </p>
        {settings.demo_mode && (
          <p className="badge demo" style={{ marginBottom: 10, display: 'inline-block' }}>
            Сейчас DEMO-режим: токена нет, свечи и портфель синтетические
          </p>
        )}
        <div className="row">
          <input
            type={showToken ? 'text' : 'password'}
            className="grow"
            placeholder={settings.tinkoff_token_set ? 'токен сохранён — введите новый, чтобы заменить' : 'токен T-Invest (tinkoffinvest token)'}
            value={token}
            onChange={(e) => setToken(e.target.value)}
          />
          <button className="secondary" title={showToken
            ? 'Спрятать токен за звёздочками (он остаётся сохранённым, скрытие — только визуальное)'
            : 'Показать токен в поле ввода открытым текстом — это личное приложение, маскировка не обязательна'}
                  onClick={() => setShowToken(!showToken)}>
            {showToken ? '🙈 Скрыть' : '👁 Показать'}
          </button>
          <button className="primary" onClick={saveToken} disabled={busy !== ''}
                  title="Сохранить введённый токен T-Invest в .env и применить сразу, без перезапуска. Старый токен перезапишется. Взять новый: Т-Банк → Настройки → API-токены.">
            {busy === 'token' ? 'Сохранение...' : 'Заменить токен'}
          </button>
          <button className="secondary" onClick={() => test('tinkoff')} disabled={busy !== ''}
                  title="Проверить токен: приложение отправит тестовый запрос в T-Invest API и покажет, что счёт боевой и токен рабочий. Токен не расходуется и не отправляется никуда кроме Т-Банка.">
            {busy === 'tinkoff' ? 'Проверка...' : 'Проверить токен'}
          </button>
        </div>
        {/* СЧЁТ ПО УМОЛЧАНИЮ (v30.23): если у токена несколько счетов, «первый»
            из GetAccounts может быть не тем, что ты видишь в приложении —
            кассы не сходились, ордера падали 30049 «Пользователь не найден» */}
        <div className="row" style={{ marginTop: 10, alignItems: 'center', flexWrap: 'wrap' }}>
          <button className="secondary" onClick={loadTAccounts} disabled={busy !== ''}
                  title="Показать все счета, к которым у токена есть доступ. Если в приложении Т-Инвестиций у тебя несколько счетов (брокерский, ИИС, копилка) — здесь видно, какой сейчас берётся по умолчанию.">
            {busy === 't-accounts' ? 'Запрашиваю счета…' : '📋 Мои счета в токене'}
          </button>
          {settings.t_invest_account_id
            ? <span className="badge ok">закреплён счёт: {settings.t_invest_account_id}</span>
            : <span className="muted" style={{ fontSize: 12 }}>счёт не закреплён — берётся первый из списка токена</span>}
        </div>
        {tAccounts.length > 0 && (
          <div style={{ marginTop: 8 }}>
            <p className="muted" style={{ margin: '4px 0', fontSize: 13 }}>
              Нажми на счёт, который видишь в приложении Т-Инвестиций — он станет
              основным для кассы, позиций и ордеров:
            </p>
            {tAccounts.map((a) => (
              <button key={a.id} className="secondary" style={{ display: 'block', width: '100%', textAlign: 'left', marginBottom: 6 }}
                      onClick={() => pickAccount(a.id)} disabled={busy !== ''}
                      title="Закрепить этот счёт (T_INVEST_ACCOUNT_ID в .env). Повторное нажатие после «снять закрепление» не нужно — выбери другой.">
                {a.name || a.type || 'счёт'} · {a.id}
              </button>
            ))}
            <button className="secondary" style={{ marginBottom: 6 }} onClick={() => pickAccount('')}
                    disabled={busy !== ''}
                    title="Убрать закрепление: вернуться к поведению по умолчанию (первый счёт из GetAccounts).">
              ↩ Снять закрепление (первый счёт токена)
            </button>
          </div>
        )}
        {/* РЕАЛЬНЫЕ ОРДЕРА: тот самый предохранитель, о котором спрашивает Автопилот */}
        <div className="row" style={{ marginTop: 10, alignItems: 'center' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: 8, cursor: 'pointer' }}
                 title="Разрешить отправку РЕАЛЬНЫХ заявок на биржу со счёта: ручник в шапке, кнопка «Исполнить» на советах и автоторговля. Пока галочка снята, заявки блокируются предохранителем и в журнале помечаются ⚠. В DEMO/песочнице галочка не нужна — там и так тренировочный счёт.">
            <input type="checkbox" checked={!!settings.allow_real_orders}
                   onChange={(e) => saveRealOrders(e.target.checked)}
                   disabled={busy === 'real'} />
            <b>Разрешить реальные ордера (ALLOW_REAL_ORDERS)</b>
          </label>
          <span className={`badge ${settings.allow_real_orders ? 'ok' : 'demo'}`}>
            {settings.allow_real_orders ? 'ВКЛ — заявки идут на биржу' : 'ВЫКЛ — только просмотр'}
          </span>
          {busy === 'real' && <span className="muted">сохраняю…</span>}
        </div>
        {settings.allow_real_orders && (
          <p className="muted" style={{ marginBottom: 0 }}>
            ⚠ Реальные деньги: покупка/продажа через приложение исполняется на твоём
            счёте T-Invest. Отключить можно в любой момент снятием галочки.
          </p>
        )}
      </div>

      <div className="panel">
        <h2>💬 MAX — уведомления о сделках
          {maxUserSt && (
            <span className={`badge ${maxUserSt.session && maxUserSt.enabled ? 'ok' : 'demo'}`} style={{ marginLeft: 10 }}>
              {maxUserSt.session
                ? (maxUserSt.enabled ? 'включено' : 'сессия есть, выключено')
                : 'нужен первый вход (SMS)'}
            </span>
          )}
        </h2>
        <p className="muted" style={{ marginTop: 0 }}>
          О каждой ФАКТИЧЕСКОЙ сделке (покупка/продажа с суммой и PnL) и журнал
          автопилота — в твой MAX <b>от твоего собственного имени</b> в канал
          «Traider». Вход — прямо здесь, без батников: телефон → код из SMS.
        </p>

        {/* ОТ СВОЕГО ИМЕНИ (v30.23, токен бота убран по решению владельца
            31.12 — PyMax-канал единственный) */}
        <div style={{ marginTop: 8 }}>
          <h3 style={{ margin: '0 0 6px' }}>Подключение (один раз) и журнал
            {maxUserSt && (
              <span className={`badge ${maxUserSt.session && maxUserSt.enabled ? 'ok' : 'demo'}`} style={{ marginLeft: 10 }}>
                {maxUserSt.session
                  ? (maxUserSt.enabled ? 'включено' : 'сессия есть, выключено')
                  : 'нужен первый вход (SMS)'}
              </span>
            )}
          </h3>
          <p className="muted" style={{ margin: '4px 0', fontSize: 13 }}>
            Сообщения будут приходить <b>от твоего собственного аккаунта</b> в твой
            канал (например «Traider») — без создания бота. Разница с ботом: тут
            ещё и <b>журнал автопилота раз в N часов</b>.
            <br /><b>Подключение (один раз), всё в этом окне:</b> сохрани телефон →
            нажми «Войти» → введи код из SMS. Дальше всё работает без кода.
            <br />⚠ PyMax — неофициальная библиотека: API MAX может измениться,
            теоретический риск для аккаунта. Всё выключается одной галочкой.
          </p>
          {/* вход через приложение: статус idle/connecting/sms/2fa/ok/error */}
          {(maxLoginMsg || (maxLogin && maxLogin.status !== 'idle' && maxLogin.status !== 'ok')) && (
            <div className="row" style={{ marginTop: 6, alignItems: 'center', flexWrap: 'wrap' }}>
              {maxLoginMsg && (
                <span style={{ color: 'var(--bad, #d64545)', fontSize: 13, fontWeight: 600 }}>{maxLoginMsg}</span>
              )}
              {maxLogin && maxLogin.status !== 'idle' && maxLogin.status !== 'ok' && (
                <>
                  <span className={`badge ${maxLogin.status === 'error' ? 'demo' : 'ok'}`}>
                    {maxLogin.status === 'connecting' ? 'подключаюсь…'
                      : maxLogin.status === 'sms' ? 'ждём код из SMS'
                      : maxLogin.status === '2fa' ? 'ждём пароль 2FA'
                      : `ошибка: ${maxLogin.error || '?'}`}
                  </span>
                  {(maxLogin.status === 'sms' || maxLogin.status === 'connecting') && (
                    <>
                      <input
                        type="text" style={{ maxWidth: 140 }} placeholder="код из SMS"
                        value={maxCode}
                        onChange={(e) => setMaxCode(e.target.value)}
                      />
                      <button className="primary" onClick={maxLoginSubmit} disabled={busy !== '' || !maxCode.trim()}>
                        {busy === 'mu-code' ? 'Отправляю...' : 'Подтвердить код'}
                      </button>
                    </>
                  )}
                  {maxLogin.status === '2fa' && (
                    <>
                      <input
                        type="password" style={{ maxWidth: 200 }} placeholder="пароль 2FA аккаунта MAX"
                        value={max2faLogin}
                        onChange={(e) => setMax2faLogin(e.target.value)}
                        title="В MAX включена двойная аутентификация: пароль аккаунта (не код из SMS). После ввода вход продолжится сам."
                      />
                      <button className="primary" onClick={maxLoginSubmit2fa} disabled={busy !== '' || !max2faLogin}>
                        {busy === 'mu-2fa' ? 'Отправляю...' : 'Подтвердить пароль'}
                      </button>
                    </>
                  )}
                </>
              )}
            </div>
          )}
          <div className="row" style={{ flexWrap: 'wrap' }}>
            <input
              type="tel" className="grow" style={{ maxWidth: 240 }}
              placeholder={settings.max_user_phone_set ? 'телефон сохранён — введите новый, чтобы заменить' : 'телефон MAX (+7XXXXXXXXXX)'}
              value={maxPhone}
              onChange={(e) => setMaxPhone(e.target.value)}
            />
            <input
              type="password" className="grow" style={{ maxWidth: 220 }}
              placeholder={settings.max_2fa_password_set ? 'пароль 2FA сохранён — введите новый, чтобы заменить' : 'пароль MAX (если включена двойная аутентификация)'}
              value={max2fa}
              onChange={(e) => setMax2fa(e.target.value)}
              title="Если в MAX включён пароль (двойная аутентификация), введи его здесь — без него вход может падать «неверный код». Хранится только в .env."
            />
            {settings.max_2fa_password_set && (
              <span className="badge ok" title="Пароль 2FA сохранён в .env">2FA ✓</span>
            )}
            <button className="primary" onClick={maxUserSavePhone} disabled={busy !== ''}
                    title="Сохранить телефон и пароль 2FA в .env.">
              {busy === 'mu-phone' ? 'Сохранение...' : 'Сохранить телефон'}
            </button>
            <button className="secondary" onClick={maxLoginStart} disabled={busy !== ''}
                    title="Вход прямо здесь: пришлёт SMS с кодом, код введёшь в этом окне. МАКС_ВХОД.bat не нужен.">
              {busy === 'mu-login' ? 'Отправляю SMS...' : 'Войти (SMS)'}
            </button>
            <button className="secondary" onClick={maxUserTest} disabled={busy !== ''}
                    title="Отправить тестовое сообщение от твоего имени в выбранный чат/канал. Требуется выполненный вход (SMS).">
              {busy === 'mu-test' ? 'Отправляю...' : 'Отправить тест себе'}
            </button>
            <label style={{ display: 'flex', alignItems: 'center', gap: 6, cursor: 'pointer' }}>
              <input type="checkbox" checked={!!settings.max_self_enabled}
                     disabled={busy !== ''}
                     onChange={(e) => maxUserToggle(e.target.checked)} /> включено
            </label>
          </div>
          <div className="row" style={{ marginTop: 8, alignItems: 'center' }}>
            <label className="muted">Журнал автопилота в MAX:</label>
            <select
              value={String(settings.max_journal_hours ?? 3)}
              onChange={(e) => maxUserJournal(Number(e.target.value))}
              disabled={busy !== ''}
              title="Раз в сколько часов присылать журнал (сделки + события автопилота) себе в MAX. 0 = журнал выключен; события сделок приходят независимо.">
              <option value="1">раз в 1 ч</option>
              <option value="2">раз в 2 ч</option>
              <option value="3">раз в 3 ч</option>
              <option value="4">раз в 4 ч</option>
              <option value="6">раз в 6 ч</option>
              <option value="0">выключить журнал</option>
            </select>
            {maxUserSt?.self_chat_id ? (
              <span className="muted" style={{ fontSize: 12 }}>чат: {maxUserSt.self_chat_id}</span>
            ) : (
              <span className="muted" style={{ fontSize: 12 }}>чат не выбран — нажми «Войти (SMS)» выше</span>
            )}
          </div>
        </div>
      </div>

      <div className="panel">
        <h2>Локальная LLM (Ollama на этом ПК)</h2>
        <p className="muted">
          Подключение за один шаг: запусти Ollama, укажи URL, выбери модель из
          списка и нажми «Проверить Ollama». Все промпты анализа уже встроены —
          модель сразу готова работать.
        </p>
        <div className="row">
          <label className="muted">URL Ollama:</label>
          <input value={ollamaUrl} onChange={(e) => setOllamaUrl(e.target.value)}
                 placeholder="http://localhost:11434" className="grow" />
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <label className="muted">Модель:</label>
          {models.length > 0 ? (
            <select value={llmModel} onChange={(e) => setLlmModel(e.target.value)}
                    style={{ minWidth: 260 }}>
              {!models.includes(llmModel) && llmModel && <option value={llmModel}>{llmModel} (текущая)</option>}
              {models.map((m) => <option key={m} value={m}>{m}</option>)}
            </select>
          ) : (
            <input value={llmModel} onChange={(e) => setLlmModel(e.target.value)}
                   placeholder="qwen-coder-32k" />
          )}
          <button className="secondary" onClick={loadModels} disabled={busy !== ''}
                  title="Запросить у Ollama (localhost:11434) список установленных моделей для выбора. Если список пуст — Ollama не запущена: запустите её (ollama serve или АГЕНТ_АВТОЗАПУСК.bat) и нажмите снова.">
            {models.length ? '↻ Обновить список' : 'Получить список моделей'}
          </button>
        </div>
        <div className="row" style={{ marginTop: 8, alignItems: 'center' }}>
          <label className="muted" title="Сколько процентов процессора отдавать модели. 70 = модель отвечает быстро и не душит систему (рекомендуется).">Нагрузка CPU, %:</label>
          <input type="number" min={10} max={100} style={{ width: 70 }}
                 value={llmCpuPercent}
                 onChange={(e) => setLlmCpuPercent(Number(e.target.value))}
          />
          <label className="muted" title="Сколько минут модель живёт в памяти между запросами. Пока она в памяти — ответы мгновенные, без перезагрузки весов (это и есть главное ускорение видеопамяти/ОЗУ).">Модель в памяти, мин:</label>
          <input type="number" min={1} max={1440} style={{ width: 80 }}
                 value={llmKeepAliveMin}
                 onChange={(e) => setLlmKeepAliveMin(Number(e.target.value))}
          />
          <span className="muted" style={{ fontSize: 12 }}>70% + 30 мин — быстро и оперативно</span>
        </div>
        <div className="row" style={{ marginTop: 8 }}>
          <label className="muted">Движок:</label>
          <label>
            <input
              type="radio" name="llm_engine" value="ollama"
              checked={llmEngine === 'ollama'}
              onChange={() => setLlmEngine('ollama')}
            /> Ollama (этот ПК, бесплатно)
          </label>
          <label>
            <input
              type="radio" name="llm_engine" value="claude"
              checked={llmEngine === 'claude'}
              onChange={() => setLlmEngine('claude')}
            /> Claude API (платно, точнее)
          </label>
          {llmEngine === 'claude' && (
            <input
              type="password"
              className="grow"
              placeholder={settings.claude_key_set ? 'ключ Anthropic сохранён — введите новый, чтобы заменить' : 'ANTHROPIC_API_KEY (console.anthropic.com)'}
              value={claudeKey}
              onChange={(e) => setClaudeKey(e.target.value)}
            />
          )}
        </div>
        {llmEngine === 'claude' && !settings.claude_key_set && (
          <p className="muted" style={{ marginTop: 6 }}>
            Ключ ещё не задан: без него при движке «claude» анализ упадёт с ошибкой 401.
          </p>
        )}
        <div className="row" style={{ marginTop: 12, alignItems: 'center' }}>
          <label className="muted">GPT-советник (getmerlin.in):</label>
          <input
            type="text" className="grow" style={{ maxWidth: 220 }}
            placeholder={settings.merlin_login_set ? 'логин сохранён — введите новый, чтобы заменить' : 'логин (email) от getmerlin.in'}
            value={merlinLogin}
            onChange={(e) => setMerlinLogin(e.target.value)}
          />
          <input
            type="password" className="grow" style={{ maxWidth: 220 }}
            placeholder={settings.merlin_password_set ? 'пароль сохранён — введите новый, чтобы заменить' : 'пароль от getmerlin.in'}
            value={merlinPassword}
            onChange={(e) => setMerlinPassword(e.target.value)}
          />
          <span className={`badge ${settings.merlin_login_set && settings.merlin_password_set ? 'ok' : 'demo'}`}>
            {settings.merlin_login_set && settings.merlin_password_set ? 'креды заданы' : 'креды не заданы'}
          </span>
        </div>
        <p className="muted" style={{ marginTop: 6 }}>
          Креды пишутся только в .env (в git не попадают). Итоговое решение —
          три РАВНЫХ голоса (1:1:1): математический анализ + ситуация на
          рынке/новости + совет GPT (он видит оба пункта). Ответы GPT пишутся
          в журнал и подмешиваются в промпт локальной модели — модель учится.
          Браузер открывается кнопкой «Подключить GPT» (вкладка «🧠 GPT» или
          карточка анализа); если автологин не прошёл — войди руками в открытом окне.
        </p>
        <div className="row" style={{ marginTop: 12 }}>
          <button className="primary" onClick={save} disabled={busy !== ''}
                  title="Сохранить URL Ollama, выбранную модель и движок анализа (Ollama или Claude API). Применяется сразу, перезапуск не нужен.">
            {busy === 'save' ? 'Сохранение...' : 'Сохранить настройки LLM'}
          </button>
          <button className="secondary" onClick={() => test('ollama')} disabled={busy !== ''}
                  title="Проверить связь с Ollama: покажет список моделей, если всё работает. При ошибке — подскажет, что Ollama не запущена.">
            {busy === 'ollama' ? 'Проверка...' : 'Проверить Ollama'}
          </button>
          {/* Результат проверки — СРАЗУ под кнопкой, а не внизу страницы */}
          {busy === 'ollama' && <span className="muted">жду ответа Ollama…</span>}
          {message && <span className="badge ok" style={{ whiteSpace: 'normal', textAlign: 'left', maxWidth: 640 }}>{message}</span>}
        </div>
      </div>

      <div className="panel">
        <h2>🧠 Платный GPT-советник (вес 60%)
          <span className={`badge ${gptSt?.logged_in ? 'ok' : 'demo'}`} style={{ marginLeft: 10 }}>
            {gptSt?.logged_in ? 'подключён' : gptSt?.browser_open ? 'окно открыто — войди и подтверди' : 'не подключён'}
          </span>
        </h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Как подключить: 1) нажми «🔌 Подключить GPT» — откроется окно Chrome с
          getmerlin.in; 2) войди в нём руками (логин/пароль из блока выше);
          3) нажми «✅ Я вошёл» — приложение проверит окно и начнёт работать.
          Никаких таймеров: момент входа регулируешь ты. Окно держится открытым,
          пока работает приложение — чат не грузится лишний раз.
        </p>
        <div className="row" style={{ flexWrap: 'wrap' }}>
          <button className="secondary" onClick={gptConnect} disabled={busy !== ''}
                  title="Открыть окно Chrome с getmerlin.in. Автологин попробует заполнить креды из .env, если не выйдет — войди руками и нажми «Я вошёл».">
            {busy === 'gpt-connect' ? 'Открываю...' : '🔌 Подключить GPT'}
          </button>
          <button className="primary" onClick={gptConfirm} disabled={busy !== '' || !gptSt?.browser_open}
                  title="Я закончил авторизацию в открытом окне — проверить и разрешить вопросы.">
            {busy === 'gpt-confirm' ? 'Проверяю...' : '✅ Я вошёл'}
          </button>
          <button className="secondary" onClick={gptStop} disabled={busy !== '' || !gptSt?.browser_open}
                  title="Закрыть окно браузера с GPT (сессия сохранится в браузере, при следующем подключении вход не понадобится).">
            {busy === 'gpt-stop' ? 'Закрываю...' : '⏹ Закрыть окно'}
          </button>
        </div>
        <div className="row" style={{ marginTop: 12, alignItems: 'flex-start' }}>
          <textarea
            className="grow" rows={3}
            placeholder="Свободный вопрос GPT (необязательно): «Какой сектор сейчас переоценён?», «Что думаешь про ставку ЦБ для рынка?» — ответ сохраняется в обучалку локальной модели"
            value={gptQ} onChange={(e) => setGptQ(e.target.value)}
          />
          <button className="primary" onClick={gptAsk} disabled={busy !== '' || !gptSt?.logged_in}
                  title="Задать свой вопрос платному GPT. Ответ анализируется (вердикт/уверенность) и падает в журнал advisor_qa — локальная модель учится на нём.">
            {busy === 'gpt-ask' ? '⏳ GPT думает (до 3 мин)...' : '💬 Задать вопрос'}
          </button>
          <button className="secondary" onClick={gptFetch} disabled={busy !== '' || !gptSt?.browser_open}
                  title="Прочитать последнюю реплику из окна GPT. Если авто-ловушка не дождалась ответа (GPT думал дольше таймаута) — забери его этой кнопкой; ответ сохранится в журнал мнений.">
            {busy === 'gpt-fetch' ? 'Читаю...' : '📥 Забрать ответ'}
          </button>
        </div>
        {gptAns && (
          <div style={{ marginTop: 10 }}>
            {gptAns.gpt.verdict && (
              <p style={{ marginTop: 0 }}>
                <b>GPT: {gptAns.gpt.verdict}</b>
                {gptAns.gpt.confidence != null && <> · уверенность {gptAns.gpt.confidence}%</>}
                <span className="muted" style={{ marginLeft: 8, fontSize: 12 }}>
                  (не 100% прогноз — хороший эксперт; ответы копятся в общую картину
                  и подмешиваются в промпты локальной модели)
                </span>
              </p>
            )}
            <pre className="reason" style={{ whiteSpace: 'pre-wrap', fontSize: 13 }}>{gptAns.answer}</pre>
          </div>
        )}
      </div>

      <div className="panel">
        <h2>Встроенные промпты анализа (профили)</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Модель получает готовые промпты автоматически, настраивать не нужно.
          Три профиля анализа данных:
        </p>
        <div className="kv">
          <span className="k"><b>Вертикальный</b></span>
          <span>Глубокий разбор ОДНОЙ бумаги: техскор и стратегии, микротренд по
            5-мин свечам, новости с горячими словами, стоп/тейк, риск-фильтр.
            Кнопки «▲ КУПИТЬ / ◆ ДЕРЖАТЬ / ▼ ПРОДАТЬ» во вкладке «Анализ».</span>
          <span className="k"><b>Горизонтальный</b></span>
          <span>Разбор ВСЕХ открытых позиций по очереди: держать / докупать /
            продавать, уверенность, стоп и тейк по каждой. Кнопка
            «🤖 Полный разбор моделью» во вкладке «Новости».</span>
          <span className="k"><b>Плоский</b></span>
          <span>Обзор рынка целиком: макро-фон по направлениям (ставка ЦБ,
            нефть, санкции, валюта) и механика влияния на позиции. Кнопка
            «Сухой обзор от LLM» во вкладке «Новости».</span>
        </div>
        <p className="muted" style={{ marginTop: 8 }}>
          Промпты лежат в папке prompts/ проекта (SYSTEM_PROMPT.md и др.) —
          их можно править, изменения подхватываются без перезапуска.
        </p>
      </div>

      <div className="panel">
        <h2>Накопление данных</h2>
        <p className="muted">
          Пока приложение открыто, фоновый сборщик каждые {collect?.interval_min ?? 30} мин
          сохраняет свечи по списку {collect?.watchlist?.join(', ') ?? '—'} и новости в базу
          (SQLite). Кроме того, копилка «market_candles» накапливает дневные свечи ВСЕГО
          рынка: каждую бумагу, которую автотрейдер посмотрел при сканах, — история для
          анализа и обучения LLM растёт сама.
        </p>
        {collect && (
          <div className="kv">
            <span className="k">Свечей в базе</span><span>{collect.db.candles}</span>
            <span className="k">Новостей в базе</span><span>{collect.db.news}</span>
            <span className="k">Решений в журнале</span><span>{collect.db.deals}</span>
            <span className="k">Проходов сбора</span><span>{collect.runs}</span>
            <span className="k" title="Копилка дневных свечей всего рынка: всё, что автотрейдер посмотрел при сканах, остаётся в базе навсегда">Копилка рынка</span>
            <span>{collect.market_candles
              ? `${collect.market_candles.tickers} бумаг · ${collect.market_candles.rows} свечей${collect.market_candles.last_date ? ` · до ${collect.market_candles.last_date}` : ''}`
              : '—'}</span>
          </div>
        )}
        {stats && stats.evaluated > 0 && (
          <p style={{ marginTop: 10 }}>
            Проверка решений: {stats.wins} в плюс / {stats.losses} в минус
            (win rate {stats.win_rate}%, средний PnL {stats.avg_pnl_percent}%)
          </p>
        )}
        <div className="row" style={{ marginTop: 10 }}>
          <button className="secondary" onClick={collectNow} disabled={busy !== ''}
                  title="Запустить фоновый сбор прямо сейчас, не дожидаясь таймера: история свечей по бумагам ватчлиста и позициям счёта + свежие новости всех лент сохраняются в базу SQLite.">
            {busy === 'collect' ? 'Сбор...' : 'Собрать сейчас'}
          </button>
          <button className="secondary" onClick={backfillStart} disabled={busy !== ''}
                  title="Одноразовая заливка истории за 3 года по ВСЕЙ бирже (~2500 тикеров, ~150–200 МБ) в копилку market_candles. Идёт фоном в вежливом темпе, после рестарта продолжается с места. После заливки автотрейдер и подборки читают историю из базы мгновенно.">
            {busy === 'backfill' ? 'Запускаю…' : '⤓ Скачать историю 3 года · весь рынок'}
          </button>
          {backfill?.running && (
            <button className="secondary" onClick={backfillStop}
                    title="Остановить заливку — прогресс сохранится, продолжится с места">
              ⏹ Стоп
            </button>
          )}
        </div>
        {backfill && (backfill.running || backfill.total > 0) && (
          <div className="kv" style={{ marginTop: 8 }}>
            <span className="k">Заливка истории</span>
            <span>
              {backfill.running
                ? `⏳ ${backfill.done}/${backfill.total} · сейчас: ${backfill.current || '—'}`
                : `✅ готово: ${backfill.done}/${backfill.total}`}
              {` · свечей: ${backfill.candles}`}
              {backfill.failed ? ` · ошибок: ${backfill.failed}` : ''}
              {backfill.skipped_done ? ` · с прошлого раза: ${backfill.skipped_done}` : ''}
            </span>
            {backfill.errors && backfill.errors.length > 0 && (
              <><span className="k">Последние ошибки</span>
                <span className="muted" style={{ fontSize: 11 }}>
                  {backfill.errors.slice(-3).join('; ')}
                </span></>
            )}
          </div>
        )}
      </div>

      <div className="panel">
        <h2>Риск-лимиты</h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Ограничения риск-фильтра: он проверяет КАЖДОЕ решение модели и блокирует
          опасные сделки. Значения можно менять — применяются сразу.
        </p>
        <div className="kv">
          <span className="k">Макс. риск на сделку, руб</span>
          <input type="number" min={1000} step={500}
                 value={risk.max_risk_per_trade_rub}
                 onChange={(e) => setRisk({ ...risk, max_risk_per_trade_rub: Number(e.target.value) })} />
          <span className="k">Макс. доля эмитента, %</span>
          <input type="number" min={5} max={100} step={1}
                 value={risk.max_issuer_percent}
                 onChange={(e) => setRisk({ ...risk, max_issuer_percent: Number(e.target.value) })} />
          <span className="k">Дневная просадка (стоп автоторговли), %</span>
          <input type="number" min={0.5} max={20} step={0.5}
                 value={risk.daily_max_loss_percent}
                 onChange={(e) => setRisk({ ...risk, daily_max_loss_percent: Number(e.target.value) })} />
          <span className="k">Мин. уверенность модели (0–100)</span>
          <input type="number" min={50} max={99} step={1}
                 value={risk.min_confidence}
                 onChange={(e) => setRisk({ ...risk, min_confidence: Number(e.target.value) })} />
          <span className="k">Мин. Risk/Reward</span>
          <input type="number" min={1} max={5} step={0.1}
                 value={risk.min_risk_reward}
                 onChange={(e) => setRisk({ ...risk, min_risk_reward: Number(e.target.value) })} />
        </div>
        <div className="row" style={{ marginTop: 12 }}>
          <button className="primary" onClick={saveRisk} disabled={busy !== ''}
                  title="Сохранить лимиты риск-фильтра — применяются сразу ко всем новым решениям модели и автоторговли: риск-фильтр проверяет каждое решение по этим цифрам и блокирует опасные сделки.">
            {busy === 'risk' ? 'Сохранение...' : 'Сохранить риск-лимиты'}
          </button>
        </div>
      </div>

      <div className="row">
        <button className="primary" onClick={save} disabled={busy !== ''}
                title="Дублирует кнопку «Сохранить настройки LLM» выше: сохраняет URL Ollama, модель и движок.">
          {busy === 'save' ? 'Сохранение...' : 'Сохранить настройки'}
        </button>
        {message && <span className="badge ok">{message}</span>}
      </div>
      {error && <div className="error" style={{ marginTop: 8 }}>{error}</div>}

      <div className="panel">
        <h2>🔄 Git-синк журналов
          {gitSt?.ok && (
            <span className="badge ok" style={{ marginLeft: 10 }}>
              {gitSt.branch}
              {gitSt.behind ? ` · отстаём на ${gitSt.behind}` : ''}
              {gitSt.ahead ? ` · не отправлено ${gitSt.ahead}` : ''}
            </span>
          )}
          {!gitSt?.ok && <span className="badge demo" style={{ marginLeft: 10 }}>гит недоступен</span>}
        </h2>
        <p className="muted" style={{ marginTop: 0 }}>
          Как это работает: журналы автоторговли (agent_log, agent_state,
          agent_activity, ответы GPT) едут через GitHub. Ты отправляешь их на
          гит с одного ПК, здесь жмёшь «Пул с гита» — приложение забирает
          свежие журналы, их смотрит модель/агент, разбор отправляется обратно
          кнопкой «Пуш на гит», а ты забираешь его на своём ПК и обновляешь
          сервер. При конфликте пул берёт версию с гита, пуш — свою.
          {gitSt?.last_commit && <> Последний коммит: {gitSt.last_commit}</>}
        </p>
        <div className="row">
          <button className="secondary" onClick={gitPull} disabled={busy !== ''}
                  title="Забрать с GitHub свежие журналы и разборы. При конфликте берётся версия с гита (там всегда самый свежий разбор владельца).">
            {busy === 'git-pull' ? 'Тяну с гита...' : '⬇ Пул с гита'}
          </button>
          <button className="primary" onClick={gitPush} disabled={busy !== ''}
                  title="Отправить на GitHub журналы автоторговли и разборы: коммит файлов из data/ и push. Если удалённый убежал вперёд — сначала подтянет чужие коммиты (своё держим), потом отправит.">
            {busy === 'git-push' ? 'Отправляю на гит...' : '⬆ Пуш на гит'}
          </button>
          <button className="secondary" onClick={loadGit} disabled={busy !== ''}
                  title="Обновить статус: ветка, сколько коммитов не отправлено / не забрано, последний коммит.">
            ↻ Статус
          </button>
        </div>
        {gitLog && (
          <pre className="reason" style={{ whiteSpace: 'pre-wrap', fontSize: 12, marginTop: 10 }}>{gitLog}</pre>
        )}
      </div>
    </>
  );
}
