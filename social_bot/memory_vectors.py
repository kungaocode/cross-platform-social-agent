"""Local sentence embeddings and cosine search for the shared SQLite memory."""
from __future__ import annotations

import json
import math
import struct
import threading
from pathlib import Path


MODEL_NAME = 'sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2'
DEFAULT_MIN_SIMILARITY = .5
PASSAGE_CHARS = 112
PASSAGE_OVERLAP = 32
VECTOR_FORMAT = struct.Struct('<384f')
# Bump this key when the model or passage preprocessing changes.
INDEX_KEY = MODEL_NAME + ':1'

_model = None
_model_lock = threading.Lock()


def load_embedding_model(*, download=False):
    global _model
    with _model_lock:
        if _model is None:
            from fastembed import TextEmbedding

            cache = Path.home() / '.cache' / 'deepseek-for-social' / 'fastembed'
            _model = TextEmbedding(MODEL_NAME, cache_dir=str(cache), threads=2,
                                   providers=['CPUExecutionProvider'], local_files_only=not download)
        return _model


def encode_texts(texts):
    vectors = []
    for embedding in load_embedding_model().embed(texts, batch_size=16):
        values = tuple(map(float, embedding))
        norm = math.hypot(*values)
        if len(values) * 4 != VECTOR_FORMAT.size or not math.isfinite(norm) or norm == 0:
            raise ValueError('Invalid memory embedding')
        vectors.append(tuple(value / norm for value in values))
    return vectors


def searchable_content(content):
    return bool(content.strip()) and not (content.startswith('[') and content.endswith(']'))


def embedding_text(content, channel):
    if not searchable_content(content):
        return ''
    if channel == 'video':
        try:
            evidence = json.loads(content)
            text = '\n'.join(str(evidence.get(key) or '').strip() for key in ('title', 'text')).strip()
            if text:
                return text
        except (ValueError, TypeError, AttributeError):
            pass
    return content.strip()


def passage_offsets(text):
    step = PASSAGE_CHARS - PASSAGE_OVERLAP
    return range(0, max(1, len(text) - PASSAGE_OVERLAP), step)


def cosine_matches(rows, query_vector, min_similarity):
    """Keep the best passage per event after the caller has applied source filters."""
    matches = {}
    for event_key, start, packed in rows:
        if len(packed) != VECTOR_FORMAT.size:
            continue
        similarity = min(math.sumprod(query_vector, VECTOR_FORMAT.unpack(packed)), 1.0)
        previous = matches.get(event_key)
        if similarity > min_similarity and (previous is None or (similarity, -start) > (previous[0], -previous[1])):
            matches[event_key] = (similarity, start)
    return matches
