"""Turns text into vectors with a model that runs on this computer."""

import asyncio
import json
import logging
import os
import threading
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import numpy as np

from .models import Vector

# Trained on English plus about 30 programming languages.
MODEL = "jinaai/jina-embeddings-v2-base-code"
MODEL_FILES = ("tokenizer_config.json", "tokenizer.json", "onnx/model_quantized.onnx")
# All but one core, counting two threads as one core. In long runs on a laptop, heat makes the last core
# add nothing, and other programs need it.
THREADS = max(1, (os.process_cpu_count() or 1) // 2 - 1)


class LocalEmbedder:
    """The model is downloaded once, on first use. Code is never uploaded."""

    id = f"{MODEL}:q8"

    def __init__(self, cache_dir: Path, on_progress: Callable[[str], None] = lambda message: None) -> None:
        self._folder = cache_dir / MODEL
        self._on_progress = on_progress
        self._loading = threading.Lock()
        self._tokenizer: Any = None
        self._session: Any = None

    async def embed(self, texts: Sequence[str]) -> list[Vector]:
        # In a thread, so that this process can answer other requests meanwhile.
        return await asyncio.to_thread(self._embed_all, texts)

    def _embed_all(self, texts: Sequence[str]) -> list[Vector]:
        with self._loading:
            if self._session is None:
                self._load()
        # One at a time is faster here than in groups, which pad short texts to match long ones, and uses less memory.
        return [self._embed_one(text) for text in texts]

    def _load(self) -> None:
        # Imported here because they are slow to load and most commands don't need them.
        import onnxruntime
        from tokenizers import Tokenizer, Truncation

        try:
            self._download()
        except Exception as error:
            raise RuntimeError(
                f"Could not load the search model. Check your internet connection, then try again.\n{error}"
            ) from error
        settings = json.loads((self._folder / "tokenizer_config.json").read_text())
        tokenizer = Tokenizer.from_file(str(self._folder / "tokenizer.json"))
        tokenizer.truncation = Truncation(max_length=settings["model_max_length"])
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = THREADS
        self._tokenizer = tokenizer.compile()
        self._session = onnxruntime.InferenceSession(
            str(self._folder / "onnx/model_quantized.onnx"), options, providers=["CPUExecutionProvider"]
        )

    def _download(self) -> None:
        missing = [name for name in MODEL_FILES if not (self._folder / name).exists()]
        if not missing:
            return
        from huggingface_hub import hf_hub_download

        # Without this, it tells people to set up a Hugging Face account, which they don't need.
        logging.getLogger("huggingface_hub").setLevel(logging.ERROR)
        self._on_progress("Downloading the search model (about 160 MB, only the first time)")
        for name in missing:
            hf_hub_download(MODEL, name, local_dir=self._folder)

    def _embed_one(self, text: str) -> Vector:
        tokens = np.array([self._tokenizer.encode(text).ids], dtype=np.int64)
        inputs = {"input_ids": tokens, "attention_mask": np.ones_like(tokens)}
        # One vector per token. Their average, scaled to length 1, stands for the whole text.
        token_vectors = self._session.run(None, inputs)[0][0]
        average = token_vectors.mean(axis=0)
        vector: Vector = (average / np.linalg.norm(average)).astype(np.float32)
        return vector
