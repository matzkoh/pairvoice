"""モデルの状態機械と、生成の直列実行。

MLX は同時実行に弱いので、生成も解放もグローバルに1本のキューで順に処理する。
キューが順番を、専用の1本のスレッド（_MLX_EXECUTOR）が実行する場所を揃える。
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from enum import StrEnum
from operator import attrgetter
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import numpy as np

from . import curate, fold, generations, launchd, spatial, sref
from .config import PDD_STEPS, Config, config_is_stale, load_config
from .curate import Analysis, Outcome
from .player import Player

if TYPE_CHECKING:
    from .profiles import MixVoice
    from .tts import SpeechResult

_log = logging.getLogger(__name__)

DROP_WINDOW_SECONDS = 300.0
MAINTENANCE_INTERVAL_SECONDS = 30.0
# 設定ファイルの変更を見に行く間隔
CONFIG_POLL_SECONDS = 1.0
# 動かしたまま差し替えられない項目。変わったら再起動する（ポートは待ち受け、置き場所は
# studio の API、モデルは読み込んだ重みが握っている）
RESTART_FIELDS = (
    "port",
    "tts.output_dir",
    "llm.model",
    "tts.model",
    "stt.model",
    "curate.diarize_model",
    "curate.dereverb_model",
)
PRUNE_INTERVAL_SECONDS = 86400.0

# MLX のストリームはスレッドごとに持たれる。モデルを読み込んだスレッドと別のスレッドで
# 生成すると「There is no Stream(gpu, N) in current thread」で落ちる。asyncio.to_thread の
# 既定プールは複数のワーカーを持ち、どれに当たるかは呼ぶたびに変わるので、読み込み・
# 生成・解放はすべてこの1本で実行する（ダウンロードは MLX を触らないので対象外）
_MLX_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="mlx")


async def on_mlx_thread(fn: Callable, *args):
    return await asyncio.get_running_loop().run_in_executor(_MLX_EXECUTOR, fn, *args)


def limit_mlx_cache() -> None:
    """常駐サーバーと `pairvoice eval --model` が、同じメモリの条件で MLX を動かすための設定。"""
    import mlx.core as mx

    # MLX は解放したバッファを再利用のためにプロセス内に溜め、既定では上限が実質無い。
    # 常駐中ずっと抱えたままになる（TTS の合成後に最大 2.7GB）ので、すぐ OS に返させる。
    # 要約・合成とも 1 回が秒単位で、確保し直す分の遅れは計測で誤差に埋もれた
    mx.set_cache_limit(0)


class ModelState(StrEnum):
    UNLOADED = "unloaded"
    DOWNLOADING = "downloading"
    LOADING = "loading"
    LOADED = "loaded"
    FAILED = "failed"
    MISCONFIGURED = "misconfigured"


# warmup が読み込みを始める状態。メニューの事前ロードもこれで押せるかを決める
WARMABLE_STATES = frozenset({ModelState.UNLOADED, ModelState.FAILED})


class Backend(Protocol):
    name: str
    model: str

    def preflight(self) -> str | None: ...
    def is_downloaded(self) -> bool: ...
    def download(self) -> None: ...
    def load(self) -> None: ...
    def unload(self) -> None: ...
    def configure(self, config) -> None: ...


class ModelUnavailable(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


class Superseded(Exception):
    """後発の要求に追い越されて捨てられた。"""


def _consume_exception(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


class ManagedModel:
    def __init__(
        self,
        backend: Backend,
        idle_unload_seconds: float,
        load_timeout_seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._backend = backend
        self._idle_unload_seconds = idle_unload_seconds
        self._load_timeout_seconds = load_timeout_seconds
        self._clock = clock
        self._state = ModelState.UNLOADED
        self._detail = ""
        self._loading: asyncio.Task | None = None
        # ロードのタイムアウトはダウンロードを含めず、LOADING に入ってから数える。
        # 期限は _load() が LOADING に入るときに決め、Event で待っている側に知らせる
        self._loading_started = asyncio.Event()
        self._loading_deadline = 0.0
        self._loaded_at: float | None = None
        self._last_used: float | None = None

    def configure(self, config) -> None:
        """読み直した設定を当てる。モデル名は変わらない（変わるなら再起動する）。"""
        self._backend.configure(config)
        self._idle_unload_seconds = config.idle_unload_seconds
        self._load_timeout_seconds = config.load_timeout_seconds

    async def ensure_loaded(self, wait_download: bool = True) -> None:
        """wait_download=False なら、ダウンロードを始める（続ける）だけで待たずに断る。

        フックはタイムアウトの短い要求で呼ぶので、初回の数 GB のダウンロードを待つと
        打ち切られて理由が分からなくなる。ダウンロードは背景で続き、次の要求が合流する。
        """
        problem = self._backend.preflight()
        if problem:
            # DOWNLOADING / LOADING / LOADED はロード経路が持つ状態で、重みは載っている
            # （載りつつある）。ここで MISCONFIGURED に書き換えると unload_if_idle が
            # 解放せず、refresh_preflight が unloaded と申告して二重に読み込む
            if self._state in (ModelState.UNLOADED, ModelState.MISCONFIGURED, ModelState.FAILED):
                self._state = ModelState.MISCONFIGURED
                self._detail = problem
            elif self._state is ModelState.LOADED:
                # 状態は重みに合わせて loaded のまま、503 になる理由を detail で見せる
                self._detail = problem
            raise ModelUnavailable(problem, f"{self._backend.name}: 設定を確認してください")

        if self._state is ModelState.LOADED:
            self._detail = ""
            return

        task = self._start_loading()

        # _loading_started が立つまでは、ダウンロード中かこれから始まる（タスクがまだ走っていない）
        if not wait_download and not self._loading_started.is_set() and self._needs_download():
            # 待たないので、背景のタスクの失敗はここでは受け取れない。state と detail に残る
            task.add_done_callback(_consume_exception)
            raise ModelUnavailable(
                "model_downloading", f"{self._backend.name}: モデルをダウンロードしています"
            )

        # asyncio.wait は待つのをやめても task を取り消さない。タイムアウトで呼び出し側に
        # 返した後もロードは背景で続き、後から来た呼び出しがそれに合流する
        await self._wait_until_started(task)
        if not task.done():
            await asyncio.wait({task}, timeout=max(self._loading_deadline - self._clock(), 0))
        if not task.done():
            # state は LOADING のまま残す。ロードはまだ走っているので、ここで FAILED に
            # すると snapshot() が嘘をつき、後から合流した呼び出しもタイムアウトを
            # 数えられなくなる
            self._detail = "load timeout"
            raise ModelUnavailable("model_load_failed", "ロードがタイムアウトしました")

        self._raise_if_failed(task)

    async def ensure_downloaded(self) -> None:
        """ダウンロードが要るなら始め、終わるまで待つ。読み込みは待たない。

        Runner の外で呼ぶ。数 GB のダウンロードの間 Runner を塞ぐと、待たずに断るはずの
        フックの要求まで後ろで待たされる。ダウンロードが終わると読み込みは背景で続き、
        後から ensure_loaded() が合流する。
        """
        # 設定の不備は ensure_loaded() が state と detail に載せて断る
        if self._backend.preflight() or not self._needs_download():
            return
        task = self._start_loading()
        await self._wait_until_started(task)
        if task.done():
            # ここで受け取らないと、次の ensure_loaded() がダウンロードからやり直して Runner を塞ぐ
            self._raise_if_failed(task)

    def _needs_download(self) -> bool:
        return self._state is ModelState.DOWNLOADING or not self._backend.is_downloaded()

    async def _wait_until_started(self, task: asyncio.Task) -> None:
        """ダウンロードを終えて LOADING に入るか、task が終わるまで待つ。"""
        started = asyncio.ensure_future(self._loading_started.wait())
        try:
            await asyncio.wait({task, started}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            started.cancel()

    def _raise_if_failed(self, task: asyncio.Task) -> None:
        error = task.exception()
        if error is not None:
            self._state = ModelState.FAILED
            self._detail = str(error)
            raise ModelUnavailable("model_load_failed", str(error))

    def _start_loading(self) -> asyncio.Task:
        if self._loading is None or self._loading.done():
            self._loading_started = asyncio.Event()
            self._loading = asyncio.create_task(self._load())
        return self._loading

    async def _load(self) -> None:
        try:
            if not self._backend.is_downloaded():
                self._state = ModelState.DOWNLOADING
                await asyncio.to_thread(self._backend.download)
            self._state = ModelState.LOADING
            self._loading_deadline = self._clock() + self._load_timeout_seconds
            self._loading_started.set()
            await on_mlx_thread(self._backend.load)
        except BaseException:
            self._state = ModelState.FAILED
            raise
        self._state = ModelState.LOADED
        self._detail = ""
        self._loaded_at = self._clock()

    def touch(self) -> None:
        self._last_used = self._clock()

    async def unload_if_idle(self) -> bool:
        if self._state is not ModelState.LOADED:
            return False
        reference = max(filter(None, (self._loaded_at, self._last_used)), default=None)
        if reference is None:
            return False
        if self._clock() - reference <= self._idle_unload_seconds:
            return False
        await on_mlx_thread(self._backend.unload)
        self._state = ModelState.UNLOADED
        self._loaded_at = None
        return True

    def refresh_preflight(self) -> None:
        """UNLOADED / MISCONFIGURED の間は preflight() を再評価し、状態に反映する。

        DOWNLOADING / LOADING / LOADED / FAILED はロード経路が所有する状態なので、
        状態は触らない（LOADED を preflight 差し戻しで誤って misconfigured に
        したり、LOADING を横から書き換えたりしないため）。LOADED だけは、要求が
        503 になる理由を detail に載せる（重みは載ったまま、使えない）。
        """
        if self._state is ModelState.LOADED:
            self._detail = self._backend.preflight() or ""
            return
        if self._state not in (ModelState.UNLOADED, ModelState.MISCONFIGURED):
            return
        problem = self._backend.preflight()
        if problem:
            self._state = ModelState.MISCONFIGURED
            self._detail = problem
        else:
            self._state = ModelState.UNLOADED
            self._detail = ""

    def snapshot(self) -> dict:
        return {
            "model": self._backend.model,
            "state": self._state.value,
            "last_used": self._last_used,
            "detail": self._detail,
        }


class Runner:
    """実行中1件のキュー。捨てられるのは待機中の droppable な要求だけ。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self._pending: object | None = None
        self._superseded: set[object] = set()
        self._drops: list[float] = []
        self.running = 0
        self.waiting = 0

    async def run(self, fn: Callable, droppable: bool):
        token = object()
        if droppable:
            if self._pending is not None:
                self._superseded.add(self._pending)
            self._pending = token

        self.waiting += 1
        acquired = False
        try:
            await self._lock.acquire()
            acquired = True
            self.waiting -= 1

            if token in self._superseded:
                self._superseded.discard(token)
                self._drops.append(self._clock())
                raise Superseded

            if self._pending is token:
                self._pending = None

            self.running += 1
            try:
                return await fn()
            finally:
                self.running -= 1
        finally:
            # 外部キャンセル（クライアント切断等）を含め、どの経路で抜けても
            # 自分の token を後片付けする。これをしないと、待機中に
            # キャンセルされた droppable な呼び出しが _superseded / _pending に
            # 残り続け、誰にも回収されない残骸になる。
            self._superseded.discard(token)
            if self._pending is token:
                self._pending = None
            if acquired:
                self._lock.release()
            else:
                self.waiting -= 1

    def dropped_recent(self, window: float = DROP_WINDOW_SECONDS) -> int:
        cutoff = self._clock() - window
        self._drops = [at for at in self._drops if at >= cutoff]
        return len(self._drops)


class MutedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Engine:
    """設定・バックエンド・ミュート判定・直列キューを束ねる。"""

    def __init__(
        self,
        config,
        llm_backend,
        tts_backend,
        mute,
        clock: Callable[[], float] = time.monotonic,
        player: Player | None = None,
        *,
        stt_backend,
        curate_backend,
        restart: Callable[[], object] = launchd.restart,
    ) -> None:
        self._config = config
        self._llm_backend = llm_backend
        self._tts_backend = tts_backend
        self._stt_backend = stt_backend
        self._curate_backend = curate_backend
        self.mute = mute
        self._restart = restart
        # 当てられなかった設定ファイルの mtime。直るまで同じ版を読み直さない
        self._rejected_mtime: float | None = None
        self.player = player or Player(
            config.playback, mute, prepare=self._spatialize, shape=self._stream_shaper
        )
        self._clock = clock
        self._runner = Runner(clock=clock)
        self._llm = ManagedModel(
            backend=llm_backend,
            idle_unload_seconds=config.llm.idle_unload_seconds,
            load_timeout_seconds=config.llm.load_timeout_seconds,
            clock=clock,
        )
        self._tts = ManagedModel(
            backend=tts_backend,
            idle_unload_seconds=config.tts.idle_unload_seconds,
            load_timeout_seconds=config.tts.load_timeout_seconds,
            clock=clock,
        )
        # 声を引くときだけ使う。事前ロードや保存済みの声の読み上げでは取得しない。
        self._sref_backend = sref.Backend()
        self._sref = ManagedModel(
            backend=self._sref_backend,
            idle_unload_seconds=config.tts.idle_unload_seconds,
            load_timeout_seconds=config.tts.load_timeout_seconds,
            clock=clock,
        )
        self._stt = ManagedModel(
            backend=stt_backend,
            idle_unload_seconds=config.stt.idle_unload_seconds,
            load_timeout_seconds=config.stt.load_timeout_seconds,
            clock=clock,
        )
        self._curate = ManagedModel(
            backend=curate_backend,
            idle_unload_seconds=config.curate.idle_unload_seconds,
            load_timeout_seconds=config.curate.load_timeout_seconds,
            clock=clock,
        )
        self._tasks: list[asyncio.Task] = []
        self._last_prune: float | None = None

    @property
    def config(self) -> Config:
        return self._config

    @property
    def tts_model(self) -> str:
        """今の合成モデルの名前。声の表現がこのモデルのものかを見分けるのに使う。"""
        return str(self._tts_backend.model)

    @staticmethod
    def _raise_if_muted(state) -> None:
        if state.active:
            raise MutedError(state.reason or "manual")

    async def _run(
        self,
        fn: Callable,
        *,
        check_mute: bool,
        droppable: bool,
        download: ManagedModel | None = None,
    ):
        """Runner で fn を実行する。check_mute なら、キューに入れる前と実行する直前の2回ミュートを確かめる。

        download のモデルは、ダウンロードが要ればキューに入れる前に待つ。
        """
        if check_mute:
            # 通知音のような短い音なら止むのを待つ。キューの外なので Runner は塞がない
            self._raise_if_muted(await self.mute.wait_state())
        if download is not None:
            await download.ensure_downloaded()

        async def work():
            # キューで待っている間にミュートが有効化されうるので、実行直前にもう一度判定する。
            # 投入前のチェックは早期に返せる分だけ得なので残す
            if check_mute:
                # ここで音が止むのを待つと Runner を塞ぐので、ほかのアプリの音は見ない。
                # 音は Player が鳴らす直前に確かめる
                self._raise_if_muted(self.mute.state(include_output=False))
            return await fn()

        return await self._runner.run(work, droppable=droppable)

    async def summarize(
        self,
        system: str,
        prompt: str,
        max_tokens: int | None = None,
        respect_mute: bool = False,
        droppable: bool = True,
        wait_download: bool = True,
    ) -> str:
        """droppable なら、待っている間に後発の要約が来たら捨てる（もう読み上げる意味が無い）。

        読み上げに使う要約（フック）は respect_mute で呼び、ミュート中は要約しない。
        """

        async def work():
            await self._llm.ensure_loaded(wait_download=wait_download)
            text = await on_mlx_thread(self._llm_backend.generate, system, prompt, max_tokens)
            self._llm.touch()
            return text

        return await self._run(
            work,
            check_mute=respect_mute,
            droppable=droppable,
            download=self._llm if wait_download else None,
        )

    async def synthesize(
        self,
        text: str,
        caption: str | None = None,
        sampler: dict | None = None,
        design: bool = False,
        profile_id: str | None = None,
        wait_download: bool = True,
        mix: list[tuple[str | MixVoice, float]] | None = None,
        style: str | None = None,
        unmuffle: float = 0.0,
        *,
        sref_tokens: np.ndarray | None = None,
        check_mute: bool = False,
    ):
        """wav を作るだけ。鳴らさないのでミュートは見ない（speak が check_mute で頼むときを除く）。

        unmuffle は mix に足すこもりの向きの量（こもった声を直す）。
        """

        async def work():
            await self._tts.ensure_loaded(wait_download=wait_download)
            resolved_mix = self._resolve_mix(mix) if mix else None
            result = await on_mlx_thread(
                self._tts_backend.speak,
                text,
                caption,
                sampler,
                design,
                profile_id,
                resolved_mix,
                style,
                unmuffle,
                sref_tokens,
            )
            self._tts.touch()
            return result

        return await self._run(
            work,
            check_mute=check_mute,
            droppable=False,
            download=self._tts if wait_download else None,
        )

    def _spatialize(self, path: Path) -> Path | None:
        place = spatial.PLACEMENTS.get(self._config.playback.spatial)
        return spatial.spatialize(path, place) if place else None

    def _stream_shaper(self, sample_rate: int):
        """合成しながら鳴らす波形に掛ける加工（_spatialize と同じ鳴らし方）。"""
        shaper = spatial.STREAM_SHAPERS.get(self._config.playback.spatial)
        return shaper(sample_rate) if shaper else None

    def _streams(self) -> bool:
        """合成しながら鳴らすか。文ごとに合成する設定と、全体の長さから音の動きを決める
        鳴らし方（orbit）では、合成を待ってから鳴らす。"""
        playback = self._config.playback
        return (
            playback.streaming
            and not self._config.tts.split_sentences
            and playback.spatial in spatial.STREAM_SHAPERS
        )

    def reload_config(self) -> None:
        """設定ファイルが変わっていれば読み直して当てる。

        読めない（壊れている）ときは今の設定のまま動き、config_stale で知らせる。
        動かしたまま差し替えられない項目（RESTART_FIELDS）が変わったら、常駐サーバーを再起動する。
        どちらも同じ版を何度も試さない（直して保存し直すか、再起動が済むまで待つ）。
        """
        path = self._config.source_path
        if path is None or not config_is_stale(self._config):
            return
        try:
            mtime = path.stat().st_mtime
        except OSError:
            return
        if mtime == self._rejected_mtime:
            return
        try:
            new = load_config(path)
        except (OSError, ValueError) as error:  # ConfigError と TOMLDecodeError は ValueError
            self._rejected_mtime = mtime
            _log.warning("設定ファイルを読めないので、今の設定のまま動きます: %s", error)
            return
        if changed := [
            name
            for name in RESTART_FIELDS
            if attrgetter(name)(self._config) != attrgetter(name)(new)
        ]:
            self._rejected_mtime = mtime
            _log.info("設定の %s が変わったので再起動します", "・".join(changed))
            self._restart()
            return
        self._rejected_mtime = None
        self._config = new
        self.player.configure(new.playback)
        self.mute.configure(new.mute)
        for model, section in (
            (self._llm, new.llm),
            (self._tts, new.tts),
            (self._sref, new.tts),
            (self._stt, new.stt),
            (self._curate, new.curate),
        ):
            model.configure(section)
        _log.info("設定ファイルを読み直しました")

    async def speak(
        self,
        text: str,
        bypass_mute: bool = False,
        caption: str | None = None,
        profile_id: str | None = None,
        wait_download: bool = True,
        style: str | None = None,
    ):
        """合成して鳴らし、合成した wav を返す。鳴り終わるのは待たない。

        既定では合成しながら鳴らす。全文を1回で合成し、波形に解けた所から Player に渡すので、
        全部を解き終わる前に鳴り始める。文ごとに合成する設定なら、できた文から Player の列に
        積み、全部を積んだら、つないだ1本を返す。
        """
        # 合成を待っている間に「止める」が押されたら、出来上がっても鳴らさない
        epoch = self.player.epoch

        async def work():
            await self._tts.ensure_loaded(wait_download=wait_download)
            if self._streams():
                return await self._speak_streaming(
                    text, caption, profile_id, style, bypass_mute=bypass_mute, epoch=epoch
                )
            sentences = self._tts_backend.speak_sentences(text, caption, profile_id, style)
            parts = []
            # 文の間に他の合成を挟まないよう、全文を1つの仕事で合成する
            while (part := await on_mlx_thread(next, sentences, None)) is not None:
                self.player.enqueue(part.path, bypass_mute=bypass_mute, epoch=epoch)
                parts.append(part)
            self._tts.touch()
            return await asyncio.to_thread(self._tts_backend.join, parts)

        return await self._run(
            work,
            check_mute=not bypass_mute,
            droppable=False,
            download=self._tts if wait_download else None,
        )

    async def _speak_streaming(
        self,
        text: str,
        caption: str | None,
        profile_id: str | None,
        style: str | None,
        *,
        bypass_mute: bool,
        epoch: int,
    ):
        """合成しながら鳴らす。合成の側は波形を渡すだけで、鳴らす側を待たない。"""
        stream = self.player.open_stream(
            self._tts_backend.sample_rate, bypass_mute=bypass_mute, epoch=epoch
        )
        started = self._clock()
        first_wave_at: float | None = None

        def feed(samples: np.ndarray) -> None:
            nonlocal first_wave_at
            if first_wave_at is None:
                first_wave_at = self._clock()
            stream.feed(samples)

        try:
            result = await on_mlx_thread(
                self._tts_backend.speak_streaming, text, caption, profile_id, style, feed
            )
        except BaseException:
            # 合成の失敗も、待っている側の取り消しも、途中まで鳴らした音を止める
            stream.abort()
            raise
        stream.close(result.path)
        self._tts.touch()
        # 2つが同じなら、全部を合成し終わってから鳴らしている（初めての声・短い文・切り方が決まらない）
        finished = self._clock()
        _log.info(
            "合成しながら鳴らしました: 最初の波形まで %.2f 秒、合成の完了まで %.2f 秒",
            (finished if first_wave_at is None else first_wave_at) - started,
            finished - started,
        )
        return result

    async def _measure(self, model: ManagedModel, fn: Callable, *args, wait_download: bool = True):
        """音を出さずにモデルで測る仕事を1つ列に並べる。音は出さないのでミュートは効かせない。"""

        async def work():
            await model.ensure_loaded(wait_download=wait_download)
            result = await on_mlx_thread(fn, *args)
            model.touch()
            return result

        return await self._run(
            work, check_mute=False, droppable=False, download=model if wait_download else None
        )

    async def sref_tokens(self, seed: int, wait_download: bool = True) -> np.ndarray:
        if self.tts_model not in PDD_STEPS:
            raise sref.Unsupported(
                "声質ガチャには Irodori-TTS v5 PDD（4ステップ版か2ステップ版）が必要です"
            )
        return await self._measure(
            self._sref, self._sref_backend.generate, seed, wait_download=wait_download
        )

    async def speaker_vector(self, audio: str) -> list[float]:
        """データの置き場所の wav の話者ベクトル。2択でもとの声どうしの位置を測る。"""
        path = self._tts_backend.resolve_audio(audio)
        return await self._measure(self._tts, self._tts_backend.speaker_vector, path)

    async def band_limited(self, path: Path) -> bool:
        """合成した wav の上の帯域が切れているか。モデルを使わないので列に並ばない。"""
        return await asyncio.to_thread(self._tts_backend.band_limited, path)

    def _resolve_mix(
        self, mix: list[tuple[str | MixVoice, float]]
    ) -> list[tuple[Path | MixVoice, float]]:
        """mix の audio（データの置き場所からの相対パス）を wav に解決する。声はそのまま渡す。"""
        return [
            (self._tts_backend.resolve_audio(source) if isinstance(source, str) else source, weight)
            for source, weight in mix
        ]

    async def mix_tokens(
        self, mix: list[tuple[str | MixVoice, float]], unmuffle: float = 0.0
    ) -> tuple[np.ndarray, str, bool]:
        """プロファイルに保存する話者の表現、合成モデルの名前、先頭の要約の有無。"""
        tokens, with_summary = await self._measure(
            self._tts, self._tts_backend.mix_tokens, self._resolve_mix(mix), unmuffle
        )
        return tokens, self.tts_model, with_summary

    @property
    def can_unmuffle(self) -> bool:
        """いまの合成モデルに、こもりの向きがあるか（こもった声を直せるか）。"""
        return self._tts_backend.can_unmuffle

    async def save_audio(self, samples: np.ndarray, sample_rate: int) -> SpeechResult:
        """合成した wav と同じ所に置く（日が経つと消える）。モデルは使わない。"""
        return await asyncio.to_thread(self._tts_backend.save, samples, sample_rate)

    async def transcribe(self, path: Path) -> str:
        """wav を聞き取った文。合成した音声が原稿どおりに読めているかを確かめるのに使う。"""
        return await self._measure(self._stt, self._stt_backend.transcribe, path)

    def _diarizer(self):
        """話者分離を1チャンクずつ列に並べる関数（続きの状態を持つので、素材ごとに作る）。"""
        state = None

        async def diarize(chunk):
            nonlocal state
            segments, state = await self._measure(
                self._curate, self._curate_backend.diarize, chunk, state
            )
            return segments

        return diarize

    async def _enhance(self, samples: np.ndarray) -> np.ndarray:
        return await self._measure(self._curate, self._curate_backend.enhance, samples)

    async def _dereverb_chunk(self, samples: np.ndarray) -> np.ndarray:
        return await self._measure(self._curate, self._curate_backend.dereverb, samples)

    @property
    def _dereverb(self):
        return self._dereverb_chunk if self._curate_backend.dereverbs else None

    async def curate_analyze(self, files: list[tuple[str, Path]], directory: Path) -> Analysis:
        """素材をデコードして話者を分け、区間を採点する。デコードした素材は directory に置く。

        話者分離はチャンクごとに列に並べる。素材が長くても、その合間に読み上げが割り込める。
        """
        material = await asyncio.to_thread(curate.decode, files, directory)
        return await curate.analyze(material, self._diarizer(), asyncio.to_thread)

    async def curate_render(self, analysis: Analysis, selection: list[int] | None) -> Outcome:
        """解析した区間の雑音と響きを除いてつなぐ。selection は区間の番号で、None なら自動で選ぶ。

        雑音除去は区間ごとに、残響除去は 8 秒ずつ列に並べる。
        """
        return await curate.render(
            analysis, selection, self._enhance, asyncio.to_thread, self._dereverb
        )

    async def fold_material(
        self, files: list[tuple[str, Path]], directory: Path, progress: fold.Progress
    ) -> fold.Folded:
        """素材を話者の表現1つに畳み込む。雑音除去・残響除去・話者分離・符号化は、どれも
        小分けにして列に並べる（数分かかっても、その合間に読み上げが割り込める）。"""

        async def encode(samples):
            return await self._measure(self._tts, self._tts_backend.speaker_tokens, samples)

        return await fold.fold(
            files,
            directory,
            enhance=self._enhance,
            dereverb=self._dereverb,
            diarize=self._diarizer(),
            encode=encode,
            model=str(self._tts_backend.model),
            offload=asyncio.to_thread,
            progress=progress,
        )

    async def warmup(self, respect_mute: bool = False) -> dict:
        if respect_mute:
            # 読み上げないなら載せる意味が無い。ほかのアプリの音は鳴り止むので見ない
            self._raise_if_muted(self.mute.state(include_output=False))
        # ロードも直列キューを通し、llm と tts を順に読み込む（並行だとピークメモリが両方の合計になる）
        started, already = [], []
        for name, model in (("llm", self._llm), ("tts", self._tts)):
            if model.snapshot()["state"] in WARMABLE_STATES:
                started.append(name)
            else:
                already.append(name)
        for name, model in (("llm", self._llm), ("tts", self._tts)):
            try:
                await self._run(
                    model.ensure_loaded, check_mute=False, droppable=False, download=model
                )
            except Exception as error:
                # 失敗の中身は /health の state と detail にも残る
                _log.warning("%s の読み込みに失敗しました: %s", name, error)
                if name in started:
                    started.remove(name)
        return {"started": started, "already": already}

    def health(self) -> dict:

        # unloaded / misconfigured の間は毎回 preflight を取り直す。一度もロードしていない
        # 起動直後でも、参照音声の欠落などを health() の時点で見せるため
        self._llm.refresh_preflight()
        self._tts.refresh_preflight()

        mute_state = self.mute.state()
        # caption は studio が「いま動いている版」を初期表示するために要る。
        # caption.txt が無いときの既定値は設定の側にあり、studio はそれを知らない。
        caption, caption_source = self._tts_backend.resolve_caption()
        return {
            "ok": True,
            "llm": self._describe(self._llm),
            "tts": {
                **self._describe(self._tts),
                "caption": caption,
                "caption_source": caption_source,
                # 使用中のプロファイル。bootstrap 前（まだ一度も合成していない）は None
                "profile": self._tts_backend.describe_profile(),
                # studio のプロファイル作成が候補に読ませる文の初期値。既定の声を自動で作る
                # ときと同じ文にそろえるため、正本はバックエンドの1か所に置く
                "anchor_text": self._tts_backend.anchor_text,
                # caption と同じ理由。studio のプレイグラウンドが「いま渡している値」を
                # 初期値にするために要る。既定は studio 側の表も持つ
                "sampler": self._tts_backend.resolve_sampler(),
                "pdd_steps": PDD_STEPS.get(self.tts_model),
            },
            "sref": self._describe(self._sref),
            "stt": self._describe(self._stt),
            "curate": self._describe(self._curate),
            "mute": mute_state.describe(),
            "queue": {"running": self._runner.running, "waiting": self._runner.waiting},
            # streaming は、いまの設定で合成しながら鳴らすか
            "playback": {**self.player.describe(), "streaming": self._streams()},
            "dropped_recent": self._runner.dropped_recent(),
            # 常駐サーバーが読んだ設定ファイル。launchd に --config で渡すと既定の場所と違う
            "config_path": str(self._config.source_path) if self._config.source_path else None,
            # 変えたのに当てられていない（読めない・再起動待ち）。読み直すまでの1秒は含めない
            "config_stale": self._rejected_mtime is not None,
            "spatial": {
                "mode": self._config.playback.spatial,
                # 隠し機能。有効にしていない人には項目ごと見せない（メニューはこれの有無で出し分ける）
                **({"orbit_menu": True} if self._config.experimental.spatial else {}),
            },
        }

    def _describe(self, model: ManagedModel) -> dict:
        snapshot = model.snapshot()
        last_used = snapshot.pop("last_used")
        if last_used is not None:
            offset = self._clock() - last_used
            snapshot["last_used"] = (
                datetime.fromtimestamp(time.time() - offset).astimezone().isoformat()
            )
        else:
            snapshot["last_used"] = None
        return snapshot

    async def maintain(self) -> None:
        for model in (self._llm, self._tts, self._sref, self._stt, self._curate):
            await self._runner.run(model.unload_if_idle, droppable=False)
        # 合成音声の掃除は MLX を使わないので Runner を通さない。1日1回で足りる
        if self._last_prune is None or self._clock() - self._last_prune >= PRUNE_INTERVAL_SECONDS:
            self._last_prune = self._clock()
            tts = self._config.tts
            await asyncio.to_thread(generations.prune, tts.output_dir, tts.output_max_age_days)

    async def start(self) -> None:
        self._tasks = [
            asyncio.create_task(self._maintain_loop()),
            asyncio.create_task(self.player.run()),
            asyncio.create_task(self._watch_config()),
        ]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._tasks = []

    async def _watch_config(self) -> None:
        while True:
            await asyncio.sleep(CONFIG_POLL_SECONDS)
            try:
                # 小さなファイルを stat して読むだけなので、ループの上でそのまま当てる
                self.reload_config()
            except Exception as error:
                _log.warning("設定ファイルを読み直せませんでした: %s", error)

    async def _maintain_loop(self) -> None:
        while True:
            await asyncio.sleep(MAINTENANCE_INTERVAL_SECONDS)
            try:
                await self.maintain()
            except Exception as error:
                _log.warning("maintain に失敗しました: %s", error)
