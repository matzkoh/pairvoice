"""API のエラー応答。どれも {"error": コード, "detail": 補足} の形にそろえる。

ドメインの例外は、どのエンドポイントから起きても同じ応答にする。対応はこの表1か所に置き、
エンドポイントは例外を捕まえずにストアを呼ぶだけにする。
"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .curate import FfmpegMissing, InvalidAudio, InvalidSelection, TooLittleSpeech
from .curate_jobs import CurateJobNotFound
from .fold import FoldJobNotFound
from .history import InvalidVersion, VersionNotFound
from .lifecycle import Superseded
from .narration import NoJapaneseSummary, NothingToSay
from .profiles import ProfileInUse, ProfileNotFound, ProfileRejected, TakeRejected
from .prompt import PromptMissing
from .sref import Unsupported as SrefUnsupported
from .styles import StyleInvalid, StyleNotFound, StyleRejected
from .tts import AudioNotFound, UnmuffleUnsupported
from .wav import WavFormatError


class BodyTooLarge(Exception):
    """本文が上限を超える（申告の長さで判断する）。"""


class ErrorResponse(BaseModel):
    error: str = Field(description="エラーの種類")
    detail: str | None = Field(default=None, description="補足（無いこともある）")


def error_doc(description: str) -> dict:
    """/docs に載せるエラーの説明。"""
    return {"model": ErrorResponse, "description": description}


def fail(status: int, error: str, detail: str | None = None) -> JSONResponse:
    content = {"error": error} if detail is None else {"error": error, "detail": detail}
    return JSONResponse(status_code=status, content=content)


# 例外 → (HTTP の状態, error のコード, 例外の文言を detail に載せるか)
_ERRORS: dict[type[Exception], tuple[int, str, bool]] = {
    StyleNotFound: (404, "style_not_found", False),
    StyleInvalid: (500, "style_invalid", True),
    StyleRejected: (400, "invalid_style", True),
    ProfileNotFound: (404, "profile_not_found", False),
    ProfileInUse: (409, "profile_in_use", True),
    ProfileRejected: (400, "invalid_profile", True),
    AudioNotFound: (404, "audio_not_found", False),
    UnmuffleUnsupported: (409, "unmuffle_unsupported", True),
    SrefUnsupported: (409, "sref_unsupported", True),
    InvalidVersion: (400, "invalid_version", False),
    VersionNotFound: (404, "version_not_found", False),
    WavFormatError: (400, "invalid_take", True),
    TakeRejected: (400, "invalid_take", True),
    NothingToSay: (400, "no_speakable_text", False),
    PromptMissing: (503, "prompt_missing", True),
    Superseded: (409, "dropped", False),
    NoJapaneseSummary: (503, "no_japanese_summary", False),
    InvalidAudio: (400, "invalid_audio", True),
    TooLittleSpeech: (422, "too_little_speech", True),
    FfmpegMissing: (503, "ffmpeg_missing", True),
    InvalidSelection: (400, "invalid_selection", True),
    CurateJobNotFound: (404, "curate_job_not_found", False),
    FoldJobNotFound: (404, "fold_job_not_found", False),
    BodyTooLarge: (413, "body_too_large", False),
}


def describe_error(error: Exception) -> tuple[str, str | None]:
    """例外の error のコードと detail。後ろで走らせた仕事の失敗を、問い合わせに返すのに使う。

    応答と同じく、例外の型を親へたどって最初に表にあるものを使う。
    """
    for cls in type(error).__mro__:
        entry = _ERRORS.get(cls)
        if entry is not None:
            _, code, with_detail = entry
            return code, str(error) if with_detail else None
    return "internal_error", None


def install_error_handlers(app: FastAPI) -> None:
    for exception, (status, code, with_detail) in _ERRORS.items():

        async def handle(
            request: Request, error: Exception, status=status, code=code, with_detail=with_detail
        ):
            return fail(status, code, str(error) if with_detail else None)

        app.add_exception_handler(exception, handle)
