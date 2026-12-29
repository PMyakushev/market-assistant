"""Тесты волны 20–21 (28.12): журнал действий агента + GPT-разбор новостей.

Изоляция живых данных (факт 11 PROJECT_MEMORY): пути журналов патчатся в tmp_path.
"""
from app import agent
import app.news as news


# ==================== журнал действий агента ====================

def test_agent_activity_journal(tmp_path, monkeypatch):
    """_log_act пишет и в память, и в jsonl; _load_act восстанавливает ленту."""
    monkeypatch.setattr(agent, "_ACT_PATH", tmp_path / "act.jsonl")
    agent._activity.clear()
    agent._log_act("run", "тестовый прогон")
    agent._log_act("wait", "жду 5 мин")
    evs = agent.activity(5)
    assert evs[0]["kind"] == "wait" and evs[0]["text"] == "жду 5 мин"  # свежие первыми
    assert evs[1]["text"] == "тестовый прогон"
    assert len(agent.activity(1)) == 1
    # файл записан и читается обратно (переживает рестарт бэкенда)
    agent._activity.clear()
    agent._load_act()
    assert agent.activity(5)[1]["kind"] == "run"


def test_agent_activity_module_has_endpoint():
    """GET /api/agent/activity зарегистрирован в FastAPI."""
    from app.main import app
    paths = {r.path for r in app.routes}
    assert "/api/agent/activity" in paths


# ==================== GPT-разбор новостей ====================

def test_extract_gpt_keywords():
    ans = ("ВЫВОД: фон негативный.\nЧТО ДЕЛАТЬ: держать.\n"
           "КЛЮЧЕВЫЕ СЛОВА: санкц, девальвац, opec")
    assert news.extract_gpt_keywords(ans) == ["санкц", "девальвац", "opec"]
    assert news.extract_gpt_keywords("ответ без блока слов") == []


def test_add_gpt_keywords_and_match(tmp_path, monkeypatch):
    """Слова GPT сохраняются (без дублей/мусора) и участвуют в поиске новостей."""
    monkeypatch.setattr(news, "_GPT_KW_PATH", tmp_path / "kw.json")
    merged = news.add_gpt_keywords("валюта", ["дедолларизац", "дедолларизац", "а"])
    assert "дедолларизац" in merged
    assert "а" not in merged          # слишком короткое отсечено
    assert merged.count("дедолларизац") == 1
    # поиск по направлению ловит новость с новым словом
    assert news.match_direction("Дедолларизация расчётов ускоряется", "валюта")


def test_news_gpt_prompt_form():
    """Промпт — полноценная форма: направление, тон, вопрос, формат ответа."""
    digest = {"direction": "валюта", "hours": 24, "count": 2, "tone": -1,
              "impact": "Тест", "items": [
                  {"ts": "2026-12-28T10:00:00+00:00", "source": "ТАСС", "title": "Курс рубля"}]}
    p = news.news_gpt_prompt(digest, "что ждёт рубль?")
    assert "Направление: валюта" in p
    assert "Вопрос владельца: что ждёт рубль?" in p
    assert "КЛЮЧЕВЫЕ СЛОВА" in p and "ЧТО ДЕЛАТЬ" in p and "ВЫВОД" in p
    assert "Курс рубля" in p


def test_news_gpt_endpoints_registered():
    from app.main import app
    paths = {r.path for r in app.routes}
    assert "/api/news/gpt-analyze" in paths
    assert "/api/news/gpt-keywords" in paths
