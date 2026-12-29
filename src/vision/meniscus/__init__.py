"""Local SAM3 liquid-surface measurement for tip-down centrifuge tubes."""


def _refill_text(refill: bool) -> str:
    return "需要补液" if refill else "不需要补液"


def refill_decision(height_px: float, threshold_px: float) -> tuple[bool, str]:
    """Compare a measured height with the scaled threshold before display rounding."""
    refill = height_px < threshold_px
    return refill, _refill_text(refill)


def simulated_decision(refill: bool, *, fixed: bool = False) -> dict[str, object]:
    """Keep all selectable fields present without inventing a measured liquid level."""
    return {
        "simulated": True,
        "method": "fixed_decision" if fixed else "random_decision",
        "refill": refill,
        "sufficient": not refill,
        "result": _refill_text(refill),
        "fallback_used": False,
        "detected": False,
        "reason": None,
        "height_px": None,
        "diameter_px": None,
        "surface_y": None,
        "tip_y": None,
        "reference_height_px": None,
        "threshold_px": None,
        "prompt": None,
        "score": None,
        "tube_score": None,
        "frames_processed": 0,
        "inference_count": 0,
        "duration_seconds": 0.0,
    }
