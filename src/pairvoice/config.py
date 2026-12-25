"""設定ファイルの読み込み。すべての項目に既定値があり、ファイルが無くても起動できる。"""

from __future__ import annotations

import dataclasses
import logging
import os
import tomllib
import types
import typing
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

_log = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = Path("~/.config/pairvoice/config.toml")
PDD_4STEP = "dena-ai/Irodori-TTS-v5-Small-PDD-4step"
PDD_STEPS = {PDD_4STEP: 4, "dena-ai/Irodori-TTS-v5-Small-PDD-2step": 2}


@dataclass(frozen=True)
class LLMConfig:
    model: str = "mlx-community/gemma-4-e4b-it-8bit"
    max_tokens: int = 128
    idle_unload_seconds: int = 600
    load_timeout_seconds: int = 120


def default_data_root() -> Path:
    """データの置き場所。フックと同じく PAIRVOICE_DATA_ROOT → 既定の場所の順で決める。"""
    configured = os.environ.get("PAIRVOICE_DATA_ROOT")
    if configured:
        # 相対パスはいまの作業ディレクトリで絶対にする。launchd は / で起こすので、
        # 焼き込む値と、この場で雛形を置く場所がずれないように
        return Path(configured).expanduser().absolute()
    return Path.home() / "Library" / "Application Support" / "pairvoice"


@dataclass(frozen=True)
class SamplerConfig:
    """mlx-audio の generate() に渡すサンプラー。

    DeNA の PDD 版ではステップ数と誘導が学習時に決まる。sampler_values で
    duration_scale、seconds、rng_seed だけを選び、以下の速度調整は従来版にだけ使う。

    None は「モデルの既定に任せる」を意味する（キーごと渡さない）。モデルの既定値を
    写さないのは、正本がモデルの config.json 側にあり、pairvoice に複製すると二重管理に
    なるためである。None 以外を既定にするのは、モデルの既定から意図して外す項目だけ:

    - num_steps / t_schedule_mode / sway_coeff: モデル既定の 40 段 linear に対し、
      10 段の Sway Sampling で読み上げが約2倍速い。聴き比べで、10 段 linear はうっすら
      音質が落ち、8 段 sway はたまに崩れ、6 段は使えなかった
    - cfg_min_t: モデル既定の 0.5 では 10 段のうち 7 段で CFG を掛け、その段は3倍の量を
      計算する。0.75 で最初の 5 段に絞ると読み上げが約1.2倍速い。聴き比べで、5 段は許容、
      4 段は迷う所、最初の 3 段だけや中ほど 4 段（最初の 3 段を外す）は短い文が崩れた

    ここで既定を変えたら、studio の KNOBS（samplerKnobs.ts）の init もそろえる。
    「TOML でコピー」はその init との差分を書き出す。

    フィールド名は generate() の引数名そのままにしてある。名前がずれた値は黙って
    捨てられるので、途中で変換する層を作らない。項目を増やすときはここに1行足すだけで
    config.toml と /synthesize の両方に効く。

    かつて 24kHz の参照音声のこもりを補うために cfg_scale_speaker を 1.5 まで下げていたが、
    参照音声を 44.1kHz に差し替えて原因が消えたので既定に戻した。「既定に戻した」がいまは None で表されている。
    ここを動かすときは1項目ずつ A/B すること。
    """

    num_steps: int | None = 10
    cfg_guidance_mode: str | None = None
    cfg_scale_text: float | None = None
    cfg_scale_caption: float | None = None
    cfg_scale_speaker: float | None = None
    t_schedule_mode: str | None = "sway"
    sway_coeff: float | None = -1.0
    duration_scale: float | None = None
    seconds: float | None = None
    rng_seed: int | None = None
    cfg_min_t: float | None = 0.75
    cfg_max_t: float | None = None
    context_kv_cache: bool | None = None
    speaker_kv_scale: float | None = None
    truncation_factor: float | None = None
    rescale_k: float | None = None
    rescale_sigma: float | None = None


@dataclass(frozen=True)
class ProfileConfig:
    """参照音声と、その声をどう喋らせるかの既定。

    既定値は特定の人物を指さない。使う声は各自が config.toml で指定する。

    ref_audio が None（未指定、または空文字）なら参照音声を使わず、caption だけで
    声を作る（Irodori-TTS の VoiceDesign）。指定したのにファイルが無い場合は
    VoiceDesign に落とさず misconfigured にする。
    """

    name: str = "reference"
    ref_audio: Path | None = None
    caption: str = "落ち着いた若い女性の声。ややゆっくりと、丸い声で穏やかに話す。"


@dataclass(frozen=True)
class TTSConfig:
    model: str = PDD_4STEP
    idle_unload_seconds: int = 600
    load_timeout_seconds: int = 120
    output_dir: Path = field(default_factory=lambda: default_data_root() / "generations")
    # output_dir の wav を、作ってからこの日数で消す。0 で消さない
    output_max_age_days: int = 7
    # 読み上げを文ごとに合成し、できた文から鳴らす。鳴り始めは早くなるが、文の間の抑揚がつながらない
    split_sentences: bool = False
    sampler: SamplerConfig = field(default_factory=SamplerConfig)
    profile: ProfileConfig = field(default_factory=ProfileConfig)

    def sampler_values(self, override: Mapping[str, object] | None = None) -> dict[str, object]:
        """設定の表示と合成で、モデルが実際に使う項目をそろえる。"""
        merged = dataclasses.asdict(self.sampler)
        if override:
            merged.update(override)
        if steps := PDD_STEPS.get(self.model):
            # 保存済みスタイルや声の作成時の上書きでも、蒸留したステップ数と誘導は変えない。
            return {
                "num_steps": steps,
                "duration_scale": merged["duration_scale"],
                "seconds": merged["seconds"],
                "rng_seed": merged["rng_seed"],
            }
        return merged

    @property
    def data_root(self) -> Path:
        """合成と API が読み書きするデータの置き場所。生成音声の置き場所の親。"""
        return self.output_dir.parent


@dataclass(frozen=True)
class STTConfig:
    """`/transcribe` の聞き取り。合成した音声が原稿どおりに読めているかを確かめるのに使う。"""

    model: str = "mlx-community/whisper-large-v3-turbo-asr-fp16"
    # モデルの generate() にそのまま渡す。言語の書き方はモデルごとに違う（Qwen3-ASR は "Japanese"）
    language: str = "ja"
    idle_unload_seconds: int = 600
    load_timeout_seconds: int = 120


@dataclass(frozen=True)
class CurateConfig:
    """`/profiles/curate` の、素材から参照音声を作る話者分離・雑音除去・残響除去のモデル。"""

    diarize_model: str = "mlx-community/diar_streaming_sortformer_4spk-v2.1-fp16"
    # 残響除去のモデル。重みは curate.DEREVERB_WEIGHTS の1ファイルだけを使う。空にすると響きを除かない
    dereverb_model: str = "anvuew/dereverb_mel_band_roformer"
    idle_unload_seconds: int = 600
    load_timeout_seconds: int = 120


@dataclass(frozen=True)
class MuteConfig:
    auto_microphone: bool = True
    auto_audio_output: bool = True
    audio_output_wait_seconds: float = 5.0
    # 自分の再生はプロセス ID で除外するので、ここに足すのはほかのアプリだけでよい
    audio_output_ignore_processes: tuple[str, ...] = ()
    # 入ったままマイクを切っている通話（Slack のハドルなど）は、入力を開いたままにする
    microphone_ignore_processes: tuple[str, ...] = ()


Spatial = typing.Literal["outside", "orbit", "off"]


@dataclass(frozen=True)
class PlaybackConfig:
    """常駐サーバーが読み上げを鳴らすときの音量と待ち時間。"""

    volume: float = 1.0
    # ほかのアプリの音が鳴っている間に下げる音量
    duck_volume: float = 0.3
    # 先の読み上げが終わるのをこれ以上待ったものは、古くなったとみなして捨てる
    max_wait_seconds: float = 60.0
    # 鳴らし方（spatial.py）。outside は頭の外で鳴らす（ヘッドホン向け）、off はそのまま鳴らす。
    # orbit（耳元で動かす）は隠し機能
    spatial: Spatial = "outside"
    # 合成しながら鳴らす。全部を合成し終わる前に、波形に解けた所から鳴らし始める。
    # false にすると、合成し終わってから鳴らす
    streaming: bool = True


@dataclass(frozen=True)
class EvalConfig:
    """`pairvoice eval` の判定。style = "casual" でです・ます調を違反にする（タメ口の話者向け）。"""

    style: str = "any"


@dataclass(frozen=True)
class ExperimentalConfig:
    """隠し機能。`pairvoice config` の一覧にも説明にも出さない。"""

    # メニューバーに「耳元で動かす」（[playback] spatial = "orbit"）を出す（spatial.py）
    spatial: bool = False


# 常駐サーバーの API はすべてこの下にある。根は studio の画面が使う
API_PREFIX = "/api"


@dataclass(frozen=True)
class Config:
    port: int = 17495
    llm: LLMConfig = field(default_factory=LLMConfig)
    tts: TTSConfig = field(default_factory=TTSConfig)
    stt: STTConfig = field(default_factory=STTConfig)
    curate: CurateConfig = field(default_factory=CurateConfig)
    mute: MuteConfig = field(default_factory=MuteConfig)
    playback: PlaybackConfig = field(default_factory=PlaybackConfig)
    eval: EvalConfig = field(default_factory=EvalConfig)
    experimental: ExperimentalConfig = field(default_factory=ExperimentalConfig)
    source_path: Path | None = None
    source_mtime: float | None = None

    @property
    def url(self) -> str:
        """常駐サーバーの接続先。`pairvoice url` がこれを出し、フックやスキルはそれを使う。"""
        return f"http://127.0.0.1:{self.port}"


class ConfigError(ValueError):
    """config.toml の値の型が違う。読み込みで止め、使う場面（合成・掃除）まで持ち越さない。"""


def _expand(value: object, base: Path) -> Path:
    # 相対パスは設定ファイルのディレクトリを基準にする。作業ディレクトリ基準だと、
    # launchd（/ で起こす）とシェルで別の場所を指す
    path = Path(str(value)).expanduser()
    return path if path.is_absolute() else base / path


def _coerce(where: str, value: object, hint: object) -> object:
    """TOML の値を型注釈に照らして検める。int は float の欄に通すが、bool は int に通さない。"""
    if isinstance(hint, types.UnionType) or typing.get_origin(hint) is typing.Union:
        # TOML に null は無いので、X | None の None 側は来ない
        (hint,) = [arg for arg in typing.get_args(hint) if arg is not type(None)]
    if typing.get_origin(hint) is typing.Literal:
        if value in typing.get_args(hint):
            return value
        expected = " / ".join(f'"{choice}"' for choice in typing.get_args(hint)) + " のどれか"
    elif typing.get_origin(hint) is tuple:
        # 1つだけなら配列でなく文字列で書きたくなる。tuple("zoom.us") は1文字ずつに割れる
        items = [value] if isinstance(value, str) else value
        if isinstance(items, list) and all(isinstance(item, str) for item in items):
            return tuple(items)
        expected = "文字列の配列"
    elif hint is bool:
        if isinstance(value, bool):
            return value
        expected = "true / false"
    elif hint is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        expected = "整数"
    elif hint is float:
        if isinstance(value, int | float) and not isinstance(value, bool):
            return float(value)
        expected = "数値"
    elif hint in (str, Path):
        if isinstance(value, str):
            return value
        expected = "文字列"
    else:  # 項目を足したら上の分岐にも足す
        raise AssertionError(hint)
    raise ConfigError(f"{where} は{expected}で指定してください（{value!r}）")


def _section(raw: dict, name: str) -> dict:
    value = raw.get(name, {})
    if not isinstance(value, dict):
        raise ConfigError(f"[{name}] は表（テーブル）で指定してください（{value!r}）")
    return value


def _build(cls, raw: dict, section: str, base: Path, *, nested: tuple[str, ...] = ()):
    """dataclass のフィールド名と一致するキーだけを拾い、残りは既定値に任せる。

    知らないキーは打ち間違いのことが多いが、バージョンをまたいで設定を使い回すこともあるので
    止めずに警告する。nested は呼び出し側が別に組み立てる下位の表。
    """
    hints = typing.get_type_hints(cls)
    known = {f.name for f in dataclasses.fields(cls)}
    for key in raw.keys() - known - set(nested):
        _log.warning("config.toml の [%s] %s は使われません（打ち間違い？）", section, key)
    kwargs = {}
    for name in known - set(nested):
        if name not in raw:
            continue
        value = _coerce(f"[{section}] {name}", raw[name], hints[name])
        if hints[name] in (Path, Path | None):
            value = _expand(value, base)
        kwargs[name] = value
    return cls(**kwargs)


_SECTIONS = ("port", "llm", "tts", "stt", "curate", "mute", "playback", "eval", "experimental")


def load_config(path: Path | None = None) -> Config:
    resolved = Path(path if path is not None else DEFAULT_CONFIG_PATH).expanduser().absolute()
    if not resolved.exists():
        return Config(source_path=resolved, source_mtime=None)

    raw = tomllib.loads(resolved.read_text(encoding="utf-8"))
    base = resolved.parent
    for key in raw.keys() - set(_SECTIONS):
        _log.warning("config.toml の %s は使われません（打ち間違い？）", key)
    tts_raw = _section(raw, "tts")
    sampler_raw = _section(tts_raw, "sampler")
    profile_raw = dict(_section(tts_raw, "profile"))
    # TOML に null は無いので、空文字を「参照音声を使わない」と読む
    ref_audio = profile_raw.get("ref_audio")
    if isinstance(ref_audio, str) and not ref_audio.strip():
        profile_raw.pop("ref_audio")

    tts = _build(TTSConfig, tts_raw, "tts", base, nested=("sampler", "profile"))
    tts = dataclasses.replace(
        tts,
        sampler=_build(SamplerConfig, sampler_raw, "tts.sampler", base),
        profile=_build(ProfileConfig, profile_raw, "tts.profile", base),
    )

    port = raw.get("port", 17495)
    return Config(
        port=typing.cast(int, _coerce("port", port, int)),
        llm=_build(LLMConfig, _section(raw, "llm"), "llm", base),
        tts=tts,
        stt=_build(STTConfig, _section(raw, "stt"), "stt", base),
        curate=_build(CurateConfig, _section(raw, "curate"), "curate", base),
        mute=_build(MuteConfig, _section(raw, "mute"), "mute", base),
        playback=_build(PlaybackConfig, _section(raw, "playback"), "playback", base),
        eval=_build(EvalConfig, _section(raw, "eval"), "eval", base),
        experimental=_build(
            ExperimentalConfig, _section(raw, "experimental"), "experimental", base
        ),
        source_path=resolved,
        source_mtime=resolved.stat().st_mtime,
    )


def set_value(path: Path, section: str, key: str, value: object) -> None:
    """設定ファイルの1項目だけを書き換える。利用者のコメントや他の項目はそのまま残す。"""
    import tomlkit

    from .files import atomic_write

    document = (
        tomlkit.parse(path.read_text(encoding="utf-8")) if path.exists() else tomlkit.document()
    )
    if section not in document:
        document[section] = tomlkit.table()
    document[section][key] = value  # type: ignore[index]
    atomic_write(path, tomlkit.dumps(document))


def config_is_stale(config: Config) -> bool:
    """設定ファイルが読み込み後に更新されていれば True。常駐サーバーはこれを見て読み直す。"""
    if config.source_path is None or not config.source_path.exists():
        return False
    if config.source_mtime is None:
        return True
    # 古い mtime のファイルで置き換えられること（バックアップからの復元など）もあるので != で見る
    return config.source_path.stat().st_mtime != config.source_mtime
