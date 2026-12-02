"""要約バックエンド。読み上げごとに変わる本文の手前まで、指示の計算結果を使い回す。"""

from __future__ import annotations

import logging
from collections import OrderedDict
from copy import deepcopy

import mlx.core as mx
from mlx_lm import generate as mlx_generate
from mlx_lm import load as mlx_load
from mlx_lm.models.cache import make_prompt_cache

from . import hub
from .config import LLMConfig

_log = logging.getLogger(__name__)

# 長い指示の先頭だけを控え、声やプロンプトを何度切り替えても常駐メモリを増やさない。
_MAX_PREFIX_TOKENS = 2048
_MAX_PREFIX_BYTES = 128 * 1024**2


def _instruction_prefix(tokens: list[int], empty: list[int]) -> tuple[int, ...]:
    # 本文との境目でトークンの切れ目が変わることがある。次の語を予測するため、
    # 空の本文とすべて一致しても、最後のトークンは generate に渡す。
    limit = min(max(len(tokens) - 1, 0), len(empty), _MAX_PREFIX_TOKENS)
    end = next((i for i in range(limit) if tokens[i] != empty[i]), limit)
    return tuple(tokens[:end])


class MlxLmBackend:
    name = "llm"

    def __init__(self, config: LLMConfig) -> None:
        self._config = config
        self.model = config.model
        self._model = None
        self._tokenizer = None
        self._prefixes: OrderedDict[tuple[int, ...], tuple[list, int]] = OrderedDict()

    def configure(self, config: LLMConfig) -> None:
        """読み直した設定を当てる。モデル名は変わらない（変わるなら再起動する）。"""
        self._config = config

    def preflight(self) -> str | None:
        return None

    def is_downloaded(self) -> bool:
        return hub.is_downloaded(self.model)

    def download(self) -> None:
        hub.download(self.model)

    def _load_model(self):
        return mlx_load(self.model)

    def load(self) -> None:
        self._model, self._tokenizer = self._load_model()
        self._prefixes.clear()

    def unload(self) -> None:
        self._prefixes.clear()
        self._model = None
        self._tokenizer = None
        mx.clear_cache()

    def generate(self, system: str, prompt: str, max_tokens: int | None = None) -> str:
        model, tokenizer = self._require_loaded()
        rendered = self._render(system, prompt)
        options = {}
        if isinstance(rendered, list) and system and len(rendered) > 1:
            rendered, cache = self._reuse_instructions(model, system, rendered)
            if cache is not None:
                options["prompt_cache"] = cache
        text = mlx_generate(
            model,
            tokenizer,
            prompt=rendered,
            max_tokens=self._config.max_tokens if max_tokens is None else max_tokens,
            verbose=False,
            **options,
        )
        return text.strip()

    def _reuse_instructions(self, model, system: str, tokens: list[int]):
        try:
            empty = self._render(system, "")
        except Exception:
            # 空の本文を受け付けないテンプレートでも、通常の生成はできる。
            return tokens, None
        prefix = _instruction_prefix(tokens, empty) if isinstance(empty, list) else ()
        if not prefix:
            return tokens, None
        remaining = tokens[len(prefix) :]
        if prefix in self._prefixes:
            self._prefixes.move_to_end(prefix)
            return remaining, deepcopy(self._prefixes[prefix][0])

        cache = make_prompt_cache(model)
        model(mx.array(prefix)[None], cache=cache)
        mx.eval([layer.state for layer in cache])
        size = sum(layer.nbytes for layer in cache)
        if size <= _MAX_PREFIX_BYTES:
            while self._prefixes and (
                len(self._prefixes) >= 4
                or sum(n for _, n in self._prefixes.values()) + size > _MAX_PREFIX_BYTES
            ):
                self._prefixes.popitem(last=False)
            # generate は渡したキャッシュに本文と生成した語を追記する。
            self._prefixes[prefix] = deepcopy(cache), size
        return remaining, cache

    def _require_loaded(self):
        if self._model is None or self._tokenizer is None:
            raise RuntimeError("llm backend is not loaded")
        return self._model, self._tokenizer

    def _render(self, system: str, prompt: str) -> str | list[int]:
        """system ロールを受け付けないテンプレートのために連結版へ退避する。

        enable_thinking=False は両方の経路で必須。既定では思考モデルが読み上げ用
        要約の前に英語の chain-of-thought を出力してしまい、それがそのまま
        read-aloud フックで音声として読み上げられる（フックの日本語判定はユーザー
        入力を引用した思考ブロックにも一致してしまうため見逃せない）。
        """
        _, tokenizer = self._require_loaded()
        try:
            return tokenizer.apply_chat_template(
                [
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                add_generation_prompt=True,
                enable_thinking=False,
            )
        except Exception as error:
            _log.warning(
                "chat template rejected the system role; falling back to concatenation: %s",
                error,
            )
            return tokenizer.apply_chat_template(
                [{"role": "user", "content": f"{system}\n\n{prompt}"}],
                add_generation_prompt=True,
                enable_thinking=False,
            )
