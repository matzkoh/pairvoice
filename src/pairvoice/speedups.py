"""Irodori-TTS の合成を、出す音を変えずに速める差し替え。mlx-audio 0.6.13 の中身に合わせてある。

音の中身を決める DiT（拡散モデルのサンプラー）の式は変えない。

v4 系の DiT では、次の計算を減らす。

- 条件の符号化（encode_conditions_full）: 1回の生成の中で、継続時間の予測とサンプラーが
  同じ入力で2回呼ぶので、2回目は1回目の結果を返す
- 同じ話し方の caption と同じ話者のキーを使い回す
- 拡散ブロックの MLP の出力重みは、float32 への型変換を読み込み時に1回だけ行う
- サンプラーの注意: 重みが0になるテキストの詰め物のキーを、値が変わらない単位で除く

v4 系と v5 で共通の処理も速める。

- RF サンプラーの時刻ごとの AdaLN 係数を使い回す
- 無音の位置探し（_find_silence_point）: 窓ごとに GPU と同期していたのを、numpy でまとめて
  測ってから、しきい値に近い窓だけ元の式で確かめる
- DACVAE のエンコードでも、重み正規化と snake 活性化にデコーダーと同じ最適化を使う
- DACVAE のデコード:
  - 重み正規化した重みを、呼ぶたびでなく読み込み時に1回だけ作る
  - 転置畳み込みを行列積に書き直す。MLX は転置畳み込みをゼロを挟んだ入力への畳み込みとして
    計算するので、掛け算の大半がゼロとの積になり遅い（1チャンクの時間の4割を占めていた）
  - snake 活性化を1つのカーネルにまとめる
  - 連続する残差ブロックをまとめ、バイアスの加算と活性化の間で中間結果を書き戻さない
  - チャンクの間で GPU のキャッシュを捨てない
  - 無音として切り捨てる先のチャンクは解かない（チャンクの切り方とつなぎ方は変えない）

転置畳み込みと snake は浮動小数点の足し合わせの順が変わるので、デコードした波形は 1e-6 程度
ずれる（16bit の wav で高々 1 LSB）。それ以外の差し替えはビット単位で同じ値を返す。

デコードはチャンク（2秒）ごとに進むので、解けた波形を解けた順に渡す口（streaming）も
ここに置く。全部を解き終わる前に鳴らし始めるのに使う。渡す値は generate() が返す波形と同じ。
"""

from __future__ import annotations

import functools
import types
import weakref
from collections import OrderedDict
from collections.abc import Callable, Generator
from contextlib import contextmanager

import mlx.core as mx
import mlx.nn as nn
import numpy as np

SILENCE_WINDOW = 20
SILENCE_STD = 0.05
SILENCE_MEAN = 0.1
# numpy（float64）と MLX（float32）の測り方の差よりずっと大きく取る。この幅に入った窓だけ元の式で確かめる
_SILENCE_MARGIN = 1e-3


def install(model) -> bool:
    """読み込んだ Irodori-TTS のモデルに差し替えを入れる。形が想定と違えば何もせず False を返す。"""
    from mlx_audio.codec.models.dacvae import codec
    from mlx_audio.tts.models.irodori_tts import irodori_tts

    dit = getattr(model, "model", None)
    dac = getattr(model, "dacvae", None)
    if not isinstance(getattr(dac, "decoder", None), codec.Decoder):
        return False
    if not hasattr(irodori_tts, "_find_silence_point") or not hasattr(dac, "_decode_frames"):
        return False

    if hasattr(dit, "encode_conditions_full"):
        _reuse_caption(dit)
        _reuse_voice_keys(dit)
        _prepare_diffusion_blocks(dit)
        _reuse_second_call(dit)
        _trim_text_padding(dit)
    elif hasattr(dit, "encode_conditions") and hasattr(dit, "encode_speaker"):
        _prepare_diffusion_blocks(dit)
    else:
        return False

    # 同じ引数と戻り値でも、ty は関数そのものの差し替えを認めない
    irodori_tts._find_silence_point = find_silence_point  # ty: ignore[invalid-assignment]
    _speed_up_encoder(dac.encoder, codec)
    _speed_up_decoder(dac.decoder, codec)
    _freeze_weight(dac.quantizer_out_proj, codec)
    # 差し替えたメソッドから本体を強参照すると、unload 後も重みが GC まで残る。
    dac._decode_chunked = types.MethodType(_decode_chunked, weakref.proxy(dac))
    return True


def _reuse_voice_keys(dit) -> None:
    """話者と caption の層ごとのキー・値を、同じ表現を使う次の合成でも使う。"""
    original = getattr(dit, "build_kv_cache", None)
    if original is None:
        return
    last_speaker = last_caption = None
    speaker_keys = caption_keys = None

    def build(text_state, speaker_state=None, caption_state=None):
        nonlocal last_speaker, last_caption, speaker_keys, caption_keys
        same_speaker = speaker_state is last_speaker
        same_caption = caption_state is last_caption
        text, speaker, caption = original(
            text_state,
            None if same_speaker else speaker_state,
            None if same_caption else caption_state,
        )
        if not same_speaker:
            last_speaker, speaker_keys = speaker_state, speaker
        if not same_caption:
            last_caption, caption_keys = caption_state, caption
        return text, speaker_keys, caption_keys

    dit.build_kv_cache = build


class _TimestepAdaLN:
    _modulation_slots: Callable[[], dict]
    _slot: int
    shift_up: nn.Linear
    shift_down: nn.Linear
    scale_up: nn.Linear
    scale_down: nn.Linear
    gate_up: nn.Linear
    gate_down: nn.Linear
    eps: float

    def __call__(self, x, cond_embed):
        slots = self._modulation_slots()
        if self._slot not in slots:
            shift, scale, gate = mx.split(cond_embed, 3, axis=-1)
            shift = self.shift_up(self.shift_down(nn.silu(shift))) + shift
            scale = self.scale_up(self.scale_down(nn.silu(scale))) + scale
            gate = self.gate_up(self.gate_down(nn.silu(gate))) + gate
            slots[self._slot] = (shift, 1.0 + scale, mx.tanh(gate))

        shift, scale, gate = slots[self._slot]
        values = x.astype(mx.float32)
        values = values * mx.rsqrt(mx.mean(mx.square(values), axis=-1, keepdims=True) + self.eps)
        return (values * scale + shift).astype(x.dtype), gate


class _Float32OutputProjection:
    weight: mx.array

    def __call__(self, x: mx.array) -> mx.array:
        # 通常のサンプラーは float32。他の入力型では元の float16 重みとの型昇格に従う。
        weight = self.weight if x.dtype == mx.float32 else self.weight.astype(mx.float16)
        return x @ weight.T


def _prepare_diffusion_blocks(dit) -> None:
    """RF サンプラーの AdaLN の係数は、時刻と型だけで決まり、文や声には依存しない。"""
    from mlx_audio.tts.models.irodori_tts.model import IrodoriDiT, LowRankAdaLN
    from mlx_audio.tts.models.irodori_tts.v5 import IrodoriDiTV5

    if not isinstance(dit, (IrodoriDiT, IrodoriDiTV5)) or dit.delta_cond_module is not None:
        return
    layers = [layer for b in dit.blocks for layer in (b.attention_adaln, b.mlp_adaln)]
    if not all(type(layer) is LowRankAdaLN for layer in layers):
        return
    if isinstance(dit, IrodoriDiT):
        for block in dit.blocks:
            proj = block.mlp.w2
            if type(proj) is nn.Linear and "bias" not in proj and proj.weight.dtype == mx.float16:
                proj.weight = proj.weight.astype(mx.float32)
                mx.eval(proj.weight)
                proj.__class__ = _subclass(type(proj), _Float32OutputProjection)

    method = "velocity" if isinstance(dit, IrodoriDiTV5) else "forward_with_conditions"
    original = types.MethodType(getattr(type(dit), method), weakref.proxy(dit))
    recent = OrderedDict()
    slots = None

    def forward(x_t, t, *args, **kwargs):
        nonlocal slots
        # 通常の合成は CFG を含めても4行まで。大きなバッチは控えに残さない。
        if t.size <= 4:
            key = (t.shape, t.dtype, np.asarray(t).tobytes(), x_t.dtype)
            slots = recent.setdefault(key, {})
            recent.move_to_end(key)
            if len(recent) > 16:
                recent.popitem(last=False)
        else:
            slots = {}
        try:
            return original(x_t, t, *args, **kwargs)
        finally:
            slots = None

    for index, layer in enumerate(layers):
        object.__setattr__(layer, "_modulation_slots", lambda: {} if slots is None else slots)
        object.__setattr__(layer, "_slot", index)
        layer.__class__ = _subclass(type(layer), _TimestepAdaLN)
    setattr(dit, method, forward)


def _reuse_caption(dit) -> None:
    """同じ caption の符号化結果を1件覚え、空の caption は長さ0の列として返す。

    空の caption も 512 トークン分を符号化し、DiT の注意は毎ステップその 512 個のキーも相手に
    する。マスクされたキーの重みは softmax でちょうど0になり、キーの並びの末尾にあるので、
    除いても前のキーの足し合わせの順は変わらない。継続時間の予測は caption が無いとき
    mx.where で既定のベクトルを選ぶので、長さ0でも同じ値になる。
    """
    original = dit.encode_conditions_full
    dtype = previous = state = None

    def encode(*args, **kwargs):
        nonlocal dtype, previous, state
        mask = kwargs.get("caption_mask")
        ids = kwargs.get("caption_input_ids")
        if args or mask is None or ids is None:
            return original(*args, **kwargs)
        if bool(mx.any(mask)):
            # 同じ話し方でもトークナイザーは毎回新しい配列を返すので、値で比べる。
            key = (
                ids.shape,
                ids.dtype,
                np.asarray(ids).tobytes(),
                mask.shape,
                mask.dtype,
                np.asarray(mask).tobytes(),
            )
            if key != previous or state is None:
                out = original(**kwargs)
                previous, state = key, out[4]
                return out
            out = original(**{**kwargs, "caption_input_ids": None, "caption_mask": None})
            return (*out[:4], state, mask)
        if dtype is None:
            # 長さ0の列の型が違うと、つないだキーの型が昇格して計算が変わる。最初の1回は元どおり求めて型を知る
            out = original(*args, **kwargs)
            dtype = out[4].dtype
        else:
            out = original(*args, **{**kwargs, "caption_input_ids": None, "caption_mask": None})
        batch = out[0].shape[0]
        empty = mx.zeros((batch, 0, dit.cfg.caption_dim_resolved), dtype=dtype)
        return (*out[:4], empty, mx.zeros((batch, 0), dtype=mx.bool_))

    dit.encode_conditions_full = encode


def _reuse_second_call(dit) -> None:
    """encode_conditions_full が直前と同じ引数（同じオブジェクト）で呼ばれたら、直前の結果を返す。

    1回の生成で継続時間の予測とサンプラーが同じ配列を渡して2回呼ぶ。MLX の配列は書き換え
    られないので、同じオブジェクトなら同じ値になる。2回目で控えを捨て、生成の後まで条件の
    配列を握り続けない（引数を握るのは、解放されたオブジェクトの id の使い回しで取り違えないため）。
    """
    original = dit.encode_conditions_full
    last: list = []

    def encode(*args, **kwargs):
        if last:
            held_args, held_kwargs, out = last.pop()
            if (
                len(args) == len(held_args)
                and all(a is b for a, b in zip(args, held_args, strict=True))
                and kwargs.keys() == held_kwargs.keys()
                and all(kwargs[k] is held_kwargs[k] for k in kwargs)
            ):
                return out
        out = original(*args, **kwargs)
        last.append((args, kwargs, out))
        return out

    dit.encode_conditions_full = encode


def _trim_text_padding(dit) -> None:
    """サンプラーの各ステップで、テキストの詰め物のキーをブロック単位で除く。

    テキストは 256 トークンまで詰め物で埋めてあり、DiT の注意は毎ステップそのキーも相手にする。
    マスクされたキーの重みはちょうど0になるが、キーの並びの途中にある（後ろに話者のキーが続く）。
    MLX の注意はキーを _KEY_BLOCK 個ずつのブロックで足し合わせてから全体に足すので、ブロックの
    組み合わせが変わると値が変わる。除く数をその倍数にし、最後の本物のテキストのキーを含む
    ブロックより後ろだけを除けば、どのブロックの中身も重み0のキーの所しか変わらず、同じ値になる。
    これは MLX のカーネルの作りに頼るので、読み込み時に同じ値になるかを確かめ、ならない MLX では
    除かない。
    """
    if not hasattr(dit, "forward_with_conditions") or not _text_trim_is_exact(dit):
        return
    original = dit.forward_with_conditions
    trim_caption = getattr(dit.cfg, "use_caption_condition", False) and _text_trim_is_exact(
        dit, caption=True
    )

    def forward(x_t, t, text_state, text_mask, *args, kv_text=None, **kwargs):
        if kv_text is not None and (keep := _kept_text_keys(text_mask, x_t.shape[1])) is not None:
            kv_text = [(k[:, :keep], v[:, :keep]) for k, v in kv_text]
            text_state, text_mask = text_state[:, :keep], text_mask[:, :keep]
        # caption は末尾にある。最後の有効なキーを含むブロックまでは残す。
        caption_mask = kwargs.get("caption_mask")
        kv_caption = kwargs.get("kv_caption")
        if (
            trim_caption
            and kv_caption is not None
            and kwargs.get("kv_speaker") is not None
            and caption_mask is not None
            and caption_mask.shape[1]
            and kwargs.get("caption_state") is not None
            and not args
        ):
            speaker = kwargs.get("kv_speaker")
            prefix = x_t.shape[1] + text_mask.shape[1] + (speaker[0][0].shape[1] if speaker else 0)
            keep = _kept_text_keys(caption_mask, prefix)
            if keep is not None:
                kwargs["kv_caption"] = [(k[:, :keep], v[:, :keep]) for k, v in kv_caption]
                kwargs["caption_mask"] = caption_mask[:, :keep]
                kwargs["caption_state"] = kwargs["caption_state"][:, :keep]
        return original(x_t, t, text_state, text_mask, *args, kv_text=kv_text, **kwargs)

    dit.forward_with_conditions = forward


# MLX の注意（steel attention）がキーを足し合わせる単位。32 の倍数なら 16・8 単位の倍数でもある
_KEY_BLOCK = 32


def _kept_text_keys(text_mask: mx.array, self_keys: int) -> int | None:
    """残すテキストのキーの数。除けなければ None。

    キーは [自分 self_keys 個, テキスト, 話者...] の順に並ぶ。本物のテキストのキーを含む最後の
    ブロックの終わりから、テキストの終わりまでのうち、_KEY_BLOCK の倍数だけ末尾から除く。
    """
    used = np.flatnonzero(np.asarray(text_mask).any(axis=0))
    length = text_mask.shape[1]
    last_used = self_keys + (int(used[-1]) + 1 if used.size else 0)
    last_block_end = -(-last_used // _KEY_BLOCK) * _KEY_BLOCK
    removable = max(self_keys + length - last_block_end, 0) // _KEY_BLOCK * _KEY_BLOCK
    return length - removable if removable else None


# 読み込み時の確かめに使う（自分のキーの数, 本物のテキストのキーの数）。最後の本物のキーと話者の
# キーを同じブロックに入れてしまう除き方（境目を見ずに末尾から除く）では値が変わる組を含める
_TRIM_CHECKS = [(s, u) for s in (37, 100, 179, 211) for u in (5, 21, 90)]


def _text_trim_is_exact(dit, *, caption: bool = False) -> bool:
    """この MLX で、テキストの詰め物のキーを除いても、DiT の注意がビット単位で同じ値を返すか。

    本物の注意の層に乱数の入力を渡し、除く前と後を比べる（行列積・マスクの作り方も本物のまま）。
    """
    from mlx_audio.tts.models.irodori_tts.model import precompute_freqs_cis

    attention = dit.blocks[0].attention
    if not getattr(attention, "has_speaker_condition", False):
        return False
    heads, head_dim = attention.heads, attention.head_dim
    text, speaker = 256, 178
    batch = 4 if caption else 3
    rng = np.random.default_rng(0)

    def normal(*shape, dtype=mx.float32):
        return mx.array(rng.normal(size=shape).astype(np.float32)).astype(dtype)

    def keys_and_values(count):
        # 本物と同じく、テキストと話者のキーは float16 で控えてあり、自分のキーは float32 で作られる
        shape = (batch, count, heads, head_dim)
        return normal(*shape, dtype=mx.float16), normal(*shape, dtype=mx.float16)

    k, v = keys_and_values(text)
    kv_speaker = keys_and_values(speaker)
    caption_kv = keys_and_values(512) if caption else None
    speaker_mask = mx.ones((batch, speaker), dtype=mx.bool_)
    for self_keys, used in _TRIM_CHECKS:
        if caption_kv is not None:
            # 末尾の caption も、実際のキーの並びで同じ答えになる MLX だけで短縮する。
            mask = np.zeros((batch, 512), bool)
            mask[:-1, :used] = True
            cap_mask = mx.array(mask)
            keep = _kept_text_keys(cap_mask, self_keys + text + speaker)
            if keep is None:
                continue
            ck, cv = caption_kv
            args = (
                normal(batch, self_keys, heads * head_dim),
                mx.ones((batch, text), dtype=mx.bool_),
                precompute_freqs_cis(head_dim, self_keys),
                (k, v),
                kv_speaker,
                speaker_mask,
            )
            full = attention(*args, (ck, cv), cap_mask)
            trimmed = attention(*args, (ck[:, :keep], cv[:, :keep]), cap_mask[:, :keep])
            if not mx.array_equal(full, trimmed).item():
                return False
            continue
        mask = np.zeros((3, text), bool)
        mask[:2, :used] = True  # 3行目はテキストを外した CFG の行
        text_mask = mx.array(mask)
        keep = _kept_text_keys(text_mask, self_keys)
        if keep is None:
            continue
        x = normal(3, self_keys, heads * head_dim)
        freqs = precompute_freqs_cis(head_dim, self_keys)
        full = attention(x, text_mask, freqs, (k, v), kv_speaker, speaker_mask)
        trimmed = attention(
            x, text_mask[:, :keep], freqs, (k[:, :keep], v[:, :keep]), kv_speaker, speaker_mask
        )
        if not mx.array_equal(full, trimmed).item():
            return False
    return True


def find_silence_point(
    latent: mx.array,
    window_size: int = SILENCE_WINDOW,
    std_threshold: float = SILENCE_STD,
    mean_threshold: float = SILENCE_MEAN,
) -> int:
    """mlx-audio の _find_silence_point と同じ答えを返す。

    元は窓ごとに float() で GPU と同期するので、長い文で数十ミリ秒かかる。全部の窓を numpy で
    まとめて測り、明らかに外れる窓は飛ばし、残りだけを元と同じ式（MLX の float32）で順に確かめる。
    """
    maybe, _ = _silence_masks(latent, window_size, std_threshold, mean_threshold)
    candidates = np.flatnonzero(maybe)
    if candidates.size:
        padded = mx.concatenate(
            [latent, mx.zeros((window_size, latent.shape[-1]), dtype=latent.dtype)], axis=0
        )
        for i in candidates:
            window = padded[i : i + window_size]
            if float(window.std()) < std_threshold and abs(float(window.mean())) < mean_threshold:
                return int(i)
    return int(latent.shape[0])


def silence_upper_bound(latent: mx.array) -> int | None:
    """find_silence_point の答え以上であることが確かな位置。None は「generate() は切り捨てない
    かもしれない」で、そのときは全部を解く。答えそのものは generate() が後で求める。
    """
    maybe, sure = _silence_masks(latent, SILENCE_WINDOW, SILENCE_STD, SILENCE_MEAN)
    # 先頭の窓が無音なら generate() は切り捨てずに全部を使う
    if maybe[:1].any() or not sure.any():
        return None
    return int(np.argmax(sure))


def _silence_masks(
    latent: mx.array, window_size: int, std_threshold: float, mean_threshold: float
) -> tuple[np.ndarray, np.ndarray]:
    """各位置から始まる窓が、無音かもしれないか（maybe）と、確かに無音か（sure）。

    末尾をゼロで埋めた窓の平均と標準偏差を、累積和の差で float64 で出す。MLX（float32）との
    測り方の差は _SILENCE_MARGIN よりずっと小さいので、sure は元の式でも必ず無音になる。
    """
    values = np.asarray(latent, dtype=np.float64)
    frames, dim = values.shape
    count = window_size * dim
    # 埋めたゼロの行は和に効かないので、範囲の端を frames で止めれば埋めずに済む
    ends = np.minimum(np.arange(frames) + window_size, frames)
    sums = np.concatenate([[0.0], np.cumsum(values.sum(axis=1))])
    squares = np.concatenate([[0.0], np.cumsum(np.einsum("ij,ij->i", values, values))])
    mean = (sums[ends] - sums[:frames]) / count
    mean_sq = (squares[ends] - squares[:frames]) / count
    std = np.sqrt(np.maximum(mean_sq - mean * mean, 0.0))
    abs_mean = np.abs(mean)
    maybe = (std < std_threshold + _SILENCE_MARGIN) & (abs_mean < mean_threshold + _SILENCE_MARGIN)
    sure = (std < std_threshold - _SILENCE_MARGIN) & (abs_mean < mean_threshold - _SILENCE_MARGIN)
    return maybe, sure


# --- DACVAE のデコーダー ---------------------------------------------------------------


def _speed_up_encoder(encoder, codec) -> None:
    """参照音声の符号化でも重み正規化を使い回し、Snake を1つのカーネルで実行する。"""
    for _, module in encoder.named_modules():
        _swap_snake(module, codec)
        _freeze_weight(module, codec)


def _speed_up_decoder(decoder, codec) -> None:
    # 透かしの経路（upsample_group / downsample_group）はデコードで通らないので触らない
    for block in decoder.blocks:
        _swap_snake(block.block_0, codec)
        # 行列積に置き換える層は並べ替えた重みだけを持つ（正規化した重みを別に取っておかない）
        if _is_plain_upsample(block.block_1):
            _to_matmul_transpose(block.block_1)
        else:
            _freeze_weight(block.block_1, codec)
        for unit in (block.block_4, block.block_5, block.block_8):
            _swap_snake(unit.act1, codec)
            _swap_snake(unit.act2, codec)
            _freeze_weight(unit.conv1, codec)
            _freeze_weight(unit.conv2, codec)
        object.__setattr__(
            block, "_residuals", _compile_residuals(block.block_4, block.block_5, block.block_8)
        )
        block.__class__ = _subclass(type(block), _FusedDecoderBlock)
    _freeze_weight(decoder.conv_in, codec)
    _swap_snake(decoder.snake_out, codec)
    _freeze_weight(decoder.conv_out, codec)


def _compile_residuals(first, second, third):
    # 残差ブロックは長さを変えない。末尾の短いチャンクにも同じ計算を使える。
    return mx.compile(lambda x: third(second(first(x))), shapeless=True)


class _FusedDecoderBlock:
    block_0: nn.Module
    block_1: nn.Module
    _residuals: Callable[[mx.array], mx.array]

    def __call__(self, x: mx.array) -> mx.array:
        return self._residuals(self.block_1(self.block_0(x)))


def _freeze_weight(module, codec) -> None:
    """重み正規化した重みを1回だけ作り、以後はそれを返す。式は元の _get_weight / __call__ と同じ。"""
    if isinstance(module, (codec.WNConv1d, codec.WNConvTranspose1d)):
        if not module.use_weight_norm:
            return
        weight = module._get_weight()
        mx.eval(weight)
        object.__setattr__(module, "_get_weight", lambda: weight)
    elif isinstance(module, codec.QuantizerOutProj):
        weight = module.weight_g * module.weight_v / codec.normalize_weight(module.weight_v)
        mx.eval(weight)
        object.__setattr__(module, "_frozen_weight", weight)
        module.__class__ = _subclass(type(module), _FrozenProj)


def _is_plain_upsample(module) -> bool:
    return (
        module.pad_mode == "none"
        and module.dilation == 1
        and module.kernel_size == 2 * module.stride
        and module.padding == (module.stride + 1) // 2
    )


def _to_matmul_transpose(module) -> None:
    """転置畳み込み（kernel = 2 * stride）を、ずらした入力を横に並べた行列積に置き換える。

    出力の stride 個ずつの塊 j は x[j] @ W[:, :s] と x[j-1] @ W[:, s:] の和になる。
    [x[j], x[j-1]] を並べて1回の行列積で求め、元と同じだけ両端を削る。
    """
    weight = module._get_weight()  # (C_out, 2s, C_in)
    stride = module.stride
    c_out, _, c_in = weight.shape

    def taps(part):
        return mx.transpose(part, (2, 1, 0)).reshape(c_in, stride * c_out)

    stacked = mx.concatenate([taps(weight[:, :stride]), taps(weight[:, stride:])], axis=0)
    mx.eval(stacked)
    object.__setattr__(module, "_stacked_weight", stacked)
    module.__class__ = _subclass(type(module), _MatmulTranspose)


class _MatmulTranspose:
    stride: int
    padding: int
    bias: mx.array | None
    _stacked_weight: mx.array

    def __call__(self, x: mx.array) -> mx.array:
        batch, frames, _ = x.shape
        stride = self.stride
        pairs = mx.concatenate(
            [mx.pad(x, [(0, 0), (0, 1), (0, 0)]), mx.pad(x, [(0, 0), (1, 0), (0, 0)])], axis=-1
        )
        y = (pairs @ self._stacked_weight).reshape(batch, (frames + 1) * stride, -1)
        y = y[:, self.padding : (frames + 1) * stride - self.padding]
        if self.bias is not None:
            y = y + self.bias
        return y


class _FrozenProj:
    bias: mx.array
    _frozen_weight: mx.array

    def __call__(self, x: mx.array) -> mx.array:
        return mx.conv1d(x, self._frozen_weight, stride=1, padding=0) + self.bias


def _swap_snake(module, codec) -> None:
    if isinstance(module, codec.Snake1d):
        object.__setattr__(module, "_snake", _fused_snake(codec.snake))
        module.__class__ = _subclass(type(module), _FusedSnake)


@functools.cache
def _fused_snake(snake):
    return mx.compile(snake, shapeless=True)


class _FusedSnake:
    alpha: mx.array
    _snake: Callable[[mx.array, mx.array], mx.array]

    def __call__(self, x: mx.array) -> mx.array:
        return self._snake(x, self.alpha)


_SUBCLASSES: dict[tuple[type, type], type] = {}


def _subclass(base: type, mixin: type) -> type:
    """インスタンスの __call__ だけを差し替えるための子クラス（__call__ はクラスから引かれる）。"""
    key = (base, mixin)
    if key not in _SUBCLASSES:
        _SUBCLASSES[key] = type(f"{mixin.__name__.lstrip('_')}{base.__name__}", (mixin, base), {})
    return _SUBCLASSES[key]


def _decode_chunked(self, encoded_frames: mx.array, chunk_size: int, overlap: int = 4) -> mx.array:
    """mlx-audio の DACVAE._decode_chunked と同じ切り方・つなぎ方で解く。

    違うのは、チャンクの間で GPU のキャッシュを捨てないことと、無音として切り捨てられる
    位置より先のチャンクを解かないこと。打ち切ったチャンクの末尾（次のチャンクと重ねる所）は
    元と値が違うが、そこは generate() が必ず切り捨てる位置より後ろにある。

    つなぐのは最後にまとめてではなく、チャンクを解くたびに行う（計算は同じ）。前のチャンクと
    重ねた所までは値が確定するので、聞き手（streaming）がいれば解けた順に渡す。
    """
    _, _, total_frames = encoded_frames.shape
    latent = mx.transpose(encoded_frames[0], (1, 0))
    cut = silence_upper_bound(latent)
    stop = total_frames if cut is None else cut
    emit = _emitter(self, latent)

    encoded_frames = mx.transpose(encoded_frames, (0, 2, 1))
    overlap_samples = overlap * self.hop_length
    fade_in = mx.linspace(0.0, 1.0, overlap_samples).reshape(1, -1, 1)
    fade_out = mx.linspace(1.0, 0.0, overlap_samples).reshape(1, -1, 1)

    parts = []
    # 前のチャンクの末尾。次のチャンクの頭と重ねるまで値が決まらない
    tail = None
    start = 0
    while True:
        end = min(start + chunk_size, total_frames)
        out = self._decode_frames(encoded_frames[:, start:end, :])
        mx.eval(out)
        start = end - overlap
        last = end >= total_frames or start >= stop

        settled = []
        if tail is not None:
            settled.append(tail + out[:, :overlap_samples, :] * fade_in)
            out = out[:, overlap_samples:, :]
        if last:
            settled.append(out)
        else:
            keep = out.shape[1] - overlap_samples
            settled.append(out[:, :keep, :])
            tail = out[:, keep:, :] * fade_out
        parts += settled
        if emit is not None:
            emit(settled)
        if last:
            break

    return parts[0] if len(parts) == 1 else mx.concatenate(parts, axis=1)


# 解けた波形の受け取り手。(波形, このあと届くサンプル数) で、解けた順に呼ばれる
DecodedSink = Callable[[np.ndarray, int], None]
# 受け取り手を置く DACVAE の属性。合成の間だけ立てる
_SINK = "_pairvoice_decoded_sink"


@contextmanager
def streaming(model, sink: DecodedSink) -> Generator[None]:
    """この中の generate() は、返す波形と同じものを、解けた順に sink にも渡す。

    差し替え（install）が入っていないモデルでは sink は呼ばれない。
    """
    dac = getattr(model, "dacvae", None)
    if dac is None:
        yield
        return
    object.__setattr__(dac, _SINK, sink)
    try:
        yield
    finally:
        object.__setattr__(dac, _SINK, None)


def _emitter(dac, latent: mx.array) -> Callable[[list[mx.array]], None] | None:
    """確定した波形を聞き手に渡す関数。聞き手がいなければ None。

    渡すのは generate() が残す範囲（見積もった長さと、無音として切る位置の手前）だけ。
    切る位置は潜在表現で決まるので、解く前に全体の長さが分かる。
    """
    sink = getattr(dac, _SINK, None)
    if sink is None:
        return None
    frames = int(latent.shape[0])
    silence = find_silence_point(latent)
    # 先頭の窓が無音なら generate() は切り捨てずに全部を使う
    remaining = (min(frames, silence) if silence > 0 else frames) * dac.hop_length

    def emit(parts: list[mx.array]) -> None:
        nonlocal remaining
        if remaining <= 0:
            return
        wave = np.concatenate([np.asarray(part[0, :, 0], dtype=np.float32) for part in parts])
        wave = wave[:remaining]
        remaining -= len(wave)
        sink(wave, remaining)

    return emit
