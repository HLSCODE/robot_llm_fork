"""Local SAM3 liquid-surface measurement for tip-down centrifuge tubes."""


def refill_decision(height_px: float, threshold_px: float) -> tuple[bool, str]:
    """Compare a measured height with the scaled threshold before display rounding."""
    refill = height_px < threshold_px
    return refill, "需要补液" if refill else "不需要补液"
