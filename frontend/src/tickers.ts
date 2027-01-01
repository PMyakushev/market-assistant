// СПРАВОЧНИК ТИКЕРОВ (v30.33.4, владелец: «привяжи ко всем тикерам описание,
// что это такое — валюта, пара, бумага; наводишь мышку на PIZL или LKOH —
// и везде где всплывают видно, что это»).
// Полный справочник биржи /api/instruments/all грузится один раз на сессию
// и живёт в модульном кэше; любой компонент вызывает ensureInstruments() при
// монтировании и tickerHint(ticker) для подсказки title у тикера где угодно.
import { api } from './api';

export interface InstrItem {
  ticker: string; name: string; lot: number;
  class_code: string; instrument_type: string;
}

interface Hit { name: string; type: string }

const TYPE_RU: Record<string, string> = {
  share: 'акция', etf: 'фонд', currency: 'валютная пара',
  future: 'фьючерс', bond: 'облигация', index: 'индекс',
};

let byTicker: Record<string, Hit> | null = null;
let pending: Promise<void> | null = null;

// Человеческое имя класса «Акции» → тип для тултипа, когда instrument_type пуст
const CLASS_TYPE: Record<string, string> = {
  'Акции': 'share', 'Фонды': 'etf', 'Валюты': 'currency',
  'Фьючерсы': 'future', 'Облигации': 'bond', 'Индексы': 'index',
};

export function ensureInstruments(): void {
  if (byTicker || pending) return;
  pending = api.get<Record<string, InstrItem[]>>('/api/instruments/all')
    .then((all) => seedInstruments(all))
    .catch(() => { /* справочник не доехал — подсказки просто пустые */ });
}

/** Наполнить кэш уже загруженным где-то справочником (Dashboard тянет свой). */
export function seedInstruments(all: Record<string, InstrItem[]> | null): void {
  if (byTicker || !all) return;
  const map: Record<string, Hit> = {};
  for (const [label, items] of Object.entries(all)) {
    for (const it of items || []) {
      const tk = String(it.ticker || '').toUpperCase().trim();
      if (!tk || map[tk]) continue;
      map[tk] = {
        name: String(it.name || ''),
        type: it.instrument_type || CLASS_TYPE[label] || '',
      };
    }
  }
  byTicker = map;
}

/** Подсказка для тикера: «Лукойл (акция)» или '' если не нашли. */
export function tickerHint(tk: string): string {
  const hit = byTicker?.[String(tk).toUpperCase().trim()];
  if (!hit) return '';
  const t = TYPE_RU[hit.type] || hit.type;
  return t ? `${hit.name} (${t})` : hit.name;
}
