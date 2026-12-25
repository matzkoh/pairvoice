"""Hugging Face のモデルの取得。どのバックエンドも同じ手順で落とす。"""

from __future__ import annotations

from pathlib import Path


def cached_path(model: str, files: tuple[str, ...] = ()) -> Path | None:
    """取得途中でもスナップショットは存在する。必要なファイルまで揃ったか確かめる。"""
    from huggingface_hub import snapshot_download
    from huggingface_hub.errors import LocalEntryNotFoundError

    try:
        path = Path(
            snapshot_download(model, local_files_only=True, allow_patterns=list(files) or None)
        )
    except (LocalEntryNotFoundError, OSError):
        return None
    return path if all((path / name).is_file() for name in files) else None


def is_downloaded(model: str) -> bool:
    return cached_path(model) is not None


def download(model: str, files: tuple[str, ...] = ()) -> None:
    from huggingface_hub import snapshot_download

    snapshot_download(model, allow_patterns=list(files) or None)
