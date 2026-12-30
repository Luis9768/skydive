"""The cursor glides along a smooth path and always lands exactly on the target."""
import math

from src.executor import human_path, move_time


def test_path_starts_at_origin_and_ends_exactly_on_target() -> None:
    assert human_path(100, 100, 900, 500, 0.0, 30) == (100, 100)
    assert human_path(100, 100, 900, 500, 1.0, 30) == (900, 500)


def test_path_is_smooth_progresses_and_bows_only_a_little() -> None:
    pts = [human_path(0, 0, 1000, 0, i / 60, 40) for i in range(61)]
    xs = [p[0] for p in pts]
    assert all(b >= a for a, b in zip(xs, xs[1:]))  # never goes backwards
    assert max(abs(p[1]) for p in pts) <= 40  # gentle sideways bow, never wild
    steps = [math.dist(a, b) for a, b in zip(pts, pts[1:])]
    assert steps[0] < steps[30] and steps[-1] < steps[30]  # speeds up, then brakes


def test_duration_grows_with_distance_within_limits() -> None:
    assert move_time(5) == 0.08
    assert move_time(300) < move_time(1200) <= 0.30
