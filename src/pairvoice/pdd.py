"""DeNA の Irodori-TTS v5 PDD を MLX で読む。

https://huggingface.co/dena-ai/Irodori-TTS-v5-Small-PDD-4step
蒸留版はステップごとに別の出力を持ち、誘導は学習済み。本文・話者の符号化、
長さの予測と波形への復号は mlx-audio の v5 をそのまま使う。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import mlx.core as mx
import mlx.nn as nn
import numpy as np
from mlx_audio.tts.models.irodori_tts import Model, ModelConfig
from mlx_audio.tts.models.irodori_tts.config import SamplerV5Config
from mlx_audio.tts.models.irodori_tts.irodori_tts import _check_v5_options
from mlx_audio.tts.models.irodori_tts.text import encode_text_exact, normalize_text_v5
from mlx_audio.tts.models.irodori_tts.v5 import (
    ContextKV,
    IrodoriDiTV5,
    V5Conditions,
    prepend_masked_mean_token,
)


def load(path: Path, codec: Path, steps: int) -> PddModel:
    # 配布元の safetensors に設定も入っている。MLX 用の重みを別途ディスクには保存しない。
    checkpoint = mx.load(path / "model.safetensors", return_metadata=True)
    if not isinstance(checkpoint, tuple):
        raise ValueError("PDD の重みに設定がありません")
    weights, metadata = checkpoint
    dit = json.loads(metadata["config_json"])
    dit["text_encoder_config"] = json.loads(metadata["text_encoder_config_json"])
    config = ModelConfig.from_dict(
        {
            "model_version": 5,
            "dit": dit,
            "max_text_length": dit["max_text_len"],
            "max_voice_length": dit["max_voice_len"],
            "max_style_length": dit["max_style_len"],
            "ref_max_seconds": dit["ref_max_seconds"],
            "sampler": {"num_steps": steps},
            **dit["sampling"],
        }
    )
    model = PddModel(config)
    model.model.out_proj = nn.Linear(dit["model_dim"], steps * dit["latent_dim"])
    model.load_weights(list(model.sanitize(weights).items()))
    # 元の float32 の重みを変換後まで抱えない。set_dtype は整数の分類表を変えない。
    del weights, checkpoint
    model.set_dtype(mx.float16)
    model.eval()
    mx.eval(model.parameters())
    Model.post_load_hook(model, codec)
    if model.dacvae is None:
        raise RuntimeError("Irodori-TTS の音声コーデックを読み込めませんでした")
    model._model_path = path
    model._get_tokenizer()
    return model


def _sample(dit, cond, context: ContextKV, frames: int, steps: int, seed: int) -> mx.array:
    """学習時の cosine 配分で、各段の速度をその段の出力から取る。"""
    dim = dit.cfg.latent_dim
    x = mx.random.normal((1, frames, dim), key=mx.random.key(seed))
    mask = mx.ones((1, frames), dtype=mx.bool_)
    context_mask = cond.context_mask()
    times = np.cos(np.linspace(0, np.pi / 2, steps + 1)).astype(np.float32)
    times[-1] = 0
    for i in range(steps):
        t = mx.array([float(times[i])], dtype=dit.dtype)
        out = dit.velocity(x, t, context, context_mask, cond.target_start, mask)
        velocity = out.reshape(1, frames, steps, dim)[:, :, i, :]
        x = x + float(times[i + 1] - times[i]) * velocity
        # 次の段の計算を組み立てる間に、GPU でこの段を進める。
        mx.async_eval(x)
    return x


@dataclass
class _ConditionCache:
    caption: str
    speaker: mx.array | None
    cond: V5Conditions
    context: ContextKV
    with_summary: bool = False

    def can_reuse_caption(self, caption: str, speaker: mx.array | None) -> bool:
        # 同じ caption でも、声を作るときは Voice、声を使うときは Style になる。
        return self.caption == caption and (self.speaker is None) == (speaker is None)

    def can_reuse_speaker(self, speaker: mx.array | None, with_summary: bool) -> bool:
        return self.speaker is speaker and self.with_summary == with_summary


class PddModel(Model):
    model: IrodoriDiTV5
    _previous: _ConditionCache | None = None

    def encode_reference(self, waveform: mx.array) -> mx.array:
        sampler = self.config.sampler
        assert isinstance(sampler, SamplerV5Config)
        latent, mask = self._v5_encode_reference(
            [waveform],
            max_ref_seconds=self.config.ref_max_seconds,
            normalize_db=sampler.ref_normalize_db,
            ensure_max=sampler.ref_ensure_max,
        )
        state, _ = self.model.encode_speaker(latent, mask)
        # 先頭の平均は、混ぜたり畳み込んだりした後に全体から作り直す。
        return state[:, 1:]

    def _encode_conditions(self, text_ids, text_mask, caption, speaker) -> V5Conditions:
        config = self.config
        dit = config.dit
        voice, style = (caption, "") if speaker is None else ("", caption)
        voice_ids, voice_mask = self._v5_encode_caption("Voice", voice, config.max_voice_length)
        style_ids, style_mask = self._v5_encode_caption("Style", style, config.max_style_length)
        return self.model.encode_conditions(
            text_ids=text_ids,
            text_mask=text_mask,
            voice_ids=voice_ids,
            voice_mask=voice_mask,
            style_ids=style_ids,
            style_mask=style_mask,
            ref_latent=mx.zeros((1, dit.speaker_patch_size, dit.latent_dim)),
            ref_mask=mx.zeros((1, dit.speaker_patch_size), dtype=mx.bool_),
        )

    def _conditions(
        self,
        text_ids: mx.array,
        text_mask: mx.array,
        caption: str,
        speaker: mx.array | None,
        *,
        with_summary: bool = False,
    ) -> tuple[V5Conditions, ContextKV]:
        # 本文は毎回変わる。ランダムの声でも、話し方はそのまま使える。
        prev = self._previous
        if prev is not None and prev.can_reuse_caption(caption, speaker):
            cond = prev.cond.with_text(self.model.encode_text(text_ids, text_mask), text_mask)
            context = {**prev.context, "text": self.model.project_condition("text", cond.text)}
            if prev.can_reuse_speaker(speaker, with_summary):
                return cond, context
        else:
            cond = self._encode_conditions(text_ids, text_mask, caption, speaker)
            context = None

        if speaker is not None:
            state = speaker.astype(self.model.dtype)
            mask = mx.ones(state.shape[:2], mx.bool_)
            # Sref の先頭には、平均の代わりに学習したトークンが既にある。
            if not with_summary:
                state, mask = prepend_masked_mean_token(state, mask)
            cond = cond.with_speaker(state, mask)
        if context is None:
            context = self.model.project_context(cond)
        else:
            context["speaker"] = self.model.project_condition("speaker", cond.speaker)
        # 長文では各層の本文のキーと値だけで約 60 MB になる。次に使う分だけを残す。
        reusable = {name: kv for name, kv in context.items() if name != "text"}
        self._previous = _ConditionCache(caption, speaker, cond, reusable, with_summary)
        return cond, context

    def _generate_latents_v5(
        self, text: str, *, options: dict, caption=None, speaker=None, with_summary=False, **kwargs
    ):
        _check_v5_options(options, kwargs)
        config = self.config
        normalized = normalize_text_v5(text, preserve_tags=True).strip()
        if not normalized:
            raise ValueError("正規化後の読み上げ文が空です")
        text_ids, text_mask = encode_text_exact(
            normalized,
            self._get_tokenizer(),
            config.max_text_length,
            add_bos=config.dit.text_add_bos,
        )
        cond, context = self._conditions(
            text_ids, text_mask, caption or "", speaker, with_summary=with_summary
        )
        frames, samples = self._v5_target_length(
            cond=cond,
            new_ids=text_ids,
            seconds=kwargs.get("seconds"),
            duration_scale=options["duration_scale"],
            min_seconds=options["min_seconds"],
            max_seconds=config.max_clip_frames / self._frames_per_second,
        )
        latent = _sample(
            self.model, cond, context, frames, config.sampler.num_steps, kwargs.get("rng_seed", 0)
        )
        return latent, samples, text_ids.shape[1], None
