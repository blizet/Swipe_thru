"""The take-profit is the percent the screen prints beside it."""
from __future__ import annotations

import pytest

from orchestrator.loop.state import target_from_estimate


@pytest.mark.parametrize(
    "estimate, target",
    [
        (None, None),
        (0.62, 0.62),
        # The screen shows Math.round(p * 100). On the float product 0.285 is
        # 28.4999..., so it prints 28% and the target is 0.28, not 0.29.
        (0.285, 0.28),
        (0.295, 0.30),
        (0.455, 0.46),
        (0.999, 0.99),
    ],
)
def test_the_target_is_the_estimate_as_the_screen_rounds_it(estimate, target) -> None:
    assert target_from_estimate(estimate) == target
