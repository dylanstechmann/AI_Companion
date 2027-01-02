"""
AI Companion – Long-Term Memory (ChromaDB)
===========================================
Each character gets its own ChromaDB collection so memories stay isolated.
Blocking ChromaDB operations are offloaded via ``asyncio.to_thread()``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Optional

from app import config

if TYPE_CHECKING:
    import chromadb

logger = logging.getLogger(__name__)


class MemoryManager:
    """Manages per-character vector memory via ChromaDB."""

    def __init__(self) -> None:
        import chromadb  # noqa: PLC0415

        settings = config.get_settings()
        self._chroma_lock = threading.Lock()
        self._health_status_lock = threading.Lock()
        self._last_health_status: str | None = None
        # Storage health and account setup do not need an embedding provider.
        self._client = chromadb.PersistentClient(path=settings.CHROMA_PERSIST_DIR)
        self._oai = None
        if settings.OPENROUTER_API_KEY.strip():
            import openai  # noqa: PLC0415

            self._oai = openai.AsyncOpenAI(
                api_key=settings.OPENROUTER_API_KEY,
                base_url="https://openrouter.ai/api/v1",
                timeout=15.0,
                max_retries=0,
            )
        self._embedding_model = settings.EMBEDDING_MODEL
        logger.info(
            "MemoryManager initialised – persist_dir=%s, model=%s, embeddings_enabled=%s",
            settings.CHROMA_PERSIST_DIR,
            self._embedding_model,
            self._oai is not None,
        )

    async def close(self) -> None:
        """Close the OpenAI embeddings client cleanly."""
        close_fn = getattr(self._oai, "close", None)
        if callable(close_fn):
            await close_fn()

    # ------------------------------------------------------------------
    # Collection helpers
    # ------------------------------------------------------------------

    def get_or_create_collection(self, character_id: int) -> "chromadb.Collection":
        """Return (or create) the ChromaDB collection for *character_id*."""
        name = f"character_{character_id}"
        with self._chroma_lock:
            return self._client.get_or_create_collection(
                name=name,
                metadata={"hnsw:space": "cosine"},
            )

    def _add_sync(
        self,
        character_id: int,
        doc_id: str,
        embeddings: list[list[float]],
        text: str,
        meta: dict[str, Any],
    ) -> None:
        with self._chroma_lock:
            collection = self._client.get_or_create_collection(
                name=f"character_{character_id}",
                metadata={"hnsw:space": "cosine"},
            )
            collection.add(
                ids=[doc_id],
                embeddings=embeddings,
                documents=[text],
                metadatas=[meta],
            )

    def _count_sync(self, character_id: int) -> int:
        with self._chroma_lock:
            collection = self._client.get_or_create_collection(
                name=f"character_{character_id}",
                metadata={"hnsw:space": "cosine"},
            )
            return int(collection.count())

    def _query_sync(
        self,
        character_id: int,
        embeddings: list[list[float]],
        top_k: int,
    ) -> dict[str, Any]:
        with self._chroma_lock:
            collection = self._client.get_or_create_collection(
                name=f"character_{character_id}",
                metadata={"hnsw:space": "cosine"},
            )
            count = int(collection.count())
            if count == 0:
                return {}
            return collection.query(
                query_embeddings=embeddings,
                n_results=min(top_k, count),
                include=["documents", "metadatas", "distances"],
            )

    # ------------------------------------------------------------------
    # Embedding
    # ------------------------------------------------------------------

    async def _embed(self, texts: list[str]) -> list[list[float]]:
        """Get embedding vectors from the configured model."""
        if self._oai is None:
            raise RuntimeError("Memory embeddings require OPENROUTER_API_KEY.")
        response = await self._oai.embeddings.create(
            model=self._embedding_model,
            input=texts,
        )
        return [item.embedding for item in response.data]

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def store(
        self,
        character_id: int,
        text: str,
        metadata: Optional[dict[str, Any]] = None,
    ) -> None:
        """Embed *text* and persist it in the character's collection."""
        if not text or not text.strip():
            return

        embeddings = await self._embed([text])

        doc_id = hashlib.sha256(
            f"{character_id}:{text}:{time.time()}".encode()
        ).hexdigest()[:24]

        meta: dict[str, Any] = {"character_id": character_id, "stored_at": time.time()}
        if metadata:
            meta.update(metadata)

        await asyncio.to_thread(
            self._add_sync, character_id, doc_id, embeddings, text, meta
        )
        logger.debug("Stored memory for character %d (id=%s).", character_id, doc_id)

    async def recall(
        self,
        character_id: int,
        query: str,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """Return up to *top_k* memories most relevant to *query*."""
        count = await asyncio.to_thread(self._count_sync, character_id)
        if count == 0:
            return []

        embeddings = await self._embed([query])
        results = await asyncio.to_thread(
            self._query_sync, character_id, embeddings, top_k
        )

        memories: list[dict[str, Any]] = []
        if results and results.get("documents"):
            for doc, meta, dist in zip(
                results["documents"][0],
                results["metadatas"][0],
                results["distances"][0],
            ):
                memories.append(
                    {"text": doc, "metadata": meta, "distance": dist}
                )
        return memories

    async def search(
        self,
        character_id: int,
        query: str,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        """Public search endpoint wrapper – delegates to ``recall``."""
        return await self.recall(character_id, query, top_k)

    # ------------------------------------------------------------------
    # Health check helper
    # ------------------------------------------------------------------

    def _report_health_status(self, status: str) -> str:
        lock = getattr(self, "_health_status_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._health_status_lock = lock
        with lock:
            previous = getattr(self, "_last_health_status", None)
            if status != previous:
                if status == "ok":
                    if previous is not None:
                        logger.info("ChromaDB health recovered | previous=%s", previous)
                else:
                    logger.warning(
                        "ChromaDB health changed | previous=%s status=%s",
                        previous,
                        status,
                    )
                self._last_health_status = status
        return status

    def status(self) -> str:
        """Return a short string describing ChromaDB health without pinning worker threads."""
        acquired = self._chroma_lock.acquire(timeout=1.5)
        if not acquired:
            logger.debug("ChromaDB health probe skipped while the store is busy.")
            return self._report_health_status("busy")
        try:
            heartbeat = self._client.heartbeat()
            if heartbeat:
                return self._report_health_status("ok")
            return self._report_health_status("degraded")
        except Exception:
            logger.exception("ChromaDB health check failed.")
            return self._report_health_status("error")
        finally:
            self._chroma_lock.release()

    async def astatus(self) -> str:
        """Async wrapper for ChromaDB health probe."""
        return await asyncio.to_thread(self.status)
