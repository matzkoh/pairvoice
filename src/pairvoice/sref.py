"""Plat の Irodori-TTS v5 Sref。声の seed から話者の表現を作る。

https://huggingface.co/spaces/p1atdev/Irodori-TTS-v5-Small-Sref-Demo
デモの既定（GMM、温度 1）の乱数列と計算精度に合わせる。読み上げの乱数とは独立。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import numpy as np
from scipy.special import expit

from . import ckpt

# 保存した seed から後日同じ声を作れるよう、分布とデコーダを一緒に固定する。
_REVISION = "137482436bec07436cd1eded85df8355e448b8ea"
_PRIOR = "weights/P2_gmm.npz"
_DECODER = "weights/decoder_only.pt"
_SHA256 = {
    _PRIOR: "a64e7e17a36fdf3a73069c9bb9ee4c433d11c7a4c7d0c317599e805813d3f2aa",
    _DECODER: "df5ea362d40400c4462eca808f98677b499442d38b3dc1052be4ac0bd1728ba2",
}


class Unsupported(Exception):
    """Sref の話者の表現を受け取れないモデル。"""


class Backend:
    name = "sref"
    model = "p1atdev/Irodori-TTS-v5-Small-Sref-Demo"

    def __init__(self) -> None:
        self._weights: dict[str, np.ndarray] = {}
        self._prior: dict[str, np.ndarray] = {}

    def configure(self, config) -> None:
        pass

    def preflight(self) -> str | None:
        return None

    def _path(self, filename: str, *, local: bool = True) -> Path:
        from huggingface_hub import hf_hub_download

        return Path(
            hf_hub_download(
                self.model, filename, repo_type="space", revision=_REVISION, local_files_only=local
            )
        )

    def is_downloaded(self) -> bool:
        from huggingface_hub.errors import LocalEntryNotFoundError

        try:
            return all(self._path(name).is_file() for name in _SHA256)
        except LocalEntryNotFoundError:
            return False

    def download(self) -> None:
        for name in _SHA256:
            self._path(name, local=False)

    def load(self) -> None:
        for name, digest in _SHA256.items():
            with self._path(name).open("rb") as file:
                if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                    raise ValueError(f"Sref の {name} が配布元と一致しません")
        with np.load(self._path(_PRIOR), allow_pickle=False) as prior:
            self._prior = dict(prior)
        self._weights = ckpt.load(self._path(_DECODER))

    def generate(self, seed: int) -> np.ndarray:
        return decode(seed, self._prior, self._weights)

    def unload(self) -> None:
        self._weights.clear()
        self._prior.clear()


def decode(seed: int, prior: dict[str, np.ndarray], weights: dict[str, np.ndarray]) -> np.ndarray:
    """声の高さを4帯域から等確率で選び、その帯域の分布から64次元の声を引く。"""
    rng = np.random.default_rng(seed)
    band = rng.integers(int(prior["num_bands"]))
    probs = prior[f"weights_{band}"].astype(np.float64)
    component = rng.choice(len(probs), p=probs / probs.sum())
    mean = prior[f"means_{band}"][component]
    std = prior[f"stds_{band}"][component]
    x = (mean + rng.standard_normal(mean.size) * std).astype(np.float32)

    # Linear、LayerNorm、SiLU を2回通し、話者トークンごとの大きさをそろえる。
    for i in (1, 2):
        x = weights[f"fc{i}.weight"] @ x + weights[f"fc{i}.bias"]
        x = (x - x.mean()) / np.sqrt(x.var() + 1e-5)
        x = x * weights[f"ln{i}.weight"] + weights[f"ln{i}.bias"]
        x = x * expit(x)
    anchor = weights["mean_anchor"]
    delta = weights["fc_out.weight"] @ x + weights["fc_out.bias"]
    raw = anchor + delta.reshape(anchor.shape)
    rms = np.sqrt(np.mean(raw**2, axis=-1, keepdims=True) + 1e-6)
    target = np.logaddexp(0, weights["rms_scale_logits"][0])
    return raw * (target / rms)
