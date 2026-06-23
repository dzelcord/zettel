"""Дистилляция выделения в атомарную идею через Google Gemini API.

Происхождение и доверие: LLM только предлагает, решает пользователь. Оригинал
выделения сохраняется без изменений, идея помечается состоянием «предложено».

Ключ берётся только из переменной окружения GEMINI_API_KEY (или GOOGLE_API_KEY),
никогда не хардкодится. Если ключа нет, дистилляция недоступна, но импорт
продолжает работать без идей (поведение Фазы 1 сохраняется).
"""

import datetime
import json
import os
import re
import time
from typing import Optional

# Модель Gemini; можно переопределить переменной окружения GEMINI_MODEL.
MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash-lite")

# Состояние квоты: до какого момента (epoch) считаем лимит Gemini исчерпанным.
_quota_until = 0.0
_quota_scope = ""  # "day" — дневной лимит, "minute" — поминутный


def _next_local_midnight() -> float:
    now = datetime.datetime.now()
    tomorrow = (now + datetime.timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0)
    return tomorrow.timestamp()


def _note_quota(exc) -> None:
    """Запоминает попадание в лимит Gemini (429), оценивая масштаб лимита."""
    global _quota_until, _quota_scope
    msg = str(exc).lower()
    if "429" not in msg and "resource_exhausted" not in msg:
        return
    if "perday" in msg.replace(" ", "") or "per day" in msg:
        _quota_scope = "day"
        _quota_until = _next_local_midnight()
    else:
        _quota_scope = "minute"
        _quota_until = time.time() + 120


def _run(call):
    """Выполняет вызов к Gemini, отмечая исчерпание квоты; успех сбрасывает флаг."""
    global _quota_until, _quota_scope
    try:
        result = call()
        _quota_until = 0.0
        _quota_scope = ""
        return result
    except Exception as exc:
        _note_quota(exc)
        raise


def quota_status() -> dict:
    """Состояние квоты для UI: исчерпана ли и до какого времени."""
    now = time.time()
    if now >= _quota_until:
        return {"exhausted": False}
    return {
        "exhausted": True,
        "scope": _quota_scope,
        "until": datetime.datetime.fromtimestamp(_quota_until).isoformat(
            timespec="minutes"),
    }

# Системная подсказка задаёт роль и жёсткие правила происхождения.
_SYSTEM = (
    "Ты помощник читательского дневника. Из дословного выделения из книги ты "
    "формулируешь одну атомарную идею и предлагаешь оси. Атомарная идея — это "
    "одна законченная мысль на русском, без воды, своими словами, но верная "
    "источнику. Не выдумывай фактов, которых нет в выделении. "
    "Автора и эпоху определяй по названию книги (оно дано) и по содержанию: "
    "например, по заглавию произведения и характерным понятиям. Если уверенно "
    "определить автора или эпоху нельзя — верни пустую строку, не угадывай наобум. "
    "Понятие — это один ключевой термин, под который ложится идея. "
    "ВАЖНО: тебе дают список уже существующих понятий. Сначала постарайся выбрать "
    "понятие из этого списка дословно (контролируемый словарь). Новое понятие "
    "предлагай только если ни одно существующее не подходит по смыслу. "
    "Ответь строго JSON-объектом с ключами: idea, author, epoch, concept."
)

# Веб-версия: те же правила, но с доступом к поиску и без строгой схемы вывода
# (grounding нельзя совмещать с response_schema, поэтому просим JSON в тексте).
_SYSTEM_WEB = (
    "Ты помощник читательского дневника. Из дословного выделения из книги "
    "сформулируй одну атомарную идею (одна законченная мысль на русском, своими "
    "словами, верная источнику, без воды) и предложи оси. "
    "Автора и эпоху произведения определи по названию книги и фрагменту; при "
    "необходимости воспользуйся веб-поиском, чтобы установить автора и эпоху "
    "точно. Если даже после поиска неизвестно — пустая строка. Не выдумывай. "
    "Понятие — один ключевой термин. Тебе дают список уже существующих понятий: "
    "сначала постарайся выбрать понятие из него дословно (контролируемый словарь), "
    "новое предлагай только если ни одно не подходит. "
    "Ответь ТОЛЬКО JSON-объектом с ключами idea, author, epoch, concept, "
    "без пояснений и без ограждений кода."
)


def _parse_json(text: str) -> dict:
    """Разбирает JSON из ответа, снимая ограждения ```json ... ``` если есть."""
    t = (text or "").strip()
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
        t = re.sub(r"\s*```$", "", t).strip()
    return json.loads(t)

_DEFINE_SYSTEM = (
    "Ты помощник-словарь. Тебе дают слово или короткое выражение, выделенное при "
    "чтении (часто иностранное или редкое). Дай краткое значение или перевод на "
    "русском: одно-два предложения, по сути, без воды. Если это иностранное слово, "
    "сначала перевод, затем при необходимости короткое пояснение."
)


def _api_key() -> Optional[str]:
    return os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")


def is_available() -> bool:
    """Есть ли ключ для обращения к LLM."""
    return bool(_api_key())


def _client():
    # Импорт внутри функции: без ключа модуль не нужен на старте.
    from google import genai
    return genai.Client(api_key=_api_key())


def _normalize(data: dict) -> dict:
    return {
        "idea": (data.get("idea") or "").strip(),
        "author": (data.get("author") or "").strip(),
        "epoch": (data.get("epoch") or "").strip(),
        "concept": (data.get("concept") or "").strip(),
    }


def _build_user_text(highlight_text: str, color_name: str, book_title: str,
                     known_concepts=None) -> str:
    ctx = "Книга (название/файл): {}\n\n".format(book_title) if book_title else ""
    vocab = ""
    if known_concepts:
        # Ограничиваем длину, чтобы не раздувать запрос (контролируемый словарь).
        names = [c for c in known_concepts if c][:300]
        if names:
            vocab = (
                "Уже существующие понятия (выбирай из них; новое — только если ни "
                "одно не подходит):\n- " + "\n- ".join(names) + "\n\n"
            )
    return (
        "{vocab}{ctx}Цвет выделения: {color} (жёлтый — ключевое, зелёный — "
        "согласие, красный — возражение).\n\nВыделение:\n{text}"
    ).format(vocab=vocab, ctx=ctx, color=color_name, text=highlight_text)


def _distill_web(client, types, user_text: str) -> Optional[dict]:
    """Дистилляция с веб-поиском (grounding) для уверенного автора и эпохи."""
    response = _run(lambda: client.models.generate_content(
        model=MODEL,
        contents=user_text,
        config=types.GenerateContentConfig(
            system_instruction=_SYSTEM_WEB,
            tools=[types.Tool(google_search=types.GoogleSearch())],
        ),
    ))
    if not response.text:
        return None
    return _normalize(_parse_json(response.text))


def distill(highlight_text: str, color_name: str, book_title: str = "",
            use_web: bool = False, known_concepts=None) -> Optional[dict]:
    """Дистиллирует одно выделение в идею с осями.

    Возвращает dict с ключами idea, author, epoch, concept либо None, если
    ключа нет. Название книги передаётся как контекст для определения автора и
    эпохи. known_concepts — существующие понятия (контролируемый словарь): ИИ
    выбирает из них в первую очередь. При use_web модель может искать
    автора/эпоху в интернете; при сбое — тихий откат на обычный путь со схемой.
    """
    if not is_available():
        return None

    from google.genai import types

    client = _client()
    user_text = _build_user_text(highlight_text, color_name, book_title,
                                 known_concepts)

    if use_web:
        try:
            result = _distill_web(client, types, user_text)
            if result is not None:
                return result
        except Exception:
            pass  # веб недоступен/перегружен — продолжаем обычным путём

    response = _run(lambda: client.models.generate_content(
        model=MODEL,
        contents=user_text,
        config=types.GenerateContentConfig(
            system_instruction=_SYSTEM,
            response_mime_type="application/json",
            response_schema={
                "type": "object",
                "properties": {
                    "idea": {"type": "string"},
                    "author": {"type": "string"},
                    "epoch": {"type": "string"},
                    "concept": {"type": "string"},
                },
                "required": ["idea", "author", "epoch", "concept"],
            },
        ),
    ))
    text = response.text
    if not text:
        return None

    return _normalize(json.loads(text))


def define(term: str, context: str = "") -> Optional[str]:
    """Возвращает краткое значение/перевод термина или None, если нет ключа."""
    if not is_available():
        return None

    from google.genai import types

    client = _client()
    user_text = "Слово или выражение: {}".format(term)
    if context:
        user_text += "\nИсточник: {}".format(context)

    response = _run(lambda: client.models.generate_content(
        model=MODEL,
        contents=user_text,
        config=types.GenerateContentConfig(system_instruction=_DEFINE_SYSTEM),
    ))
    return (response.text or "").strip() or None


_LINK_SYSTEM = (
    "Ты помощник-аналитик аргументов в читательском дневнике. Тебе дают две "
    "атомарные идеи. Определи тип смысловой связи между ними, выбрав ровно одно "
    "значение из списка: исток, развивает, переосмысляет, противоречит, "
    "является примером, предполагает, нет связи. "
    "Пояснения: «исток» — одна идея восходит к другой как к источнику; "
    "«развивает» — одна продолжает и углубляет другую; «переосмысляет» — меняет "
    "смысл другой; «противоречит» — идеи несовместимы; «является примером» — одна "
    "частный случай другой; «предполагает» — одна невозможна без другой. "
    "Будь строг: если связь надуманна или её нет, верни «нет связи». "
    "Направление: \"ab\" — связь идёт от первой идеи ко второй, \"ba\" — наоборот. "
    "Ответь строго JSON-объектом с ключами type и direction."
)


def classify_link(a_text: str, b_text: str) -> Optional[dict]:
    """Классифицирует связь между двумя идеями.

    Возвращает dict {type, direction} либо None (нет ключа). type может быть
    «нет связи» — тогда вызывающая сторона связь не создаёт.
    """
    if not is_available():
        return None

    from google.genai import types

    client = _client()
    user_text = "Идея 1:\n{}\n\nИдея 2:\n{}".format(a_text, b_text)

    response = _run(lambda: client.models.generate_content(
        model=MODEL,
        contents=user_text,
        config=types.GenerateContentConfig(
            system_instruction=_LINK_SYSTEM,
            response_mime_type="application/json",
            response_schema={
                "type": "object",
                "properties": {
                    "type": {"type": "string"},
                    "direction": {"type": "string"},
                },
                "required": ["type", "direction"],
            },
        ),
    ))
    text = response.text
    if not text:
        return None

    data = json.loads(text)
    return {
        "type": (data.get("type") or "").strip().lower(),
        "direction": (data.get("direction") or "ab").strip().lower(),
    }
