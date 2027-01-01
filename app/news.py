import logging
import json
import re
from pathlib import Path
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import httpx

log = logging.getLogger("market_assistant.news")

# RSS-ленты экономических новостей (можно переопределить в .env: RSS_FEEDS=url1,url2)
# 26.12.2026: РБК убил rssexport.rbc.ru (404 на всех лентах) — заменён на ТАСС и РИА
# 27.12.2026: добавлены валютные и международные ленты (курс, ФРС, сырье) —
#   все проверены curl'ом (200); Finam/SmartLab/Banki.ru отбракованы (403/404/000)
DEFAULT_FEEDS = [
    ("Интерфакс", "https://www.interfax.ru/rss.asp"),
    ("Ведомости", "https://www.vedomosti.ru/rss/news"),
    ("Коммерсантъ", "https://www.kommersant.ru/RSS/news.xml"),
    ("Ъ-Финансы", "https://www.kommersant.ru/RSS/section-finance.xml"),
    ("Ъ-Бизнес", "https://www.kommersant.ru/RSS/section-business.xml"),
    ("ТАСС", "https://tass.ru/rss/v2.xml"),
    ("РИА", "https://ria.ru/export/rss2/archive/index.xml"),
    ("Инвестинг", "https://ru.investing.com/rss/news.rss"),
    ("БКС", "https://bcs-express.ru/rss"),
    ("CNBC", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114"),
    ("MarketWatch", "https://feeds.content.dowjones.io/public/rss/mw_topstories"),
    ("FXStreet", "https://www.fxstreet.com/rss/news"),
]

# ==================== Словарь сущностей: компании, отрасли, макро ====================
# В новостях редко пишут LKOH или SBER — пишут «Лукойл», «Сбербанк», «Герман Греф»
# или вообще про отрасль («ЦБ поднял ставку», «Нефть Brent упала»). Поэтому
# привязка новости к тикеру трёхуровневая, с убывающим весом:
#   company (1.0) — прямое упоминание компании/бренда/первого лица;
#   sector  (0.6) — новость про отрасль, к которой относится тикер;
#   macro   (0.4) — общерыночная новость (ставка ЦБ, инфляция, санкции, IMOEX);
# для банков макро-новость весит 0.7: ставка и кредитный канал бьют по ним сильнее.

# Ключи — корни слов (ловим падежи: «роснефт» находит и «Роснефть», и «Роснефти»)
TICKER_KEYWORDS = {
    "SBER": ["сбербанк", "сбер", "греф", "sber"],
    "GAZP": ["газпром", "миллер", "gazp"],
    "LKOH": ["лукойл", "алекперов", "lkoh"],
    "YDEX": ["яндекс", "yandex", "ydex"],
    "ROSN": ["роснефт", "сечин", "rosn"],
    "NVTK": ["новатэк", "nvtk"],
    "GMKN": ["норникель", "норильский никель", "гмк", "потанин", "gmkn"],
    "MTSS": ["мтс", "mtss"],
    "TATN": ["татнефт", "tatn"],
    "VTBR": ["втб", "костин", "vtbr"],
    "MOEX": ["мосбирж", "московская биржа", "moex"],
    "OZON": ["озон", "ozon"],
    "AFLT": ["аэрофлот", "савельев", "aflt"],
    "PLZL": ["полюс", "плзл", "plzl"],
    "CHMF": ["северстал", "чмф", "chmf"],
    "MGNT": ["магнит", "mgnt"],
    "RUAL": ["русал", "rual"],
    "PHOR": ["фосагро", "phor"],
    "IRAO": ["русгидро", "irao"],
    "FEES": ["росети", "россет", "fees"],
    "SNGS": ["сургутнефтегаз", "сургут", "sngs"],
    "ALRS": ["алрос", "alrs"],
    "T": ["т-технологии", "т-банк", "тинькофф", "tbank", "т-технолог"],
    # 27.12.2026: валюты и сырьевые фьючерсы — новости про курс «привязываются»
    # к торгуемым инструментам: заголовок про доллар получает стрелку у USD
    "USD000UTSTOM": ["доллар", "usd", "dollar"],
    "CNYRUB_TOM": ["юан", "cny", "yuan"],
    "EURRUB_TOM": ["евро", "eur", "euro"],
    "GDZ6": ["золот", "gold"],
    "BRM6": ["нефт", "brent", "urals", "юралс", "oil", "опек", "opec"],
    "IMOEXF": ["индекс мосбирж", "imoex", "мосбирж"],
}

# тикер -> отрасль (для отраслевого и макро-маппинга)
SECTOR_OF_TICKER = {
    "GAZP": "нефтегаз", "LKOH": "нефтегаз", "ROSN": "нефтегаз",
    "NVTK": "нефтегаз", "TATN": "нефтегаз", "SNGS": "нефтегаз",
    "SBER": "банки", "VTBR": "банки", "T": "банки", "MOEX": "банки",
    "GMKN": "металлы", "RUAL": "металлы", "ALRS": "металлы",
    "PLZL": "металлы", "CHMF": "металлы",
    "YDEX": "тех", "OZON": "тех",
    "MGNT": "ритейл",
    "IRAO": "энергетика", "FEES": "энергетика",
    "AFLT": "авиа",
    "USD000UTSTOM": "валюты", "CNYRUB_TOM": "валюты", "EURRUB_TOM": "валюты",
    "GDZ6": "сырьё", "BRM6": "сырьё",
    "IMOEXF": "индексы",
}

# отрасль -> фрагменты заголовков отраслевых новостей (корни слов, ловим падежи)
SECTOR_NEWS_WORDS = {
    "нефтегаз": ["нефт", "brent", "urals", "юралс", "опек", "газопровод",
                 "эмбарго", "потолок цен", "ндпи"],
    "банки": ["ипотек", "кредитн", "депозит", "розничн кредит", "просрочк"],
    "металлы": ["сталь", "стали", "никел", "медь", "медн", "алюмин", "золот",
                "lme", "рудн"],
    "тех": ["маркетплейс", "ит-компан", "онлайн-торг", "интернет-компан"],
    "ритейл": ["розничн", "оборот розниц", "потребительск"],
    "энергетика": ["электроэнерг", "тариф", "мощност"],
    "авиа": ["авиаперевоз", "авиакомпан", "авиац", "аэропорт", "билетов"],
    # 27.12.2026: валюты и сырьё (включая англоязычные ленты CNBC/FXStreet)
    "валюты": ["курс", "валютн", "доллар", "юан", "евро", "рубл", "обменн",
               "dollar", "euro", "yuan", "currency", "forex", "fx "],
    "сырьё": ["нефт", "brent", "urals", "юралс", "oil", "золот", "gold",
              "серебр", "сереб", "баррел", "commodit", "silver"],
    "индексы": ["индекс мосбирж", "imoex", "индекс ртс", "rtsi", "mosbirzh"],
}

# макро-новости: влияют на весь рынок (тег MACRO_MOEX), на банки — сильнее.
# Фрагменты — корни слов (ловим падежи: «ключев» находит и «ключевая», и «ключевую»)
MACRO_WORDS = ["ключев", "ставка цб", "цб рф", "банк россии",
               "центробанк", "инфляц", "индекс мосбирж", "imoex", "офз",
               "масштабирован", "санкц", "девальвац",
               # 27.12.2026: курс рубля и мировые центробанки (ФРС/ЕЦБ двигают
               # всё — от валют до акций; англоязычные ленты тоже)
               "курс доллар", "курс юан", "курс евро", "курс рубл",
               "валютн", "обменн курс", "доллар сша", "мосбиржа",
               "фрс", "fed ", "фомс", "fomc", "ецб", "ecb", "ecb ",
               "rate hike", "rate cut", "interest rate"]
MACRO_ACCENT_SECTOR = "банки"   # кому макро бьёт больнее всего
# вес привязки: насколько сильно эта новость относится к тикеру
WEIGHT_COMPANY, WEIGHT_SECTOR, WEIGHT_MACRO, WEIGHT_MACRO_ACCENT = 1.0, 0.6, 0.4, 0.7

# Грубый словарь тональности (обрезки слов, чтобы ловить формы)
POSITIVE_WORDS = [
    "выросл", "рост", "прибыл", "рекорд", "дивиденд", "выплат", "купил",
    "покупа", "контракт", "одобрил", "повышен", "прогноз повыш", "преми",
    "запуск", "расширил", "открыл", "поддержк", "субсид", "снизил ставк",
    # 27.12.2026: движение курса и мировые рынки (RU + EN)
    "укреп", "подорожал", "подскочил", "отскок", "приток капитал",
    "gains", "climbs", "rises", "surges", "rallies", "strengthens", "jumps",
]
NEGATIVE_WORDS = [
    "упал", "паден", "обвал", "убыток", "штраф", "санкц", "допэмисс",
    "расследован", "снизил", "сокраща", "увольн", "дефолт", "банкрот",
    "пожар", "авари", "инцидент", "приостанов", "отзыв лицензи", "иск к",
    "повышен тариф", "забастовк", "отрицательн",
    # 27.12.2026: движение курса и мировые рынки (RU + EN)
    "ослаб", "подешевел", "просел", "отток капитал",
    "falls", "slides", "tumbles", "declines", "weakens", "plunges", "dips",
]

# --- ВЕС НОВОСТИ: влияет / не влияет (владелец 30.12: «хочу понимать, если
# в новости что-то влияет хоть как-то на рынок, биржу, позицию») -------------
# Оценка 0–10: биржа/макро с триггером — 8–10, макро без триггера — 5–7,
# компания из ленты — по силе триггера, остальное — шум (0–2), такие чистим.
EXCHANGE_WORDS = ["мосбирж", "moex", "бирж", "торг", "лимит цен", "отсечка",
                  "дивидендный гэп", "приостановк", "сплит", "ипо", "байбэк"]


def _hot_strong() -> set[str]:
    """Маркеры весом ≥3 (санкции, дэфолты, дивиденд-гэпы) — после HOT_WORDS."""
    return {frag for frag, _lbl, weight in HOT_WORDS if abs(weight) >= 3}


def impact_of(title: str) -> tuple[int, str]:
    """Вес новости 0–10 и класс (macro/exchange/company/noise).

    macro  = двигает весь рынок (ставка, санкции, курс, индекс)
    exchange = про саму биржу/торги (приостановки, отсечки, IPO)
    company = новость конкретной компании, найден триггер
    noise  = не влияет ни на что (спорт, культура, погода, «интересное»)
    """
    t = _clean(title)
    if not t:
        return 0, "noise"
    strong = _hot_strong()
    if any(w in t for w in MACRO_WORDS):
        return (9 if any(h in t for h in strong) else 6), "macro"
    if any(w in t for w in EXCHANGE_WORDS):
        return (8 if any(h in t for h in strong) else 6), "exchange"
    # 31.12: раньше передавали ts="" — _iso("") давал None и hot_words_for
    # молча пропускал ВСЁ: ветка company была мертва, а prune_noise удалял
    # такие заголовки как шум. Свежий ts — чтобы сработал только словарь.
    hits = hot_words_for(
        [{"title": title, "ts": datetime.now(timezone.utc).isoformat(),
          "source": ""}], "", hours=24 * 30)
    if hits:
        power = max(abs(h["tone"]) for h in hits)
        return min(7, 3 * power), "company"
    # известные компании/отрасли из лент (не пустой шум) — слабый вес
    return 1, "noise"


def prune_noise(conn, keep_hours: int = 48) -> int:
    """Чистка пула: шум (без триггеров, без макро, без биржи) старше 2 суток.

    Владелец 30.12: «всё что не касается — можно чистить через 2 дня».
    Возвращает число удалённых строк; вызывается коллектором раз в час.
    """
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=keep_hours)) \
        .strftime("%Y-%m-%dT%H:%M:%S")
    rows = conn.execute(
        "SELECT id, title FROM news WHERE ts < ?", (cutoff,)).fetchall()
    ids = [r[0] for r in rows if impact_of(str(r[1]))[0] <= 2]
    if ids:
        conn.executemany("DELETE FROM news WHERE id = ?",
                         [(i,) for i in ids])
        conn.commit()
    return len(ids)


# ==================== «Горячие слова» — новостные триггеры ====================
# Словарь маркеров, которые реально двигают цены на МосБирже. Каждый маркер —
# (фрагмент в заголовке, человекочитаемая метка, вес: +позитив / −негатив).
# Сильные триггеры (±3) — то, что меняет оценку бумаги в тот же день.
HOT_WORDS: list[tuple[str, str, int]] = [
    # --- позитив ---
    ("рекомендовал дивиденд", "рекомендация дивидендов", 3),
    ("отмена дивиденд", "отмена дивидендов", -3),   # проверяется ДО «дивиденд»
    ("дивиденд", "дивиденды", 2),
    ("байбэк", "байбэк", 2),
    ("выкуп акций", "выкуп акций", 2),
    ("рекордн", "рекордный результат", 2),
    ("прогноз повыш", "повышение прогноза", 2),
    ("повысил прогноз", "повышение прогноза", 2),
    ("повышен рейтинг", "повышение рейтинга", 2),
    ("сплит", "сплит", 1),
    ("одобрил", "одобрение (совет директоров)", 1),
    ("контракт", "контракт", 1),
    ("прибыл", "прибыль в отчёте", 1),
    ("вырос", "рост показателей", 1),
    ("запуск", "запуск проекта", 1),
    # --- курс валют и ставка (27.12.2026) ---
    ("обвал рубл", "обвал рубля", -3),
    ("девальвац", "девальвация рубля", -2),
    ("укрепил", "рубль/валюта укрепилась", 1),
    ("укрепля", "рубль/валюта укрепляется", 1),
    ("ослабл", "рубль/валюта ослабла", -1),
    ("повысила ставк", "повышение ставки ЦБ", 2),
    ("снизила ставк", "снижение ставки ЦB", 2),   # снижение ставки ЦБ РФ — плюс рынку
    ("rate hike", "повышение ставки ФРС", 1),
    ("rate cut", "снижение ставки ФРС", 2),
    # --- негатив ---
    ("санкц", "санкции", -3),
    ("допэмисс", "допэмиссия (размывание)", -3),
    ("дефолт", "дефолт", -3),
    ("банкрот", "банкротство", -3),
    ("расследован", "расследование", -2),
    ("штраф", "штраф", -2),
    ("убыток", "убыток", -2),
    ("приостанов", "приостановка деятельности", -2),
    ("пожар", "авария/пожар", -2),
    ("авари", "авария", -2),
    ("иск к", "иск к компании", -2),
    ("снизил прогноз", "снижение прогноза", -2),
    ("понизил прогноз", "снижение прогноза", -2),
]


def hot_words_for(news: list[dict], ticker: str, hours: int = 24,
                  max_items: int = 6) -> list[dict]:
    """Свежие «горячие слова» по тикеру.

    Возвращает список {'word', 'tone', 'title', 'ts', 'source', 'via'} — по одному
    маркеру на заголовок (самый сильный), максимум max_items штук.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    hits: list[dict] = []
    seen: set[str] = set()
    for n in news:
        ts = _iso(n.get("ts"))
        if not ts or datetime.fromisoformat(ts) < cutoff:
            continue
        title = n.get("title", "")
        if title in seen:      # одна новость может прийти из двух лент
            continue
        ok, via, _w = match_ticker_detail(title, ticker)
        if not ok:
            continue
        t = title.lower()
        # самый сильный маркер заголовка (отмена дивидендов важнее «дивиденд»)
        best = None
        for frag, label, weight in HOT_WORDS:
            if frag in t and (best is None or abs(weight) > abs(best[2])):
                best = (frag, label, weight)
        if best is not None:
            seen.add(title)
            hits.append({"word": best[1], "tone": best[2],
                         "title": title[:160], "ts": ts,
                         "source": n.get("source", ""), "via": via})
            if len(hits) >= max_items:
                break
    return hits


def hot_words_text(hits: list[dict]) -> str:
    """Компактная строка для промпта: «+дивиденды (+2), −штраф (−2)»."""
    return ", ".join(f"{'+' if h['tone'] > 0 else ''}{h['word']} ({h['tone']:+d})"
                     for h in hits)


_HTTP_TIMEOUT = 15
_UA = "MarketAssistant/1.0 (personal analytics tool)"   # UA — только ASCII (HTTP-заголовок)

# Общий клиент для всех лент: одно соединение на ленту вместо нового TLS на каждый сбор
_HTTP = httpx.Client(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _UA},
                     follow_redirects=True)

# Корпоративный прокси может подменять TLS-сертификаты (MITM): при
# CERTIFICATE_VERIFY_FAILED повторяем запрос без проверки сертификата.
# Допустимо: ленты публичные, read-only, без секретов и cookie.
_HTTP_INSECURE = httpx.Client(timeout=_HTTP_TIMEOUT, headers={"User-Agent": _UA},
                              follow_redirects=True, verify=False)


def _get_feed(url: str) -> str | None:
    """GET RSS-ленты с фолбэком без проверки сертификата. None — не скачалось."""
    try:
        resp = _HTTP.get(url)
        resp.raise_for_status()
        return resp.text
    except Exception as exc:  # noqa: BLE001 — лента может временно лежать
        if "certificate" in str(exc).lower():
            try:
                resp = _HTTP_INSECURE.get(url)
                resp.raise_for_status()
                return resp.text
            except Exception as exc2:  # noqa: BLE001
                log.warning("RSS %s: %s", url, exc2)
                return None
        log.warning("RSS %s: %s", url, exc)
        return None


def fetch_news(feeds: list[tuple[str, str]] | None = None,
               limit_per_feed: int = 40) -> list[dict]:
    """Тянет RSS-ленты. Возвращает [{ts, source, title, link}] (свежие сверху).

    Упавшая лента не ломает сбор остальных — ошибка пишется в лог.
    Лимит — по КАЖДОЙ ленте отдельно: раньше глобальная обрезка позволяла
    частым лентам (ТАСС/РИА) вытеснять экономику целиком.
    """
    items: list[dict] = []
    for source, url in (feeds or DEFAULT_FEEDS):
        text = _get_feed(url)
        if text is None:
            continue
        try:
            parsed = _parse_rss(text, source)
        except Exception as exc:  # noqa: BLE001 — кривой XML одной ленты не ломает сбор
            log.warning("RSS parse %s (%s): %s", source, url, exc)
            continue
        parsed.sort(key=lambda x: x["ts"], reverse=True)
        items.extend(parsed[:limit_per_feed])
    items.sort(key=lambda x: x["ts"], reverse=True)
    return items


def _parse_rss(xml_text: str, source: str) -> list[dict]:
    """Разбор RSS 2.0 / Atom (что отдаёт лента) — только нужные поля.

    Namespace-устойчиво: теги ищутся по локальному имени (Atom-ленты носят
    xmlns, и root.iter('entry') по голому имени их не находит).
    """
    out: list[dict] = []
    try:
        root = ET.fromstring(xml_text.encode("utf-8"))
    except ET.ParseError as exc:
        log.warning("RSS %s: не разобрать XML: %s", source, exc)
        return out

    def local(tag: str) -> str:
        return tag.rsplit("}", 1)[-1]

    def child_text(el, name: str) -> str:
        for ch in el:
            if local(ch.tag) == name and ch.text:
                return ch.text.strip()
        return ""

    entries = [el for el in root.iter() if local(el.tag) in ("item", "entry")]
    for entry in entries:
        is_atom = local(entry.tag) == "entry"
        title = child_text(entry, "title")
        link = ""
        for ch in entry:
            if local(ch.tag) == "link":
                link = ch.get("href") or (ch.text or "").strip()
                if link:
                    break
        pub = child_text(entry, "pubDate") if not is_atom else \
            child_text(entry, "updated") or child_text(entry, "published")
        out.append({"ts": _parse_date(pub), "source": source,
                    "title": _clean(title), "link": link})
    return out


def _parse_date(raw: str) -> str:
    """Дата ленты -> ISO UTC; не распознали — берём текущее время.

    01.01.2027 (жалоба владельца: «новости без дат»): лента «Инвестинг»
    отдаёт pubDate без таймзоны («2027-01-01 10:00:06») — раньше не
    распарсивалась, и всем её новостям писалось время ЗАГРУЗКИ (новости
    «без даты», кучей «свежих» в один момент). Naive-время считаем UTC.
    """
    raw = raw.strip()
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
                "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).isoformat()
        except ValueError:
            continue
    return datetime.now(timezone.utc).isoformat()


def _clean(title: str) -> str:
    return re.sub(r"\s+", " ", title).strip()[:300]


def match_ticker_detail(title: str, ticker: str) -> tuple[bool, str, float]:
    """Привязка новости к тикеру по словарю сущностей, с весом.

    Возвращает (касается?, как, вес): как ∈
      "company" — прямое упоминание (компания/бренд/первое лицо/сам тикер);
      "sector:<отрасль>" — новость про отрасль тикера;
      "macro" / "macro+банки" — общерыночная новость (MACRO_MOEX);
      "" — не касается.
    """
    t = title.lower()
    tk = ticker.upper()
    # 1) компания: синонимы + сам тикер (латиницей)
    if tk in TICKER_KEYWORDS:
        for w in TICKER_KEYWORDS[tk]:
            if w in t:
                return True, "company", WEIGHT_COMPANY
    if tk.lower() in t and re.search(rf"(?<![\w.]){re.escape(tk.lower())}(?![\w.])", t):
        return True, "company", WEIGHT_COMPANY
    # 2) отрасль тикера
    sector = SECTOR_OF_TICKER.get(tk)
    if sector and any(w in t for w in SECTOR_NEWS_WORDS.get(sector, [])):
        return True, f"sector:{sector}", WEIGHT_SECTOR
    # 3) макро (весь рынок; банкам — с акцентом)
    if any(w in t for w in MACRO_WORDS):
        if sector == MACRO_ACCENT_SECTOR:
            return True, "macro+банки", WEIGHT_MACRO_ACCENT
        return True, "macro", WEIGHT_MACRO
    return False, "", 0.0


def match_ticker(title: str, ticker: str) -> bool:
    """Новость касается тикера? (компания / отрасль / макро — по словарю сущностей)"""
    return match_ticker_detail(title, ticker)[0]


def news_tone(title: str) -> int:
    """Грубая тональность заголовка: >0 позитив, <0 негатив, 0 нейтрально."""
    t = title.lower()
    score = sum(1 for w in POSITIVE_WORDS if w in t) - \
        sum(1 for w in NEGATIVE_WORDS if w in t)
    return max(-1, min(1, score))


def digest_for_ticker(news: list[dict], ticker: str, hours: int = 24,
                      max_items: int = 5) -> tuple[str, int]:
    """Промпт-строки по тикеру за часы + суммарная тональность.

    Привязка — по словарю сущностей (компания > отрасль > макро), тон считается
    с весом привязки: новость про отрасль/макро двигает оценку слабее прямой
    новости о компании. Возвращает (текст для {parsed_news_list}, tone -2..+2).
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    lines, tone_sum, tone_w = [], 0.0, 0.0
    seen: set[str] = set()
    for n in news:
        ts = _iso(n.get("ts"))
        if not ts or datetime.fromisoformat(ts) < cutoff:
            continue
        title = n.get("title", "")
        if title in seen:      # одна новость может прийти из двух лент
            continue
        # МУСОРНЫЕ СТРОКИ (дефект 28.12): в вопрос GPT улетали «-», « [» и
        # прочие обрезки из лент — считаем новостью только осмысленный заголовок
        if len(title.strip()) < 8:
            continue
        ok, via, weight = match_ticker_detail(title, ticker)
        if not ok:
            continue
        local = datetime.fromisoformat(ts).astimezone(timezone(timedelta(hours=3)))
        tag = {"company": ""}.get(via, via)   # company без пометки, остальное с тегом
        lines.append(f"[{local:%H:%M} {n.get('source')}"
                     + (f" · {via}]" if tag else "]")
                     + f" {title}")
        seen.add(title)
        tone_sum += news_tone(n.get("title", "")) * weight
        tone_w += weight
        if len(lines) >= max_items:
            break
    if not lines:
        return "заголовков по бумаге нет: анализ только технический", 0
    tone = max(-2, min(2, round(tone_sum / max(tone_w, 1e-9) * 2)))
    return "\n".join("- " + ln for ln in lines), tone


def _iso(value) -> str | None:
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    try:
        return datetime.fromisoformat(str(value)).astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


# ==================== Экономический парсер (макро → курс рубля) ====================
# Фильтр «что влияет на курс»: macro-ленты + словарь тем. Каждая тема получает
# короткую каноничную строку механики влияния — «сухие выжимки» без LLM.

# 26.12.2026: экономические RSS-варианты (Ъ-Финансы, Ведомости-Финансы, РИА-Экономика)
# умерли (404/403) — макро-лента строится по общим + ЦБ РФ + ТАСС
ECON_DEFAULT_FEEDS = [
    ("ЦБ РФ", "https://cbr.ru/rss/RSSPress"),
    ("Ъ-Финансы", "https://www.kommersant.ru/RSS/section-finance.xml"),
    ("ТАСС", "https://tass.ru/rss/v2.xml"),
    ("Интерфакс", "https://www.interfax.ru/rss.asp"),
]

MACRO_KEYWORDS = [
    "ключевая ставка", "ставка цб", "цб рф", "банк россии", "центробанк",
    "инфляц", "нефть", "brent", "urals", "юралс", "опек",
    "санкц", "эмбарго", "ограничен",
    "курс доллара", "курс рубля", "курс евро", "доллар", "рубл", "евро", "юань",
    "офз", "минфин", "бюджет", "налог", "ввп", "ввп",
    "фрс", "федрезерв", "fed", "ецб",
    "дефолт", "девальвац", "ипотек", "кредитн", "депозит",
    "индекс мосбирж", "imoex", "валютн", "таможенн", "геополитик",
]

# Сильные макро-слова: одно упоминание = экономическая новость.
MACRO_STRONG = [
    "ключевая ставка", "ставка цб", "цб рф", "банк россии", "центробанк",
    "инфляц", "нефть", "brent", "urals", "юралс", "опек", "санкц", "эмбарго",
    "курс доллара", "курс рубля", "курс евро", "доллар", "фрс", "федрезерв",
    "ецб", "дефолт", "девальвац", "офз", "минфин", "ввп",
    "индекс мосбирж", "imoex", "валютн",
]
# Слабые: «рубл» есть почти в любой соц-новости («5 тыс рублей»),
# «евро» — в «европейский». Экономической считаем новость при ДВУХ слабых.
MACRO_WEAK = ["рубл", "евро", "юань", "налог", "бюджет", "ипотек", "кредитн",
              "депозит", "геополитик", "таможенн", "ограничен"]

# слова-ловушки: фрагмент встречается внутри слов другого смысла
_KEYWORD_GUARDS = {"евро": ("европ", "евроспорт"), "ai": ("raid", "maid")}


def _kw_in(words, t: str) -> bool:
    """Совпадение ключевого слова с защитой от ложных («европейский» ≠ «евро»)."""
    for w in words:
        if w in t:
            g = _KEYWORD_GUARDS.get(w)
            if g and any(x in t for x in g):
                continue
            return True
    return False


def is_economic(title: str) -> bool:
    """Заголовок про макроэкономику/факторы курса?

    Сильное слово — достаточно; только слабые — нужно два (иначе социальная
    новость «…на 5 тыс рублей» или «европейские гранды» попала бы в макро).
    """
    t = title.lower()
    if _kw_in(MACRO_STRONG, t):
        return True
    return sum(1 for w in MACRO_WEAK if _kw_in((w,), t)) >= 2

# Тема → (шаблон распознавания, механика влияния на рубль/рынок)
THEMES = [
    ("Ставка ЦБ", ["ключевая ставка", "ставка цб", "цб рф", "банк россии", "центробанк"],
     "Ставка: повышение обычно укрепляет рубль (доходность рублёвых активов растёт), но давит на акции; снижение — наоборот."),
    ("Нефть", ["нефть", "brent", "urals", "юралс", "опек"],
     "Нефть: дорожает — валютная выручка растёт, рубль крепче; дешевеет — рубль слабеет. Главный внешний драйвер."),
    ("Санкции/геополитика", ["санкц", "эмбарго", "ограничен", "геополитик", "конфликт"],
     "Санкции: новые ограничения обычно ослабляют рубль и бьют по затронутым бумагам; смягчение — поддержка."),
    ("Курс валют", ["курс доллара", "курс рубля", "курс евро", "доллар", "рубл", "евро", "юань", "валютн"],
     "Валюта: решения о курсе/регулировании напрямую двигают пару USD/RUB и валютные прогнозы."),
    ("Инфляция/бюджет", ["инфляц", "индекс потребц", "бюджет", "минфин", "офз", "налог"],
     "Инфляция/бюджет: высокая инфляция — повод ЦБ держать ставку выше дольше; это давит на акции, поддерживает рубль."),
    ("Мировые ЦБ", ["фрс", "федрезерв", "fed", "ецб"],
     "ФРС/ЕЦБ: их ставки двигают доллар глобально; мягкий ФРС = слабый доллар = крепче рубль и эмержинг."),
    ("Макростатистика", ["ввп", "пми", "безработиц", "тorgt", "торговый баланс"],
     "Макростатистика: сильные данные экономики поддерживают рубль и рынок; слабые — наоборот."),
]


def econ_theme(title: str) -> tuple[str, str]:
    """Возвращает (тема, механика влияния). Не совпало — ('Прочее', '')."""
    t = title.lower()
    for theme, words, impact in THEMES:
        if _kw_in(words, t):
            return theme, impact
    return "Прочее", ""


def news_affects(title: str) -> dict:
    """На что влияет новость: какие тикеры, отрасли, весь ли рынок.

    Возвращает {companies: [тикеры прямого упоминания], sectors: [отрасли],
    macro: bool (общерыночная)}. Используется в UI обзоров: под новостью
    видно, на какой тикет она влияет.
    """
    t = title.lower()
    companies = [tk for tk, kws in TICKER_KEYWORDS.items() if any(w in t for w in kws)]
    sectors = sorted({s for s, words in SECTOR_NEWS_WORDS.items() if any(w in t for w in words)})
    macro = is_economic(title)   # общерыночная = проходит макро-фильтр
    return {"companies": companies[:5], "sectors": sectors, "macro": macro}


def econ_digest(feeds: list[tuple[str, str]] | None = None,
                hours: int = 24, max_items: int = 40) -> dict:
    """Сухая выжимка экономических новостей за часы: события + тема + механика.

    Работает БЕЗ LLM (правила), поэтому всегда доступна. Формат элемента:
    {ts, source, title, link, theme, impact, tone}.
    """
    raw = fetch_news(feeds or ECON_DEFAULT_FEEDS, limit_per_feed=40)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    items = []
    theme_count: dict[str, int] = {}
    tone_sum = 0
    for n in raw:
        ts = _iso(n.get("ts"))
        if not ts or datetime.fromisoformat(ts) < cutoff:
            continue
        title = n.get("title", "")
        if not is_economic(title):
            continue
        theme, impact = econ_theme(title)
        tone = news_tone(title)
        tone_sum += tone
        theme_count[theme] = theme_count.get(theme, 0) + 1
        items.append({"ts": ts, "source": n.get("source"), "title": title,
                      "link": n.get("link", ""), "theme": theme,
                      "impact": impact, "tone": tone,
                      "affects": news_affects(title)})
        if len(items) >= max_items:
            break
    tone = max(-2, min(2, round(tone_sum / len(items) * 2))) if items else 0
    themes_sorted = dict(sorted(theme_count.items(), key=lambda kv: -kv[1]))
    return {"hours": hours, "count": len(items), "tone": tone,
            "themes": themes_sorted, "items": items}


def econ_summary_prompt(digest: dict) -> str:
    """Собирает компактный текст выжимки для LLM-нарратива (экономический обзор)."""
    lines = [f"Экономические новости за {digest.get('hours', 24)} ч (тон: {digest.get('tone',''):+d}):"]
    for it in digest.get('items','')[:25]:
        local = datetime.fromisoformat(it["ts"]).astimezone(timezone(timedelta(hours=3)))
        lines.append(f"[{local:%d.%m %H:%M} {it['source']} | {it['theme']}] {it['title']}")
    return "\n".join(lines)


# ==================== Направления (любой сектор/актив/тикер) ====================
# Пользователь выбирает НАПРАВЛЕНИЕ («валюта», «нефтегаз», «банки», SBER, «металлы»…)
# — и новости, их тональность и механика влияния перестраиваются под него.
# Это общий механизм: работает для любого сектора и любого тикера.

DIRECTION_KEYWORDS = {
    "валюта": {
        "words": ["курс доллара", "курс рубля", "курс евро", "доллар", "рубл",
                  "евро", "юань", "валютн", "фрс", "федрезерв", "ецб", "дефолт",
                  "девальвац", "масштабирован"],
        "impact": ("Валюта: пара USD/RUB двигается нефтью, ставкой ЦБ, санкциями и "
                   "глобальным долларом (ФРС). Крепче рубль = дешевле доллар."),
    },
    "нефтегаз": {
        "words": ["нефть", "brent", "urals", "юралс", "опек", "газпром", "новатэк",
                  "роснефть", "лукойл", "татнефть", "трубопровод", "экспорт", "эмбарго",
                  "потолок цен", "нефтепродукт"],
        "impact": ("Нефтегаз: цены нефти/газа и условия экспорта определяют и выручку "
                   "сектора, и курс рубля (валютная выручка)."),
    },
    "банки": {
        "words": ["сбер", "сбербанк", "втб", "альфа-банк", "банк", "ключевая ставка",
                  "кредитн", "ипотек", "депозит", "розничн"],
        "impact": ("Банки: маржа зависит от ключевой ставки (кредиты vs депозиты) и "
                   "роста кредитного портфеля. Высокая ставка — неоднозначно."),
    },
    "металлы": {
        "words": ["металл", "сталь", "норникель", "гмк", "никел", "медь", "алюмин",
                  "русал", "серверстал", "северсталь", "руд", "золот"],
        "impact": ("Металлы: мировые цены (LME) + спрос Китая. Курс рубля влияет на "
                   "выручку экспортёров (крепче рубль = меньше выручка в рублях)."),
    },
    "тех": {
        "words": ["яндекс", "ozon", "озон", "технолог", "ит-", "ai", "искусственн",
                  "вк", "вконтакте", "маркетплейс", "электронн"],
        "impact": ("Тех-сектор: чувствителен к ставке (дисконт будущей прибыли) и "
                   "потребительской активности."),
    },
    "ритейл": {
        "words": ["магнит", "x5", "лента", "ритейл", "продаж", "потребительск",
                  "оборотн розниц", "маркетплейс"],
        "impact": ("Ритейл: реальные доходы населения и ставка по потребительским "
                   "кредитам. Инфляция давит на маржу."),
    },
    "энергетика": {
        "words": ["русгидро", "росети", "энерго", "электроэнерг", "тариф"],
        "impact": ("Энергетика: регулируемые тарифы. Рост тарифов = рост выручки, "
                   "но решение за государством."),
    },
    "облигации": {
        "words": ["офз", "облигац", "доходност", "минфин", "аукцион", "купон"],
        "impact": ("Облигации: доходность ОФЗ — якорь всего рынка. Рост доходности = "
                   "падение цен облигаций и давление на акции."),
    },
}


def normalize_direction(direction: str) -> str:
    """«Нефтегаз», «НЕФТЬ И ГАЗ» -> ключ направления; неизвестное -> как есть."""
    d = direction.strip().lower()
    for key in DIRECTION_KEYWORDS:
        if key in d or d in key:
            return key
    return d


def match_direction(title: str, direction: str) -> bool:
    """Новость касается направления? Тикер -> по TICKER_KEYWORDS, сектор -> словарь.
    Слова, подсвеченные GPT (см. add_gpt_keywords), добавляются к поиску."""
    t = title.lower()
    d = normalize_direction(direction)
    gpt_kw = load_gpt_keywords().get(d, [])
    if d in DIRECTION_KEYWORDS:
        return _kw_in(list(DIRECTION_KEYWORDS[d]["words"]) + gpt_kw, t)
    # неизвестное направление: тикер или свободный набор слов
    if d.upper() in TICKER_KEYWORDS:
        return match_ticker(title, d) or (bool(gpt_kw) and _kw_in(gpt_kw, t))
    words = [w.strip() for w in d.replace(",", " ").split() if len(w.strip()) > 2]
    return bool(words or gpt_kw) and _kw_in(words + gpt_kw, t)


def direction_digest(direction: str, feeds: list[tuple[str, str]] | None = None,
                     hours: int = 24, max_items: int = 40) -> dict:
    """Сухая выжимка новостей ПО ЛЮБОМУ НАПРАВЛЕНИЮ (сектор/актив/тикер).

    Выбираете направление — новости, темы и механика влияния перестраиваются.
    Работает без LLM; для любого тикера использует TICKER_KEYWORDS.
    """
    raw = fetch_news(feeds or DEFAULT_FEEDS, limit_per_feed=40)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    d = normalize_direction(direction)
    # механика влияния: у направления-сектора своя, у тикера — от сектора тикера
    impact = DIRECTION_KEYWORDS.get(d, {}).get("impact", "")
    if not impact and d.upper() in TICKER_KEYWORDS:
        impact = f"Тикер {d.upper()}: смотрим новости компании и её сектора."
    items = []
    tone_sum = 0
    for n in raw:
        ts = _iso(n.get("ts"))
        if not ts or datetime.fromisoformat(ts) < cutoff:
            continue
        title = n.get("title", "")
        if not match_direction(title, direction):
            continue
        theme, _th_impact = econ_theme(title)
        tone = news_tone(title)
        tone_sum += tone
        items.append({"ts": ts, "source": n.get("source"), "title": title,
                      "link": n.get("link", ""), "theme": theme or d,
                      "impact": impact, "tone": tone,
                      "affects": news_affects(title)})
        if len(items) >= max_items:
            break
    tone = max(-2, min(2, round(tone_sum / len(items) * 2))) if items else 0
    return {"direction": d, "hours": hours, "count": len(items), "tone": tone,
            "impact": impact, "items": items}


def direction_summary_prompt(digest: dict) -> str:
    """Промпт LLM-обзора по выбранному направлению."""
    lines = [f"Направление: {digest.get('direction', 'Макроэкономика')}. Новости за {digest.get('hours', 24)} ч "
             f"(тон: {digest.get('tone',''):+d}):"]
    for it in digest.get('items','')[:25]:
        local = datetime.fromisoformat(it["ts"]).astimezone(timezone(timedelta(hours=3)))
        lines.append(f"[{local:%d.%m %H:%M} {it['source']}] {it['title']}")
    return "\n".join(lines)


# ==================== Ключевые слова от GPT (самообучение поиска) ====================
# Просьба владельца 28.12: «GPT подсветит ключевые слова — ты ещё добавишь их в
# перечень для поиска». GPT возвращает блок «КЛЮЧЕВЫЕ СЛОВА: …» — слова вливаются
# в data/gpt_keywords.json (привязка к направлению) и участвуют в поиске
# новостей наравне со словарями выше. Так поиск расширяется сам, без правки кода.
_GPT_KW_PATH = Path(__file__).resolve().parent.parent / "data" / "gpt_keywords.json"
_kw_cache: tuple[str, float, dict[str, list[str]]] | None = None  # (путь, mtime, данные)


def load_gpt_keywords() -> dict[str, list[str]]:
    """Слова, добавленные GPT: {направление: [корни слов]}.

    Читается на КАЖДУЮ новость при разборе дайджеста — кэшируем по пути+mtime,
    иначе сотни чтений файла на один запрос (слабое место, найдено 28.12)."""
    global _kw_cache
    try:
        mt = _GPT_KW_PATH.stat().st_mtime
    except OSError:
        return {}
    if _kw_cache is not None and _kw_cache[0] == str(_GPT_KW_PATH) and _kw_cache[1] == mt:
        return _kw_cache[2]
    try:
        data = json.loads(_GPT_KW_PATH.read_text(encoding="utf-8"))
        data = data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        data = {}
    _kw_cache = (str(_GPT_KW_PATH), mt, data)
    return data


def add_gpt_keywords(direction: str, words: list[str]) -> list[str]:
    """Добавить слова GPT к направлению (без дублей), вернуть итоговый набор."""
    global _kw_cache
    d = normalize_direction(direction)
    data = dict(load_gpt_keywords())
    cur = list(data.get(d, []))
    for w in words:
        w = str(w).strip().lower()
        if 3 <= len(w) <= 40 and w not in cur:
            cur.append(w)
    data[d] = cur[:100]
    try:
        _GPT_KW_PATH.parent.mkdir(parents=True, exist_ok=True)
        _GPT_KW_PATH.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        _kw_cache = None  # сбросить кэш: mtime может не измениться в ту же секунду
    except OSError:
        pass  # сохранение не роняет разбор ответа
    return cur


def extract_gpt_keywords(answer: str) -> list[str]:
    """Вытащить «КЛЮЧЕВЫЕ СЛОВА: слово1, слово2…» из ответа GPT."""
    m = re.search(r"ключев\w*\s+слов\w*[:\s]+([^\n]+)", (answer or ""), re.IGNORECASE)
    if not m:
        return []
    raw = m.group(1)
    return [w.strip(" .-–—•") for w in re.split(r"[,;]", raw)
            if 3 <= len(w.strip(" .-–—•")) <= 40][:8]


def news_gpt_prompt(digest: dict, question: str = "") -> str:
    """ПОЛНОЦЕННЫЙ промпт (форма запроса) для платного GPT: направление,
    механика влияния, тональность, список заголовков + вопрос владельца.
    Ответ в жёстком формате — «КЛЮЧЕВЫЕ СЛОВА» мы потом вольём в поиск."""
    lines = [
        "Ты — финансовый аналитик частного инвестора на Московской бирже.",
        f"Направление: {digest.get('direction', 'Макроэкономика')}. "
        f"Новостей за {digest.get('hours', 24)} ч: {digest.get('count', 0)}. "
        f"Средний тон заголовков: {int(digest.get('tone') or 0):+d} "
        "(−2 очень негативный … +2 очень позитивный).",
    ]
    if digest.get("impact"):
        lines.append(f"Механика влияния на актив: {digest['impact']}")
    if question:
        lines.append(f"Вопрос владельца: {question}")
    lines.append("Новости:")
    for it in (digest.get("items") or [])[:25]:
        try:
            local = datetime.fromisoformat(it["ts"]).astimezone(timezone(timedelta(hours=3)))
            stamp = f"{local:%d.%m %H:%M}"
        except (ValueError, TypeError, KeyError):
            stamp = ""
        lines.append(f"[{stamp} {it.get('source', '')}] {it.get('title', '')}")
    lines.append(
        "Ответь СТРОГО в формате (три блока, каждый с новой строки):\n"
        "ВЫВОД: 2-4 предложения — что происходит и как это влияет на направление.\n"
        "ЧТО ДЕЛАТЬ: рекомендация владельцу (держать / покупать / продавать / ждать) "
        "с обоснованием в 1-2 предложениях.\n"
        "КЛЮЧЕВЫЕ СЛОВА: 3-8 слов или корней слов через запятую, которых НЕ хватает "
        "в поиске новостей по этому направлению (расширим фильтр: например "
        "«санкц, девальвац, opec»)."
    )
    return "\n".join(lines)
