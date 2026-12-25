"""声の設計と、保存した声での読み上げの間で caption を取り違えない。"""

from typing import Any

from pairvoice.pdd import _ConditionCache


def caption_reuse(old: str, new: str, was_design: bool, design: bool) -> bool:
    """
    pre: len(old) <= 8 and len(new) <= 8
    post: __return__
    """
    # 話者の配列は毎回別のものを渡す。再利用できるのは caption の役割と内容が同じとき。
    state: Any = object()
    cached = _ConditionCache(old, None if was_design else state, state, state)
    speaker: Any = None if design else object()
    return cached.can_reuse_caption(new, speaker) == (
        ("Voice" if was_design else "Style", old) == ("Voice" if design else "Style", new)
    )
