"""Pinned local E5, independent of the generation endpoint."""

import hashlib
import math
import re
from functools import lru_cache

from langchain_core.embeddings import Embeddings

from bond_agent.errors import AppError
from bond_agent.rag.limits import (
    MAX_CHUNKS,
    MAX_CONTEXT_CHARS,
    MAX_PAGES,
    MAX_PARSED_CHARS,
    PACKED_CHUNKING_VERSION,
    require_budget,
)


@lru_cache(maxsize=2)
def load_model(model, revision, device):
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(
        model, revision=revision, device=device, local_files_only=True
    )


class E5Embeddings(Embeddings):
    def __init__(self, settings):
        self.settings = settings
        self.mode = settings.embedding_mode
        self.revision = (
            "mock-hash-v1" if self.mode == "mock" else settings.embedding_revision
        )
        if self.mode != "mock" and not re.fullmatch("[a-f0-9]{40}", self.revision):
            raise AppError(
                "EMBEDDING_NOT_CONFIGURED",
                "請先下載 E5 並固定 EMBEDDING_REVISION。",
                409,
            )

    @property
    def model(self):
        return load_model(
            self.settings.embedding_model, self.revision, self.settings.embedding_device
        )

    def _mock(self, text):
        v = [0.0] * 384
        for word in re.findall(r"\w+", text.lower()):
            v[int(hashlib.sha256(word.encode()).hexdigest(), 16) % 384] += 1
        n = math.sqrt(sum(x * x for x in v)) or 1
        return [x / n for x in v]

    def _encode(self, texts, prefix):
        inputs = [prefix + t.removeprefix(prefix) for t in texts]
        if self.mode == "mock":
            return [self._mock(t) for t in inputs]
        if any(len(self.model.tokenizer(t)["input_ids"]) > 512 for t in inputs):
            raise AppError(
                "EMBEDDING_INPUT_TOO_LONG", "向量輸入過長，需保留條件重新分段。", 422
            )
        vectors = self.model.encode(
            inputs, batch_size=16, normalize_embeddings=True, show_progress_bar=False
        ).tolist()
        if any(
            len(v) != 384
            or not all(math.isfinite(x) for x in v)
            or abs(math.sqrt(sum(x * x for x in v)) - 1) > 1e-4
            for v in vectors
        ):
            raise AppError("INVALID_EMBEDDING", "向量維度或正規化不正確。", 500)
        return vectors

    def embed_documents(self, texts):
        return self._encode(texts, "passage: ")

    def embed_query(self, text):
        return self._encode([text], "query: ")[0]

    def plan(self, pages):
        """Select packing only for a legacy chunk-count completeness failure."""
        try:
            parts = self.split(pages)
            return {"parts": parts, "chunking_policy": None}
        except AppError as error:
            if (
                error.code != "SOURCE_BUDGET_EXCEEDED"
                or error.details.get("metric") != "chunks"
            ):
                raise
        return {
            "parts": self.split(pages, chunking_policy=PACKED_CHUNKING_VERSION),
            "chunking_policy": PACKED_CHUNKING_VERSION,
        }

    def split(self, pages, *, chunking_policy=None):
        if chunking_policy is None:
            return self._split_legacy(pages)
        if chunking_policy != PACKED_CHUNKING_VERSION:
            raise AppError(
                "SOURCE_CHUNKING_POLICY_INVALID",
                "原文分段政策無法辨識，未沿用未知索引。",
                409,
            )
        return self._split_packed(pages)

    def _split_legacy(self, pages):
        require_budget("pages", len(pages), MAX_PAGES)
        require_budget(
            "parsed_characters",
            sum(len(page["text"]) for page in pages),
            MAX_PARSED_CHARS,
        )
        chunks = []
        for page in pages:
            for section, paragraph in enumerate(re.split(r"\n\s*\n", page["text"]), 1):
                if not paragraph.strip():
                    continue
                for window, start in enumerate(
                    range(0, len(paragraph), MAX_CONTEXT_CHARS - 128), 1
                ):
                    context = paragraph[start : start + MAX_CONTEXT_CHARS]
                    if self.mode == "mock":
                        tokens = context.split()
                        decode = lambda xs: " ".join(xs)
                    else:
                        tokens = self.model.tokenizer.encode(
                            context, add_special_tokens=False
                        )
                        decode = self.model.tokenizer.decode
                    for offset in range(0, len(tokens), 272):
                        text = decode(tokens[offset : offset + 320])
                        require_budget("chunk_characters", len(text), MAX_CONTEXT_CHARS)
                        chunks.append(
                            {
                                "text": text,
                                "parent_text": context,
                                "context_excerpt": len(paragraph) > MAX_CONTEXT_CHARS,
                                "anchor": f"{page['anchor']}/section:{section}/context:{window}",
                            }
                        )
                        require_budget("chunks", len(chunks), MAX_CHUNKS)
                        if offset + 320 >= len(tokens):
                            break
                    if start + MAX_CONTEXT_CHARS >= len(paragraph):
                        break
        return chunks

    def _split_packed(self, pages):
        require_budget("pages", len(pages), MAX_PAGES)
        require_budget(
            "parsed_characters",
            sum(len(page["text"]) for page in pages),
            MAX_PARSED_CHARS,
        )
        chunks = []
        for page in pages:
            original = page["text"]
            contexts = []
            pending = None
            cursor = 0
            for section, paragraph in enumerate(re.split(r"\n\s*\n", original), 1):
                start = original.find(paragraph, cursor)
                end = start + len(paragraph)
                cursor = end
                if not paragraph.strip():
                    continue
                if len(paragraph) > MAX_CONTEXT_CHARS:
                    if pending:
                        contexts.append((*pending, False))
                        pending = None
                    for offset in range(0, len(paragraph), MAX_CONTEXT_CHARS - 128):
                        stop = min(end, start + offset + MAX_CONTEXT_CHARS)
                        contexts.append((section, section, start + offset, stop, True))
                        if stop >= end:
                            break
                    continue
                if pending and end - pending[2] > MAX_CONTEXT_CHARS:
                    contexts.append((*pending, False))
                    pending = None
                pending = (
                    (pending[0], section, pending[2], end)
                    if pending
                    else (section, section, start, end)
                )
            if pending:
                contexts.append((*pending, False))
            for first, last, start, end, excerpted in contexts:
                context = original[start:end]
                if self.mode == "mock":
                    tokens = context.split()
                    decode = lambda xs: " ".join(xs)
                else:
                    tokens = self.model.tokenizer.encode(
                        context, add_special_tokens=False
                    )
                    decode = self.model.tokenizer.decode
                for offset in range(0, len(tokens), 272):
                    value = decode(tokens[offset : offset + 320])
                    require_budget("chunk_characters", len(value), MAX_CONTEXT_CHARS)
                    chunks.append(
                        {
                            "text": value,
                            "parent_text": context,
                            "context_excerpt": excerpted,
                            "anchor": f"{page['anchor']}/sections:{first}-{last}/chars:{start}-{end}",
                        }
                    )
                    require_budget("chunks", len(chunks), MAX_CHUNKS)
                    if offset + 320 >= len(tokens):
                        break
        return chunks
