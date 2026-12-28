"""Prepare the pinned RAG embedding cache, then start the application services."""

import os
import sys

from bond_agent.settings import Settings


def prepare_embeddings(settings):
    if settings.embedding_mode == "mock":
        return
    if not settings.embedding_revision:
        raise SystemExit("EMBEDDING_REVISION is required for the live RAG model.")

    os.environ.setdefault("HF_HOME", "/var/lib/bondscribe/models/huggingface")
    from huggingface_hub import snapshot_download

    kwargs = {
        "repo_id": settings.embedding_model,
        "revision": settings.embedding_revision,
        "allow_patterns": ["*.json", "*.txt", "*.model", "*.safetensors", "1_Pooling/*"],
        "ignore_patterns": ["onnx/*", "openvino/*"],
    }
    try:
        snapshot_download(**kwargs, local_files_only=True)
        print("Reusing cached multilingual-e5-small RAG model.", flush=True)
        return
    except Exception:  # noqa: BLE001 - cache miss falls back to hub download
        print("Preparing the pinned multilingual-e5-small RAG model cache.", flush=True)

    snapshot_download(**kwargs)


def main():
    settings = Settings()
    prepare_embeddings(settings)
    os.execv(sys.executable, [sys.executable, "-m", "bond_agent.cli", "run"])


if __name__ == "__main__":
    main()
