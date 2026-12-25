"""FastAPI のルーティング。判断は Engine に置き、ここは HTTP との変換だけを担う。"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import os
import signal
import tempfile
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Body, Depends, FastAPI, Header, Request
from fastapi.openapi.models import Example
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from . import evaluation, launchd
from .api_errors import ErrorResponse, fail, install_error_handlers
from .api_errors import error_doc as _error
from .audio_state import AudioProbe
from .config import API_PREFIX, Config
from .corpus_api import corpus_router
from .curate import MlxCurateBackend
from .data_api import DataAudioPath, MixPart, SrefSeed, data_router, read_wav_body
from .lifecycle import Engine, ModelUnavailable, MutedError, limit_mlx_cache
from .llm import MlxLmBackend
from .mute import MAX_MINUTES, MIN_MINUTES, InvalidMinutes, MuteController
from .narration import NarrateResponse, narrate
from .prompt import SummaryPrompt
from .stt import MlxSttBackend
from .studio_web import mount_studio, open_studio
from .tts import MlxAudioBackend
from .unmuffle import UnmuffleAmount
from .updates import UpdateChecker

LOCAL_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "[::1]"})
# 開発中の studio（Vite）の待ち受け。proxy は Host だけを書き換え、画面の Origin はそのまま届く
STUDIO_DEV_PORT = 17493


def _hostname(netloc: str) -> str:
    # 末尾の :port を落とす。IPv6 は [::1]:port なので、角括弧の外のコロンだけを見る
    host, _, port = netloc.rpartition(":")
    return (host if port.isdigit() and not netloc.endswith("]") else netloc).lower()


@functools.cache
def _local_origins(port: int) -> frozenset[str]:
    # ブラウザは http の既定ポート 80 を Origin から省く
    ports = {port, STUDIO_DEV_PORT}
    return frozenset(
        f"http://{host}" if p == 80 else f"http://{host}:{p}"
        for host in LOCAL_HOSTNAMES
        for p in ports
    )


def is_local_request(host: str | None, origin: str | None, port: int) -> bool:
    """ブラウザで開いた外部のページからの要求を断るための判定。

    127.0.0.1 にだけ待ち受けても、外部のページから2つの経路で届く。DNS rebinding では Host が
    外部の名前のまま届き、単純な POST（no-cors）では Host は 127.0.0.1 でも Origin に外部の
    ページが付く。Origin はブラウザしか付けないので、無ければ通す（フック、CLI）。
    Origin はポートまで見る。ループバックの別のポートで動く他のサービスのページも外部のページである。
    """
    if host is None or _hostname(host) not in LOCAL_HOSTNAMES:
        return False
    return origin is None or origin.lower() in _local_origins(port)


# 外部のページに iframe で埋めさせない（studio/vite.config.ts の dev / preview も同じ値を送る）
FRAME_GUARD_HEADERS = {
    "Content-Security-Policy": "frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
}


MAX_TOKENS_LIMIT = 1024

API_DESCRIPTION = """\
pairvoice の常駐サーバーの API。要約（mlx-lm）と音声合成（Irodori-TTS）を1本のキューで順に処理する。

- API はすべて `/api` の下にある（根の `/` は studio の画面）。この説明と各項目の説明では `/api` を省いて書く
- 待ち受けは 127.0.0.1 だけ。ブラウザで開いた外部のページ（Host がループバックでない要求、または Origin がこのサーバーか開発中の studio（:17493）でない要求）は 403 で断る
- 認証は無い。同じ Mac で 127.0.0.1 に繋げるプロセスは誰でも使える（ひとりで使う Mac を前提にしている）
- ミュート中は `/speak`（鳴らす）と `respect_mute` 付きの `/llm`・`/warmup` を 409 `{"error": "muted", "reason": ...}` で断る。`/speak` は `bypass_mute` で鳴らせる。`/synthesize` は wav を作るだけなのでミュートを見ない
- 声は `voice`（プロファイルの名前か ID）、話し方は `style`（studio の「スタイル」画面で作る名前）で選ぶ。選べる名前は `GET /profiles` と `GET /styles` で引ける
- ランダムの声（`source` が `random` のプロファイル）は、要約・合成のたびにメンバーから1つを選ぶ（メンバーのランダムの声はたどって、行き着く末端の声すべてから等しく選ぶ。`order` が `shuffle` なら、末端の声の全員を一巡するまで同じ声を選ばない）。`group` を渡すと、同じ `group` には同じ声を選び続ける（読み上げフックは Claude Code のセッションごとに渡す）。`/llm` が返す `voice` を `/speak` に渡すと、要約の口調と同じ声で読む（`/narrate` はこれを1回で行う）
"""

# /docs の「Try it out」の初期値。例が無いと Swagger UI はすべての項目を 0 で埋めた本文を出し、
# そのまま送ると num_steps: 0 などの壊れた合成になる
_SPEAK_BASIC = {"text": "テスト全部通ったよ。"}
_SPEAK_EXAMPLES: dict[str, Example] = {
    "basic": {"summary": "使用中の声で読む", "value": _SPEAK_BASIC},
    "voice_and_style": {
        "summary": "声とスタイルを選ぶ",
        "value": {**_SPEAK_BASIC, "voice": "優しい", "style": "ゆっくり"},
    },
}
_SUMMARY_EXAMPLES: dict[str, Example] = {
    "basic": {
        "summary": "要約する",
        "value": {"system": "日本語で一文に要約する。", "prompt": "テストがすべて通った。"},
    }
}

# 要約と合成の両方にある項目。説明を1か所に置く
WaitDownload = Annotated[
    bool,
    Field(
        description="false なら、初回のモデルのダウンロード中は待たずに 503 `model_downloading` を返す"
    ),
]
Group = Annotated[
    str | None,
    Field(
        description="同じ値の読み上げには、ランダムの声から同じ声を選ぶ。初めての値には新しく選ぶ"
        "（`shuffle` なら、ほかの値と別の声を選ぶ）。省くと毎回選ぶ。ランダムでない声では見ない"
    ),
]


_MODEL_UNAVAILABLE = _error(
    "モデルを使えない。`error` は `model_downloading`（初回のダウンロード中で、"
    "`wait_download: false` のとき）、`model_load_failed`（読み込みの失敗・時間切れ）、"
    "`profile_missing`（設定の参照音声が無い）のどれか"
)
_STYLE_INVALID = _error("`style_invalid`（styles.json が壊れている）")


class MutedResponse(BaseModel):
    error: Literal["muted"] = Field(description="ミュート中で、合成・要約しなかった")
    reason: str = Field(
        description="`manual`（手動）、`microphone`（マイク使用中）、`audio_output`（ほかのアプリが音を出している）など"
    )


class SummaryResponse(BaseModel):
    text: str = Field(description="要約した文")
    voice: str | None = Field(
        description="口調を足した声（プロファイル）の ID。ランダムの声なら選んだメンバー。"
        "`system` を渡したときと、声がまだ無いときは null"
    )


class SynthesisResponse(BaseModel):
    path: str = Field(description="合成した wav の絶対パス")
    relative_path: str = Field(description="データの置き場所からの相対パス")
    duration: float = Field(description="長さ（秒）")
    band_limited: bool | None = Field(
        default=None,
        description="`design` の合成だけ測る。12.5〜16kHz がほぼ空の、こもった音か"
        "（caption だけで作る声は seed しだいでそうなり、混ぜた声にもそのまま移る）",
    )


class SummaryRequest(BaseModel):
    system: str | None = Field(
        default=None,
        description="システムプロンプト（要約の指示）。省くと共通のプロンプトに `voice` の声の口調を足して組む",
    )
    voice: str | None = Field(
        default=None,
        description="口調を使う声（プロファイル）の名前か ID。`system` を省いたときだけ見る。"
        "省くと使用中のプロファイル",
    )
    group: Group = None
    prompt: str = Field(description="要約する文")
    # mlx_lm は負の値を無制限とみなす。上限は読み上げ要約の既定（128）に十分な余裕を
    # 持たせた値で、これを超える生成は Runner を塞いでフックの読み上げを待たせるだけ
    max_tokens: StrictInt | None = Field(
        default=None,
        ge=1,
        le=MAX_TOKENS_LIMIT,
        description="生成する最大トークン数。省くと config.toml の `[llm] max_tokens`",
    )
    respect_mute: bool = Field(
        default=False,
        description="ミュート中なら要約せず 409 `muted` を返す（読み上げに使う要約のため）",
    )
    droppable: bool = Field(
        default=True,
        description="待っている間に後発の要約が来たら、これを捨てて 409 `dropped` を返す（読み上げの古い要約を飛ばすため）",
    )
    wait_download: WaitDownload = True


class NarrateRequest(BaseModel):
    text: str = Field(description="読み上げる返事。要約してから読む")
    message_id: str = Field(description="読み上げの記録（corpus.jsonl）の ID")
    voice: str | None = Field(
        default=None,
        description="声（プロファイル）の名前か ID。要約の口調もこの声のもの。省くと使用中のプロファイル",
    )
    style: str | None = Field(default=None, description="スタイルの名前（`/speak` と同じ）")
    group: Group = None
    wait_download: WaitDownload = True


class WarmupRequest(BaseModel):
    respect_mute: bool = Field(
        default=False,
        description="ミュート中（ほかのアプリの音は除く）なら読み込まず 409 `muted` を返す（フックの先読みのため）",
    )


class SamplerOverrides(BaseModel):
    """Irodori-TTS のサンプラーの上書き。省いた項目はスタイル → config.toml → SamplerConfig の既定 → モデル既定の順で決まる。

    DeNA の v5 PDD 版で変更できるのは duration_scale、seconds、rng_seed のみ。
    ステップ数はモデルで決まり、従来版の誘導やスケジュールの指定は無視する。

    フィールド名は mlx-audio の generate() の引数名そのまま。名前がずれた値は
    黙って捨てられるので、途中で変換しない。extra="forbid" は、キーの打ち間違いを
    422 にして「指定したのに効かない」を起こさないため。

    未指定（None）は「config.toml と既定に任せる」の意味で、そのまま送ると
    config の値を潰してしまうので model_dump(exclude_none=True) で落とす。
    """

    model_config = ConfigDict(extra="forbid")

    # 説明に既定値を書かない。正本はモデルの config.json と SamplerConfig と config.toml
    num_steps: int | None = Field(default=None, description="サンプリングのステップ数")
    cfg_guidance_mode: str | None = Field(
        default=None, description="`independent`、`joint`、`alternating` のどれか"
    )
    cfg_scale_text: float | None = Field(default=None, description="読む文への忠実さ")
    cfg_scale_caption: float | None = Field(default=None, description="caption の効く強さ")
    cfg_scale_speaker: float | None = Field(default=None, description="参照音声の声への寄せ方")
    t_schedule_mode: str | None = Field(default=None, description="`linear` か `sway`")
    sway_coeff: float | None = Field(default=None, description="`sway` のときの係数")
    duration_scale: float | None = Field(
        default=None, description="予測した長さに掛ける倍率。1 より大きいとゆっくり"
    )
    seconds: float | None = Field(default=None, description="長さを秒で固定する。省くと自動")
    rng_seed: int | None = Field(default=None, description="乱数の種。同じ条件と種なら同じ音になる")
    cfg_min_t: float | None = Field(default=None, description="CFG を掛ける timestep の下限")
    cfg_max_t: float | None = Field(default=None, description="CFG を掛ける timestep の上限")
    context_kv_cache: bool | None = Field(
        default=None, description="条件の K/V を使い回して速くする（音は変わらない）"
    )
    speaker_kv_scale: float | None = Field(
        default=None, description="話者性を強める追加の倍率（実験的）"
    )
    truncation_factor: float | None = Field(
        default=None, description="初期ノイズに掛ける倍率。小さいとばらつきが減る"
    )
    rescale_k: float | None = Field(default=None, description="スコア再スケールの係数")
    rescale_sigma: float | None = Field(default=None, description="スコア再スケールの幅")


class SynthesisRequest(BaseModel):
    """/speak と /synthesize の両方にある項目。"""

    text: str = Field(description="読む文。合成の直前に読み辞書（dict.tsv）で読みに開く")
    voice: str | None = Field(
        default=None,
        description="声（プロファイル）の名前か ID。同じ名前が複数あれば、いちばん新しく作ったもの。"
        "省くと使用中のプロファイル。ランダムの声なら、合成のたびにメンバーから1つを選ぶ",
    )
    style: str | None = Field(
        default=None,
        description="スタイルの名前。caption と sampler の既定をそのスタイルのものに替える。"
        "変えられるのは速さ・テンション・抑揚までで、声質は `voice` で選ぶ",
    )
    caption: str | None = Field(
        default=None,
        description="話し方の指示。省くとスタイル → プロファイルの caption の順で決まる。空文字は caption なしで読む",
    )
    wait_download: WaitDownload = True


class SpeakRequest(SynthesisRequest):
    bypass_mute: bool = Field(default=False, description="ミュート中でも鳴らす")
    group: Group = None


class SynthesizeRequest(SynthesisRequest):
    sref_seed: SrefSeed | None = Field(
        default=None,
        description="声質ガチャの番号（v5 PDD）。読み方の乱数 sampler.rng_seed とは独立。同じ番号を POST /profiles/sref に渡して保存できる",
    )
    sampler: SamplerOverrides | None = Field(
        default=None, description="項目ごとにスタイルと config.toml より優先する"
    )
    design: bool = Field(
        default=False,
        description="参照音声を使わず caption だけで声を作る（studio の候補づくり用）。"
        "作るたびに違う声になるので、同じ声で読ませ続けるなら `POST /profiles/design` でプロファイルにする",
    )
    mix: list[MixPart] | None = Field(
        default=None,
        min_length=1,
        description="studio の「2択で絞り込む」と「混ぜる」用。いくつかの音声か声の話者の表現を重みで混ぜた声で読む。"
        "`voice` は使わない",
    )
    unmuffle: UnmuffleAmount = Field(
        default=0.0,
        description="こもった声を直す強さ（`mix` に足す、こもりの向きの量）。試聴して `POST /profiles/mix` の `unmuffle` に同じ値を渡すと、その声を保存する",
    )

    @model_validator(mode="after")
    def _check_mix(self):
        if self.sref_seed is not None and (
            self.design or self.voice is not None or self.mix is not None
        ):
            raise ValueError("sref_seed cannot be combined with design, voice or mix")
        # 重みは足して1に直して混ぜるので、和が 0 以下では声にならない
        if self.mix is not None and sum(part.weight for part in self.mix) <= 0:
            raise ValueError("mix weights must sum to a positive value")
        if self.unmuffle and self.mix is None:
            raise ValueError("unmuffle needs mix")
        return self


class TranscriptionResponse(BaseModel):
    text: str = Field(description="聞き取った文")


class SpeakerVectorRequest(BaseModel):
    audio: DataAudioPath


class EvalCase(BaseModel):
    id: str = Field(description="結果に添える ID")
    input: str = Field(description="要約する作業ログ")


class EvalRequest(BaseModel):
    prompt: str | None = Field(
        default=None,
        description="評価する共通のプロンプト（prompt.txt の候補）。省くといまの prompt.txt。"
        "どちらにも `voice` の声の口調を足す",
    )
    voice: str | None = Field(
        default=None, description="口調を使う声の名前か ID。省くと使用中のプロファイル"
    )
    tone: str | None = Field(
        default=None, description="評価する口調の候補。省くと `voice` の声のいまの口調"
    )
    cases: list[EvalCase] | None = Field(default=None, description="省くと同梱のケース")
    reviews: bool = Field(default=False, description="studio のレビュー（👍 / 👎）もケースに加える")


class MuteRequest(BaseModel):
    # 既定の lax だと true が 1 に化ける。範囲の判定は MuteController に任せる（400）
    minutes: StrictInt | None = Field(
        default=None,
        description=f"ミュートする分数（{MIN_MINUTES}〜{MAX_MINUTES}）。省くと解除するまで",
    )


def build_engine(config: Config) -> Engine:
    limit_mlx_cache()
    probe = AudioProbe(
        ignore_output=config.mute.audio_output_ignore_processes,
        ignore_input=config.mute.microphone_ignore_processes,
    )
    return Engine(
        config=config,
        llm_backend=MlxLmBackend(config.llm),
        tts_backend=MlxAudioBackend(config.tts),
        stt_backend=MlxSttBackend(config.stt),
        curate_backend=MlxCurateBackend(config.curate),
        mute=MuteController(config.mute, probe),
    )


# フック（プラグイン）が名乗るバージョン。常駐サーバーとは別々に更新されるので、食い違いを知らせる
PLUGIN_HEADER = "X-Pairvoice-Plugin"
LEGACY_PLUGIN = "0.6.0 以前"


def create_app(engine: Engine) -> FastAPI:
    data_root = engine.config.tts.data_root
    server_version = version("pairvoice")
    updates = UpdateChecker(server_version)
    # 最後に来たフックのバージョン。来るまでは None
    plugin_version: str | None = None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await engine.start()
        checking = asyncio.create_task(updates.run())
        try:
            yield
        finally:
            checking.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await checking
            await engine.stop()

    app = FastAPI(
        title="pairvoice",
        version=server_version,
        description=API_DESCRIPTION,
        lifespan=lifespan,
    )

    install_error_handlers(app)

    # 応答の形が {"error", "detail"} でない2つ
    @app.exception_handler(MutedError)
    async def muted(request: Request, error: MutedError):
        return JSONResponse(status_code=409, content={"error": "muted", "reason": error.reason})

    @app.exception_handler(ModelUnavailable)
    async def model_unavailable(request: Request, error: ModelUnavailable):
        return fail(503, error.code, error.detail)

    @app.middleware("http")
    async def reject_foreign_pages(request: Request, call_next):
        host, origin = request.headers.get("host"), request.headers.get("origin")
        if not is_local_request(host, origin, engine.config.port):
            response = JSONResponse(status_code=403, content={"error": "forbidden_origin"})
        else:
            response = await call_next(request)
        # 画面を開くナビゲーションには Origin が付かないので、外部のページは studio や /docs を
        # iframe に埋めて利用者に押させられる（押した要求は 127.0.0.1 から出るので上の判定を通る）
        response.headers.update(FRAME_GUARD_HEADERS)
        return response

    def note_plugin_version(
        x_pairvoice_plugin: Annotated[str | None, Header(include_in_schema=False)] = None,
    ):
        nonlocal plugin_version
        if x_pairvoice_plugin:
            plugin_version = x_pairvoice_plugin

    # 0.6.0 までのフックは /api の付かない道筋を叩き、バージョンを名乗らない
    @app.post("/llm", include_in_schema=False)
    @app.post("/speak", include_in_schema=False)
    def legacy_hook():
        nonlocal plugin_version
        plugin_version = LEGACY_PLUGIN
        return fail(404, "not_found", f"API は {API_PREFIX} の下に移った。プラグインを更新する")

    summary_prompt = SummaryPrompt(data_root)

    api = APIRouter()

    @api.post(
        "/llm",
        dependencies=[Depends(note_plugin_version)],
        summary="要約する",
        tags=["読み上げ"],
        response_model=SummaryResponse,
        responses={
            409: {
                "model": MutedResponse | ErrorResponse,
                "description": "ミュート中（`respect_mute` のとき）か、"
                "後発の要約に追い越されて捨てた（`droppable` のとき、`error` は `dropped`）",
            },
            404: _error("`profile_not_found`（`voice` の声が無い）"),
            503: _error(
                f"{_MODEL_UNAVAILABLE['description']}。`system` を省いて組んだプロンプトが空なら `prompt_missing`"
            ),
        },
    )
    async def summarize(
        request: Annotated[SummaryRequest, Body(openapi_examples=_SUMMARY_EXAMPLES)],
    ):
        if request.system is not None:
            system, profile = request.system, None
        else:
            system, profile = summary_prompt.compose_summary(request.voice, group=request.group)
        text = await engine.summarize(
            system=system,
            prompt=request.prompt,
            max_tokens=request.max_tokens,
            respect_mute=request.respect_mute,
            droppable=request.droppable,
            wait_download=request.wait_download,
        )
        return {"text": text, "voice": None if profile is None else profile.id}

    _VOICE_NOT_FOUND = (
        "`profile_not_found`（`voice` の声が無い）、`style_not_found`（`style` が無い）"
    )
    _SYNTHESIS_ERRORS: dict[int | str, dict] = {
        404: _error(_VOICE_NOT_FOUND),
        500: _STYLE_INVALID,
        503: _MODEL_UNAVAILABLE,
    }

    def speech_response(result) -> dict:
        return {
            "path": str(result.path),
            "relative_path": result.relative_path,
            "duration": result.duration,
        }

    @api.post(
        "/speak",
        dependencies=[Depends(note_plugin_version)],
        summary="合成して鳴らす",
        tags=["読み上げ"],
        response_model=SynthesisResponse,
        responses={409: {"model": MutedResponse, "description": "ミュート中"}, **_SYNTHESIS_ERRORS},
    )
    async def speak(request: Annotated[SpeakRequest, Body(openapi_examples=_SPEAK_EXAMPLES)]):
        """合成が終わったら返り、鳴り終わるのは待たない。既定では合成しながら鳴らすので、返る前に鳴り始めている。
        鳴らす直前に入ったミュートでは鳴らず、鳴っている間に入れば止まる。"""
        profile_id = request.voice
        if request.group is not None:
            # グループの声はここで決めて名指しする（合成のスレッドまで group を持ち込まない）
            picked = summary_prompt.profiles.resolve(request.voice, request.group)
            if picked is not None:
                profile_id = picked.id
        result = await engine.speak(
            request.text,
            bypass_mute=request.bypass_mute,
            caption=request.caption,
            profile_id=profile_id,
            wait_download=request.wait_download,
            style=request.style,
        )
        return speech_response(result)

    @api.post(
        "/narrate",
        dependencies=[Depends(note_plugin_version)],
        summary="要約して鳴らす",
        tags=["読み上げ"],
        response_model=NarrateResponse,
        responses={
            400: _error("`no_speakable_text`（閉じタグやコードフェンスだけで、読む中身が無い）"),
            409: {
                "model": MutedResponse | ErrorResponse,
                "description": "ミュート中か、後発の読み上げに追い越されて捨てた（`error` は `dropped`）",
            },
            **_SYNTHESIS_ERRORS,
            503: _error(
                f"{_MODEL_UNAVAILABLE['description']}。プロンプトが空なら `prompt_missing`、"
                "何度要約させても日本語にならなければ `no_japanese_summary`"
            ),
        },
    )
    async def narrate_reply(request: NarrateRequest):
        """Claude Code のフックが返事ごとに叩く。要約を、その口調の声で鳴らし、corpus.jsonl に記録する。

        要約できて鳴らせなかったときも記録する。鳴り終わるのは待たない。
        """
        return await narrate(
            engine,
            summary_prompt,
            data_root,
            text=request.text,
            message_id=request.message_id,
            voice=request.voice,
            style=request.style,
            group=request.group,
            wait_download=request.wait_download,
        )

    @api.post(
        "/synthesize",
        summary="合成する（鳴らさない）",
        tags=["読み上げ"],
        response_model=SynthesisResponse,
        responses={
            **_SYNTHESIS_ERRORS,
            404: _error(
                f"{_VOICE_NOT_FOUND}（`mix` の `voice` も）、`audio_not_found`（`mix` の wav が無い）"
            ),
            400: _error("`invalid_profile`（`mix` にランダムの声）"),
            409: _error("`sref_unsupported`（声質ガチャに対応していない合成モデル）"),
        },
    )
    async def synthesize(
        request: Annotated[SynthesizeRequest, Body(openapi_examples=_SPEAK_EXAMPLES)],
    ):
        """wav を作るだけで、ミュートは見ない。studio の試聴と声づくりが使う。"""
        result = await engine.synthesize(
            request.text,
            caption=request.caption,
            sampler=(
                request.sampler.model_dump(exclude_none=True)
                if request.sampler is not None
                else None
            ),
            design=request.design,
            sref_tokens=await engine.sref_tokens(request.sref_seed, request.wait_download)
            if request.sref_seed is not None
            else None,
            profile_id=request.voice,
            wait_download=request.wait_download,
            mix=(
                [(part.source(), part.weight) for part in request.mix]
                if request.mix is not None
                else None
            ),
            style=request.style,
            unmuffle=request.unmuffle,
        )
        response = speech_response(result)
        if request.design:
            # caption だけの声は混ぜる材料になるので、こもった音かを添える（読み上げでは測らない）
            response["band_limited"] = await engine.band_limited(result.path)
        return response

    @api.post(
        "/speaker-vector",
        summary="話者ベクトルを測る（studio 用）",
        tags=["声"],
        responses={404: _error("`audio_not_found`"), 503: _MODEL_UNAVAILABLE},
    )
    async def speaker_vector(request: SpeakerVectorRequest):
        return {"vector": await engine.speaker_vector(request.audio)}

    @api.post(
        "/transcribe",
        summary="聞き取る",
        tags=["読み上げ"],
        response_model=TranscriptionResponse,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"audio/wav": {"schema": {"type": "string", "format": "binary"}}},
            }
        },
        responses={
            400: _error("`invalid_audio`（wav でない）"),
            413: _error("`body_too_large`（50MB まで）"),
            503: _MODEL_UNAVAILABLE,
        },
    )
    async def transcribe(request: Request):
        """本文に wav をそのまま送る。合成した音声が原稿どおりに読めているかを確かめるのに使う。

        聞き取りのモデルは `[stt]` の設定で、初めて使うときに読み込む（初回はダウンロードも）。
        合成と同じ列に並ぶ。
        """
        audio = await read_wav_body(request)
        if isinstance(audio, JSONResponse):
            return audio
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "audio.wav"
            await asyncio.to_thread(path.write_bytes, audio)
            return {"text": await engine.transcribe(path)}

    @api.get("/health", summary="状態", tags=["状態"])
    async def health():
        """モデルの状態、使用中の声、ミュート、キューの混み具合、常駐サーバーとプラグインのバージョン。

        `update` は PyPI の最新バージョン（`latest`、取れるまでは null）と、それが手元より新しいか（`available`）。
        起動の1分後と、それから1日ごとに確かめる。"""
        return {
            **engine.health(),
            "version": server_version,
            "plugin": {
                "version": plugin_version,
                "mismatch": plugin_version is not None and plugin_version != server_version,
            },
            "update": updates.state,
        }

    @api.post(
        "/update/check",
        summary="アップデートを確かめる",
        tags=["状態"],
        responses={502: _error("`pypi_unreachable`（PyPI に届かない）")},
    )
    async def check_update():
        """1日ごとの確認を待たずに、PyPI の最新バージョンをいま確かめる。応答は `/health` の `update` と同じ形。"""
        if not await updates.check():
            return fail(502, "pypi_unreachable")
        return updates.state

    @api.post(
        "/warmup",
        status_code=202,
        summary="モデルを読み込む",
        tags=["状態"],
        responses={
            409: {"model": MutedResponse, "description": "ミュート中（`respect_mute` のとき）"}
        },
    )
    async def warmup(request: Annotated[WarmupRequest, Body(default_factory=WarmupRequest)]):
        """要約と合成のモデルを読み込み、終わるまで待つ（初回はダウンロードも）。"""
        return await engine.warmup(respect_mute=request.respect_mute)

    @api.get("/mute", summary="ミュートの状態", tags=["ミュート"])
    async def mute_state():
        """`processes` は自動ミュート（`microphone` / `audio_output`）のもとになったプロセス名。
        `config.toml` の `[mute]` の除外リストに書く名前はこれ。"""
        return engine.mute.state().describe()

    @api.post("/stop", summary="読み上げを止める", tags=["読み上げ"])
    async def stop():
        """鳴っている読み上げと、順番待ちの読み上げをすべて捨てる。"""
        return {"stopped": engine.player.stop()}

    @api.post(
        "/mute",
        summary="ミュートする",
        tags=["ミュート"],
        responses={400: _error("`invalid_minutes`（範囲の外）")},
    )
    async def mute(request: MuteRequest):
        try:
            state = engine.mute.mute(request.minutes)
        except InvalidMinutes as error:
            return fail(400, "invalid_minutes", str(error))
        return state.describe()

    @api.post("/unmute", summary="ミュートを解く", tags=["ミュート"])
    async def unmute():
        state = engine.mute.unmute()
        return {"active": state.active}

    @api.post("/restart", status_code=202, summary="常駐サーバーを再起動する", tags=["運用"])
    async def restart(background: BackgroundTasks):
        """応答を返してから LaunchAgent に再起動させる。"""
        background.add_task(launchd.restart)
        return {"restarting": True}

    @api.post("/shutdown", status_code=202, summary="常駐サーバーを終了する", tags=["運用"])
    async def shutdown(background: BackgroundTasks):
        """応答を返してから終了する。メニューの「pairvoice を終了」と同じく、LaunchAgent は復活させない。"""
        # serve の signal ハンドラがメニューバーを片付けて終了コード 0 で降りる
        background.add_task(os.kill, os.getpid(), signal.SIGTERM)
        return {"stopping": True}

    @api.post("/studio/open", summary="studio をブラウザで開く", tags=["運用"])
    def open_studio_page():
        """studio の画面はこの常駐サーバーが根（`/`）で配っている。"""
        return {"url": open_studio(engine.config.url)}

    def load_eval_inputs(request: EvalRequest) -> tuple[str, list[evaluation.Case]]:
        system, _ = summary_prompt.compose_summary(request.voice, request.prompt, request.tone)
        if request.cases is not None:
            cases = [evaluation.Case(id=c.id, input=c.input) for c in request.cases]
        else:
            cases = evaluation.load_tsv_cases(evaluation.DEFAULT_CASES)
        if request.reviews:
            cases += evaluation.load_review_cases(data_root)
        return system, cases

    @api.post(
        "/eval",
        summary="要約プロンプトを評価する",
        tags=["運用"],
        responses={
            404: _error("`profile_not_found`（`voice` の声が無い）"),
            503: _MODEL_UNAVAILABLE,
        },
    )
    async def evaluate(request: EvalRequest):
        """ケースを常駐サーバーのモデルで要約し、規則で判定する（`pairvoice eval` と同じ）。

        ケースの数だけ要約するので時間がかかる。読み上げの要約とは同じ列に並ぶ。
        """
        # corpus.jsonl は伸び続けるので、ファイルを読むのはイベントループの外で行う
        system, cases = await asyncio.to_thread(load_eval_inputs, request)
        results = []
        for case in cases:
            output = await engine.summarize(system, case.input, droppable=False)
            results.append(evaluation.judge(case, output, engine.config.eval.style))
        return {"summary": evaluation.format_summary(results), "results": results}

    api.include_router(
        data_router(
            data_root,
            engine.synthesize,
            engine.curate_analyze,
            engine.curate_render,
            engine.transcribe,
            engine.save_audio,
            engine.fold_material,
            engine.mix_tokens,
            engine.sref_tokens,
            lambda: engine.tts_model,
            lambda: engine.can_unmuffle,
        )
    )
    api.include_router(corpus_router(data_root))
    app.include_router(api, prefix=API_PREFIX)
    # 画面はどの道筋にも index.html を返すので、API のあとに足す
    mount_studio(app)
    return app
