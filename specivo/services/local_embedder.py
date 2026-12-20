"""Local ONNX-based embedding inference.

Provides the ``LocalEmbedder`` class for generating embeddings using
ONNX Runtime and HuggingFace tokenizers. A model's files are
``<model_name>.onnx`` and ``tokenizer.json``, either in a folder of its own,
``data/models/<model_name>/`` (needed for a second model, which has its own
tokenizer), or directly in ``data/models/`` (the bundled multilingual-e5-small
as the download command places it). :func:`model_files` says which.

The ``get_local_embedder()`` factory caches instances per model name so
that tokenizer and ONNX session are loaded only once, even when several
threads ask for the same model at the same time (the API embeds queries in
worker threads, see ``EmbeddingService.generate_embedding``).
"""

from __future__ import annotations

import logging
import math
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_DEFAULT_MODEL_DIR = Path("data/models")

# Module-level cache: model_name -> LocalEmbedder
_embedder_cache: dict[str, LocalEmbedder] = {}
_embedder_cache_lock = threading.Lock()


def model_files(model_name: str, root: Path | None = None) -> tuple[Path, Path]:
    """The ONNX file and the tokenizer of *model_name*: in its own folder when that has both, else in *root*.

    *root* defaults to ``data/models`` (read when called, so tests can point it elsewhere). The files
    may not exist: callers check.
    """
    root = _DEFAULT_MODEL_DIR if root is None else root
    folder = root / model_name
    own = (folder / f"{model_name}.onnx", folder / "tokenizer.json")
    if own[0].is_file() and own[1].is_file():
        return own
    return root / f"{model_name}.onnx", root / "tokenizer.json"


class LocalEmbedder:
    """ONNX-based local embedding model.

    Args:
        model_dir: Root directory containing model subdirectories.
        model_name: Name of the model (subdirectory under model_dir).
    """

    def __init__(self, model_dir: Path | None = None, model_name: str = "multilingual-e5-small") -> None:
        self._model_dir = model_dir
        self._model_name = model_name
        self._session: Any | None = None
        self._tokenizer: Any | None = None
        # Two threads that encode the first text at once must not both build a
        # session: each one holds the whole model (several hundred MB).
        self._load_lock = threading.Lock()

    def files(self) -> tuple[Path, Path]:
        """The ONNX file and the tokenizer this embedder reads (:func:`model_files`)."""
        return model_files(self._model_name, self._model_dir)

    def is_available(self) -> bool:
        """Check whether both the ONNX model and tokenizer files exist."""
        onnx_path, tokenizer_path = self.files()
        return onnx_path.exists() and tokenizer_path.exists()

    def _ensure_loaded(self) -> None:
        """Lazy-load ONNX session and tokenizer on first use, once even when threads race."""
        if self._session is not None:
            return
        with self._load_lock:
            if self._session is None:
                self._load()

    def _load(self) -> None:
        """Read the tokenizer and build the ONNX session; the caller holds ``_load_lock``."""
        import os

        import onnxruntime
        import tokenizers

        onnx_file, tokenizer_file = self.files()
        tokenizer_path, onnx_path = str(tokenizer_file), str(onnx_file)

        self._tokenizer = tokenizers.Tokenizer.from_file(tokenizer_path)
        self._tokenizer.enable_truncation(max_length=512)

        # EMBEDDING_ONNX_THREADS: 0 = auto (all cores), >0 = limit.
        # Set via environment or docker-compose. Default 2 avoids CPU
        # starvation on small servers; 0 for maximum throughput.
        threads = int(os.environ.get("EMBEDDING_ONNX_THREADS", "2"))
        opts = onnxruntime.SessionOptions()
        if threads > 0:
            opts.intra_op_num_threads = threads
            opts.inter_op_num_threads = 1
        self._session = onnxruntime.InferenceSession(onnx_path, sess_options=opts)
        logger.info(
            "Loaded ONNX model %s from %s (threads=%s)",
            self._model_name,
            onnx_path,
            threads or "auto",
        )

    def encode(self, text: str) -> list[float]:
        """Encode text into an embedding vector.

        Loads the ONNX session and tokenizer on first call, tokenizes the
        input, runs inference, mean-pools the token embeddings, and
        L2-normalizes the result.

        Args:
            text: Input text (prefix should already be applied by caller).

        Returns:
            A unit-normalized list of floats.
        """
        import numpy as np

        self._ensure_loaded()
        assert self._tokenizer is not None and self._session is not None  # noqa: S101 - set by _ensure_loaded

        # Tokenize
        encoded = self._tokenizer.encode(text)
        input_ids = np.array([encoded.ids], dtype=np.int64)
        attention_mask = np.array([encoded.attention_mask], dtype=np.int64)

        # token_type_ids — zeros for single-sequence input
        token_type_ids = np.zeros_like(input_ids)

        # Run inference
        outputs = self._session.run(
            None,
            {"input_ids": input_ids, "attention_mask": attention_mask, "token_type_ids": token_type_ids},
        )

        # outputs[0] shape: (1, seq_len, dims)
        token_embeddings = outputs[0]

        # Mean pooling over the sequence dimension
        mean_pooled = np.mean(token_embeddings, axis=1)  # shape: (1, dims)

        # L2 normalize
        vector = mean_pooled[0]
        magnitude = math.sqrt(float(np.sum(vector * vector)))
        if magnitude > 0:
            vector = vector / magnitude

        result: list[float] = vector.tolist()
        return result

    def encode_batch(self, texts: list[str]) -> list[list[float]]:
        """Encode several texts in one inference call; the same vectors :meth:`encode` gives one by one.

        The texts are padded to the longest of them (at most 512 tokens) and
        the mean pooling counts only real tokens, through the attention mask,
        so padding does not move a vector. Memory grows with ``len(texts)``
        times the longest text: callers pass bounded batches
        (``EMBED_ENCODE_BATCH`` in ``embedding_service``).
        """
        import numpy as np

        if not texts:
            return []
        self._ensure_loaded()
        assert self._tokenizer is not None and self._session is not None  # noqa: S101 - set by _ensure_loaded

        encoded = self._tokenizer.encode_batch(texts)
        width = max(len(e.ids) for e in encoded)
        input_ids = np.zeros((len(encoded), width), dtype=np.int64)
        attention_mask = np.zeros((len(encoded), width), dtype=np.int64)
        for row, item in enumerate(encoded):
            input_ids[row, : len(item.ids)] = item.ids
            attention_mask[row, : len(item.attention_mask)] = item.attention_mask
        outputs = self._session.run(
            None,
            {"input_ids": input_ids, "attention_mask": attention_mask, "token_type_ids": np.zeros_like(input_ids)},
        )
        mask = attention_mask[:, :, None].astype(outputs[0].dtype)
        pooled = (outputs[0] * mask).sum(axis=1) / np.maximum(mask.sum(axis=1), 1)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        pooled = pooled / np.where(norms > 0, norms, 1)
        result: list[list[float]] = pooled.tolist()
        return result


def get_local_embedder(model_name: str = "multilingual-e5-small") -> LocalEmbedder:
    """Get or create a cached LocalEmbedder instance.

    Args:
        model_name: The model name (subdirectory under data/models/).

    Returns:
        A cached LocalEmbedder instance.
    """
    embedder = _embedder_cache.get(model_name)
    if embedder is not None:
        return embedder
    with _embedder_cache_lock:
        return _embedder_cache.setdefault(model_name, LocalEmbedder(model_name=model_name))
