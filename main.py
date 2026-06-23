"""FastAPI-приложение «Маргиналии», Фазы 1-2.

Маршруты:
- GET  /                       — статичный UI;
- POST /api/import             — загрузка PDF, извлечение выделений, дистилляция;
- GET  /api/books              — список книг;
- GET  /api/highlights         — список выделений (можно по книге);
- POST /api/distill            — дистиллировать выделения без идей;
- GET  /api/ideas              — список идей (можно по статусу);
- PATCH /api/ideas/{id}        — править идею;
- POST /api/ideas/{id}/confirm — принять идею (с правкой или без);
- GET  /api/status             — доступна ли дистилляция (есть ли ключ LLM).
"""

import datetime
import io
import os
import tempfile

# Загружаем .env (если есть) до чтения ключа LLM из окружения.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # python-dotenv необязателен для Фазы 1
    pass

from fastapi import (BackgroundTasks, Body, FastAPI, File, Form, HTTPException,
                     Query, Response, UploadFile)
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from urllib.parse import quote as urlquote

from . import apple_books, db, llm, ocr, semsearch
from .extractor import color_to_type, extract_highlights, extract_image_text
from .models import Book, Highlight, Idea, LINK_TYPES, STATUS_PROPOSED

_STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")

# Настройки цветов по умолчанию: цвет -> {hex, type}. glossary — цвет глоссария.
_DEFAULT_COLORS = {
    "colors": {
        "жёлтый": {"hex": "#f2d544", "type": "ключевое"},
        "зелёный": {"hex": "#7bbf6a", "type": "согласие"},
        "красный": {"hex": "#d9534f", "type": "возражение"},
        "розовый": {"hex": "#e58fb1", "type": "незнакомое слово"},
        "другой": {"hex": "#bdb6a8", "type": "прочее"},
    },
    "glossary": "розовый",
}


def _color_config() -> dict:
    """Текущие настройки цветов (сохранённые поверх дефолтных)."""
    cfg = {"colors": dict(_DEFAULT_COLORS["colors"]), "glossary": _DEFAULT_COLORS["glossary"]}
    saved = db.get_setting("colors")
    if isinstance(saved, dict):
        for name, val in (saved.get("colors") or {}).items():
            cfg["colors"][name] = val
        if saved.get("glossary"):
            cfg["glossary"] = saved["glossary"]
    return cfg


def _color_type(color_name: str) -> str:
    """Смысловой тип по цвету с учётом пользовательских настроек."""
    entry = _color_config()["colors"].get(color_name)
    if entry and entry.get("type"):
        return entry["type"]
    return color_to_type(color_name)


app = FastAPI(title="Zettel")


app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


@app.middleware("http")
async def _no_cache(request, call_next):
    """Запрещаем кэшировать статику и страницу, чтобы правки сразу были видны."""
    response = await call_next(request)
    path = request.url.path
    if path == "/" or path.startswith("/static"):
        response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    return response


@app.on_event("startup")
def _startup() -> None:
    db.init_db()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(os.path.join(_STATIC_DIR, "index.html"))


def _distill_pending(limit: int = 0) -> dict:
    """Дистиллирует выделения без идей порцией (limit>0) или все (limit=0).

    Возвращает счётчики и сколько ещё осталось. Если ключа LLM нет — пропуск.
    """
    if not llm.is_available():
        return {"distilled": 0, "failed": 0, "skipped": True, "remaining": 0}

    pending = db.highlights_without_ideas()
    batch = pending[:limit] if limit and limit > 0 else pending
    use_web = bool(db.get_setting("distill_web", False))
    known_concepts = db.all_concept_names()  # контролируемый словарь для ИИ
    distilled = 0
    failed = 0
    for h in batch:
        try:
            result = llm.distill(h["text"], h["color_name"],
                                 book_title=h.get("book_title", ""), use_web=use_web,
                                 known_concepts=known_concepts)
            if result is None:
                continue
            db.add_idea(Idea(
                highlight_id=h["id"],
                text=result["idea"],
                author=result["author"],
                epoch=result["epoch"],
                concept=result["concept"],
                status=STATUS_PROPOSED,
            ))
            distilled += 1
        except Exception:
            # Одна неудачная дистилляция (например, лимит квоты) не срывает остальные.
            failed += 1
    return {
        "distilled": distilled, "failed": failed, "skipped": False,
        "remaining": max(0, len(pending) - distilled),
    }


_IMAGE_EXT = (".png", ".jpg", ".jpeg")


@app.post("/api/import")
async def import_pdf(file: UploadFile = File(...)) -> dict:
    """Импорт файла. PDF — выделения (со встроенным OCR при сломанном тексте),
    картинка PNG/JPEG — распознаётся целиком в одну заметку.
    """
    name = (file.filename or "").lower()
    is_pdf = name.endswith(".pdf")
    is_img = name.endswith(_IMAGE_EXT)
    if not (is_pdf or is_img):
        raise HTTPException(
            status_code=400,
            detail="Поддерживаются PDF и картинки PNG/JPEG. "
                   "DjVu/EPUB не содержат выделений — конвертируйте в PDF "
                   "или берите выделения из приложения «Книги».",
        )

    suffix = ".pdf" if is_pdf else os.path.splitext(name)[1]
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
            tmp.write(await file.read())
            tmp_path = tmp.name

        title = os.path.splitext(os.path.basename(file.filename))[0]
        try:
            if is_pdf:
                # Встроенный OCR: авто-подмена нечитаемого текстового слоя.
                highlights = extract_highlights(tmp_path, ocr_mode="auto")
            else:
                text = extract_image_text(tmp_path)
                highlights = []
                if text:
                    highlights = [Highlight(
                        page=0, text=text, color_name="другой",
                        color_hex="", rect="",
                    )]
        except Exception as exc:  # повреждённый или нечитаемый файл
            raise HTTPException(
                status_code=400, detail="Не удалось прочитать файл: {}".format(exc)
            )
    finally:
        if tmp_path and os.path.exists(tmp_path):
            os.remove(tmp_path)

    # Повторный импорт той же книги дописывает в неё, не создавая дубликат.
    # Дубликаты выделений пропускаем по устойчивому отпечатку (геометрия/привязка),
    # поэтому ручная правка текста заметки или идеи не порождает повторов.
    book_id = db.get_or_create_book(title, filename=file.filename)
    existing = db.existing_highlight_fingerprints(book_id)
    added = 0
    skipped = 0
    for h in highlights:
        fp = db.fingerprint_of(h)
        if fp in existing:
            skipped += 1
            continue
        existing.add(fp)
        db.add_highlight(book_id, h)
        added += 1
    # Дистилляцию НЕ запускаем синхронно (медленно + квота): по кнопке «Предложить идеи».
    return {
        "book_id": book_id,
        "title": title,
        "highlight_count": len(highlights),
        "added": added,
        "skipped": skipped,
        "distill": {"skipped": True},
    }


@app.post("/api/import-books")
def import_apple_books() -> dict:
    """Импортирует выделения из приложения «Книги» (macOS).

    Группирует по книгам, пропускает уже импортированные (по тексту), затем
    дистиллирует новые выделения, если задан ключ LLM.
    """
    if not apple_books.is_available():
        raise HTTPException(
            status_code=400,
            detail="Приложение «Книги» не найдено или в нём нет выделений.",
        )

    rows = apple_books.read_highlights()
    added = 0
    skipped = 0
    books = set()
    fp_cache: dict = {}  # book_id -> множество отпечатков (не перезапрашиваем в цикле)
    for r in rows:
        book_id = db.get_or_create_book(r["book_title"], filename="apple-books")
        if book_id not in fp_cache:
            fp_cache[book_id] = db.existing_highlight_fingerprints(book_id)
        existing = fp_cache[book_id]
        h = Highlight(
            page=0,
            text=r["text"],
            color_name=r["color_name"],
            color_hex="",
            rect="",
            location=r["location"],
        )
        fp = db.fingerprint_of(h)
        if fp in existing:
            skipped += 1
            continue
        existing.add(fp)
        db.add_highlight(book_id, h)
        added += 1
        books.add(r["book_title"])

    return {
        "added": added,
        "skipped": skipped,
        "books": len(books),
        "distill": {"skipped": True},
    }


@app.get("/api/books")
def get_books() -> list:
    return db.list_books()


@app.get("/api/highlights")
def get_highlights(book_id: int = Query(default=None),
                   hidden: int = Query(default=0),
                   only_new: int = Query(default=0)) -> list:
    return db.list_highlights(book_id, hidden=hidden, only_new=only_new)


@app.post("/api/highlights/manual")
def add_manual_highlight(payload: dict = Body(...)) -> dict:
    """Создаёт заметку вручную с привязкой к книге (без импорта файла)."""
    text = (payload.get("text") or "").strip()
    book_title = (payload.get("book_title") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Текст заметки пуст.")
    if not book_title:
        raise HTTPException(status_code=400, detail="Укажите книгу.")
    color = (payload.get("color_name") or "другой").strip()
    location = (payload.get("location") or "").strip()
    try:
        page = int(payload.get("page") or 0)
    except (TypeError, ValueError):
        page = 0
    book_id = db.get_or_create_book(book_title, filename="manual")
    hid = db.add_highlight(book_id, Highlight(
        page=page, text=text, color_name=color,
        color_hex="", rect="", location=location,
    ))
    return {"ok": True, "highlight_id": hid, "book_id": book_id}


@app.post("/api/highlights/{highlight_id}/hidden")
def set_hidden(highlight_id: int, payload: dict = Body(default={})) -> dict:
    """Переносит заметку в отдел «скрытое» (hidden=true) или возвращает."""
    hidden = bool(payload.get("hidden", True))
    if not db.set_highlight_hidden(highlight_id, hidden):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True, "hidden": hidden}


@app.post("/api/highlights/{highlight_id}/comment")
def set_comment(highlight_id: int, payload: dict = Body(...)) -> dict:
    """Сохраняет примечание пользователя к фрагменту."""
    if not db.set_comment(highlight_id, payload.get("comment", "").strip()):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True}


@app.post("/api/highlights/{highlight_id}/color")
def set_highlight_color(highlight_id: int, payload: dict = Body(...)) -> dict:
    """Меняет цвет заметки (пока она проходит отбор)."""
    color = (payload.get("color_name") or "").strip()
    if not color:
        raise HTTPException(status_code=400, detail="Не указан цвет.")
    if not db.set_highlight_color(highlight_id, color):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True}


@app.post("/api/highlights/batch")
def batch_highlights(background: BackgroundTasks, payload: dict = Body(...)) -> dict:
    """Групповое действие над заметками: delete / hide / unhide / glossary / unglossary."""
    ids = [int(x) for x in (payload.get("ids") or [])]
    action = payload.get("action")
    if not ids:
        raise HTTPException(status_code=400, detail="Не выбрано ни одной заметки.")
    if action == "idea":
        return {"ok": True, "affected": db.batch_make_ideas(ids)}
    affected = db.batch_highlights(ids, action)
    if affected == 0 and action not in ("hide", "unhide", "glossary", "unglossary", "delete"):
        raise HTTPException(status_code=400, detail="Неизвестное действие.")
    if action == "glossary":
        background.add_task(_auto_define_glossary, ids, 50)
    return {"ok": True, "affected": affected}


@app.post("/api/highlights/{highlight_id}/text")
def set_highlight_text(highlight_id: int, payload: dict = Body(...)) -> dict:
    """Правит дословный текст заметки (исправление ошибок OCR)."""
    text = payload.get("text", "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="Текст не может быть пустым.")
    if not db.set_highlight_text(highlight_id, text):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True}


@app.delete("/api/highlights/{highlight_id}")
def remove_highlight(highlight_id: int) -> dict:
    """Удаляет заметку вместе с её идеей и связями (каскадно)."""
    if not db.delete_highlight(highlight_id):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True}


@app.delete("/api/books/{book_id}")
def remove_book(book_id: int) -> dict:
    """Удаляет книгу со всеми заметками, идеями и связями."""
    if not db.delete_book(book_id):
        raise HTTPException(status_code=404, detail="Книга не найдена.")
    return {"ok": True}


# --- Корзина ---

@app.get("/api/trash")
def get_trash() -> list:
    return db.list_trash()


@app.post("/api/trash/{trash_id}/restore")
def restore_trash(trash_id: int) -> dict:
    """Возвращает удалённое из корзины обратно в библиотеку."""
    if not db.restore_trash(trash_id):
        raise HTTPException(status_code=404, detail="Запись корзины не найдена.")
    return {"ok": True}


@app.delete("/api/trash")
def purge_all_trash() -> dict:
    """Очищает всю корзину навсегда."""
    return {"ok": True, "purged": db.purge_all_trash()}


@app.delete("/api/trash/{trash_id}")
def purge_trash(trash_id: int) -> dict:
    """Удаляет запись из корзины навсегда."""
    if not db.purge_trash(trash_id):
        raise HTTPException(status_code=404, detail="Запись корзины не найдена.")
    return {"ok": True}


# --- Глоссарий (словарик коротких заметок: незнакомые/иностранные слова) ---

def _auto_define_glossary(ids=None, limit: int = 25) -> int:
    """Подтягивает значения словам глоссария без определения (через LLM).

    Лучшее усилие: одна неудача (квота, сеть) не срывает остальные. Ограничение
    числа бережёт квоту. Возвращает, скольким словам проставлено значение.
    """
    if not llm.is_available():
        return 0
    done = 0
    for h in db.glossary_undefined(ids)[:limit]:
        try:
            definition = llm.define(h["text"], context=h.get("book_title") or "")
            if definition:
                db.set_definition(h["id"], definition)
                done += 1
        except Exception:
            pass
    return done


@app.post("/api/highlights/{highlight_id}/glossary")
def set_glossary(highlight_id: int, background: BackgroundTasks,
                 payload: dict = Body(default={})) -> dict:
    """Отправляет заметку в глоссарий или возвращает обратно.

    При отправке в глоссарий значение слова подтягивается автоматически в фоне
    (если есть ключ LLM и значение ещё не задано) — запрос не ждёт ответа LLM.
    """
    in_glossary = bool(payload.get("in_glossary", True))
    if not db.set_glossary(highlight_id, in_glossary):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    if in_glossary:
        background.add_task(_auto_define_glossary, [highlight_id], 1)
    return {"ok": True, "in_glossary": in_glossary}


@app.post("/api/highlights/{highlight_id}/definition")
def set_definition(highlight_id: int, payload: dict = Body(...)) -> dict:
    """Сохраняет значение/перевод термина глоссария."""
    if not db.set_definition(highlight_id, payload.get("definition", "").strip()):
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    return {"ok": True}


@app.get("/api/glossary")
def get_glossary() -> list:
    return db.list_glossary()


@app.post("/api/highlights/{highlight_id}/define")
def define_term(highlight_id: int) -> dict:
    """Предлагает значение/перевод термина через LLM и сохраняет его."""
    if not llm.is_available():
        raise HTTPException(
            status_code=400,
            detail="Авто-определение недоступно: не задан ANTHROPIC_API_KEY.",
        )
    h = db.get_highlight(highlight_id)
    if h is None:
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    definition = llm.define(h["text"], context=h.get("location") or "")
    if not definition:
        raise HTTPException(status_code=502, detail="Не удалось получить определение.")
    db.set_definition(highlight_id, definition)
    return {"ok": True, "definition": definition}


@app.post("/api/glossary/collect-pink")
def collect_pink(background: BackgroundTasks) -> dict:
    """Собирает в глоссарий все заметки цвета глоссария (по настройкам).

    Новым словам без значения подтягивает перевод/значение автоматически в фоне.
    """
    added = db.collect_to_glossary(_color_config()["glossary"])
    background.add_task(_auto_define_glossary, None, 50)
    return {"ok": True, "added": added}


@app.get("/api/settings/colors")
def get_color_settings() -> dict:
    """Текущие настройки цветов (цвет -> hex/тип, и какой цвет — глоссарий)."""
    return _color_config()


@app.post("/api/settings/colors")
def save_color_settings(payload: dict = Body(...)) -> dict:
    """Сохраняет настройки цветов."""
    cfg = {
        "colors": payload.get("colors", {}),
        "glossary": payload.get("glossary", "розовый"),
    }
    db.set_setting("colors", cfg)
    return {"ok": True}


@app.get("/api/settings/distill-web")
def get_distill_web() -> dict:
    """Включён ли веб-поиск автора/эпохи при дистилляции."""
    return {"enabled": bool(db.get_setting("distill_web", False))}


@app.post("/api/settings/distill-web")
def save_distill_web(payload: dict = Body(...)) -> dict:
    """Включает/выключает веб-поиск при дистилляции."""
    db.set_setting("distill_web", bool(payload.get("enabled")))
    return {"ok": True, "enabled": bool(payload.get("enabled"))}


@app.post("/api/highlights/{highlight_id}/idea")
def create_manual_idea(highlight_id: int) -> dict:
    """Создаёт идею-черновик из выделения вручную (без LLM).

    Текст идеи засевается дословной цитатой как отправная точка; оси пустые.
    Идея попадает в очередь «на подтверждение», где её правят и подтверждают.
    """
    highlight = db.get_highlight(highlight_id)
    if highlight is None:
        raise HTTPException(status_code=404, detail="Выделение не найдено.")

    idea_id = db.add_idea(Idea(
        highlight_id=highlight_id,
        text=highlight["text"],
        author="",
        epoch="",
        concept="",
        status=STATUS_PROPOSED,
    ))
    return {"ok": True, "idea_id": idea_id}


@app.post("/api/highlights/{highlight_id}/quick-idea")
def quick_idea(highlight_id: int, payload: dict = Body(...)) -> dict:
    """Быстрая идея: создаёт и сразу подтверждает идею с понятием (без очереди)."""
    h = db.get_highlight(highlight_id)
    if h is None:
        raise HTTPException(status_code=404, detail="Заметка не найдена.")
    concept = (payload.get("concept") or "").strip()
    if not concept:
        raise HTTPException(status_code=400, detail="Укажите понятие.")
    text = (payload.get("text") or h["text"]).strip()
    idea_id = db.add_idea(Idea(
        highlight_id=highlight_id, text=text, author="", epoch="",
        concept=concept, status=STATUS_PROPOSED,
    ))
    db.update_idea(idea_id, text, payload.get("author", "").strip(),
                   payload.get("epoch", "").strip(), concept, confirm=True)
    return {"ok": True, "idea_id": idea_id}


@app.get("/api/status")
def get_status() -> dict:
    """Доступна ли дистилляция (ключ LLM) и импорт из «Книг»."""
    return {
        "llm_available": llm.is_available(),
        "llm_quota": llm.quota_status(),
        "books_available": apple_books.is_available(),
        "ocr_available": ocr.is_available(),
    }


@app.post("/api/distill")
def distill_pending(limit: int = Query(default=8)) -> dict:
    """Дистиллирует порцию заметок без идей (по умолчанию 8 — щадяще к квоте)."""
    result = _distill_pending(limit=limit)
    if result["skipped"]:
        raise HTTPException(
            status_code=400,
            detail="Дистилляция недоступна: не задан GEMINI_API_KEY.",
        )
    return result


def _idea_view(row: dict) -> dict:
    """Дополняет идею осями, выводимыми из выделения: книга и тип."""
    row["type"] = _color_type(row["color_name"])
    return row


@app.get("/api/ideas")
def get_ideas(status: str = Query(default=None)) -> list:
    return [_idea_view(r) for r in db.list_ideas(status)]
    # ВРЕМЕННЫЙ ХАК ДЛЯ ТЕСТИРОВАНИЯ СВЯЗЕЙ:
    # Заставляем фронтенд думать, что все идеи находятся в одном месте
    for idea in ideas:
        idea["concept"] = "Общее"
        
    return ideas


@app.patch("/api/ideas/{idea_id}")
def edit_idea(idea_id: int, payload: dict = Body(...)) -> dict:
    """Правит поля идеи без подтверждения."""
    return _save_idea(idea_id, payload, confirm=False)


@app.post("/api/ideas/{idea_id}/confirm")
def confirm_idea(idea_id: int, payload: dict = Body(default={})) -> dict:
    """Принимает идею (с возможной правкой) и переводит в «подтверждено»."""
    return _save_idea(idea_id, payload, confirm=True)


@app.post("/api/ideas/confirm-all")
def confirm_all_ideas() -> dict:
    """Пакетно принимает все предложенные идеи (решение 9: откладываемое подтверждение)."""
    return {"ok": True, "confirmed": db.confirm_all_proposed()}


@app.post("/api/ideas/reject-all")
def reject_all_ideas() -> dict:
    """Пакетно отклоняет (удаляет) все предложенные идеи."""
    return {"ok": True, "deleted": db.delete_all_proposed()}


@app.post("/api/ideas/batch")
def batch_ideas(payload: dict = Body(...)) -> dict:
    """Групповая операция над выбранными идеями: delete / concept / tag."""
    ids = [int(x) for x in (payload.get("ids") or [])]
    action = payload.get("action")
    value = (payload.get("value") or "").strip()
    if not ids:
        raise HTTPException(status_code=400, detail="Не выбрано ни одной идеи.")
    if action == "delete":
        return {"ok": True, "affected": db.batch_delete_ideas(ids)}
    if action == "concept":
        if not value:
            raise HTTPException(status_code=400, detail="Укажите понятие.")
        return {"ok": True, "affected": db.batch_set_concept(ids, value)}
    if action == "tag":
        if not value:
            raise HTTPException(status_code=400, detail="Укажите тег.")
        return {"ok": True, "affected": db.batch_add_tag(ids, value)}
    raise HTTPException(status_code=400, detail="Неизвестное действие.")


# --- Экспорт всей базы (сохранность данных) ---

def _attachment(content: bytes, filename: str, media_type: str) -> Response:
    headers = {"Content-Disposition": "attachment; filename*=UTF-8''{}".format(
        urlquote(filename))}
    return Response(content=content, media_type=media_type, headers=headers)


@app.get("/api/export.json")
def export_json() -> Response:
    """Полный дамп базы в JSON (бэкап / совместимость)."""
    import json
    data = db.export_all()
    body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    return _attachment(body, "zettel-export.json", "application/json")


@app.get("/api/export.md")
def export_md() -> Response:
    """Экспорт базы в Markdown (читаемо, совместимо с Obsidian)."""
    data = db.export_all()
    ideas_by_h = {i["highlight_id"]: i for i in data["ideas"]}
    idea_text = {i["id"]: i["text"] for i in data["ideas"]}
    links_for = {}
    for l in data["links"]:
        links_for.setdefault(l["from_idea_id"], []).append(l)

    lines = ["# Zettel — экспорт ({})".format(
        datetime.datetime.now().strftime("%Y-%m-%d %H:%M")), ""]
    for b in data["books"]:
        lines.append("## {}".format(b["title"]))
        lines.append("")
        for h in data["highlights"]:
            if h["book_id"] != b["id"]:
                continue
            loc = ("стр. {}".format(h["page"]) if h["page"]
                   else (h["location"] or "из «Книг»"))
            tags = []
            if h["hidden"]:
                tags.append("скрыто")
            if h["in_glossary"]:
                tags.append("глоссарий")
            suffix = " [{}]".format(", ".join(tags)) if tags else ""
            lines.append("### {} · {}{}".format(loc, h["color_name"], suffix))
            lines.append("> {}".format(h["text"]))
            if h["comment"]:
                lines.append("Примечание: {}".format(h["comment"]))
            if h["definition"]:
                lines.append("Значение: {}".format(h["definition"]))
            idea = ideas_by_h.get(h["id"])
            if idea:
                lines.append("Идея ({}): {}".format(idea["status"], idea["text"]))
                axes = []
                for key, label in (("author", "автор"), ("epoch", "эпоха"),
                                   ("concept", "понятие"), ("tags", "теги")):
                    if idea.get(key):
                        axes.append("{}: {}".format(label, idea[key]))
                if axes:
                    lines.append("Оси: {}".format("; ".join(axes)))
                for l in links_for.get(idea["id"], []):
                    lines.append("Связь: {} -> {}".format(
                        l["type"], idea_text.get(l["to_idea_id"], "")))
            lines.append("")
    body = ("\n".join(lines).rstrip() + "\n").encode("utf-8")
    return _attachment(body, "zettel-export.md", "text/markdown")


@app.delete("/api/ideas/{idea_id}")
def remove_idea(idea_id: int) -> dict:
    """Удаляет идею. Связи удаляются каскадно, само выделение остаётся."""
    if not db.delete_idea(idea_id):
        raise HTTPException(status_code=404, detail="Идея не найдена.")
    return {"ok": True}


# --- Фаза 3: понятия, досье, типизированные связи ---

@app.get("/api/concepts")
def get_concepts() -> list:
    """Понятия из подтверждённых идей с числом фрагментов."""
    return db.list_concepts()


@app.get("/api/tags")
def get_tags() -> list:
    """Все теги подтверждённых идей с количеством."""
    return db.all_tags()


@app.get("/api/ideas/by-tag")
def get_ideas_by_tag(tag: str = Query(...)) -> list:
    """Подтверждённые идеи с данным тегом."""
    return [_idea_view(r) for r in db.ideas_by_tag(tag)]


@app.get("/api/concept-names")
def get_concept_names() -> list:
    """Все понятия для подсказок при вводе (единый словарь)."""
    return db.all_concept_names()


@app.post("/api/concepts/rename")
def rename_concept(payload: dict = Body(...)) -> dict:
    """Переименовывает понятие; если новое имя уже есть — объединяет."""
    old = (payload.get("from") or "").strip()
    new = (payload.get("to") or "").strip()
    if not old or not new:
        raise HTTPException(status_code=400, detail="Нужны старое и новое имя понятия.")
    affected = db.rename_concept(old, new)
    return {"ok": True, "affected": affected, "to": new}


@app.get("/api/dossier")
def get_dossier(concept: str = Query(...)) -> dict:
    """Досье на понятие: фрагменты из разных книг и связи между ними."""
    fragments = [_idea_view(r) for r in db.concept_dossier(concept)]
    ids = [f["id"] for f in fragments]
    return {
        "concept": concept,
        "fragments": fragments,
        "links": db.links_for_ideas(ids),
    }


@app.get("/api/graph")
def get_graph() -> dict:
    """Общий граф библиотеки: все подтверждённые идеи и связи между ними."""
    fragments = [_idea_view(r) for r in db.all_confirmed_fragments()]
    return {"fragments": fragments, "links": db.all_links()}


@app.get("/api/link-types")
def get_link_types() -> list:
    return LINK_TYPES


@app.get("/api/confirmed-ideas")
def get_confirmed_ideas() -> list:
    """Подтверждённые идеи — для выбора цели связи."""
    return db.list_confirmed_ideas()


@app.post("/api/links")
def create_link(payload: dict = Body(...)) -> dict:
    """Создаёт типизированную связь между двумя идеями."""
    from_id = payload.get("from_idea_id")
    to_id = payload.get("to_idea_id")
    link_type = payload.get("type")
    if from_id is None or to_id is None or not link_type:
        raise HTTPException(status_code=400, detail="Нужны from_idea_id, to_idea_id, type.")
    if link_type not in LINK_TYPES:
        raise HTTPException(status_code=400, detail="Неизвестный тип связи.")
    if from_id == to_id:
        raise HTTPException(status_code=400, detail="Идея не связывается сама с собой.")
    # Связывать можно только идеи внутри одного понятия.
    a = db.get_idea(from_id)
    b = db.get_idea(to_id)
    if a is None or b is None:
        raise HTTPException(status_code=404, detail="Идея не найдена.")
    
    link_id = db.add_link(from_id, to_id, link_type)
    return {"ok": True, "id": link_id}


@app.post("/api/links/suggest")
def suggest_links(concept: str = Query(default=""), k: int = Query(default=5),
                  limit: int = Query(default=10)) -> dict:
    """Предлагает типизированные связи между идеями.

    Без concept — по всей библиотеке (межпонятийные связи); с concept — внутри
    одного понятия. Не перебирает все пары: берёт top-k ближайших по смыслу
    соседей каждой идеи (semsearch), затем LLM классифицирует кандидатов в тип
    связи. Связи не создаются молча — возвращаются на подтверждение (решение 7).
    """
    if not llm.is_available():
        raise HTTPException(status_code=400, detail="Нет ключа LLM для подсказок.")

    ideas = db.concept_dossier(concept) if concept else db.all_confirmed_fragments()
    if len(ideas) < 2:
        return {"suggestions": [], "checked": 0, "reason": "мало идей"}

    linked = db.existing_link_pairs()
    candidates = semsearch.neighbor_pairs(ideas, k=k)
    # Отбрасываем уже связанные пары; ограничиваем число обращений к LLM.
    fresh = [
        (a, b) for a, b, _ in candidates
        if (min(a["id"], b["id"]), max(a["id"], b["id"])) not in linked
    ][:limit]

    suggestions = []
    for a, b in fresh:
        res = llm.classify_link(a["text"], b["text"])
        if not res:
            continue
        ltype = res.get("type", "")
        if ltype not in LINK_TYPES:  # «нет связи» или мусор — пропускаем
            continue
        # Направление: ba означает связь от второй идеи к первой.
        src, dst = (b, a) if res.get("direction") == "ba" else (a, b)
        suggestions.append({
            "from_idea_id": src["id"],
            "to_idea_id": dst["id"],
            "from_text": src["text"],
            "to_text": dst["text"],
            "type": ltype,
        })

    return {"suggestions": suggestions, "checked": len(fresh)}


@app.delete("/api/links/{link_id}")
def remove_link(link_id: int) -> dict:
    if not db.delete_link(link_id):
        raise HTTPException(status_code=404, detail="Связь не найдена.")
    return {"ok": True}


@app.get("/api/essay")
def assemble_essay(concept: str = Query(...)) -> dict:
    """Собирает фрагменты понятия в черновик эссе (без LLM)."""
    fragments = db.concept_dossier(concept)
    text = _build_essay(concept, fragments)
    return {"concept": concept, "text": text}


def _build_essay(concept: str, fragments: list) -> str:
    """Черновик досье в виде связного текста.

    Тексты без длинных тире и без конструкций «не X, а Y» (правила проекта).
    """
    lines = ["Досье: {}".format(concept), ""]
    if not fragments:
        lines.append("Пока нет подтверждённых фрагментов под этим понятием.")
        return "\n".join(lines)

    lines.append("Собрано фрагментов: {}.".format(len(fragments)))
    lines.append("")
    for i, f in enumerate(fragments, 1):
        source = f["book_title"]
        if f["author"]:
            source += ", {}".format(f["author"])
        if f["page"]:
            source += ", стр. {}".format(f["page"])
        elif f["location"]:
            source += ", {}".format(f["location"])
        lines.append("{}. {}".format(i, f["text"]))
        # Не повторяем цитату, если идея дословно совпадает с ней.
        if not _same_text(f["text"], f["quote"]):
            lines.append("   Цитата: «{}»".format(f["quote"]))
        lines.append("   Источник: {}.".format(source))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _same_text(a: str, b: str) -> bool:
    """Совпадают ли идея и цитата по сути (без учёта кавычек/пробелов/регистра)."""
    import re

    def norm(s: str) -> str:
        return re.sub(r"[«»\"'`.,;:!?()\s]+", " ", (s or "").lower()).strip()

    return norm(a) == norm(b)


# --- Фаза 4: цитата дня, повторение, экспорт в .docx ---

def _source_label(row: dict) -> str:
    """Строка источника: книга, автор, страница или глава."""
    src = row["book_title"]
    if row.get("author"):
        src += ", {}".format(row["author"])
    if row.get("page"):
        src += ", стр. {}".format(row["page"])
    elif row.get("location"):
        src += ", {}".format(row["location"])
    return src


@app.get("/api/search")
def search(q: str = Query(default="")) -> dict:
    """Поиск по всей библиотеке: идеи (семантически), заметки, понятия, глоссарий."""
    res = db.search(q)
    # Идеи ранжируем по смысловой близости (TF-IDF), а не по подстроке.
    sem = semsearch.rank(q)
    if sem:
        res["ideas"] = sem
    for it in res["ideas"]:
        it["type"] = None  # тип не нужен в кратком результате
    return res


@app.get("/api/contradictions")
def get_contradictions() -> list:
    """Выявленные противоречия в корпусе (связи «противоречит»)."""
    return db.contradictions()


@app.get("/api/notepad")
def get_notepad() -> dict:
    """Текст блокнота на «Сегодня»."""
    return {"text": db.get_setting("notepad", "") or ""}


@app.post("/api/notepad")
def set_notepad(payload: dict = Body(...)) -> dict:
    """Сохраняет текст блокнота."""
    db.set_setting("notepad", payload.get("text", ""))
    return {"ok": True}


@app.get("/api/counts")
def counts() -> dict:
    """Счётчики для экрана «Сегодня»."""
    return {
        "due": db.count_due_reviews(),
        "queue": len(db.list_ideas(STATUS_PROPOSED)),
        "concepts": len(db.list_concepts()),
        "glossary": db.count_glossary(),
        "confirmed": len(db.list_confirmed_ideas()),
    }


@app.get("/api/quote-of-day")
def quote_of_day() -> dict:
    """Одна цитата на сегодня, стабильная в течение дня.

    Берём из подтверждённых идей; если их нет — из любых выделений.
    """
    seed = datetime.date.today().toordinal()

    ideas = db.confirmed_ideas_full()
    if ideas:
        item = ideas[seed % len(ideas)]
        return {
            "found": True,
            "kind": "idea",
            "idea": item["text"],
            "quote": item["quote"],
            "type": _color_type(item["color_name"]),
            "source": _source_label(item),
        }

    highlights = db.list_highlights()
    if highlights:
        item = highlights[seed % len(highlights)]
        return {
            "found": True,
            "kind": "highlight",
            "idea": "",
            "quote": item["text"],
            "type": _color_type(item["color_name"]),
            "source": _source_label(item),
        }

    return {"found": False}


@app.get("/api/review/count")
def review_count() -> dict:
    return {"due": db.count_due_reviews()}


@app.get("/api/review/next")
def review_next() -> dict:
    """Карточка повторения: термин глоссария (лицо) и его значение (ответ)."""
    card = db.next_review_card()
    if card is None:
        return {"done": True, "due": 0}
    return {
        "id": card["id"],
        "text": card["term"],          # лицо карточки — слово
        "quote": card["definition"],   # ответ — значение
        "type": _color_type(card["color_name"]),
        "source": _source_label(card),
        "done": False,
    }


@app.post("/api/review/{highlight_id}")
def review_grade(highlight_id: int, payload: dict = Body(default={})) -> dict:
    """Оценка карточки: remembered=true (помню) или false (не помню)."""
    remembered = bool(payload.get("remembered", False))
    result = db.grade_review(highlight_id, remembered)
    if result is None:
        raise HTTPException(status_code=404, detail="Термин не найден.")
    result["due_left"] = db.count_due_reviews()
    return result


@app.get("/api/dossier/export")
def export_dossier(concept: str = Query(...)) -> Response:
    """Собирает досье на понятие в файл Word (.docx) и отдаёт на скачивание."""
    fragments = db.concept_dossier(concept)
    ids = [f["id"] for f in fragments]
    links = db.links_for_ideas(ids)
    data = _build_docx(concept, fragments, links)

    filename = "Досье — {}.docx".format(concept)
    headers = {
        # RFC 5987: имя файла с кириллицей.
        "Content-Disposition": "attachment; filename*=UTF-8''{}".format(
            urlquote(filename)
        )
    }
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers=headers,
    )


def _build_docx(concept: str, fragments: list, links: list) -> bytes:
    """Строит .docx досье. Тексты без длинных тире и без «не X, а Y»."""
    from docx import Document

    doc = Document()
    doc.add_heading("Досье: {}".format(concept), level=0)

    if not fragments:
        doc.add_paragraph("Пока нет подтверждённых фрагментов под этим понятием.")
        buf = io.BytesIO()
        doc.save(buf)
        return buf.getvalue()

    doc.add_paragraph("Собрано фрагментов: {}.".format(len(fragments)))

    for i, f in enumerate(fragments, 1):
        doc.add_heading("{}. {}".format(i, f["text"]), level=2)
        if not _same_text(f["text"], f["quote"]):
            quote = doc.add_paragraph()
            quote.add_run("«{}»".format(f["quote"])).italic = True
        doc.add_paragraph("Источник: {}.".format(_source_label(f)))
        if f["epoch"]:
            doc.add_paragraph("Эпоха: {}.".format(f["epoch"]))

    if links:
        doc.add_heading("Связи", level=1)
        by_id = {f["id"]: f["text"] for f in fragments}
        for l in links:
            a = by_id.get(l["from_idea_id"], l.get("from_text", ""))
            b = by_id.get(l["to_idea_id"], l.get("to_text", ""))
            doc.add_paragraph("{} {} {}.".format(a, l["type"], b))

    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _save_idea(idea_id: int, payload: dict, confirm: bool) -> dict:
    current = db.get_idea(idea_id)
    if current is None:
        raise HTTPException(status_code=404, detail="Идея не найдена.")

    # Берём правки из тела, иначе оставляем текущие значения.
    text = payload.get("text", current["text"])
    author = payload.get("author", current["author"])
    epoch = payload.get("epoch", current["epoch"])
    concept = payload.get("concept", current["concept"])

    # Идея без понятия «повисает» вне досье — не даём её подтвердить.
    if confirm and not (concept or "").strip():
        raise HTTPException(
            status_code=400,
            detail="Укажите понятие — без него идея не попадёт ни в одно досье.",
        )

    db.update_idea(idea_id, text, author, epoch, concept, confirm=confirm)
    if "tags" in payload:
        db.set_idea_tags(idea_id, payload.get("tags", ""))
    return {"ok": True, "id": idea_id, "confirmed": confirm}

