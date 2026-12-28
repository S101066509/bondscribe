"""Prepare the pinned RAG embedding cache, then start the application services."""

import os
import sys

from bond_agent.settings import Settings


def prepare_embeddings(settings):
    if settings.embedding_mode == "mock":
        return
    if not settings.embedding_revision:
        raise SystemExit("EMBEDDING_REVISION is required for the live RAG model.")

    from huggingface_hub import snapshot_download

    cache_dir = os.environ.get("HF_HOME", "/var/lib/bondscribe/models/huggingface")
    print("Preparing the pinned multilingual-e5-small RAG model cache.", flush=True)
    snapshot_download(
        repo_id=settings.embedding_model,
        revision=settings.embedding_revision,
        cache_dir=cache_dir,
        allow_patterns=["*.json", "*.txt", "*.model", "*.safetensors", "1_Pooling/*"],
        ignore_patterns=["onnx/*", "openvino/*"],
    )


def main():
    settings = Settings()
    prepare_embeddings(settings)
    os.execv(sys.executable, [sys.executable, "-m", "bond_agent.cli", "run"])


if __name__ == "__main__":
    main()
