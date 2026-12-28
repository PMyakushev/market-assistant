import logging
from datetime import datetime, timedelta, timezone

from app.news import (digest_for_ticker, fetch_news, match_ticker,
                      match_ticker_detail, news_tone, _parse_rss)

log = logging.getLogger("market_assistant.tests.test_news")

RSS_SAMPLE = """<?xml version="1.0" encoding="utf-8"?>
<rss version="2.0"><channel>
<item>
  <title>Сбербанк повысил прогноз по чистой прибыли на 2026 год</title>
  <link>https://example.com/1</link>
  <pubDate>Mon, 22 Dec 2026 10:00:00 +0300</pubDate>
</item>
<item>
  <title>Газпром отчитался об убытке за квартал</title>
  <link>https://example.com/2</link>
  <pubDate>Mon, 22 Dec 2026 09:00:00 +0300</pubDate>
</item>
<item>
  <title>ЦБ РФ сохранил ключевую ставку без изменений</title>
  <link>https://example.com/3</link>
  <pubDate>Mon, 22 Dec 2026 08:00:00 +0300</pubDate>
</item>
<item>
  <title>Broken date item</title>
  <link>https://example.com/4</link>
  <pubDate>not a date</pubDate>
</item>
</channel></rss>"""


def test_parse_rss_titles_and_dates():
    items = _parse_rss(RSS_SAMPLE, "Тест")
    assert len(items) == 4
    assert items[0]["title"].startswith("Сбербанк")
    assert items[0]["source"] == "Тест"
    # 10:00 МСК = 07:00 UTC
    assert items[0]["ts"] == "2026-12-22T07:00:00+00:00"
    # нераспознанная дата -> текущее время (ISO, не падаем)
    datetime.fromisoformat(items[3]["ts"])


def test_parse_rss_atom():
    atom = """<feed xmlns="http://www.w3.org/2005/Atom">
    <entry><title>Яндекс запустил новый сервис</title>
    <link href="https://example.com/a1"/><updated>2026-12-22T07:00:00Z</updated></entry>
    </feed>"""
    items = _parse_rss(atom, "Тест")
    assert len(items) == 1
    assert "Яндекс" in items[0]["title"]


def test_match_ticker():
    assert match_ticker("Сбербанк выплатит дивиденды", "SBER")
    assert match_ticker("SBER удивил рынок", "SBER")
    assert not match_ticker("Газпром снизил долг", "SBER")
    assert match_ticker("Газпром снизил долг", "GAZP")


def test_entity_company_first_person():
    # первый лицо и бренды привязываются к тикеру
    ok, via, w = match_ticker_detail("Греф рассказал о цифровой трансформации", "SBER")
    assert ok and via == "company" and w == 1.0
    ok, via, _ = match_ticker_detail("Алекперов отметил рост добычи", "LKOH")
    assert ok and via == "company"
    ok, via, _ = match_ticker_detail("Т-Технологии показали рекордную прибыль", "T")
    assert ok and via == "company"


def test_entity_sector_mapping():
    # отраслевая новость достаётся всем нефтяникам, но с меньшим весом
    ok, via, w = match_ticker_detail("Нефть Brent подешевела до $60", "LKOH")
    assert ok and via == "sector:нефтегаз" and w == 0.6
    ok, via, _ = match_ticker_detail("ОПЕК+ снизила добычу", "ROSN")
    assert ok and via.startswith("sector:")
    # для внеотраслевого тикера та же новость не привязывается
    assert not match_ticker_detail("ОПЕК+ снизила добычу", "MGNT")[0]


def test_entity_macro_mapping():
    # макро-новость касается всего рынка, банкам — с акцентом
    ok, via, w_bank = match_ticker_detail("ЦБ повысил ключевую ставку", "SBER")
    assert ok and via == "macro+банки" and w_bank == 0.7
    ok, via, w_other = match_ticker_detail("ЦБ повысил ключевую ставку", "LKOH")
    assert ok and via == "macro" and w_other == 0.4
    assert w_bank > w_other


def test_entity_weighted_tone_in_digest():
    now = datetime.now(timezone(timedelta(hours=3))).isoformat()
    news = [{"ts": now, "source": "Т", "title": "Санкции усилили давление на рынок",
             "link": ""}]
    # макро-новость с негативом: тон ослабляется весом привязки
    text, tone = digest_for_ticker(news, "LKOH", hours=24)
    assert "Санкции" in text and "macro" in text
    assert -2 <= tone <= 2


def test_news_tone():
    assert news_tone("Прибыль Сбербанка выросла на 11%") > 0
    assert news_tone("Акции упали на фоне штрафа") < 0
    assert news_tone("ЦБ сохранил ставку") == 0
    # шкала ограничена [-1, 1]
    assert news_tone("рост рост рост") == 1


def _fresh(ts: str) -> dict:
    return {"ts": ts, "source": "Тест", "title": ts, "link": ""}


def test_digest_filters_by_ticker_and_time():
    now = datetime.now(timezone.utc)
    fresh = datetime.now(timezone(timedelta(hours=3))).isoformat()
    old = (now - timedelta(hours=48)).isoformat()
    news = [
        {"ts": fresh, "source": "РБК", "title": "Сбербанк повысил прогноз прибыли",
         "link": ""},
        {"ts": old, "source": "РБК", "title": "Сбербанк записал рекорд выручки",
         "link": ""},
        {"ts": fresh, "source": "РБК", "title": "Газпром убыток", "link": ""},
    ]
    text, tone = digest_for_ticker(news, "SBER", hours=24)
    assert "Сбербанк повысил" in text
    assert "рекорд" not in text          # старое отрезано по времени
    assert "Газпром" not in text         # чужой тикер отрезан
    assert tone >= 0                     # «повысил/прибыль» = плюс


def test_digest_empty():
    text, tone = digest_for_ticker([], "SBER", hours=24)
    assert "нет" in text and tone == 0


def test_fetch_news_bad_feed_does_not_crash():
    # упавшая лента не валит сбор остальных
    items = fetch_news(feeds=[("битая", "http://127.0.0.1:1/rss")], limit_per_feed=5)
    assert items == []


# ---------------- 27.12.2026: валюты/сырьё/международные маркеры ----------------

def test_currency_tickers_bind():
    """Курс доллара/юаня/евро привязывается к торгуемым валютным тикерам."""
    from app.news import match_ticker_detail, news_tone
    ok, how, w = match_ticker_detail("Курс доллара вырос на МосБирже", "USD000UTSTOM")
    assert ok and how == "company" and w == 1.0
    ok, _, _ = match_ticker_detail("Юань обновил минимум к рублю", "CNYRUB_TOM")
    assert ok
    ok, _, _ = match_ticker_detail("Euro strengthens against dollar", "EURRUB_TOM")
    assert ok


def test_currency_and_english_tone():
    """Тональность видит укрепление/ослабление и англоязычные глаголы."""
    from app.news import news_tone
    assert news_tone("Рубль укрепился к доллару на фоне нефти") > 0
    assert news_tone("Юань ослабил позиции после решения ФРС") < 0
    assert news_tone("Dollar surges as Fed signals higher rates") > 0
    assert news_tone("Ruble tumbles on sanctions risk") < 0


def test_commodity_futures_bind():
    """Нефть/золото привязываются к фьючерсам BRM6/GDZ6."""
    from app.news import match_ticker_detail
    ok, _, _ = match_ticker_detail("Brent подорожал до $80 за баррель", "BRM6")
    assert ok
    ok, _, _ = match_ticker_detail("Золото выросло выше $3600", "GDZ6")
    assert ok


def test_macro_international():
    """ФРС/ЕЦБ/rate hike — макро-новости, бьются с любым тикером."""
    from app.news import match_ticker_detail
    ok, how, _ = match_ticker_detail("ФРС намекнула на rate hike в марте", "SBER")
    assert ok and how.startswith("macro")
