"""Aprendizaje continuo: cada 👍/👎 que das a un clip entrena un modelo que afina la selección."""
from __future__ import annotations

import json
import pickle
import time

import numpy as np

from .config import data_dir
from .highlights import FEATS

FEEDBACK_FILE = data_dir() / "valoraciones.jsonl"
MODEL_FILE = data_dir() / "modelo_gustos.pkl"


def add_rating(clip_meta: dict, liked: bool) -> int:
    rec = {"t": time.time(), "liked": int(liked), "feats": clip_meta.get("feats", {}),
           "source": clip_meta.get("source"), "start": clip_meta.get("start"), "end": clip_meta.get("end"),
           "title": clip_meta.get("title", ""), "text": clip_meta.get("text", ""), "game": clip_meta.get("game", "")}
    with open(FEEDBACK_FILE, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return retrain()


def _records() -> list[dict]:
    if not FEEDBACK_FILE.exists():
        return []
    # La última valoración de un mismo clip manda
    latest: dict = {}
    for line in FEEDBACK_FILE.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
            latest[(r.get("source"), r.get("start"), r.get("end"))] = r
        except Exception:
            pass
    return list(latest.values())


def counts() -> tuple[int, int]:
    rs = _records()
    pos = sum(r["liked"] for r in rs)
    return pos, len(rs) - pos


def examples(game: str = "", n: int = 6) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """Los últimos clips que te gustaron y que no, como (título, lo que se dice), del mismo juego si se sabe."""
    liked, disliked = [], []
    for r in sorted(_records(), key=lambda r: r.get("t", 0), reverse=True):
        if not r.get("text") or (game and r.get("game") and r["game"] != game):
            continue
        group = liked if r["liked"] else disliked
        if len(group) < n:
            group.append((r.get("title", ""), r["text"]))
    return liked, disliked


def retrain() -> int:
    from sklearn.linear_model import LogisticRegression
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    rs = [r for r in _records() if r["feats"]]
    y = np.array([r["liked"] for r in rs])
    if len(rs) < 6 or y.min() == y.max():
        return len(rs)
    X = np.array([[r["feats"].get(k, 0.0) for k in FEATS] for r in rs], dtype=np.float32)
    model = make_pipeline(StandardScaler(), LogisticRegression(C=0.5, class_weight="balanced", max_iter=500))
    model.fit(X, y)
    with open(MODEL_FILE, "wb") as f:
        pickle.dump(model, f)
    return len(rs)


def load_model():
    if MODEL_FILE.exists():
        try:
            with open(MODEL_FILE, "rb") as f:
                return pickle.load(f)
        except Exception:
            return None
    return None
