"""A small local multilingual embedding model (intfloat/multilingual-e5-small, int8 ONNX). Nothing is sent outside.

The pinned files and the mean-pooling code come from my assignment 4.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
from pathlib import Path

import numpy as np
import requests

from .config import ROOT

MODEL_NAME = "intfloat/multilingual-e5-small@614241f622f53c4eeff9890bdc4f31cfecc418b3 (qint8 ONNX)"
MODEL_DIR = ROOT / "models" / "e5"
SOURCE = "https://huggingface.co/intfloat/multilingual-e5-small/resolve/614241f622f53c4eeff9890bdc4f31cfecc418b3/onnx"
FILES = {"model_qint8.onnx": ("model_qint8_avx512_vnni.onnx", "dd476dd0c2514e9b9be83aeb3853fac0763e0bdf4a71645407587d77c48a2d88"),
         "tokenizer.json": ("tokenizer.json", "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39")}
MAX_TOKENS = 512


def available() -> bool:
    return all((MODEL_DIR / name).exists() for name in FILES)


def _checked(name: str) -> Path:
    path = MODEL_DIR / name

    if hashlib.sha256(path.read_bytes()).hexdigest() != FILES[name][1]:
        raise RuntimeError(f"{name} differs from the pinned file")

    return path


def download() -> None:
    """Fetch the pinned files (about 130 MB) once and verify them."""
    MODEL_DIR.mkdir(parents=True, exist_ok=True)

    for name, (remote, _) in FILES.items():
        if not (MODEL_DIR / name).exists():
            response = requests.get(f"{SOURCE}/{remote}", timeout=300)
            response.raise_for_status()
            (MODEL_DIR / name).write_bytes(response.content)

        _checked(name)


@lru_cache(maxsize=1)
def _model():
    import onnxruntime
    from tokenizers import Tokenizer, Truncation

    tokenizer = Tokenizer.from_file(str(_checked("tokenizer.json")))
    tokenizer.truncation = Truncation(max_length=MAX_TOKENS)

    return tokenizer.compile(), onnxruntime.InferenceSession(str(_checked("model_qint8.onnx")), providers=["CPUExecutionProvider"])


def embed(texts: list[str]) -> np.ndarray:
    """One unit vector per text. Each text runs alone, so padding never changes a vector."""
    tokenizer, session = _model()
    wanted = {node.name for node in session.get_inputs()}
    vectors = []

    for text in texts:
        ids = np.array([tokenizer.encode(text).ids], dtype=np.int64)
        feed = {"input_ids": ids, "attention_mask": np.ones_like(ids), "token_type_ids": np.zeros_like(ids)}
        mean = session.run(None, {name: array for name, array in feed.items() if name in wanted})[0][0].mean(axis=0)
        vectors.append(mean / np.linalg.norm(mean))

    return np.array(vectors, dtype=np.float32)
