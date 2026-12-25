import numpy as np
import pytest

from pairvoice import sref
from pairvoice.config import PDD_STEPS, TTSConfig
from pairvoice.tts import MlxAudioBackend
from tests.test_server import build
from tests.test_tts import FakeModel, FakeResult


def test_gmm_seed_and_decoder_match_reference():
    # 小さな重みで配布元の PyTorch 版と比較する。実モデルの取得は不要。
    prior = {"num_bands": np.array(4)}
    for b in range(4):
        prior[f"weights_{b}"] = np.array([0.25, 0.75], np.float32)
        prior[f"means_{b}"] = np.array([[b, 0, -b], [-b, b, 0]], np.float32)
        prior[f"stds_{b}"] = np.full((2, 3), 0.4, np.float32)
    weights = {
        "mean_anchor": np.array([[0.1, 0.2], [0.3, 0.4]], np.float32),
        "rms_scale_logits": np.array([[[0.2], [-0.4]]], np.float32),
        "fc_out.weight": np.array([[1, 2, 1], [0, 1, -0.5], [-1, 0, 1], [0, -1, 1]], np.float32),
        "fc_out.bias": np.zeros(4, np.float32),
    }
    for i in (1, 2):
        weights[f"fc{i}.weight"] = np.eye(3, dtype=np.float32)
        weights[f"fc{i}.bias"] = np.zeros(3, np.float32)
        weights[f"ln{i}.weight"] = np.ones(3, np.float32)
        weights[f"ln{i}.bias"] = np.zeros(3, np.float32)
    for seed, expected in (
        (0, [[0.9041901, 0.6756413], [0.27775335, -0.67023975]]),
        (9001, [[0.8979041, 0.68397295], [0.21652158, -0.69244975]]),
    ):
        actual = sref.decode(seed, prior, weights)
        assert actual.dtype == np.float32
        np.testing.assert_allclose(actual, expected, atol=1e-6)


def test_backend_only_loads_verified_files_from_the_pinned_space(tmp_path, monkeypatch):
    from huggingface_hub.errors import LocalEntryNotFoundError

    def fetch(repo_id, filename, *, repo_type, revision, local_files_only):
        assert repo_id == sref.Backend.model
        assert repo_type == "space"
        assert revision == sref._REVISION
        path = tmp_path / filename
        if not local_files_only:
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(b"broken")
        if not path.exists():
            raise LocalEntryNotFoundError("missing")
        return path

    monkeypatch.setattr("huggingface_hub.hf_hub_download", fetch)
    backend = sref.Backend()
    assert not backend.is_downloaded()
    backend.download()
    assert backend.is_downloaded()
    with pytest.raises(ValueError, match="配布元と一致しません"):
        backend.load()


@pytest.fixture(params=list(PDD_STEPS))
def studio(tmp_path, monkeypatch, request):
    class RecordingModel(FakeModel):
        def generate(self, text, **kwargs):
            # 混ぜた話者の遅延計算も、合成を担当する MLX のスレッドで終わらせる。
            kwargs["speaker"] = np.asarray(kwargs["speaker"])
            return super().generate(text, **kwargs)

    model = request.param
    tts = MlxAudioBackend(TTSConfig(model=model, output_dir=tmp_path / "generations"))
    synth = RecordingModel(FakeResult(np.ones(4800, np.float32)))
    monkeypatch.setattr(tts, "is_downloaded", lambda: True)
    monkeypatch.setattr(tts, "_load_model", lambda: synth)
    _, client = build(tts=tts, data_root=tmp_path)
    monkeypatch.setattr(sref.Backend, "is_downloaded", lambda self: True)
    monkeypatch.setattr(sref.Backend, "load", lambda self: None)
    monkeypatch.setattr(
        sref.Backend, "generate", lambda self, seed: np.full((32, 768), seed, np.float32)
    )
    return client, synth, model


def test_preview_uses_voice_seed_independently_of_sampler_and_active_voice(studio):
    client, synth, _ = studio
    assert client.get("/health").json()["sref"]["state"] == "unloaded"
    for seed in (0, 777):
        response = client.post(
            "/synthesize",
            json={
                "text": "テスト",
                "sref_seed": seed,
                "sampler": {"rng_seed": 42},
            },
        )
        assert response.status_code == 200, response.text
        call = synth.calls[-1]
        assert call["caption"] == ""
        assert call["rng_seed"] == 42
        assert call["with_summary"]
        np.testing.assert_array_equal(call["speaker"], np.full((1, 32, 768), seed))
    assert client.get("/profiles").json()["items"] == []
    assert client.get("/health").json()["sref"]["state"] == "loaded"


def test_save_retains_exact_voice_and_seed_without_changing_active_profile(studio, monkeypatch):
    client, synth, model = studio
    first = client.post("/profiles/sref", json={"name": "最初", "sref_seed": 777})
    assert first.status_code == 201, first.text
    body = {"name": "保存", "sref_seed": 0, "caption": "明るく"}
    response = client.post("/profiles/sref", json=body)
    assert response.status_code == 201, response.text
    saved = response.json()
    assert saved["source"] == "sref"
    assert saved["sref_seed"] == 0
    assert saved["speaker_model"] == model
    assert client.get(f"/profiles/{saved['id']}/audio").content.startswith(b"RIFF")
    listing = client.get("/profiles").json()
    assert listing["items"][0] == saved
    assert listing["active"] == first.json()["id"]
    monkeypatch.setattr(sref.Backend, "generate", lambda *_: pytest.fail("保存した声を引き直した"))
    for voice, seed in [("最初", 777), (saved["id"], 0)]:
        assert (
            client.post("/synthesize", json={"text": "別の文", "voice": voice}).status_code == 200
        )
        call = synth.calls[-1]
        assert call["with_summary"]
        np.testing.assert_array_equal(call["speaker"], np.full((1, 32, 768), seed))
    assert synth.calls[-1]["caption"] == "明るく"


def test_mixing_sref_preserves_the_first_token_through_preview_and_save(studio):
    client, synth, _ = studio
    for name, seed in [("A", 4), ("B", 8)]:
        assert (
            client.post("/profiles/sref", json={"name": name, "sref_seed": seed}).status_code == 201
        )
    mix = [{"voice": "A", "weight": 1}, {"voice": "B", "weight": 1}]
    assert client.post("/synthesize", json={"text": "声", "mix": mix}).status_code == 200
    assert synth.calls[-1]["with_summary"]
    saved = client.post("/profiles/mix", json={"name": "混合", "voices": mix})
    assert saved.status_code == 201, saved.text
    assert client.post("/synthesize", json={"text": "声", "voice": "混合"}).status_code == 200
    assert synth.calls[-1]["with_summary"]
    np.testing.assert_array_equal(synth.calls[-1]["speaker"], np.full((1, 32, 768), 6))


def test_mix_aligns_a_recording_and_an_sref_voice(studio, monkeypatch):
    import mlx.core as mx

    client, synth, _ = studio
    assert client.post("/profiles/sref", json={"name": "A", "sref_seed": 4}).status_code == 201
    take = client.post("/synthesize", json={"text": "声", "voice": "A"}).json()
    # 参照音声の2フレームは 2, 4。先頭に平均の3を加えてから Sref の4と混ぜる。
    monkeypatch.setattr(
        MlxAudioBackend, "_speaker_state", lambda self, path: mx.array([[[2.0] * 768, [4.0] * 768]])
    )
    mix = [{"voice": "A", "weight": 1}, {"audio": take["relative_path"], "weight": 1}]
    response = client.post("/synthesize", json={"text": "声", "mix": mix})
    assert response.status_code == 200, response.text
    assert synth.calls[-1]["with_summary"]
    np.testing.assert_array_equal(synth.calls[-1]["speaker"][0, :, 0], [3.5, 3, 4])


def test_invalid_seeds_and_conflicts_never_fall_back_to_a_different_voice(tmp_path):
    _, client = build(data_root=tmp_path)
    for path, payload in [("/synthesize", {"text": "文"}), ("/profiles/sref", {"name": "声"})]:
        for value in (-1, 1_000_000_000, True, 0.5, "42"):
            assert client.post(path, json={**payload, "sref_seed": value}).status_code == 422
        response = client.post(path, json={**payload, "sref_seed": 999_999_999})
        assert response.status_code == 409
        assert response.json()["error"] == "sref_unsupported"
    for conflict in ({"design": True}, {"voice": "声"}, {"mix": [{"voice": "声", "weight": 1}]}):
        assert (
            client.post("/synthesize", json={"text": "文", "sref_seed": 0, **conflict}).status_code
            == 422
        )
