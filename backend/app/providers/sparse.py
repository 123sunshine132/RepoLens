"""Build-scoped BM25 with identifier-aware lexical preprocessing."""

import re
from functools import lru_cache
from pathlib import Path
from statistics import mean
from typing import Any

from fastembed import SparseTextEmbedding
from fastembed.common.utils import get_all_punctuation, remove_non_alphanumeric
from fastembed.sparse.utils.tokenizer import SimpleTokenizer
from qdrant_client.models import SparseVector

MODEL = "Qdrant/bm25"
LEGACY_TOKENIZER = "repolens_identifiers_v1"
TOKENIZER = "repolens_identifiers_v2"
TOKEN_MAX_LENGTH = 40
PUNCTUATION = set(get_all_punctuation())
CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
LEGACY_WORDS = re.compile(r"\w+")
WORDS = re.compile(r"[A-Za-z0-9_]+|[^\W\x00-\x7f]+")
TOKENIZER_IMPL = SimpleTokenizer()
MODEL_DIR = Path(__file__).resolve().parents[2] / "assets" / "bm25"


def preprocess(text: str, tokenizer_version: str = TOKENIZER) -> str:
    legacy = tokenizer_version == LEGACY_TOKENIZER
    words = LEGACY_WORDS if legacy else WORDS
    tokens = []
    for word in words.findall(text):
        tokens.append(word)
        parts = CAMEL_BOUNDARY.sub(" ", word.replace("_", " ")).split()
        expand = len(parts) > 1 if legacy else bool(parts and parts != [word])
        if expand:
            tokens.extend(parts)
    return " ".join(tokens)


def corpus_config(texts: list[str]) -> dict[str, Any]:
    # With stemming and stopwords disabled, these are FastEmbed Bm25._stem's filters.
    lengths = [
        sum(
            token not in PUNCTUATION and len(token) <= TOKEN_MAX_LENGTH
            for token in TOKENIZER_IMPL.tokenize(remove_non_alphanumeric(preprocess(text)))
        )
        for text in texts
    ]
    return {
        "model": MODEL,
        "tokenizer_version": TOKENIZER,
        "k": 1.2,
        "b": 0.75,
        "avg_len": mean(lengths) if lengths else 0.0,
    }


class SparseEncoder:
    def __init__(self, k: float, b: float, avg_len: float, tokenizer_version: str) -> None:
        self.tokenizer_version = tokenizer_version
        self.model = SparseTextEmbedding(
            model_name=MODEL,
            k=k,
            b=b,
            avg_len=avg_len or 1.0,
            disable_stemmer=True,
            token_max_length=TOKEN_MAX_LENGTH,
            specific_model_path=str(MODEL_DIR),
        )

    def encode_documents(self, texts: list[str]) -> list[SparseVector]:
        return [
            SparseVector(indices=item.indices.tolist(), values=item.values.tolist())
            for item in self.model.embed(
                [preprocess(text, self.tokenizer_version) for text in texts]
            )
        ]

    def encode_query(self, text: str) -> SparseVector:
        item = next(iter(self.model.query_embed(preprocess(text, self.tokenizer_version))))
        return SparseVector(indices=item.indices.tolist(), values=item.values.tolist())


@lru_cache(maxsize=16)
def cached_encoder(k: float, b: float, avg_len: float, tokenizer_version: str) -> SparseEncoder:
    return SparseEncoder(k, b, avg_len, tokenizer_version)


def encoder_for(config: dict[str, Any]) -> SparseEncoder:
    version = config["tokenizer_version"]
    if config["model"] != MODEL or version not in {LEGACY_TOKENIZER, TOKENIZER}:
        raise ValueError("Unsupported sparse model or tokenizer version.")
    return cached_encoder(config["k"], config["b"], config["avg_len"], version)
