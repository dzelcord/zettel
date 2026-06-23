"""Распознавание текста (OCR) для PDF со сломанным или отсутствующим текстовым слоем.

Используется EasyOCR (офлайн, с поддержкой русского). Движок тяжёлый и
инициализируется медленно, поэтому читатель создаётся один раз и лениво.
OCR применяется к картинке области выделения, отрисованной из PDF.
"""

import threading

_reader = None
_lock = threading.Lock()


def is_available() -> bool:
    """Установлен ли движок OCR."""
    try:
        import easyocr  # noqa: F401
        return True
    except Exception:
        return False


def _get_reader():
    """Лениво создаёт и кэширует EasyOCR-ридер (русский + английский)."""
    global _reader
    with _lock:
        if _reader is None:
            import easyocr
            _reader = easyocr.Reader(["ru", "en"], gpu=False, verbose=False)
    return _reader


def ocr_pixmap(pix) -> str:
    """Распознаёт текст на картинке-области (PyMuPDF Pixmap). Возвращает строку."""
    import numpy as np

    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(
        pix.height, pix.width, pix.n
    )
    if pix.n >= 3:
        img = img[:, :, :3]  # отбрасываем альфа-канал, оставляем RGB

    reader = _get_reader()
    parts = reader.readtext(img, detail=0, paragraph=True)
    return " ".join(" ".join(parts).split())
