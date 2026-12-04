"""Integer money helpers. All amounts are minor units (int); percentages are basis points."""


def pct_of(amount: int, bp: int) -> int:
    """bp basis points of amount, rounded half-up. The engine's only rounding step."""
    if amount < 0 or bp < 0:
        raise ValueError("pct_of expects non-negative inputs")
    return (amount * bp + 5000) // 10000


def spread(total: int, weights: list[int]) -> list[int]:
    """Split `total` across `weights` proportionally so the parts sum exactly to `total`.

    Largest-remainder method: everyone gets floor(total * w / W); the leftover units go to
    the largest fractional remainders, ties broken towards the LAST index.
    spread(1000, [1000, 1000, 1000]) == [333, 333, 334].
    """
    if total < 0 or any(w < 0 for w in weights):
        raise ValueError("spread expects non-negative inputs")
    weight_sum = sum(weights)
    if weight_sum == 0:
        if total != 0:
            raise ValueError("cannot spread a non-zero total over zero weight")
        return [0] * len(weights)
    base = [total * w // weight_sum for w in weights]
    # fractional remainder numerators (comparable since they share denominator weight_sum)
    rems = [total * w % weight_sum for w in weights]
    leftover = total - sum(base)
    order = sorted(range(len(weights)), key=lambda i: (-rems[i], -i))
    for i in order[:leftover]:
        base[i] += 1
    return base
