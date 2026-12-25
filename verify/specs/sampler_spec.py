"""蒸留版の段数は設定やスタイルで上書きできず、種と長さは指定どおりに使う。"""

from pathlib import Path

from pairvoice.config import SamplerConfig, TTSConfig


def distilled_sampler(steps: int, requested: int, seed: int, override_seed: int | None) -> bool:
    """
    pre: steps == 2 or steps == 4
    post: __return__
    """
    config = TTSConfig(
        model=f"dena-ai/Irodori-TTS-v5-Small-PDD-{2 if steps == 2 else 4}step",
        output_dir=Path("generations"),
        sampler=SamplerConfig(rng_seed=seed, duration_scale=1.2),
    )
    override = {"num_steps": requested, "cfg_scale_text": 3, "seconds": 2}
    if override_seed is not None:
        override["rng_seed"] = override_seed
    return config.sampler_values(override) == {
        "num_steps": steps,
        "duration_scale": 1.2,
        "seconds": 2,
        "rng_seed": seed if override_seed is None else override_seed,
    }
