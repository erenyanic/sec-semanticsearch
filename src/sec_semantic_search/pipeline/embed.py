"""
Embedding generation using sentence-transformers.

This module generates vector embeddings for text chunks using a
sentence-transformer model. It supports GPU acceleration and batch
processing for efficiency.

Usage:
    from sec_semantic_search.pipeline import EmbeddingGenerator

    generator = EmbeddingGenerator()
    embeddings = generator.embed_chunks(chunks)
    query_embedding = generator.embed_query("What are the risk factors?")
"""

import os
import threading
import time
from typing import TYPE_CHECKING, cast

import numpy as np
import torch

from sec_semantic_search.config import EMBEDDING_DIMENSION, get_settings
from sec_semantic_search.core import Chunk, EmbeddingBusyError, EmbeddingError, get_logger

if TYPE_CHECKING:
    from sentence_transformers import SentenceTransformer

logger = get_logger(__name__)


class EmbeddingGenerator:
    """
    Generates vector embeddings using sentence-transformers.

    This class wraps the sentence-transformers library to provide
    GPU-accelerated embedding generation. The model is loaded lazily
    on first use to avoid unnecessary initialisation.

    Attributes:
        model_name: Name of the sentence-transformer model
        device: Device to run model on ('cuda', 'cpu', or 'auto')
        batch_size: Batch size for encoding

    Example:
        >>> generator = EmbeddingGenerator()
        >>> embeddings = generator.embed_chunks(chunks)
        >>> print(f"Generated {len(embeddings)} embeddings of dim {embeddings.shape[1]}")
    """

    def __init__(
        self,
        model_name: str | None = None,
        device: str | None = None,
        batch_size: int | None = None,
    ) -> None:
        """
        Initialise the embedding generator.

        Args:
            model_name: Model name. If None, uses settings.
            device: Device ('cuda', 'cpu', 'auto'). If None, uses settings.
            batch_size: Batch size for encoding. If None, uses settings.
        """
        settings = get_settings()

        self.model_name = model_name or settings.embedding.model_name
        self._device_setting = device or settings.embedding.device
        self.batch_size = batch_size or settings.embedding.batch_size

        # Set HF token if available (for faster downloads)
        hf_token = settings.hugging_face.token
        if hf_token:
            os.environ["HF_TOKEN"] = hf_token

        # Model loaded lazily
        self._model: SentenceTransformer | None = None

        # Serializes load, unload and encode. API searches run in worker
        # threads and can overlap each other and an ingest; fast tokenizers
        # are not safe for concurrent use, and unload() must never free the
        # model under an in-flight encode. Re-entrant because embed_texts()
        # holds it while reading ``self.model``.
        self._lock = threading.RLock()

        # Idle timeout — auto-unload model after inactivity. A use only
        # stamps ``_last_used``; one timer at a time checks the stamp when it
        # fires and re-arms for the remainder, so a busy API does not create
        # a timer thread per search.
        self._idle_timeout_seconds: float = settings.embedding.idle_timeout_minutes * 60.0
        self._idle_timer: threading.Timer | None = None
        self._last_used = 0.0

        logger.debug(
            "EmbeddingGenerator configured: model=%s, device=%s, batch_size=%d",
            self.model_name,
            self._device_setting,
            self.batch_size,
        )

    @property
    def device(self) -> str:
        """
        Get the actual device being used.

        Returns:
            Device string ('cuda' or 'cpu').
        """
        if self._device_setting == "auto":
            return "cuda" if torch.cuda.is_available() else "cpu"
        return self._device_setting

    @property
    def is_loaded(self) -> bool:
        """Check whether the model is currently loaded (no side effects)."""
        return self._model is not None

    @property
    def approximate_vram_mb(self) -> int | None:
        """
        Approximate VRAM usage in megabytes.

        Returns ``None`` if the model is not loaded or is on CPU.
        """
        if not self.is_loaded or self.device != "cuda":
            return None
        return int(torch.cuda.memory_allocated(0) / (1024 * 1024))

    @property
    def model(self) -> "SentenceTransformer":
        """
        Get or load the sentence-transformer model.

        The model is loaded lazily on first access to avoid
        unnecessary initialisation if embeddings aren't needed.

        Returns:
            Loaded SentenceTransformer model.

        Raises:
            EmbeddingError: If model loading fails.
        """
        with self._lock:
            if self._model is None:
                self._model = self._load_model()
            self._touch()
            return self._model

    def unload(self) -> None:
        """
        Unload the embedding model and free GPU memory.

        Idempotent — safe to call when the model is not loaded.
        The model will reload automatically on the next access via
        the ``model`` property. Blocks until any in-flight encode finishes.
        """
        with self._lock:
            self._cancel_idle_timer()

            if self._model is None:
                logger.debug("Model already unloaded — nothing to do.")
                return

            device = self.device
            del self._model
            self._model = None

            if device == "cuda":
                torch.cuda.empty_cache()

            logger.info("Embedding model unloaded (device was %s).", device)

    # ------------------------------------------------------------------
    # Idle timer
    # ------------------------------------------------------------------

    def _touch(self) -> None:
        """Record a use of the loaded model; start the idle timer if none runs.

        Caller holds the lock. Cheap by design: it runs on every model
        access, and a timer thread is created at most once per idle period.
        """
        if self._idle_timeout_seconds <= 0 or self._model is None:
            return
        self._last_used = time.monotonic()
        if self._idle_timer is None:
            self._start_idle_timer(self._idle_timeout_seconds)

    def _start_idle_timer(self, delay: float) -> None:
        """Arm the idle timer to fire after ``delay`` seconds. Caller holds the lock."""
        timer = threading.Timer(delay, self._on_idle_timeout)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _cancel_idle_timer(self) -> None:
        """Cancel any running idle timer."""
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _on_idle_timeout(self) -> None:
        """Called on the timer's thread when the idle timer fires."""
        with self._lock:
            # Only the armed timer may act. One cancelled by ``unload()`` or
            # replaced after a reload may still run once it gets the lock.
            if self._idle_timer is not threading.current_thread():
                return
            self._idle_timer = None
            if self._model is None:
                return
            # Used since the timer was armed (or an encode that held the
            # lock past the deadline just ended): wait out the remainder.
            remaining = self._idle_timeout_seconds - (time.monotonic() - self._last_used)
            if remaining > 0:
                self._start_idle_timer(remaining)
                return
            logger.info(
                "Embedding model idle for %d minute(s) — auto-unloading.",
                int(self._idle_timeout_seconds / 60),
            )
            self.unload()

    def _load_model(self) -> "SentenceTransformer":
        """
        Load the sentence-transformer model, optionally with BF16 quantisation.

        BF16 (bfloat16) reduces VRAM usage by approximately 50% with minimal
        quality loss (99.99% embedding similarity vs FP32). It is applied
        automatically on CUDA devices.

        Returns:
            Loaded model on configured device.

        Raises:
            EmbeddingError: If loading fails.
        """
        try:
            from sentence_transformers import SentenceTransformer

            logger.info(
                "Loading embedding model '%s' on %s",
                self.model_name,
                self.device,
            )

            # BF16 quantisation for CUDA: ~50% VRAM reduction with 99.99% quality
            model_kwargs = {}
            if self.device == "cuda":
                # `dtype`, not `torch_dtype`, which transformers 5 deprecates (S-2.13 d)
                model_kwargs["dtype"] = torch.bfloat16
                logger.debug("BF16 quantisation enabled for GPU inference")

            model = SentenceTransformer(
                self.model_name,
                device=self.device,
                model_kwargs=model_kwargs,
            )

            # GPU info logging is best-effort only. Tests and CI often use a
            # CPU-only torch build while still mocking a CUDA device path.
            if self.device == "cuda":
                try:
                    if torch.cuda.is_available():
                        gpu_name = torch.cuda.get_device_name(0)
                        vram_mb = int(torch.cuda.memory_allocated(0) / (1024 * 1024))
                        logger.info(
                            "Loaded on GPU: %s (VRAM allocated: %d MB)",
                            gpu_name,
                            vram_mb,
                        )
                    else:
                        logger.debug(
                            "CUDA device requested but torch.cuda is unavailable; skipping GPU info logging"
                        )
                except Exception as exc:
                    logger.debug("Failed to read CUDA device info: %s", exc)

            return cast("SentenceTransformer", model)

        except Exception as e:
            raise EmbeddingError(
                f"Failed to load model '{self.model_name}'",
                details=str(e),
            ) from e

    def embed_texts(
        self,
        texts: list[str],
        show_progress: bool = True,
        *,
        lock_timeout: float | None = None,
    ) -> np.ndarray:
        """
        Generate document embeddings for a list of texts.

        Texts are encoded as documents, with the model's document prompt
        (see ``_encode``). Queries go through ``embed_query``.

        Only one encode runs at a time. A caller that must not wait
        indefinitely behind another encode or a model load passes
        ``lock_timeout``.

        Args:
            texts: List of text strings to embed.
            show_progress: Whether to show progress bar.
            lock_timeout: Seconds to wait for the model. ``None`` waits
                without limit (CLI and ingest).

        Returns:
            NumPy array of shape (n_texts, embedding_dim).

        Raises:
            EmbeddingBusyError: If ``lock_timeout`` elapses first.
            EmbeddingError: If embedding generation fails.
        """
        if not texts:
            raise EmbeddingError(
                "No texts to embed",
                details="Received empty texts list.",
            )
        return self._embed(texts, show_progress, lock_timeout, query=False)

    def _embed(
        self,
        texts: list[str],
        show_progress: bool,
        lock_timeout: float | None,
        *,
        query: bool,
    ) -> np.ndarray:
        """Acquire the model lock (bounded by ``lock_timeout``) and encode."""
        if not self._lock.acquire(timeout=-1 if lock_timeout is None else lock_timeout):
            raise EmbeddingBusyError(
                "Embedding model is busy",
                details=f"Not acquired within {lock_timeout:g}s.",
            )
        try:
            return self._encode(texts, show_progress, query=query)
        finally:
            # Idle time counts from the end of an encode, not its start, so
            # a long ingest encode is not followed by an immediate unload.
            self._touch()
            self._lock.release()

    def _encode(self, texts: list[str], show_progress: bool, *, query: bool) -> np.ndarray:
        """
        Encode queries or documents. Caller holds the lock.

        Retrieval models such as ``google/embeddinggemma-300m`` are trained
        with different prompts for queries and documents, declared in the
        model's sentence-transformers config. ``encode_query`` and
        ``encode_document`` apply them; for a model without prompts both
        behave like ``encode``. Changing prompts changes every stored
        vector, so the index must be rebuilt with the same prompts.
        """
        try:
            logger.debug(
                "Embedding %d %s with batch_size=%d",
                len(texts),
                "queries" if query else "documents",
                self.batch_size,
            )

            model = self.model
            encode = model.encode_query if query else model.encode_document
            embeddings: np.ndarray = encode(
                texts,
                batch_size=self.batch_size,
                show_progress_bar=show_progress,
                convert_to_numpy=True,
            )

            # Verify dimensions
            if embeddings.shape[1] != EMBEDDING_DIMENSION:
                logger.warning(
                    "Unexpected embedding dimension: got %d, expected %d",
                    embeddings.shape[1],
                    EMBEDDING_DIMENSION,
                )

            return embeddings

        except EmbeddingError:
            raise
        except Exception as e:
            raise EmbeddingError(
                "Failed to generate embeddings",
                details=str(e),
            ) from e

    def embed_chunks(
        self,
        chunks: list[Chunk],
        show_progress: bool = True,
    ) -> np.ndarray:
        """
        Generate embeddings for a list of chunks.

        This is the main method for embedding chunks during ingestion.
        It extracts text content from chunks and generates embeddings.

        Args:
            chunks: List of Chunk objects to embed.
            show_progress: Whether to show progress bar.

        Returns:
            NumPy array of shape (n_chunks, embedding_dim).

        Raises:
            EmbeddingError: If embedding generation fails.

        Example:
            >>> embeddings = generator.embed_chunks(chunks)
            >>> print(f"Shape: {embeddings.shape}")
        """
        if not chunks:
            raise EmbeddingError(
                "No chunks to embed",
                details="Received empty chunks list.",
            )

        filing_id = chunks[0].filing_id

        logger.info(
            "Embedding %d chunks from %s %s",
            len(chunks),
            filing_id.ticker,
            filing_id.form_type,
        )

        texts = [chunk.content for chunk in chunks]
        embeddings = self.embed_texts(texts, show_progress=show_progress)

        logger.info(
            "Generated embeddings: shape %s",
            embeddings.shape,
        )

        return embeddings

    def embed_query(self, query: str, *, lock_timeout: float | None = None) -> np.ndarray:
        """
        Generate embedding for a search query.

        The query is encoded with the model's query prompt, the counterpart
        of the document prompt used for chunks. Returns a 1D array suitable
        for a ChromaDB query.

        Args:
            query: Search query text.
            lock_timeout: Seconds to wait for the model; see ``embed_texts``.

        Returns:
            NumPy array of shape (embedding_dim,).

        Raises:
            EmbeddingBusyError: If ``lock_timeout`` elapses first.
            EmbeddingError: If query is empty or embedding fails.

        Example:
            >>> query_embedding = generator.embed_query("What are the risk factors?")
            >>> print(f"Shape: {query_embedding.shape}")
        """
        if not query or not query.strip():
            raise EmbeddingError(
                "Empty query",
                details="Cannot embed empty or whitespace-only query.",
            )

        embeddings = self._embed([query], False, lock_timeout, query=True)

        # Return as 1D array
        vector: np.ndarray = embeddings[0]
        return vector

    def embed_query_for_chromadb(
        self,
        query: str,
        *,
        lock_timeout: float | None = None,
    ) -> list[list[float]]:
        """
        Generate embedding in ChromaDB query format.

        ChromaDB expects query_embeddings as list[list[float]].
        This method provides the correct format.

        Args:
            query: Search query text.
            lock_timeout: Seconds to wait for the model; see ``embed_texts``.

        Returns:
            List containing single embedding as list of floats.
        """
        embedding = self.embed_query(query, lock_timeout=lock_timeout)
        return [embedding.tolist()]
