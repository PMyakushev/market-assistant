// Fetch-клиент API market-assistant. Все запросы идут через прокси Vite (/api -> :8920).

async function request<T>(path: string, options?: RequestInit): Promise<T> {
  const resp = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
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
}

export const api = {
  get: <T>(path: string) => request<T>(path),
  post: <T>(path: string, body?: unknown) =>
    request<T>(path, { method: 'POST', body: body ? JSON.stringify(body) : undefined }),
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

export interface NewsItem { ts: string; source: string; title: string; link: string; tickers?: { ticker: string; tone: number }[] }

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
  max_risk_per_trade_rub: number;
  max_issuer_percent: number;
  daily_max_loss_percent: number;
  min_confidence: number;
  min_risk_reward: number;
  api_port: number;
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
