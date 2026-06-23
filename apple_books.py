"""Импорт выделений из приложения «Книги» (Apple Books) на macOS.

Выделения в «Книгах» хранятся не внутри файла книги, а в локальной базе SQLite
приложения. Там лежит дословный выделенный текст, цвет и привязка к книге —
поэтому импорт отсюда даёт читаемые цитаты для любого формата (EPUB, PDF, и т. п.),
прочитанного в «Книгах», в обход сломанных текстовых слоёв PDF.

Читаем только копию базы (не трогаем рабочие файлы приложения).
"""

import glob
import os
import shutil
import sqlite3
import tempfile
from typing import List

# Каталоги баз приложения «Книги».
_HOME = os.path.expanduser("~")
_ANNOTATION_DIR = os.path.join(
    _HOME, "Library/Containers/com.apple.iBooksX/Data/Documents/AEAnnotation"
)
_LIBRARY_DIR = os.path.join(
    _HOME, "Library/Containers/com.apple.iBooksX/Data/Documents/BKLibrary"
)

# Стиль выделения в «Книгах» -> смысловой цвет нашего приложения.
# 1 — зелёный, 3 — жёлтый, 4 — розовый (у пользователя = незнакомые слова).
_STYLE_TO_COLOR = {
    0: "другой",   # подчёркивание без заливки
    1: "зелёный",
    2: "другой",   # синий
    3: "жёлтый",
    4: "розовый",
    5: "другой",   # фиолетовый
}


def is_available() -> bool:
    """Установлено ли приложение «Книги» и есть ли база аннотаций."""
    return bool(_find_db(_ANNOTATION_DIR)) and bool(_find_db(_LIBRARY_DIR))


def _find_db(directory: str) -> str:
    """Путь к основному .sqlite в каталоге (без -wal/-shm) или пустая строка."""
    if not os.path.isdir(directory):
        return ""
    candidates = [
        p for p in glob.glob(os.path.join(directory, "*.sqlite"))
        if not p.endswith(("-wal", "-shm"))
    ]
    return candidates[0] if candidates else ""


def _copy_db(src: str, dst: str) -> None:
    """Копирует базу вместе с журналами -wal/-shm, чтобы видеть свежие данные."""
    shutil.copy(src, dst)
    for suffix in ("-wal", "-shm"):
        if os.path.exists(src + suffix):
            shutil.copy(src + suffix, dst + suffix)


def read_highlights() -> List[dict]:
    """Читает выделения из «Книг».

    Возвращает список словарей: book_title, author, text, color_name, location.
    Группировка по книгам выполняется на стороне вызывающего кода.
    """
    ann_src = _find_db(_ANNOTATION_DIR)
    lib_src = _find_db(_LIBRARY_DIR)
    if not ann_src or not lib_src:
        return []

    tmp = tempfile.mkdtemp(prefix="marginalia_books_")
    ann = os.path.join(tmp, "ann.sqlite")
    lib = os.path.join(tmp, "lib.sqlite")
    try:
        _copy_db(ann_src, ann)
        _copy_db(lib_src, lib)

        conn = sqlite3.connect(ann)
        conn.row_factory = sqlite3.Row
        conn.execute("ATTACH DATABASE ? AS lib", (lib,))
        rows = conn.execute(
            """
            SELECT a.ZANNOTATIONSTYLE        AS style,
                   a.ZANNOTATIONSELECTEDTEXT AS text,
                   a.ZFUTUREPROOFING5        AS chapter,
                   l.ZTITLE                  AS title,
                   l.ZAUTHOR                 AS author
              FROM ZAEANNOTATION a
              LEFT JOIN lib.ZBKLIBRARYASSET l
                     ON l.ZASSETID = a.ZANNOTATIONASSETID
             WHERE a.ZANNOTATIONSELECTEDTEXT IS NOT NULL
               AND TRIM(a.ZANNOTATIONSELECTEDTEXT) <> ''
               AND a.ZANNOTATIONDELETED = 0
             ORDER BY l.ZTITLE, a.ZPLLOCATIONRANGESTART
            """
        ).fetchall()
        conn.close()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    result = []
    for r in rows:
        text = " ".join((r["text"] or "").split())
        if not text:
            continue
        result.append({
            "book_title": (r["title"] or "Без названия").strip(),
            "author": (r["author"] or "").strip(),
            "text": text,
            "color_name": _STYLE_TO_COLOR.get(r["style"], "другой"),
            "location": (r["chapter"] or "").strip(),
        })
    return result
