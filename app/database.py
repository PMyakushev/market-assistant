import sqlite3
from sqlite3 import Error

def _tune_connection(conn):
    """WAL + busy_timeout: фоновый коллектор/авто-сверка пишут параллельно
    с запросами дашборда — без этого ловим 'database is locked'.

    v31.01.3 (разбор живого журнала 01.01: 9 из 12 кандидатов потеряли совет
    из-за «database is locked»): PRAGMA busy_timeout=5000 ПЕРЕКРЫВАЛА
    timeout=15 из sqlite3.connect, срезая ожидание до 5 секунд — а полный
    скан в ~18 потоков пишет свечи/прогнозы непрерывно, очередь не успевала.
    Поднимаем до 30 с: записи короткие, просто их МНОГО параллельно.

    WAL включается best-effort: на некоторых файловых системах (например,
    сетевые/DrvFs в WSL) SQLite молча оставит журнал по умолчанию — это
    не ошибка, busy_timeout всё равно помогает.
    """
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
    except sqlite3.Error:
        pass  # тюнинг не критичен: старое поведение (timeout=15) остаётся

def create_connection(db_file):
    """Создает соединение с базой данных SQLite.

    timeout=15 — ждём освобождения блокировки: бэкенд и фоновый сборщик
    пишут конкурентно, без таймаута ловим 'database is locked'.
    """
    conn = None
    try:
        conn = sqlite3.connect(db_file, timeout=15)
        _tune_connection(conn)
        return conn
    except Error as e:
        print(e)
    return conn

def create_table(conn, create_table_sql):
    """Создает таблицу из SQL запроса."""
    try:
        c = conn.cursor()
        c.execute(create_table_sql)
    except Error as e:
        print(e)

def create_candle(conn, candle):
    """Создает новую свечу в таблице candles."""
    sql = ''' INSERT INTO candles(ticker, datetime, open, high, low, close, volume, source)
              VALUES(?,?,?,?,?,?,?,?) '''
    cur = conn.cursor()
    cur.execute(sql, candle)
    conn.commit()
    return cur.lastrowid

def create_deal(conn, deal):
    """Создает новую запись в журнале решений."""
    sql = ''' INSERT INTO deals(ticker, datetime, action, price, quantity, reason)
              VALUES(?,?,?,?,?,?) '''
    cur = conn.cursor()
    cur.execute(sql, deal)
    conn.commit()
    return cur.lastrowid

sql_create_candles_table = """ CREATE TABLE IF NOT EXISTS candles (
                                    id integer PRIMARY KEY,
                                    ticker text NOT NULL,
                                    datetime text NOT NULL,
                                    open real NOT NULL,
                                    high real NOT NULL,
                                    low real NOT NULL,
                                    close real NOT NULL,
                                    volume integer NOT NULL,
                                    source text NOT NULL
                                ); """

sql_create_deals_table = """ CREATE TABLE IF NOT EXISTS deals (
                                    id integer PRIMARY KEY,
                                    ticker text NOT NULL,
                                    datetime text NOT NULL,
                                    action text NOT NULL,
                                    price real NOT NULL,
                                    quantity integer NOT NULL,
                                    reason text NOT NULL
                                ); """

sql_create_news_table = """ CREATE TABLE IF NOT EXISTS news (
                                    id integer PRIMARY KEY,
                                    ts text NOT NULL,
                                    source text NOT NULL,
                                    title text NOT NULL,
                                    link text NOT NULL UNIQUE,
                                    gpt_tickers text DEFAULT '',
                                    gpt_sentiment text DEFAULT '',
                                    gpt_note text DEFAULT ''
                                ); """

sql_create_llm_answers_table = """ CREATE TABLE IF NOT EXISTS llm_answers (
                                    id integer PRIMARY KEY,
                                    ticker text NOT NULL,
                                    ts text NOT NULL,
                                    price real,
                                    raw text NOT NULL,
                                    decision text NOT NULL,
                                    risk_ok integer NOT NULL DEFAULT 0,
                                    risk_reasons text NOT NULL DEFAULT '',
                                    outcome text,
                                    signal_score real,
                                    evaluated_at text
                                ); """

sql_create_forecast_journal_table = """ CREATE TABLE IF NOT EXISTS forecast_journal (
                                    id integer PRIMARY KEY,
                                    ticker text NOT NULL,
                                    created_at text NOT NULL,
                                    base_date text NOT NULL,
                                    base_price real NOT NULL,
                                    horizon_days integer NOT NULL,
                                    fit_days integer NOT NULL,
                                    trend text NOT NULL,
                                    source text NOT NULL DEFAULT 'dashboard',
                                    points text NOT NULL,
                                    verdicts text,
                                    revisions integer NOT NULL DEFAULT 0,
                                    status text NOT NULL DEFAULT 'open',
                                    UNIQUE(ticker, base_date, horizon_days, source)
                                ); """

sql_create_agent_trades_table = """ CREATE TABLE IF NOT EXISTS agent_trades (
                                    id integer PRIMARY KEY,
                                    ts text NOT NULL,
                                    ticker text NOT NULL,
                                    action text NOT NULL,
                                    lots integer NOT NULL,
                                    lot_size integer NOT NULL DEFAULT 1,
                                    price real NOT NULL,
                                    commission real NOT NULL DEFAULT 0,
                                    pnl real,
                                    source text NOT NULL DEFAULT 'manual',
                                    order_id text,
                                    reason text NOT NULL DEFAULT ''
                                ); """

sql_create_swing_journal_table = """ CREATE TABLE IF NOT EXISTS swing_journal (
                                    id integer PRIMARY KEY,
                                    ticker text NOT NULL,
                                    ts text NOT NULL,
                                    sig_date text NOT NULL,
                                    base_price real NOT NULL,
                                    vote text NOT NULL,
                                    score real NOT NULL,
                                    signals text NOT NULL,
                                    outcome text,
                                    fact_chg_pct real,
                                    UNIQUE(ticker, sig_date, vote)
                                ); """

# 27.12.2026: ответы платного GPT-советника (getmerlin.in) — «60% правды»;
# локальная модель учится: последние мнения GPT подмешиваются в её промпт
sql_create_advisor_qa_table = """ CREATE TABLE IF NOT EXISTS advisor_qa (
                                    id integer PRIMARY KEY,
                                    ts text NOT NULL,
                                    ticker text NOT NULL,
                                    question text NOT NULL,
                                    answer text NOT NULL,
                                    verdict text,
                                    confidence integer
                                ); """

# 28.12.2026: разборы журнала сделок моделью (Ollama/Claude). Раньше разбор
# жил только на экране и пропадал после перезагрузки страницы — теперь храним.
sql_create_journal_reviews_table = """ CREATE TABLE IF NOT EXISTS journal_reviews (
                                    id integer PRIMARY KEY,
                                    ts text NOT NULL,
                                    source text NOT NULL,
                                    text text NOT NULL,
                                    summary text
                                ); """


# 30.12.2026: копилка дневных свечей ВСЕГО рынка. Автотрейдер при каждом
# прогоне тянет историю по ~2500 бумаг из T-Invest и выбрасывает (кэш памяти
# живёт 10–15 минут) — в SQLite оседали только 4 бумаги MOEX-фолбэка. Теперь
# всё, что агент посмотрел при скане/анализе, оседает здесь: история для
# анализа и обучения LLM растёт сама собой, без отдельного «сборщика».
sql_create_market_candles_table = """ CREATE TABLE IF NOT EXISTS market_candles (
                                    ticker text NOT NULL,
                                    d text NOT NULL,
                                    open real NOT NULL,
                                    high real NOT NULL,
                                    low real NOT NULL,
                                    close real NOT NULL,
                                    volume real NOT NULL DEFAULT 0,
                                    source text NOT NULL DEFAULT '',
                                    PRIMARY KEY (ticker, d)
                                ); """


def upsert_market_candles(conn, ticker: str, candles, source: str = "") -> int:
    """Свечи в копилку: дубль по (тикер, дата) перезаписывается последним
    значением. Возвращает число сохранённых строк."""
    rows = []
    for r in candles or []:
        r = r or {}
        d = str(r.get("ts") or "")[:10]   # '2026-12-29 10:00:00' -> '2026-12-29'
        if len(d) != 10:
            continue
        try:
            rows.append((ticker, d, float(r["open"]), float(r["high"]),
                         float(r["low"]), float(r["close"]),
                         float(r.get("volume") or 0), source))
        except (KeyError, TypeError, ValueError):
            continue
    if not rows:
        return 0
    conn.executemany(
        "INSERT INTO market_candles(ticker, d, open, high, low, close, volume, source) "
        "VALUES(?,?,?,?,?,?,?,?) "
        "ON CONFLICT(ticker, d) DO UPDATE SET open=excluded.open, high=excluded.high, "
        "low=excluded.low, close=excluded.close, volume=excluded.volume, "
        "source=excluded.source",
        rows)
    conn.commit()
    return len(rows)


def market_candles_stats(conn) -> dict:
    """Сводка копилки: сколько бумаг, строк, самая свежая дата."""
    try:
        row = conn.execute(
            "SELECT COUNT(DISTINCT ticker), COUNT(*), MAX(d) "
            "FROM market_candles").fetchone()
    except sqlite3.Error:
        row = (0, 0, "")
    return {"tickers": row[0] or 0, "rows": row[1] or 0, "last_date": row[2] or ""}


def load_market_candles(conn, ticker: str, days: int) -> list:
    """Копилка -> свечи того же вида, что отдаёт _fetch_candles
    ({ts, open, high, low, close, volume}), последние days дней, старые -> новые."""
    try:
        rows = conn.execute(
            "SELECT d, open, high, low, close, volume FROM market_candles "
            "WHERE ticker = ? ORDER BY d", (str(ticker).upper(),)).fetchall()
    except sqlite3.Error:
        return []
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=int(days))).isoformat()
    return [{"ts": d, "open": o, "high": h, "low": l, "close": c, "volume": v}
            for d, o, h, l, c, v in rows if d >= cutoff]


def add_journal_review(conn, ts: str, source: str, text: str,
                       summary_json: str | None) -> int:
    """Разбор журнала моделью — в БД. Держим историю разбора (последний живёт
    в /api/agent/journal-review GET)."""
    cur = conn.execute(
        "INSERT INTO journal_reviews(ts, source, text, summary) VALUES (?,?,?,?)",
        (ts, source, text, summary_json))
    conn.commit()
    return int(cur.lastrowid)


def last_journal_review(conn) -> dict | None:
    cur = conn.execute(
        "SELECT ts, source, text, summary FROM journal_reviews "
        "ORDER BY id DESC LIMIT 1")
    row = cur.fetchone()
    if not row:
        return None
    return {"ts": row[0], "source": row[1], "text": row[2], "summary": row[3]}


# миграции для старых БД: добавляем колонки авто-сверки, если их ещё нет
_LLM_ANSWERS_MIGRATIONS = (
    "ALTER TABLE llm_answers ADD COLUMN outcome text",
    "ALTER TABLE llm_answers ADD COLUMN signal_score real",
    "ALTER TABLE llm_answers ADD COLUMN evaluated_at text",
)

# волна v30.21: вердикт GPT по новости (тикер(ы) + настроение + суть)
_NEWS_MIGRATIONS = (
    "ALTER TABLE news ADD COLUMN gpt_tickers text DEFAULT ''",
    "ALTER TABLE news ADD COLUMN gpt_sentiment text DEFAULT ''",
    "ALTER TABLE news ADD COLUMN gpt_note text DEFAULT ''",
)

# 31.12, УРОК С ЖИВОЙ БАЗЫ: у владельца колонок gpt_* НЕТ (бэкенд жил на
# старом коде, init_db не добегал) — прогон новостей через GPT отвечал, но
# save_news_gpt падал на «no such column: gpt_sentiment», и результат ГПТ
# терялся молча («куда складывается — не пойму»). Миграции теперь не только
# в init_db: каждая новостная GPT-функция самозалечивает колонку при входе.
_news_gpt_cols_ready = False


def ensure_news_gpt_columns(conn) -> None:
    """Гарантирует колонки gpt_* в news (однократно за процесс, идемпотентно)."""
    global _news_gpt_cols_ready
    if _news_gpt_cols_ready:
        return
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(news)")}
        for ddl in _NEWS_MIGRATIONS:
            name = ddl.split("ADD COLUMN ")[1].split(" ")[0]
            if name not in cols:
                conn.execute(ddl)
        conn.commit()
        _news_gpt_cols_ready = True
    except sqlite3.Error:
        pass  # не смогли — как раньше: функции поймают свою ошибку


def init_db(conn):
    """Создаёт все таблицы + уникальный индекс news.link.

    Если БД старая (таблица news без UNIQUE) — сначала чистит дубли.
    """
    if conn is None:
        raise sqlite3.Error("init_db: соединение с БД не создано (conn=None)")
    create_table(conn, sql_create_candles_table)
    create_table(conn, sql_create_deals_table)
    create_table(conn, sql_create_news_table)
    create_table(conn, sql_create_llm_answers_table)
    create_table(conn, sql_create_forecast_journal_table)
    create_table(conn, sql_create_agent_trades_table)
    create_table(conn, sql_create_swing_journal_table)
    create_table(conn, sql_create_advisor_qa_table)
    create_table(conn, sql_create_journal_reviews_table)
    create_table(conn, sql_create_market_candles_table)
    cur = conn.cursor()
    for ddl in _LLM_ANSWERS_MIGRATIONS + _NEWS_MIGRATIONS:
        try:
            cur.execute(ddl)
            conn.commit()
        except sqlite3.OperationalError:
            conn.rollback()  # колонка уже есть — нормально
    try:
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_link ON news(link)")
        conn.commit()
    except sqlite3.OperationalError:
        conn.rollback()
        # старая таблица с дублями: удаляем повторы link (оставляем первый)
        cur.execute(
            "DELETE FROM news WHERE id NOT IN "
            "(SELECT MIN(id) FROM news GROUP BY link)")
        conn.commit()
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_news_link ON news(link)")
        conn.commit()


def create_news(conn, item):
    """Добавляет новость; дубликат по link игнорируется."""
    sql = ''' INSERT OR IGNORE INTO news(ts, source, title, link)
              VALUES(?,?,?,?) '''
    cur = conn.cursor()
    cur.execute(sql, (item.get("ts", ""), item.get("source", ""),
                      item.get("title", ""), item.get("link", "")))
    conn.commit()
    return cur.rowcount  # 1 = новая, 0 = дубликат


def save_news_gpt(conn, link: str, tickers: str, sentiment: str,
                  note: str) -> None:
    """Вердикт GPT по новости (волна v30.21): тикер(ы), настроение
    (pos/neg/neutral/empty) и суть. Ключ — link (лента читается заново
    при каждом запросе, id строк RSS не стабилен)."""
    ensure_news_gpt_columns(conn)
    conn.execute(
        "UPDATE news SET gpt_tickers=?, gpt_sentiment=?, gpt_note=? WHERE link=?",
        (tickers, sentiment, note, link))
    conn.commit()


def news_gpt_map(conn, links: list[str]) -> dict[str, dict]:
    """Вердикты GPT по ссылкам: {link: {gpt_tickers, gpt_sentiment, gpt_note}}."""
    ensure_news_gpt_columns(conn)
    out: dict[str, dict] = {}
    links = [l for l in links if l]
    if not links:
        return out
    qmarks = ",".join("?" * len(links))
    for row in conn.execute(
            f"SELECT link, gpt_tickers, gpt_sentiment, gpt_note "
            f"FROM news WHERE link IN ({qmarks})", links):
        out[row[0]] = {"gpt_tickers": row[1] or "",
                       "gpt_sentiment": row[2] or "", "gpt_note": row[3] or ""}
    return out


def news_normalize_pool(conn, note_max: int = 120) -> int:
    """Разовая нормализация копилки новостей к ЕДИНОМУ ФОРМАТУ (01.01, владелец:
    «есть старые форматы, почисти, чтобы всё раскладывалось по новому»):

      1. «суть» GPT длиннее note_max — подрезается (не было длинных записей);
      2. переносы/двойные пробелы в «сути» схлопываются;
      3. тикеры-прочерки «-»/«—» → '' (пустая строка = без тикеров);
      4. записи с пустым/битым ts или заголовком короче 8 знаков удаляются —
         это «новости без дат» и обрезки лент, анализировать их нечего.

    Возвращает число затронутых строк. Вызывается при старте бэкенда.
    """
    ensure_news_gpt_columns(conn)
    touched = 0
    # 1–3: подрезаем «суть» и чистим тикеры-прочерки
    rows = conn.execute(
        "SELECT id, gpt_tickers, gpt_note FROM news "
        "WHERE gpt_sentiment IS NOT NULL AND gpt_sentiment != ''").fetchall()
    for nid, tick, note in rows:
        new_note = " ".join(str(note or "").split())[:note_max]
        new_tick = str(tick or "").strip()
        if new_tick in ("-", "—", "–"):
            new_tick = ""
        if new_note != (note or "") or new_tick != (tick or ""):
            conn.execute("UPDATE news SET gpt_tickers=?, gpt_note=? WHERE id=?",
                         (new_tick, new_note, nid))
            touched += 1
    if touched:
        conn.commit()
    # 4: мусорные/битые записи — физически из БД
    cur = conn.execute(
        "DELETE FROM news WHERE title IS NULL OR length(trim(title)) < 8 "
        "OR ts IS NULL OR ts = ''")
    touched += cur.rowcount or 0
    if cur.rowcount:
        conn.commit()
    return touched


def news_purge_stale(conn, hours: int = 48) -> dict:
    """Чистка корзины новостей (01.01, владелец: «корзина всегда полная,
    попадаются сводки старого формата — дропнуть»).

      1. НЕразмеченные старше `hours` часов — удаляются: их GPT-окно
         пропущено (разбор падал / GPT вернул мусор), копить их незачем —
         они вечно занимали очередь и «корзина никогда не пустеет».
      2. НЕразмеченные дайджесты старого формата («Сводка …», «Итог дня»,
         «Обзор», «digest», «Рынок за …») — это генеренные сводки, а не
         новости: дропаем независимо от возраста.

    Размеченные записи (уже в «Направлении») не трогаются.
    """
    ensure_news_gpt_columns(conn)
    # SQLite UPPER() не знает кириллицу — паттерны в обоих регистрах
    like = ["Сводка%", "сводка%", "Итог дня%", "итог дня%", "Обзор%",
            "обзор%", "Дайджест%", "дайджест%", "digest%", "Digest%",
            "Рынок за%", "рынок за%"]
    where_like = " OR ".join("title LIKE ?" for _ in like)
    cur1 = conn.execute(
        f"DELETE FROM news WHERE (gpt_sentiment IS NULL OR gpt_sentiment = '') "
        f"AND ({where_like})", like)
    digests = cur1.rowcount or 0
    cur2 = conn.execute(
        "DELETE FROM news WHERE (gpt_sentiment IS NULL OR gpt_sentiment = '') "
        "AND ts IS NOT NULL AND ts != '' AND "
        "julianday('now', 'localtime') - julianday(ts) > ?", (hours / 24.0,))
    stale = cur2.rowcount or 0
    if digests or stale:
        conn.commit()
    return {"digests": digests, "stale": stale}


def news_list_unmarked(conn, limit: int = 100) -> list[dict]:
    """Пул для классификации GPT: новости копилки БЕЗ вердикта (свежие сверху).

    Именно отсюда берёт новости и ручная кнопка, и авто-прогон каждые
    NEWS_GPT_CLASSIFY_HOURS часов — всё, что накопил сборщик, а не только
    свежий срез RSS.
    """
    ensure_news_gpt_columns(conn)
    rows = conn.execute(
        "SELECT ts, source, title, link FROM news "
        "WHERE (gpt_sentiment IS NULL OR gpt_sentiment = '') "
        "ORDER BY id DESC LIMIT ?", (int(limit),))
    return [{"ts": r[0], "source": r[1], "title": r[2], "link": r[3]}
            for r in rows]


def news_of_day(conn, limit: int = 150) -> list[dict]:
    """Все новости за сегодня (по дате ts) для «Итога дня через GPT».

    Пустые (empty, непривязанные) исключаем — мусор в обзор дня не нужен.
    """
    rows = conn.execute(
        "SELECT ts, source, title, link FROM news "
        "WHERE date(ts) = date('now', 'localtime') "
        "AND (gpt_sentiment IS NULL OR gpt_sentiment != 'empty') "
        "ORDER BY id DESC LIMIT ?", (int(limit),))
    return [{"ts": r[0], "source": r[1], "title": r[2], "link": r[3]}
            for r in rows]


def store_candles(conn, ticker, candles):
    """Сохраняет свечи тикера в SQLite (idempotent: старые значения
    по тому же datetime перезаписываются)."""
    cur = conn.cursor()
    n = 0
    for c in candles:
        ts = str(c.get("ts", ""))
        if not ts:
            continue
        cur.execute("DELETE FROM candles WHERE ticker=? AND datetime=?",
                    (ticker, ts))
        cur.execute(
            "INSERT INTO candles(ticker, datetime, open, high, low, close, volume, source)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (ticker, ts, c.get("open"), c.get("high"), c.get("low"),
             c.get("close"), int(c.get("volume") or 0), c.get("source", "UNKNOWN")))
        n += 1
    conn.commit()
    return n

def save_llm_answer(conn, ticker, price, raw, decision, risk_ok, risk_reasons,
                    signal_score=None):
    """Сохраняет ответ модели в журнал llm_answers (для разбора ошибок
    и последующей авто-сверки «прогноз → факт»)."""
    import json
    from datetime import datetime, timezone
    sql = ''' INSERT INTO llm_answers(ticker, ts, price, raw, decision, risk_ok,
                                      risk_reasons, signal_score)
              VALUES(?,?,?,?,?,?,?,?) '''
    cur = conn.cursor()
    cur.execute(sql, (ticker, datetime.now(timezone.utc).isoformat(), float(price or 0),
                      str(raw or "")[:8000], json.dumps(decision, ensure_ascii=False),
                      1 if risk_ok else 0,
                      "; ".join(risk_reasons or [])[:2000],
                      float(signal_score) if signal_score is not None else None))
    conn.commit()
    return cur.lastrowid


def update_outcome(conn, answer_id: int, outcome: str) -> int:
    """Записывает результат авто-сверки сигнала (WIN/LOSS/EXPIRED/OPEN)."""
    from datetime import datetime, timezone
    cur = conn.cursor()
    cur.execute("UPDATE llm_answers SET outcome=?, evaluated_at=? WHERE id=?",
                (outcome, datetime.now(timezone.utc).isoformat(), int(answer_id)))
    conn.commit()
    return cur.rowcount


def main():
    database = "market_assistant.db"

    # Создание соединения с базой данных
    conn = create_connection(database)

    # Создание таблиц
    if conn is not None:
        create_table(conn, sql_create_candles_table)
        create_table(conn, sql_create_deals_table)
    else:
        print("Ошибка! Не удалось создать соединение с базой данных.")

if __name__ == '__main__':
    main()


# ---------------- журнал сделок агента ----------------

def add_agent_trade(conn, ts: str, ticker: str, action: str, lots: int,
                    lot_size: int, price: float, commission: float,
                    pnl: float | None, source: str, order_id: str | None,
                    reason: str = "") -> int:
    """Одна фактическая сделка агента (авто- или ручное исполнение совета)."""
    cur = conn.execute(
        "INSERT INTO agent_trades (ts, ticker, action, lots, lot_size, price, "
        "commission, pnl, source, order_id, reason) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (ts, ticker.upper(), action.upper(), int(lots), int(lot_size),
         float(price), float(commission), pnl, source, order_id, reason))
    conn.commit()
    return cur.lastrowid


def agent_trades_list(conn, limit: int = 100) -> list[dict]:
    cur = conn.execute(
        "SELECT ts, ticker, action, lots, lot_size, price, commission, pnl, "
        "source, order_id, reason FROM agent_trades ORDER BY id DESC LIMIT ?",
        (int(limit),))
    rows = cur.fetchall() or []
    keys = ["ts", "ticker", "action", "lots", "lot_size", "price",
            "commission", "pnl", "source", "order_id", "reason"]
    return [dict(zip(keys, r)) for r in rows]


def save_forecast(conn, ticker: str, created_at: str, base_date: str,
                  base_price: float, horizon_days: int, fit_days: int,
                  trend: str, source: str, points_json: str) -> int:
    """Записывает прогноз в журнал. Если прогноз на тот же день/горизонт уже
    был — перезаписывает точки и считает ревизию (прогноз пересчитан)."""
    cur = conn.execute(
        "SELECT id, revisions FROM forecast_journal "
        "WHERE ticker=? AND base_date=? AND horizon_days=? AND source=?",
        (ticker.upper(), base_date, int(horizon_days), source))
    row = cur.fetchone()
    if row:
        cur.execute("SELECT points FROM forecast_journal WHERE id=?", (row[0],))
        old = cur.fetchone()
        if old and str(old[0] or "") == points_json:
            return int(row[0])   # тот же прогноз — вердикты не трогаем
        conn.execute(
            "UPDATE forecast_journal SET created_at=?, base_price=?, fit_days=?, "
            "trend=?, points=?, verdicts=NULL, revisions=revisions+1, "
            "status='open' WHERE id=?", (created_at, float(base_price),
                                         int(fit_days), trend, points_json, row[0]))
        conn.commit()
        return int(row[0])
    cur = conn.execute(
        "INSERT INTO forecast_journal(ticker, created_at, base_date, base_price, "
        "horizon_days, fit_days, trend, source, points) VALUES (?,?,?,?,?,?,?,?,?)",
        (ticker.upper(), created_at, base_date, float(base_price), int(horizon_days),
         int(fit_days), trend, source, points_json))
    conn.commit()
    return int(cur.lastrowid)


def forecasts_list(conn, limit: int = 30) -> list[dict]:
    cur = conn.execute(
        "SELECT id, ticker, created_at, base_date, base_price, horizon_days, "
        "fit_days, trend, source, points, verdicts, revisions, status "
        "FROM forecast_journal ORDER BY id DESC LIMIT ?", (int(limit),))
    rows = cur.fetchall() or []
    keys = ["id", "ticker", "created_at", "base_date", "base_price",
            "horizon_days", "fit_days", "trend", "source", "points",
            "verdicts", "revisions", "status"]
    return [dict(zip(keys, r)) for r in rows]


def forecasts_pending(conn) -> list[dict]:
    cur = conn.execute(
        "SELECT id, ticker, base_date, base_price, horizon_days, points, verdicts "
        "FROM forecast_journal WHERE status='open'")
    rows = cur.fetchall() or []
    keys = ["id", "ticker", "base_date", "base_price", "horizon_days",
            "points", "verdicts"]
    return [dict(zip(keys, r)) for r in rows]


def update_forecast_verdicts(conn, fid: int, verdicts_json: str | None,
                             status: str) -> None:
    cur = conn.execute("UPDATE forecast_journal SET verdicts=?, status=? WHERE id=?",
                       (verdicts_json, status, int(fid)))
    conn.commit()
    return cur.rowcount


def agent_trades_summary(conn) -> dict:
    """Сводка по журналу: обороты, комиссии, реализованный PnL."""
    cur = conn.execute(
        "SELECT COUNT(*), "
        "COALESCE(SUM(CASE WHEN action='BUY' THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(CASE WHEN action='SELL' THEN 1 ELSE 0 END), 0), "
        "COALESCE(SUM(commission), 0), "
        "COALESCE(SUM(pnl), 0) "
        "FROM agent_trades")
    n, buys, sells, comm, pnl = cur.fetchone() or (0, 0, 0, 0.0, 0.0)
    return {"trades": int(n), "buys": int(buys), "sells": int(sells),
            "commissions": round(float(comm), 2), "realized_pnl": round(float(pnl or 0), 2)}


# ---------------- журнал свинг-сигналов ----------------

def save_swing_signal(conn, ticker: str, ts: str, sig_date: str,
                      base_price: float, vote: str, score: float,
                      signals_json: str) -> int:
    """Голос свинга дня. Дедуп по (ticker, sig_date, vote): сигнал дня уже
    записан — не дублируем, чтобы повторные открытия страницы не мусорили."""
    cur = conn.execute(
        "SELECT id FROM swing_journal WHERE ticker=? AND sig_date=? AND vote=?",
        (ticker.upper(), sig_date, vote))
    row = cur.fetchone()
    if row:
        return int(row[0])
    cur = conn.execute(
        "INSERT INTO swing_journal(ticker, ts, sig_date, base_price, vote, "
        "score, signals) VALUES (?,?,?,?,?,?,?)",
        (ticker.upper(), ts, sig_date, float(base_price), vote,
         float(score), signals_json))
    conn.commit()
    return int(cur.lastrowid)


def swings_pending(conn) -> list[dict]:
    cur = conn.execute(
        "SELECT id, ticker, ts, sig_date, base_price, vote FROM swing_journal "
        "WHERE outcome IS NULL")
    rows = cur.fetchall() or []
    keys = ["id", "ticker", "ts", "sig_date", "base_price", "vote"]
    return [dict(zip(keys, r)) for r in rows]


def update_swing_outcome(conn, sid: int, outcome: str, chg_pct: float) -> None:
    conn.execute("UPDATE swing_journal SET outcome=?, fact_chg_pct=? WHERE id=?",
                 (outcome, float(chg_pct), int(sid)))
    conn.commit()


def swings_list(conn, limit: int = 200) -> list[dict]:
    cur = conn.execute(
        "SELECT id, ticker, ts, sig_date, base_price, vote, score, signals, "
        "outcome, fact_chg_pct FROM swing_journal ORDER BY id DESC LIMIT ?",
        (int(limit),))
    rows = cur.fetchall() or []
    keys = ["id", "ticker", "ts", "sig_date", "base_price", "vote", "score",
            "signals", "outcome", "fact_chg_pct"]
    return [dict(zip(keys, r)) for r in rows]
