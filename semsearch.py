"""Семантический поиск по идеям без внешних моделей и скачиваний.

Ранжирование по TF-IDF на символьных триграммах + косинусная близость.
Ловит однокоренные слова, формы и частичные совпадения (не только точную
подстроку). Это офлайн-замена нейро-эмбеддингам: когда появится возможность
скачать модель (sentence-transformers), функцию rank() можно заменить, сохранив
интерфейс. Кросс-языковой поиск триграммами не делается — для него нужна модель.
"""

import math
import re
from collections import Counter

from . import db


def _grams(text: str):
    t = re.sub(r"\s+", " ", (text or "").lower())
    t = " " + t + " "
    return [t[i:i + 3] for i in range(len(t) - 2)] if len(t) >= 3 else []


def _norm_vec(grams, idf):
    tf = Counter(grams)
    v = {g: c * idf.get(g, 0.0) for g, c in tf.items()}
    norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
    return {g: x / norm for g, x in v.items()}


def rank(query: str, limit: int = 20):
    """Возвращает идеи, отсортированные по смысловой близости к запросу."""
    q = (query or "").strip()
    if not q:
        return []
    rows = db.all_ideas_for_search()
    docs = []
    for r in rows:
        g = _grams(" ".join([r.get("text") or "", r.get("quote") or "",
                             r.get("concept") or ""]))
        if g:
            docs.append((r, g))
    if not docs:
        return []

    n = len(docs)
    dfreq = Counter()
    for _, g in docs:
        dfreq.update(set(g))
    idf = {g: math.log((1 + n) / (1 + d)) + 1.0 for g, d in dfreq.items()}

    qv = _norm_vec(_grams(q), idf)
    if not qv:
        return []

    scored = []
    for r, g in docs:
        dv = _norm_vec(g, idf)
        s = sum(w * dv.get(k, 0.0) for k, w in qv.items())
        if s > 0.02:
            item = dict(r)
            item["score"] = round(s, 3)
            scored.append((s, item))
    scored.sort(key=lambda x: -x[0])
    return [it for _, it in scored[:limit]]


def _vectors(rows):
    """Готовит нормированные TF-IDF векторы для списка идей (id, text, concept)."""
    docs = []
    for r in rows:
        g = _grams(" ".join([r.get("text") or "", r.get("quote") or "",
                             r.get("concept") or ""]))
        docs.append((r, g))
    n = len(docs) or 1
    dfreq = Counter()
    for _, g in docs:
        dfreq.update(set(g))
    idf = {g: math.log((1 + n) / (1 + d)) + 1.0 for g, d in dfreq.items()}
    return [(r, _norm_vec(g, idf)) for r, g in docs]


def neighbor_pairs(rows, k: int = 5, min_score: float = 0.05):
    """Кандидаты на связь: для каждой идеи k ближайших по смыслу соседей.

    Возвращает список (a, b, score) без повторов (пары неупорядочены),
    отсортированный по убыванию близости. Так мы не перебираем все N^2 пар,
    а смотрим только ближайших соседей каждой идеи (план Фазы 3 — защита от
    комбинаторного взрыва).
    """
    vecs = _vectors(rows)
    m = len(vecs)
    seen = set()
    pairs = []
    for i in range(m):
        ri, vi = vecs[i]
        sims = []
        for j in range(m):
            if i == j:
                continue
            rj, vj = vecs[j]
            # Косинус: векторы уже нормированы, перебираем меньший словарь.
            small, big = (vi, vj) if len(vi) <= len(vj) else (vj, vi)
            s = sum(w * big.get(g, 0.0) for g, w in small.items())
            if s >= min_score:
                sims.append((s, j))
        sims.sort(key=lambda x: -x[0])
        for s, j in sims[:k]:
            rj = vecs[j][0]
            key = (min(ri["id"], rj["id"]), max(ri["id"], rj["id"]))
            if key in seen:
                continue
            seen.add(key)
            pairs.append((ri, rj, round(s, 3)))
    pairs.sort(key=lambda x: -x[2])
    return pairs
