"""要約指示の控えは、実際の入力と一致する先頭だけで、生成に必要な最後の語を含まない。"""

from pairvoice.llm import _instruction_prefix


def prefix_matches_both_inputs(tokens: list[int], empty: list[int]) -> bool:
    """
    pre: len(tokens) <= 4 and len(empty) <= 4
    post: __return__
    """
    prefix = _instruction_prefix(tokens, empty)
    n = len(prefix)
    limit = min(max(len(tokens) - 1, 0), len(empty))
    return (
        n <= limit
        and all(prefix[i] == tokens[i] == empty[i] for i in range(n))
        and (n == limit or tokens[n] != empty[n])
    )
