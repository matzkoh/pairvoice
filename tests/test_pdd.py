"""DeNA の重みはテストに載せず、出力の選び方と合成に入る条件を確かめる。"""

import weakref
from types import SimpleNamespace

import huggingface_hub
import mlx.core as mx
import mlx.nn as nn
import numpy as np
import pytest
from mlx_audio.tts.models.irodori_tts import ModelConfig
from mlx_audio.tts.models.irodori_tts.config import IrodoriV5DiTConfig

from pairvoice import speedups
from pairvoice.config import PDD_4STEP, TTSConfig
from pairvoice.pdd import PddModel, _sample
from pairvoice.tts import MlxAudioBackend
from tests.test_tts import FakeModel, FakeResult, make_backend


@pytest.mark.parametrize("steps", [2, 4])
def test_each_step_uses_its_own_velocity_and_the_training_grid(steps):
    times = []
    inputs = []
    heads = np.arange(steps * 2, dtype=np.float32).reshape(steps, 2)

    def velocity(x, t, context, mask, start, latent_mask):
        times.append(t.item())
        inputs.append(np.asarray(x))
        return mx.broadcast_to(mx.array(heads.ravel()), (1, 3, steps * 2))

    dit = SimpleNamespace(
        cfg=SimpleNamespace(latent_dim=2),
        dtype=mx.float32,
        velocity=velocity,
    )
    cond = SimpleNamespace(context_mask=lambda: None, target_start=0)
    actual = _sample(dit, cond, {}, frames=3, steps=steps, seed=7)

    # DeNA の 128 区間の時刻列を等間隔で間引いたもの。
    grid = np.cos(np.arange(129) * np.pi / 256).astype(np.float32)[:: 128 // steps]
    grid[-1] = 0
    np.testing.assert_array_equal(times, grid[:-1])
    expected = np.asarray(mx.random.normal((1, 3, 2), key=mx.random.key(7)))
    for i, delta in enumerate(np.diff(grid)):
        np.testing.assert_allclose(inputs[i], expected, atol=1e-6)
        expected = expected + delta * heads[i]
    np.testing.assert_allclose(actual, expected, atol=1e-6)


def tiny_pdd():
    mx.random.seed(3)
    dit = IrodoriV5DiTConfig(
        model_dim=64,
        num_layers=1,
        num_heads=2,
        text_encoder_config={
            "vocab_size": 16,
            "hidden_size": 32,
            "intermediate_size": 64,
            "num_hidden_layers": 1,
            "num_attention_heads": 2,
        },
        text_dim=32,
        caption_dim=32,
        speaker_dim=32,
        speaker_layers=1,
        speaker_heads=2,
        prefix_dim=32,
        prefix_layers=1,
        prefix_heads=2,
        timestep_embed_dim=32,
        adaln_rank=8,
        use_duration_predictor=False,
    )
    model = PddModel(ModelConfig(model_version=5, dit=dit))
    model.model.out_proj = nn.Linear(dit.model_dim, 4 * dit.latent_dim)
    model.set_dtype(mx.float16)
    model._tokenizer = SimpleNamespace(
        pad_token_id=0, bos_token_id=1, encode=lambda s, **kw: [len(s)]
    )
    return model


def test_cached_timesteps_do_not_keep_the_model_alive():
    model = tiny_pdd()
    ref = weakref.ref(model.model)
    speedups._prepare_diffusion_blocks(model.model)
    del model
    assert ref() is None


def test_sref_supplies_its_own_summary_token_even_when_switching_voices():
    model = tiny_pdd()
    ids = mx.array([[1, 2]])
    speaker = mx.random.normal((1, 32, 32))
    for ready in (False, True, True, False):
        cond, _ = model._conditions(
            ids, mx.ones_like(ids, dtype=mx.bool_), "", speaker, with_summary=ready
        )
        # 録音の先頭には平均が要る。Sref は学習した先頭を含めて32トークン。
        expected = (
            speaker if ready else mx.concatenate([speaker.mean(1, keepdims=True), speaker], axis=1)
        )
        assert cond.speaker_mask.shape == expected.shape[:2]
        np.testing.assert_allclose(cond.speaker, expected, atol=0.002)


def test_cached_conditions_and_timesteps_match_fresh_ones():
    # 本文・話者・話し方を別々に替えて、全段の結果を比べる。
    model = tiny_pdd()
    one = mx.random.normal((1, 5, model.model.cfg.speaker_dim))
    two = mx.random.normal((1, 7, model.model.cfg.speaker_dim))
    cases = [
        ("声", None),
        ("声", None),
        ("声", one),
        ("声", one),
        ("声", two),
        ("別の声", two),
        ("別の声", None),
    ]

    def run(i, caption, speaker):
        ids = mx.arange(1, i + 3)[None]
        cond, context = model._conditions(ids, mx.ones(ids.shape, mx.bool_), caption, speaker)
        return _sample(model.model, cond, context, frames=i + 8, steps=4, seed=i)

    expected = []
    for i, case in enumerate(cases):
        model._previous = None
        expected.append(run(i, *case))
    mx.eval(expected)
    model._previous = None
    speedups._prepare_diffusion_blocks(model.model)
    for i, case in enumerate(cases):
        np.testing.assert_array_equal(run(i, *case), expected[i])


def test_download_requires_both_tokenizer_and_codec(monkeypatch, tmp_path):
    downloaded = {}

    def snapshot(repo, *, local_files_only=False, allow_patterns):
        directory = tmp_path / repo
        if not local_files_only:
            downloaded[repo] = allow_patterns
            for name in allow_patterns:
                path = directory / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
        return str(directory)

    monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot)
    backend = MlxAudioBackend(TTSConfig(output_dir=tmp_path / "generations"))
    assert not backend.is_downloaded()
    backend.download()
    assert backend.is_downloaded()
    assert set(downloaded.pop(PDD_4STEP)) == {
        "model.safetensors",
        "tokenizer/tokenizer.json",
        "tokenizer/tokenizer_config.json",
    }
    (codec,) = downloaded
    assert set(downloaded[codec]) == {"dacvae/config.json", "dacvae/model.safetensors"}
    (tmp_path / codec / "dacvae/model.safetensors").unlink()
    assert not backend.is_downloaded()
    downloaded.clear()
    backend.download()
    assert list(downloaded) == [codec]
    (tmp_path / PDD_4STEP / "tokenizer/tokenizer.json").unlink()
    assert not backend.is_downloaded()


def test_tagged_text_keeps_tags_intact_and_skips_v4_lead(tmp_path, monkeypatch):
    config = TTSConfig(output_dir=tmp_path / "generations", split_sentences=True)
    model = FakeModel(FakeResult(np.ones(4800, dtype=np.float32)))
    backend = make_backend(config, model, tmp_path, monkeypatch)
    monkeypatch.setattr(backend, "_profile_for", lambda profile_id: None)
    (tmp_path / "dict.tsv").write_text("slow\tスロー\t\npause\tポーズ\t\nAPI\tエーピーアイ\t\n")

    list(backend.speak_sentences("[pause]<slow>APIです。</slow>slow。"))

    assert len(model.calls) == 1
    assert model.calls[0]["text"] == "[pause]<slow>エーピーアイです。</slow>スロー。"
    assert not model.calls[0]["lead"]


@pytest.mark.parametrize("steps", [2, 4])
def test_design_and_clone_use_the_fixed_sampler_and_cached_speaker(steps, tmp_path, monkeypatch):
    config = TTSConfig(
        output_dir=tmp_path / "generations", model=f"dena-ai/Irodori-TTS-v5-Small-PDD-{steps}step"
    )
    model = FakeModel(FakeResult(np.ones(4800, dtype=np.float32)))
    backend = make_backend(config, model, tmp_path, monkeypatch)
    state = mx.ones((1, 2, 768))
    monkeypatch.setattr(backend, "_reference_state", lambda path: state)

    backend.speak(
        "テスト", caption="穏やかに。", sampler={"num_steps": 80, "cfg_min_t": 0.5, "rng_seed": 9}
    )

    anchor, spoken = model.calls
    assert anchor["speaker"] is None
    assert anchor["caption"] == config.profile.caption
    assert spoken["speaker"] is state
    assert spoken["caption"] == "穏やかに。"
    assert spoken["num_steps"] == steps
    assert spoken["rng_seed"] == 9
    assert "cfg_min_t" not in spoken
    assert "t_schedule_mode" not in spoken
    assert backend.can_unmuffle
