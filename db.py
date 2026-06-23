"""Хранилище SQLite для Фазы 1.

Две таблицы: книги и выделения. Никаких идей/осей/связей — это следующие фазы.
"""

import json
import os
import sqlite3
from datetime import datetime
from typing import List

from .models import Book, Highlight, Idea, STATUS_CONFIRMED, STATUS_PROPOSED

# База лежит рядом с проектом, в data/. Каталог создаётся при инициализации.
_DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data")
# Путь к базе можно переопределить переменной окружения (удобно для тестов).
DB_PATH = os.environ.get("MARGINALIA_DB", os.path.join(_DATA_DIR, "marginalia.db"))

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    filename    TEXT NOT NULL,
    title       TEXT NOT NULL,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS highlights (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id     INTEGER NOT NULL REFERENCES books(id) ON DELETE CASCADE,
    page        INTEGER NOT NULL,
    text        TEXT NOT NULL,
    source_text TEXT NOT NULL DEFAULT '',  -- исходный извлечённый текст, не меняется при правках (для дедупликации)
    color_name  TEXT NOT NULL,
    color_hex   TEXT NOT NULL,
    rect        TEXT NOT NULL,
    location    TEXT NOT NULL DEFAULT '',
    hidden      INTEGER NOT NULL DEFAULT 0,  -- 1 = скрыто (отдел «скрытое»)
    in_glossary INTEGER NOT NULL DEFAULT 0,  -- 1 = в глоссарии (словарик)
    definition  TEXT NOT NULL DEFAULT '',    -- значение/перевод для глоссария
    comment     TEXT NOT NULL DEFAULT '',    -- примечание пользователя к фрагменту
    review_due  TEXT,                         -- дата повторения термина глоссария
    review_step INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_highlights_book ON highlights(book_id);

CREATE TABLE IF NOT EXISTS ideas (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    highlight_id INTEGER NOT NULL UNIQUE REFERENCES highlights(id) ON DELETE CASCADE,
    text         TEXT NOT NULL,
    author       TEXT NOT NULL DEFAULT '',
    epoch        TEXT NOT NULL DEFAULT '',
    concept      TEXT NOT NULL DEFAULT '',
    status       TEXT NOT NULL,
    created_at   TEXT NOT NULL,
    confirmed_at TEXT,
    review_due   TEXT,              -- дата следующего повторения (YYYY-MM-DD)
    review_step  INTEGER NOT NULL DEFAULT 0,  -- ступень интервала
    tags         TEXT NOT NULL DEFAULT ''     -- теги через запятую
);

CREATE INDEX IF NOT EXISTS idx_ideas_status ON ideas(status);

CREATE TABLE IF NOT EXISTS links (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    from_idea_id INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    to_idea_id   INTEGER NOT NULL REFERENCES ideas(id) ON DELETE CASCADE,
    type         TEXT NOT NULL,
    created_at   TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_links_from ON links(from_idea_id);
CREATE INDEX IF NOT EXISTS idx_links_to ON links(to_idea_id);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trash (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,    -- book / highlight / idea
    label      TEXT NOT NULL,    -- что это было (для списка корзины)
    payload    TEXT NOT NULL,    -- JSON-снимок строк для восстановления
    deleted_at TEXT NOT NULL
);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db() -> None:
    """Создаёт каталог data/ и таблицы, если их ещё нет."""
    os.makedirs(_DATA_DIR, exist_ok=True)
    with _connect() as conn:
        conn.executescript(_SCHEMA)
        _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """Лёгкие миграции для уже существующих баз (SQLite не умеет ADD IF NOT EXISTS)."""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(highlights)")}
    if "source_text" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN source_text TEXT NOT NULL DEFAULT ''")
        # Бэкап исходного текста для уже существующих строк: для PDF дедупликация
        # всё равно опирается на геометрию (страница+rect), а текст — запасной путь.
        conn.execute("UPDATE highlights SET source_text = text WHERE source_text = ''")
    if "location" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN location TEXT NOT NULL DEFAULT ''")
    if "hidden" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN hidden INTEGER NOT NULL DEFAULT 0")
    if "in_glossary" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN in_glossary INTEGER NOT NULL DEFAULT 0")
    if "definition" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN definition TEXT NOT NULL DEFAULT ''")
    if "comment" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN comment TEXT NOT NULL DEFAULT ''")
    if "review_due" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN review_due TEXT")
    if "review_step" not in cols:
        conn.execute("ALTER TABLE highlights ADD COLUMN review_step INTEGER NOT NULL DEFAULT 0")
    icols = {r["name"] for r in conn.execute("PRAGMA table_info(ideas)")}
    if "review_due" not in icols:
        conn.execute("ALTER TABLE ideas ADD COLUMN review_due TEXT")
    if "review_step" not in icols:
        conn.execute("ALTER TABLE ideas ADD COLUMN review_step INTEGER NOT NULL DEFAULT 0")
    if "tags" not in icols:
        conn.execute("ALTER TABLE ideas ADD COLUMN tags TEXT NOT NULL DEFAULT ''")
    # Сливаем понятия, отличающиеся только регистром (например, «любовь»/«Любовь»).
    merge_concept_cases(conn)


def add_book(book: Book, highlights: List[Highlight]) -> int:
    """Сохраняет книгу и её выделения одной транзакцией. Возвращает id книги."""
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO books (filename, title, imported_at) VALUES (?, ?, ?)",
            (book.filename, book.title, now),
        )
        book_id = cur.lastrowid
        conn.executemany(
            """INSERT INTO highlights
                   (book_id, page, text, source_text, color_name, color_hex,
                    rect, location, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [
                (book_id, h.page, h.text, h.text, h.color_name, h.color_hex,
                 h.rect, h.location, now)
                for h in highlights
            ],
        )
        return book_id


def get_or_create_book(title: str, filename: str = "") -> int:
    """Возвращает id книги по названию, создавая её при отсутствии.

    Нужен для импорта из «Книг»: повторный импорт пишет в ту же книгу.
    """
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        row = conn.execute(
            "SELECT id FROM books WHERE title = ?", (title,)
        ).fetchone()
        if row:
            return row["id"]
        cur = conn.execute(
            "INSERT INTO books (filename, title, imported_at) VALUES (?, ?, ?)",
            (filename, title, now),
        )
        return cur.lastrowid


def existing_highlight_texts(book_id: int) -> set:
    """Множество текстов выделений книги — для пропуска дубликатов при импорте."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT text FROM highlights WHERE book_id = ?", (book_id,)
        ).fetchall()
    return {r["text"] for r in rows}


def _norm_text(s: str) -> str:
    """Нормализует текст для сравнения: схлопывает пробелы, в нижний регистр."""
    return " ".join((s or "").split()).lower()


def highlight_fingerprint(location: str, page, rect: str, source_text: str) -> str:
    """Устойчивый отпечаток выделения для дедупликации при повторном импорте.

    Не зависит от ручной правки текста заметки или идеи: опирается на
    стабильные метаданные источника. Приоритет: точная привязка из «Книг»
    (location), затем геометрия выделения в PDF (страница + прямоугольник),
    и лишь в крайнем случае нормализованный исходный текст.
    """
    if location:
        return "loc:" + location.strip()
    if rect:
        return "pos:{}:{}".format(page, rect.strip())
    return "txt:" + _norm_text(source_text)


def fingerprint_of(h) -> str:
    """Отпечаток для входящего выделения (объект Highlight) при импорте."""
    return highlight_fingerprint(h.location, h.page, h.rect, h.text)


def existing_highlight_fingerprints(book_id: int) -> set:
    """Отпечатки уже сохранённых выделений книги — чтобы не плодить дубликаты.

    Использует source_text (исходный текст), поэтому правка текста заметки
    или идеи не ломает распознавание уже импортированного выделения.
    """
    with _connect() as conn:
        rows = conn.execute(
            """SELECT page, rect, location,
                      CASE WHEN source_text <> '' THEN source_text ELSE text END AS src
                 FROM highlights WHERE book_id = ?""",
            (book_id,),
        ).fetchall()
    return {
        highlight_fingerprint(r["location"], r["page"], r["rect"], r["src"])
        for r in rows
    }


def add_highlight(book_id: int, h: Highlight) -> int:
    """Добавляет одно выделение к книге. Возвращает id."""
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO highlights
                   (book_id, page, text, source_text, color_name, color_hex,
                    rect, location, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (book_id, h.page, h.text, h.text, h.color_name, h.color_hex, h.rect,
             h.location, now),
        )
        return cur.lastrowid


def list_books() -> List[dict]:
    """Все книги с числом выделений, новые сверху."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT b.id, b.title, b.filename, b.imported_at,
                      COUNT(h.id) AS highlight_count
                 FROM books b
                 LEFT JOIN highlights h ON h.book_id = b.id
                GROUP BY b.id
                ORDER BY b.imported_at DESC"""
        ).fetchall()
    return [dict(r) for r in rows]


def list_highlights(book_id: int = None, hidden: int = 0,
                    only_new: int = 0) -> List[dict]:
    """Список выделений с названием книги.

    hidden: 0 — только видимые (по умолчанию), 1 — только скрытые.
    only_new=1 — только те, из которых ещё не сделана идея.
    Если задан book_id — только эта книга. Сортировка: книга, затем страница.
    """
    query = """
        SELECT h.id, h.page, h.text, h.color_name, h.color_hex, h.rect, h.location,
               h.hidden, h.in_glossary, h.comment, h.created_at,
               b.title AS book_title, b.id AS book_id,
               EXISTS(SELECT 1 FROM ideas i WHERE i.highlight_id = h.id) AS has_idea
          FROM highlights h
          JOIN books b ON b.id = h.book_id
         WHERE h.hidden = ?
    """
    params: list = [hidden]
    # В обычном списке (видимые) не показываем заметки, ушедшие в глоссарий.
    if hidden == 0:
        query += " AND h.in_glossary = 0"
    if book_id is not None:
        query += " AND b.id = ?"
        params.append(book_id)
    if only_new:
        query += " AND NOT EXISTS(SELECT 1 FROM ideas i WHERE i.highlight_id = h.id)"
    query += " ORDER BY b.title, h.page, h.id"
    params = tuple(params)

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def set_highlight_hidden(highlight_id: int, hidden: bool) -> bool:
    """Переносит заметку в отдел «скрытое» или возвращает обратно."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET hidden = ? WHERE id = ?",
            (1 if hidden else 0, highlight_id),
        )
        return cur.rowcount > 0


def set_glossary(highlight_id: int, in_glossary: bool) -> bool:
    """Отправляет заметку в глоссарий (словарик) или возвращает обратно."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET in_glossary = ? WHERE id = ?",
            (1 if in_glossary else 0, highlight_id),
        )
        return cur.rowcount > 0


def set_definition(highlight_id: int, definition: str) -> bool:
    """Сохраняет значение термина и ставит его в очередь повторения."""
    today = datetime.now().date().isoformat()
    with _connect() as conn:
        if definition:
            cur = conn.execute(
                """UPDATE highlights
                      SET definition = ?, review_due = COALESCE(review_due, ?)
                    WHERE id = ?""",
                (definition, today, highlight_id),
            )
        else:
            cur = conn.execute(
                "UPDATE highlights SET definition = ? WHERE id = ?",
                (definition, highlight_id),
            )
        return cur.rowcount > 0


def get_setting(key: str, default=None):
    """Читает настройку (JSON-значение) по ключу."""
    import json
    with _connect() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    if row is None:
        return default
    try:
        return json.loads(row["value"])
    except Exception:
        return default


def set_setting(key: str, value) -> None:
    """Сохраняет настройку (значение сериализуется в JSON)."""
    import json
    with _connect() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def set_highlight_color(highlight_id: int, color_name: str) -> bool:
    """Меняет цвет заметки (и смысл/тип, который выводится из цвета)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET color_name = ? WHERE id = ?",
            (color_name, highlight_id),
        )
        return cur.rowcount > 0


def batch_highlights(ids: List[int], action: str) -> int:
    """Групповое действие над заметками: delete / hide / unhide / glossary / unglossary."""
    if not ids:
        return 0
    ph = ",".join("?" * len(ids))
    with _connect() as conn:
        if action == "delete":
            q = "DELETE FROM highlights WHERE id IN ({})".format(ph)
            return conn.execute(q, ids).rowcount
        sets = {
            "hide": "hidden = 1",
            "unhide": "hidden = 0",
            "glossary": "in_glossary = 1",
            "unglossary": "in_glossary = 0",
        }.get(action)
        if not sets:
            return 0
        q = "UPDATE highlights SET {} WHERE id IN ({})".format(sets, ph)
        return conn.execute(q, ids).rowcount


def batch_make_ideas(ids: List[int]) -> int:
    """Создаёт идеи-черновики из выбранных заметок (пропуская глоссарий и уже с идеей).

    Текст идеи засевается дословной цитатой; статус «предложено». Возвращает число.
    """
    if not ids:
        return 0
    now = datetime.now().isoformat(timespec="seconds")
    n = 0
    with _connect() as conn:
        for hid in ids:
            row = conn.execute(
                "SELECT text, in_glossary FROM highlights WHERE id = ?", (hid,)
            ).fetchone()
            if row is None or row["in_glossary"]:
                continue
            if conn.execute("SELECT 1 FROM ideas WHERE highlight_id = ?", (hid,)).fetchone():
                continue
            conn.execute(
                """INSERT INTO ideas (highlight_id, text, author, epoch, concept,
                                      status, created_at)
                   VALUES (?, ?, '', '', '', ?, ?)""",
                (hid, row["text"], STATUS_PROPOSED, now),
            )
            n += 1
    return n


def set_highlight_text(highlight_id: int, text: str) -> bool:
    """Правит дословный текст заметки (например, исправление ошибок OCR)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET text = ? WHERE id = ?", (text, highlight_id)
        )
        return cur.rowcount > 0


def set_comment(highlight_id: int, comment: str) -> bool:
    """Сохраняет примечание пользователя к фрагменту."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET comment = ? WHERE id = ?", (comment, highlight_id)
        )
        return cur.rowcount > 0


def collect_to_glossary(color_name: str) -> int:
    """Массово отправляет в глоссарий все заметки заданного цвета.

    Возвращает число добавленных. Удобно собрать все «розовые» (незнакомые слова).
    """
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE highlights SET in_glossary = 1 WHERE color_name = ? AND in_glossary = 0",
            (color_name,),
        )
        return cur.rowcount


def glossary_undefined(ids: List[int] = None) -> List[dict]:
    """Слова глоссария без значения (для авто-определения). Можно сузить по ids."""
    q = ("SELECT h.id, h.text, b.title AS book_title "
         "FROM highlights h JOIN books b ON b.id = h.book_id "
         "WHERE h.in_glossary = 1 AND TRIM(h.definition) = ''")
    params: tuple = ()
    if ids:
        q += " AND h.id IN ({})".format(",".join("?" * len(ids)))
        params = tuple(ids)
    q += " ORDER BY h.id"
    with _connect() as conn:
        return [dict(r) for r in conn.execute(q, params).fetchall()]


def list_glossary() -> List[dict]:
    """Термины глоссария: слово, значение и источник. Алфавитно."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT h.id, h.text AS term, h.definition, h.color_name,
                      h.page, h.location, b.title AS book_title
                 FROM highlights h
                 JOIN books b ON b.id = h.book_id
                WHERE h.in_glossary = 1
                ORDER BY LOWER(h.text)"""
        ).fetchall()
    return [dict(r) for r in rows]


def count_glossary() -> int:
    with _connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM highlights WHERE in_glossary = 1"
        ).fetchone()["n"]


def all_ideas_for_search() -> List[dict]:
    """Все идеи с цитатой и понятием — корпус для семантического ранжирования."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.concept, i.status,
                      h.text AS quote, b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id"""
        ).fetchall()
    return [dict(r) for r in rows]


def contradictions() -> List[dict]:
    """Пары подтверждённых идей со связью «противоречит» — для карточек «Сегодня»."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT l.id AS link_id, l.type,
                      a.text AS from_text, a.concept AS from_concept,
                      b.text AS to_text, b.concept AS to_concept
                 FROM links l
                 JOIN ideas a ON a.id = l.from_idea_id
                 JOIN ideas b ON b.id = l.to_idea_id
                WHERE l.type = 'противоречит'
                ORDER BY l.id DESC"""
        ).fetchall()
    return [dict(r) for r in rows]


def search(q: str) -> dict:
    """Поиск по всей библиотеке: идеи, заметки, понятия, глоссарий.

    Регистр кириллицы SQLite не понимает, поэтому фильтруем на стороне Python.
    """
    ql = q.lower().strip()
    result = {"ideas": [], "notes": [], "concepts": [], "glossary": []}
    if not ql:
        return result

    def hit(*fields):
        return any(ql in (f or "").lower() for f in fields)

    with _connect() as conn:
        ideas = conn.execute(
            """SELECT i.id, i.text, i.concept, i.status,
                      h.text AS quote, b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id"""
        ).fetchall()
        notes = conn.execute(
            """SELECT h.id, h.text, h.color_name, h.page, h.location,
                      h.in_glossary, h.hidden, b.title AS book_title
                 FROM highlights h
                 JOIN books b ON b.id = h.book_id"""
        ).fetchall()
        concepts = conn.execute(
            """SELECT concept, COUNT(*) AS count FROM ideas
                WHERE status = ? AND TRIM(concept) <> ''
                GROUP BY concept""",
            (STATUS_CONFIRMED,),
        ).fetchall()
        glossary = conn.execute(
            "SELECT id, text AS term, definition, color_name FROM highlights WHERE in_glossary = 1"
        ).fetchall()

    result["ideas"] = [dict(r) for r in ideas if hit(r["text"], r["concept"], r["quote"])][:50]
    result["notes"] = [dict(r) for r in notes if hit(r["text"])][:50]
    result["concepts"] = [dict(r) for r in concepts if hit(r["concept"])][:50]
    result["glossary"] = [dict(r) for r in glossary if hit(r["term"], r["definition"])][:50]
    return result


def get_highlight(highlight_id: int) -> dict:
    """Одно выделение по id или None."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT * FROM highlights WHERE id = ?", (highlight_id,)
        ).fetchone()
    return dict(row) if row else None


def delete_highlight(highlight_id: int) -> bool:
    """Переносит заметку в корзину (с её идеей и связями)."""
    with _connect() as conn:
        h = conn.execute(
            "SELECT * FROM highlights WHERE id = ?", (highlight_id,)
        ).fetchone()
        if not h:
            return False
        ideas = conn.execute(
            "SELECT * FROM ideas WHERE highlight_id = ?", (highlight_id,)
        ).fetchall()
        iids = [i["id"] for i in ideas]
        payload = {
            "highlights": [dict(h)],
            "ideas": [dict(i) for i in ideas],
            "links": _links_of(conn, iids),
        }
        _store_trash(conn, "highlight", h["text"][:60], payload)
        conn.execute("DELETE FROM highlights WHERE id = ?", (highlight_id,))
        return True


def delete_book(book_id: int) -> bool:
    """Переносит книгу со всеми заметками, идеями и связями в корзину."""
    with _connect() as conn:
        book = conn.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchone()
        if not book:
            return False
        hls = conn.execute(
            "SELECT * FROM highlights WHERE book_id = ?", (book_id,)
        ).fetchall()
        hids = [h["id"] for h in hls]
        ideas = []
        if hids:
            q = ",".join("?" * len(hids))
            ideas = conn.execute(
                "SELECT * FROM ideas WHERE highlight_id IN ({})".format(q), hids
            ).fetchall()
        iids = [i["id"] for i in ideas]
        payload = {
            "books": [dict(book)],
            "highlights": [dict(h) for h in hls],
            "ideas": [dict(i) for i in ideas],
            "links": _links_of(conn, iids),
        }
        _store_trash(conn, "book", book["title"], payload)
        conn.execute("DELETE FROM books WHERE id = ?", (book_id,))
        return True


def list_trash() -> List[dict]:
    """Содержимое корзины, новое сверху."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, kind, label, deleted_at FROM trash ORDER BY id DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def count_trash() -> int:
    with _connect() as conn:
        return conn.execute("SELECT COUNT(*) AS n FROM trash").fetchone()["n"]


def restore_trash(trash_id: int) -> bool:
    """Восстанавливает снимок из корзины обратно в библиотеку."""
    with _connect() as conn:
        t = conn.execute("SELECT * FROM trash WHERE id = ?", (trash_id,)).fetchone()
        if not t:
            return False
        payload = json.loads(t["payload"])
        # Порядок важен для внешних ключей: книги -> заметки -> идеи -> связи.
        for table in ("books", "highlights", "ideas", "links"):
            for row in payload.get(table, []):
                _insert_row(conn, table, row)
        conn.execute("DELETE FROM trash WHERE id = ?", (trash_id,))
        return True


def purge_trash(trash_id: int) -> bool:
    """Удаляет запись из корзины навсегда."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM trash WHERE id = ?", (trash_id,))
        return cur.rowcount > 0


def purge_all_trash() -> int:
    """Очищает всю корзину навсегда. Возвращает число удалённых записей."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM trash")
        return cur.rowcount


def confirm_all_proposed() -> int:
    """Пакетно подтверждает все предложенные идеи. Возвращает их число."""
    now = datetime.now().isoformat(timespec="seconds")
    today = datetime.now().date().isoformat()
    with _connect() as conn:
        cur = conn.execute(
            """UPDATE ideas
                  SET status=?, confirmed_at=?, review_due=COALESCE(review_due, ?)
                WHERE status=? AND TRIM(concept) <> ''""",
            (STATUS_CONFIRMED, now, today, STATUS_PROPOSED),
        )
        return cur.rowcount


def delete_all_proposed() -> int:
    """Удаляет все предложенные (неподтверждённые) идеи. Возвращает число."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM ideas WHERE status = ?", (STATUS_PROPOSED,))
        return cur.rowcount


def batch_delete_ideas(ids: List[int]) -> int:
    """Удаляет выбранные идеи (и их связи каскадно)."""
    if not ids:
        return 0
    q = "DELETE FROM ideas WHERE id IN ({})".format(",".join("?" * len(ids)))
    with _connect() as conn:
        return conn.execute(q, ids).rowcount


def batch_set_concept(ids: List[int], concept: str) -> int:
    """Переносит выбранные идеи в указанное понятие."""
    if not ids:
        return 0
    q = "UPDATE ideas SET concept = ? WHERE id IN ({})".format(",".join("?" * len(ids)))
    with _connect() as conn:
        concept = _canonical_concept(conn, concept)  # не плодим понятия по регистру
        return conn.execute(q, [concept] + ids).rowcount


def batch_add_tag(ids: List[int], tag: str) -> int:
    """Добавляет тег к каждой выбранной идее (без дублей)."""
    tag = (tag or "").strip()
    if not ids or not tag:
        return 0
    n = 0
    with _connect() as conn:
        for iid in ids:
            row = conn.execute("SELECT tags FROM ideas WHERE id = ?", (iid,)).fetchone()
            if row is None:
                continue
            tags = _norm_tags((row["tags"] or "") + ", " + tag)
            conn.execute("UPDATE ideas SET tags = ? WHERE id = ?", (tags, iid))
            n += 1
    return n


def export_all() -> dict:
    """Полный дамп базы для экспорта/бэкапа (книги, заметки, идеи, связи)."""
    with _connect() as conn:
        def rows(q):
            return [dict(r) for r in conn.execute(q).fetchall()]
        return {
            "books": rows("SELECT * FROM books ORDER BY id"),
            "highlights": rows("SELECT * FROM highlights ORDER BY book_id, page, id"),
            "ideas": rows("SELECT * FROM ideas ORDER BY id"),
            "links": rows("SELECT * FROM links ORDER BY id"),
        }


def _pick_canonical(conn, lower_key: str):
    """Лучшее написание понятия для данного ключа (в нижнем регистре) или None.

    Кириллицу SQLite не сравнивает без учёта регистра, поэтому считаем в Python.
    Канон: самое частое написание; при равенстве — с заглавной буквы, затем по
    алфавиту.
    """
    rows = conn.execute(
        "SELECT concept, COUNT(*) AS n FROM ideas WHERE TRIM(concept) <> '' "
        "GROUP BY concept"
    ).fetchall()
    variants = [(r["concept"].strip(), r["n"]) for r in rows
                if r["concept"].strip().lower() == lower_key]
    if not variants:
        return None
    variants.sort(key=lambda v: (-v[1], 0 if v[0][:1].isupper() else 1, v[0]))
    return variants[0][0]


def _canonical_concept(conn, concept: str) -> str:
    """Приводит понятие к уже существующему написанию того же слова (любой регистр).

    Так «любовь» и «Любовь» не расходятся в два разных понятия.
    """
    c = (concept or "").strip()
    if not c:
        return ""
    best = _pick_canonical(conn, c.lower())
    return best or c


def merge_concept_cases(conn) -> int:
    """Сливает понятия, отличающиеся только регистром, в одно написание.

    Возвращает число обновлённых идей. Идемпотентно: после слияния вариантов
    больше нет и ничего не меняется.
    """
    rows = conn.execute(
        "SELECT concept, COUNT(*) AS n FROM ideas WHERE TRIM(concept) <> '' "
        "GROUP BY concept"
    ).fetchall()
    groups = {}
    for r in rows:
        spelling = r["concept"].strip()
        groups.setdefault(spelling.lower(), []).append((spelling, r["n"]))
    changed = 0
    for variants in groups.values():
        if len(variants) < 2:
            continue
        variants.sort(key=lambda v: (-v[1], 0 if v[0][:1].isupper() else 1, v[0]))
        canonical = variants[0][0]
        for spelling, _ in variants[1:]:
            cur = conn.execute(
                "UPDATE ideas SET concept = ? WHERE TRIM(concept) = ?",
                (canonical, spelling),
            )
            changed += cur.rowcount
    return changed


def add_idea(idea: Idea) -> int:
    """Сохраняет предложенную идею для выделения. Возвращает id идеи.

    На одно выделение одна идея: повторная дистилляция перезаписывает прежнюю
    (ON CONFLICT по highlight_id).
    """
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        concept = _canonical_concept(conn, idea.concept)
        cur = conn.execute(
            """INSERT INTO ideas
                   (highlight_id, text, author, epoch, concept, status, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(highlight_id) DO UPDATE SET
                   text=excluded.text, author=excluded.author,
                   epoch=excluded.epoch, concept=excluded.concept,
                   status=excluded.status, created_at=excluded.created_at,
                   confirmed_at=NULL""",
            (idea.highlight_id, idea.text, idea.author, idea.epoch,
             concept, idea.status, now),
        )
        return cur.lastrowid


def highlights_without_ideas() -> List[dict]:
    """Выделения, у которых ещё нет идеи (без глоссария и скрытых).

    Слова глоссария — это словарик, их не превращаем в идеи; скрытые отложены.
    """
    with _connect() as conn:
        rows = conn.execute(
            """SELECT h.id, h.text, h.color_name, b.title AS book_title
                 FROM highlights h
                 JOIN books b ON b.id = h.book_id
                 LEFT JOIN ideas i ON i.highlight_id = h.id
                WHERE i.id IS NULL AND h.in_glossary = 0 AND h.hidden = 0
                ORDER BY h.id"""
        ).fetchall()
    return [dict(r) for r in rows]


def list_ideas(status: str = None) -> List[dict]:
    """Идеи с привязкой к выделению (доказательству) и книге.

    Возвращает оси и точный источник: книга, страница, цвет, тип.
    """
    query = """
        SELECT i.id, i.text, i.author, i.epoch, i.concept, i.status,
               i.created_at, i.confirmed_at,
               h.id AS highlight_id, h.text AS quote, h.page, h.location,
               h.color_name, h.color_hex, h.comment,
               b.id AS book_id, b.title AS book_title
          FROM ideas i
          JOIN highlights h ON h.id = i.highlight_id
          JOIN books b ON b.id = h.book_id
    """
    params: tuple = ()
    if status is not None:
        query += " WHERE i.status = ?"
        params = (status,)
    query += " ORDER BY b.title, h.page, i.id"

    with _connect() as conn:
        rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


def get_idea(idea_id: int) -> dict:
    """Одна идея по id или None."""
    with _connect() as conn:
        row = conn.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,)).fetchone()
    return dict(row) if row else None


# --- Корзина: мягкое удаление со снимком для восстановления ---

def _insert_row(conn, table: str, row: dict) -> None:
    """Вставляет строку-словарь обратно в таблицу (для восстановления)."""
    cols = list(row.keys())
    placeholders = ",".join("?" * len(cols))
    conn.execute(
        "INSERT INTO {} ({}) VALUES ({})".format(table, ",".join(cols), placeholders),
        [row[c] for c in cols],
    )


def _links_of(conn, idea_ids: list) -> list:
    """Связи, где хотя бы один конец — из заданных идей."""
    if not idea_ids:
        return []
    q = ",".join("?" * len(idea_ids))
    rows = conn.execute(
        "SELECT * FROM links WHERE from_idea_id IN ({0}) OR to_idea_id IN ({0})".format(q),
        idea_ids + idea_ids,
    ).fetchall()
    return [dict(r) for r in rows]


def _store_trash(conn, kind: str, label: str, payload: dict) -> None:
    conn.execute(
        "INSERT INTO trash (kind, label, payload, deleted_at) VALUES (?, ?, ?, ?)",
        (kind, label, json.dumps(payload, ensure_ascii=False),
         datetime.now().isoformat(timespec="seconds")),
    )


def delete_idea(idea_id: int) -> bool:
    """Переносит идею в корзину (со связями). Выделение остаётся."""
    with _connect() as conn:
        idea = conn.execute("SELECT * FROM ideas WHERE id = ?", (idea_id,)).fetchone()
        if not idea:
            return False
        payload = {"ideas": [dict(idea)], "links": _links_of(conn, [idea_id])}
        _store_trash(conn, "idea", idea["text"][:60], payload)
        conn.execute("DELETE FROM ideas WHERE id = ?", (idea_id,))
        return True


def update_idea(idea_id: int, text: str, author: str, epoch: str,
                concept: str, confirm: bool = False) -> bool:
    """Правит поля идеи; при confirm=True переводит в статус «подтверждено».

    Возвращает True, если идея найдена и обновлена.
    """
    status = STATUS_CONFIRMED if confirm else STATUS_PROPOSED
    confirmed_at = datetime.now().isoformat(timespec="seconds") if confirm else None
    # При подтверждении ставим идею в очередь повторения на сегодня.
    today = datetime.now().date().isoformat()
    with _connect() as conn:
        concept = _canonical_concept(conn, concept)  # не плодим понятия по регистру
        if confirm:
            cur = conn.execute(
                """UPDATE ideas
                      SET text=?, author=?, epoch=?, concept=?, status=?,
                          confirmed_at=?, review_due=COALESCE(review_due, ?)
                    WHERE id=?""",
                (text, author, epoch, concept, status, confirmed_at, today, idea_id),
            )
        else:
            # Обычная правка не меняет статус: подтверждённая остаётся
            # подтверждённой, предложенная — предложенной.
            cur = conn.execute(
                """UPDATE ideas
                      SET text=?, author=?, epoch=?, concept=?
                    WHERE id=?""",
                (text, author, epoch, concept, idea_id),
            )
        return cur.rowcount > 0


def _norm_tags(s: str) -> str:
    """Нормализует список тегов: триммирует, убирает дубли, join через запятую."""
    parts = [t.strip() for t in (s or "").replace(";", ",").split(",")]
    out = []
    for t in parts:
        if t and t.lower() not in [x.lower() for x in out]:
            out.append(t)
    return ", ".join(out)


def set_idea_tags(idea_id: int, tags: str) -> bool:
    """Сохраняет теги идеи (строка через запятую)."""
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE ideas SET tags=? WHERE id=?", (_norm_tags(tags), idea_id)
        )
        return cur.rowcount > 0


def all_tags() -> List[dict]:
    """Все теги подтверждённых идей с числом идей. По убыванию частоты."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT tags FROM ideas WHERE status=? AND TRIM(tags)<>''",
            (STATUS_CONFIRMED,),
        ).fetchall()
    counts = {}
    for r in rows:
        for t in [x.strip() for x in r["tags"].split(",") if x.strip()]:
            counts[t] = counts.get(t, 0) + 1
    return sorted(
        [{"tag": k, "count": v} for k, v in counts.items()],
        key=lambda d: (-d["count"], d["tag"].lower()),
    )


def ideas_by_tag(tag: str) -> List[dict]:
    """Подтверждённые идеи с данным тегом (с цитатой и источником)."""
    tl = tag.strip().lower()
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.author, i.epoch, i.concept, i.tags,
                      h.text AS quote, h.page, h.location, h.color_name,
                      b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id
                WHERE i.status = ?
                ORDER BY i.concept, i.id""",
            (STATUS_CONFIRMED,),
        ).fetchall()
    out = []
    for r in rows:
        tags = [x.strip() for x in (r["tags"] or "").split(",") if x.strip()]
        if any(t.lower() == tl for t in tags):
            out.append(dict(r))
    return out


# --- Фаза 4: повторение, цитата дня ---

# Интервалы повторения в днях по ступеням (простой алгоритм).
REVIEW_INTERVALS = [1, 3, 7, 16, 40, 90]


def confirmed_ideas_full() -> List[dict]:
    """Подтверждённые идеи с цитатой и источником — для цитаты дня."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.author, i.epoch, i.concept,
                      h.text AS quote, h.page, h.location, h.color_name,
                      b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id
                WHERE i.status = ?
                ORDER BY i.id""",
            (STATUS_CONFIRMED,),
        ).fetchall()
    return [dict(r) for r in rows]


# Повторяем термины глоссария (незнакомые слова), у которых задано значение.

def count_due_reviews() -> int:
    """Сколько терминов глоссария готовы к повторению сегодня."""
    today = datetime.now().date().isoformat()
    with _connect() as conn:
        row = conn.execute(
            """SELECT COUNT(*) AS n FROM highlights
                WHERE in_glossary = 1 AND TRIM(definition) <> ''
                  AND (review_due IS NULL OR review_due <= ?)""",
            (today,),
        ).fetchone()
    return row["n"]


def next_review_card() -> dict:
    """Следующий термин глоссария к повторению или None.

    Карточка: term — слово (показывается), definition — значение (ответ).
    """
    today = datetime.now().date().isoformat()
    with _connect() as conn:
        row = conn.execute(
            """SELECT h.id, h.text AS term, h.definition, h.color_name,
                      h.page, h.location, h.review_step, b.title AS book_title
                 FROM highlights h
                 JOIN books b ON b.id = h.book_id
                WHERE h.in_glossary = 1 AND TRIM(h.definition) <> ''
                  AND (h.review_due IS NULL OR h.review_due <= ?)
                ORDER BY h.review_due IS NULL DESC, h.review_due, h.id
                LIMIT 1""",
            (today,),
        ).fetchone()
    return dict(row) if row else None


def grade_review(highlight_id: int, remembered: bool) -> dict:
    """Оценка повторения термина: «помню» двигает интервал, «не помню» сбрасывает."""
    from datetime import timedelta

    h = get_highlight(highlight_id)
    if h is None:
        return None
    step = h["review_step"] or 0
    step = min(step + 1, len(REVIEW_INTERVALS) - 1) if remembered else 0
    days = REVIEW_INTERVALS[step]
    due = (datetime.now().date() + timedelta(days=days)).isoformat()
    with _connect() as conn:
        conn.execute(
            "UPDATE highlights SET review_step=?, review_due=? WHERE id=?",
            (step, due, highlight_id),
        )
    return {"step": step, "due": due, "interval_days": days}


# --- Фаза 3: понятия, досье, связи ---

def list_concepts() -> List[dict]:
    """Понятия из подтверждённых идей с числом фрагментов (контролируемый словарь)."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT concept, COUNT(*) AS count,
                      MAX(COALESCE(confirmed_at, created_at)) AS last_at
                 FROM ideas
                WHERE status = ? AND TRIM(concept) <> ''
                GROUP BY concept
                ORDER BY count DESC, concept""",
            (STATUS_CONFIRMED,),
        ).fetchall()
    return [dict(r) for r in rows]


def all_concept_names() -> List[str]:
    """Все встречавшиеся понятия (для подсказок при вводе — единый словарь)."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT concept FROM ideas WHERE TRIM(concept) <> '' ORDER BY concept"
        ).fetchall()
    return [r["concept"] for r in rows]


def rename_concept(old: str, new: str) -> int:
    """Переименовывает понятие во всех идеях. Если new уже есть — слияние.

    Переименование задаёт написание явно, поэтому именно оно становится каноном:
    регистровые варианты нового имени («любовь» при new=«Любовь») сливаются в него.
    Возвращает число затронутых идей.
    """
    new = (new or "").strip()
    with _connect() as conn:
        affected = conn.execute(
            "UPDATE ideas SET concept = ? WHERE concept = ?", (new, old)
        ).rowcount
        rows = conn.execute(
            "SELECT DISTINCT concept FROM ideas WHERE TRIM(concept) <> ''"
        ).fetchall()
        for r in rows:
            s = r["concept"].strip()
            if s != new and s.lower() == new.lower():
                affected += conn.execute(
                    "UPDATE ideas SET concept = ? WHERE TRIM(concept) = ?", (new, s)
                ).rowcount
        return affected


def concept_dossier(concept: str) -> List[dict]:
    """Фрагменты под одним понятием: подтверждённые идеи из разных книг."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.author, i.epoch, i.concept, i.tags,
                      h.id AS highlight_id, h.text AS quote, h.page, h.location,
                      h.color_name, h.color_hex, h.comment,
                      b.id AS book_id, b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id
                WHERE i.status = ? AND i.concept = ?
                ORDER BY b.title, h.page, i.id""",
            (STATUS_CONFIRMED, concept),
        ).fetchall()
    return [dict(r) for r in rows]


def all_confirmed_fragments() -> List[dict]:
    """Все подтверждённые идеи (узлы общего графа библиотеки)."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.author, i.epoch, i.concept, i.tags,
                      h.id AS highlight_id, h.text AS quote, h.page, h.location,
                      h.color_name, h.color_hex, h.comment,
                      b.id AS book_id, b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id
                WHERE i.status = ?
                ORDER BY i.concept, b.title, h.page, i.id""",
            (STATUS_CONFIRMED,),
        ).fetchall()
    return [dict(r) for r in rows]


def all_links() -> List[dict]:
    """Все связи с текстами концов — для общего графа."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT l.id, l.type, l.from_idea_id, l.to_idea_id,
                      fi.text AS from_text, ti.text AS to_text
                 FROM links l
                 JOIN ideas fi ON fi.id = l.from_idea_id
                 JOIN ideas ti ON ti.id = l.to_idea_id"""
        ).fetchall()
    return [dict(r) for r in rows]


def list_confirmed_ideas() -> List[dict]:
    """Краткий список подтверждённых идей — для выбора цели связи."""
    with _connect() as conn:
        rows = conn.execute(
            """SELECT i.id, i.text, i.concept, b.title AS book_title
                 FROM ideas i
                 JOIN highlights h ON h.id = i.highlight_id
                 JOIN books b ON b.id = h.book_id
                WHERE i.status = ?
                ORDER BY b.title, i.id""",
            (STATUS_CONFIRMED,),
        ).fetchall()
    return [dict(r) for r in rows]


def add_link(from_idea_id: int, to_idea_id: int, link_type: str) -> int:
    """Создаёт типизированную связь между идеями. Возвращает id связи."""
    now = datetime.now().isoformat(timespec="seconds")
    with _connect() as conn:
        cur = conn.execute(
            """INSERT INTO links (from_idea_id, to_idea_id, type, created_at)
               VALUES (?, ?, ?, ?)""",
            (from_idea_id, to_idea_id, link_type, now),
        )
        return cur.lastrowid


def delete_link(link_id: int) -> bool:
    """Удаляет связь. Возвращает True, если связь была."""
    with _connect() as conn:
        cur = conn.execute("DELETE FROM links WHERE id = ?", (link_id,))
        return cur.rowcount > 0


def existing_link_pairs() -> set:
    """Множество уже связанных пар идей (неупорядоченных) — чтобы не дублировать."""
    with _connect() as conn:
        rows = conn.execute("SELECT from_idea_id, to_idea_id FROM links").fetchall()
    return {(min(r["from_idea_id"], r["to_idea_id"]),
             max(r["from_idea_id"], r["to_idea_id"])) for r in rows}


def links_for_ideas(idea_ids: List[int]) -> List[dict]:
    """Связи, в которых участвует любая из идей, с текстом второй стороны."""
    if not idea_ids:
        return []
    placeholders = ",".join("?" * len(idea_ids))
    query = """
        SELECT l.id, l.type, l.from_idea_id, l.to_idea_id,
               fi.text AS from_text, ti.text AS to_text
          FROM links l
          JOIN ideas fi ON fi.id = l.from_idea_id
          JOIN ideas ti ON ti.id = l.to_idea_id
         WHERE l.from_idea_id IN ({0}) OR l.to_idea_id IN ({0})
    """.format(placeholders)
    with _connect() as conn:
        rows = conn.execute(query, idea_ids + idea_ids).fetchall()
    return [dict(r) for r in rows]
