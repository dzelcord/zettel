"""Извлечение выделений из PDF через PyMuPDF (fitz).

Логика по спецификации:
- выделения берём через page.annots();
- текст под выделением — page.get_text("text", clip=annot.rect);
- цвет — из annot.colors.

Цвет несёт смысл и переносится в ось «тип»:
жёлтый = ключевое, зелёный = согласие, красный = возражение.
"""

from typing import List, Tuple

import fitz  # PyMuPDF

from .models import Highlight

# Тип аннотации «выделение» в PyMuPDF.
HIGHLIGHT_ANNOT_TYPE = 8  # fitz.PDF_ANNOT_HIGHLIGHT


# Цвет выделения переносится в ось «тип» (решение спецификации).
_COLOR_TO_TYPE = {
    "жёлтый": "ключевое",
    "зелёный": "согласие",
    "красный": "возражение",
    "розовый": "незнакомое слово",
    "другой": "прочее",
}


def color_to_type(color_name: str) -> str:
    """Смысловой тип выделения по его цвету (ось «тип»)."""
    return _COLOR_TO_TYPE.get(color_name, "прочее")


def _rgb_to_hex(rgb: Tuple[float, float, float]) -> str:
    """Преобразует цвет PyMuPDF (компоненты 0..1) в #rrggbb."""
    r, g, b = (max(0, min(255, round(c * 255))) for c in rgb)
    return "#{:02x}{:02x}{:02x}".format(r, g, b)


def _classify_color(rgb: Tuple[float, float, float]) -> str:
    """Сводит произвольный цвет выделения к смысловой категории.

    Возвращает: «жёлтый» (ключевое), «зелёный» (согласие),
    «красный» (возражение) или «другой».
    """
    r, g, b = rgb
    # Жёлтый: высокие красный и зелёный, низкий синий.
    if r > 0.6 and g > 0.6 and b < 0.5:
        return "жёлтый"
    # Зелёный: зелёный заметно выше остальных.
    if g > 0.5 and g > r and g > b:
        return "зелёный"
    # Красный: красный заметно выше остальных.
    if r > 0.5 and r > g and r > b:
        return "красный"
    return "другой"


def _annot_color(annot) -> Tuple[float, float, float]:
    """Достаёт цвет выделения: предпочитаем заливку (stroke у highlight)."""
    colors = annot.colors or {}
    rgb = colors.get("stroke") or colors.get("fill")
    if not rgb or len(rgb) < 3:
        return (0.0, 0.0, 0.0)
    return (rgb[0], rgb[1], rgb[2])


def _has_cyrillic(text: str) -> bool:
    return any("Ѐ" <= ch <= "ӿ" for ch in text)


def extract_highlights(pdf_path: str, ocr_mode: str = "auto") -> List[Highlight]:
    """Извлекает все выделения из PDF-файла.

    Возвращает список Highlight в порядке: страница, затем сверху вниз.
    Пустые (без текста под выделением) пропускаются.

    ocr_mode:
      "off"   — только текстовый слой;
      "force" — всегда распознавать по картинке;
      "auto"  — текстовый слой, но если он пуст или без кириллицы (сломанный
                слой, скан), распознать область по картинке (встроенный OCR).
    """
    from . import ocr

    ocr_ready = ocr.is_available()
    highlights: List[Highlight] = []

    with fitz.open(pdf_path) as doc:
        for page_index in range(doc.page_count):
            page = doc[page_index]
            annots = page.annots()
            if annots is None:
                continue

            for annot in annots:
                if annot.type[0] != HIGHLIGHT_ANNOT_TYPE:
                    continue

                rgb = _annot_color(annot)
                text = _extract_annot_text(page, annot)
                # Встроенный OCR: подменяем нечитаемый/пустой текстовый слой.
                need_ocr = ocr_mode == "force" or (
                    ocr_mode == "auto" and (not text or not _has_cyrillic(text))
                )
                if need_ocr and ocr_ready:
                    ocr_text = _ocr_annot_text(page, annot)
                    if ocr_text:
                        text = ocr_text
                if not text:
                    continue

                rect = annot.rect
                highlights.append(
                    Highlight(
                        page=page_index + 1,
                        text=text,
                        color_name=_classify_color(rgb),
                        color_hex=_rgb_to_hex(rgb),
                        rect="{:.1f},{:.1f},{:.1f},{:.1f}".format(
                            rect.x0, rect.y0, rect.x1, rect.y1
                        ),
                    )
                )

    return highlights


def _extract_annot_text(page, annot) -> str:
    """Берёт текст под выделением.

    Выделение из нескольких строк описывается набором четырёхугольников
    (vertices); если они есть, собираем текст по каждому, чтобы не захватить
    лишнее из прямоугольной рамки. Иначе берём по annot.rect.
    """
    quads = _annot_quads(annot)
    if quads:
        parts = []
        for quad in quads:
            chunk = page.get_text("text", clip=quad.rect).strip()
            if chunk:
                parts.append(chunk)
        text = " ".join(parts)
    else:
        text = page.get_text("text", clip=annot.rect).strip()

    # Склейка переносов внутри строки: убираем дефис на конце.
    return " ".join(text.split())


def _ocr_annot_text(page, annot) -> str:
    """Распознаёт текст области выделения по картинке (OCR)."""
    from . import ocr

    # Рендерим область выделения с увеличением 3x для чёткости.
    pix = page.get_pixmap(matrix=fitz.Matrix(3, 3), clip=annot.rect)
    return ocr.ocr_pixmap(pix)


def extract_image_text(image_path: str) -> str:
    """Распознаёт весь текст на картинке (PNG/JPEG) через OCR. Для скриншотов страниц."""
    from . import ocr

    if not ocr.is_available():
        return ""
    with fitz.open(image_path) as doc:
        if doc.page_count == 0:
            return ""
        pix = doc[0].get_pixmap(matrix=fitz.Matrix(2, 2))
    return ocr.ocr_pixmap(pix)


def _annot_quads(annot):
    """Возвращает список Quad для многострочного выделения или пустой список."""
    vertices = annot.vertices
    if not vertices:
        return []

    quads = []
    # vertices идут группами по 4 точки (8 чисел) на каждый четырёхугольник.
    for i in range(0, len(vertices) - 3, 4):
        ul, ur, ll, lr = vertices[i : i + 4]
        quads.append(fitz.Quad(ul, ur, ll, lr))
    return quads
