"""DeNA の重みはテストに載せず、出力の選び方と合成に入る条件を確かめる。"""

from types import SimpleNamespace

import huggingface_hub
import mlx.core as mx
import numpy as np
import pytest

from pairvoice.config import PDD_4STEP, TTSConfig
from pairvoice.pdd import _sample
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
        project_context=lambda cond: {},
        velocity=velocity,
    )
    cond = SimpleNamespace(context_mask=lambda: None, target_start=0)
    actual = _sample(dit, cond, frames=3, steps=steps, seed=7)

    # DeNA の 128 区間の時刻列を等間隔で間引いたもの。
    grid = np.cos(np.arange(129) * np.pi / 256).astype(np.float32)[:: 128 // steps]
    grid[-1] = 0
    np.testing.assert_array_equal(times, grid[:-1])
    expected = np.asarray(mx.random.normal((1, 3, 2), key=mx.random.key(7)))
    for i, delta in enumerate(np.diff(grid)):
        np.testing.assert_allclose(inputs[i], expected, atol=1e-6)
        expected = expected + delta * heads[i]
    np.testing.assert_allclose(actual, expected, atol=1e-6)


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
