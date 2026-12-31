// Fetch-клиент API market-assistant. Все запросы идут через прокси Vite (/api -> :8920).
// У каждого запроса есть таймаут (AbortController): зависший бэкенд не должен
// крутить спиннер вечно — пользователь получает понятную ошибку через 3 минуты
// (для тяжёлых /api/depth и вопросов GPT — 5 минут).
// 30.12 (владелец: «выбрал режим — колёсико крутится бесконечно»): кнопки
// управления (режимы, тумблеры, прогон, чёрный список) отвечают за миллисекунды —
// им хватит 30 с; вечное колёсико = зависший бэкенд, ошибку показываем быстро.

const DEFAULT_TIMEOUT_MS = 180_000;
const SLOW_TIMEOUT_MS = 300_000;
const CONTROL_TIMEOUT_MS = 30_000;

function isControlPath(path: string): boolean {
  return path.startsWith('/api/agent/mode')
    || path.startsWith('/api/agent/risk')
    || path.startsWith('/api/agent/schedule')
    || path.startsWith('/api/agent/auto')
    || path.startsWith('/api/agent/blacklist')
    || path.startsWith('/api/agent/history-clear')
    || path.startsWith('/api/settings');
}

async function request<T>(path: string, options?: RequestInit, timeoutMs = DEFAULT_TIMEOUT_MS): Promise<T> {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const resp = await fetch(path, {
      headers: { 'Content-Type': 'application/json' },
      signal: ctrl.signal,
      ...options,
    });
    if (!resp.ok) {
      let detail = `HTTP ${resp.status}`;
      try {
        const body = await resp.json();
        if (body && body.detail) detail = typeof body.detail === 'string' ? body.detail : JSON.stringify(body.detail);
      } catch {
        /* тело не JSON — оставляем статус */
      }
      throw new Error(detail);
    }
    return resp.json() as Promise<T>;
  } catch (err) {
    if (err instanceof DOMException && err.name === 'AbortError')
      throw new Error(`Сервер не ответил за ${Math.round(timeoutMs / 1000)} с — запрос прерван. Проверь, запущен ли бэкенд.`);
    throw err;
  } finally {
    clearTimeout(timer);
  }
}

// Тяжёлые запросы (глубина истории, вопрос GPT через браузер) — дольше ждём.
export function isSlowPath(path: string): boolean {
  return path.startsWith('/api/depth') || path.includes('/api/advisor/ask');
}

export const api = {
  get: <T>(path: string) => request<T>(path, undefined, isSlowPath(path) ? SLOW_TIMEOUT_MS : DEFAULT_TIMEOUT_MS),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: 'POST', body: body ? JSON.stringify(body) : undefined },
               isSlowPath(path) ? SLOW_TIMEOUT_MS
               : isControlPath(path) ? CONTROL_TIMEOUT_MS
               : DEFAULT_TIMEOUT_MS),
};

// ---------- Типы данных API ----------

export interface Health {
  ok: boolean;
  demo_mode: boolean;
  sandbox: boolean;
  tinkoff_token_set: boolean;
  ollama_url: string;
  llm_model: string;
}

export interface Candle {
  ts: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  sma_10?: number | null;
  ema_10?: number | null;
  rsi_14?: number | null;
}

export interface CandlesResponse {
  ticker: string;
  source: string;
  demo: boolean;
  count: number;
  candles: Candle[];
  last: { ts: string; close: number; sma_10: number | null; ema_10: number | null; rsi_14: number | null } | null;
}

export interface NewsItem {
  ts: string; source: string; title: string; link: string;
  tickers?: { ticker: string; tone: number }[];
  impact?: number; impact_kind?: string;
  // вердикт GPT (волна v30.21): тикер(ы), настроение, суть
  gpt_tickers?: string; gpt_sentiment?: string; gpt_note?: string;
}

// 27.12: платный GPT-советник (getmerlin.in)
export interface AdvisorStatus { available: boolean; browser_open: boolean; logged_in: boolean; error: string | null; weight: number; enabled: boolean }
export interface AdvisorAnswer {
  ticker: string; action: string; price: number | null;
  local: { verdict: string | null; confidence: number | null };
  gpt: { verdict: string | null; confidence: number | null };
  final: { verdict: string | null; confidence: number | null; agreement: boolean | null };
  question: string; answer: string; source: string;
}

export interface Settings {
  tinkoff_token_set: boolean;
  sandbox: boolean;
  allow_real_orders: boolean;
  demo_mode: boolean;
  ollama_url: string;
  llm_model: string;
  llm_engine: string;
  claude_key_set: boolean;
  merlin_login_set: boolean;
  merlin_password_set: boolean;
  gpt_advisor_enabled: boolean;
  llm_timeout: number;
  llm_cpu_percent: number;
  llm_keep_alive_min: number;
  max_risk_per_trade_rub: number;
  max_issuer_percent: number;
  daily_max_loss_percent: number;
  min_confidence: number;
  min_risk_reward: number;
  api_port: number;
  max_token_set: boolean;
  max_chat_id: string;
  max_user_id: string;
  max_notify_enabled: boolean;
  max_user_phone_set: boolean;
  max_2fa_password_set: boolean;
  max_self_enabled: boolean;
  max_journal_hours: number;
  t_invest_account_id: string;
}

export interface Decision {
  ticker: string;
  action: string;
  limit_price?: number | null;
  quantity_lots?: number | null;
  stop_loss_price?: number | null;
  take_profit_price?: number | null;
  risk_reward_ratio?: number | null;
  confidence_score?: number | null;
  reason?: string;
}

export interface HotWord {
  word: string;
  tone: number;
  title: string;
  source: string;
}

export interface AnalyzeResponse {
  ticker: string;
  source: string;
  price: number;
  decision: Decision;
  risk_ok: boolean;
  risk_reasons: string[];
  phase: string;
  hot_words?: HotWord[];
  sandbox: boolean;
  demo_mode: boolean;
  context: Record<string, unknown>;
}

// Скоринг-карточка инструмента (0..100, из /api/score и /api/watchlist-score)
export interface ScoreCard {
  ticker: string;
  source?: string;
  score: number | null;
  verdict: string;
  components?: Record<string, number>;
  ensemble_vote?: string;
  ensemble_score?: number;
  rsi_14?: number | null;
  "volatility_annual_%": number;
  bars?: number;
  error?: string;
}

export interface WatchlistScoreResponse {
  count: number;
  scores: ScoreCard[];
}

// Сводка авто-сверки LLM из /api/stats (ключ "llm", app/evaluator.py)
export interface LlmBucket {
  score_bucket: string;
  evaluated: number;
  wins: number;
  losses: number;
  win_rate: number;
}

export interface LlmStats {
  evaluated: number;
  wins?: number;
  losses?: number;
  win_rate: number | null;
  by_score_bucket: LlmBucket[];
}
