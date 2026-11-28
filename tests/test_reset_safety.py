"""Episode resets against the real simulator image.

Opt-in, because it boots the full simulator (minutes, ~3 CPUs):

    DEEPRACER_REAL_SIM=1 pytest tests/test_reset_safety.py

Honors DEEPRACER_IMAGE / DEEPRACER_BACKEND like any other run, so it doubles as
the acceptance check for a freshly built image. Nothing here is specific to a
track: set DEEPRACER_TEST_WORLD to run it on another one.
"""

import math
import os

import pytest
from deepracer.defaults import default_track_config

pytestmark = pytest.mark.skipif(
    os.environ.get("DEEPRACER_REAL_SIM") != "1",
    reason="real simulator not requested (set DEEPRACER_REAL_SIM=1)",
)

WORLD = os.environ.get("DEEPRACER_TEST_WORLD", "reInvent2019_wide")
RESETS = int(os.environ.get("DEEPRACER_TEST_RESETS", "20"))
AGENT = {
    "action_space": [
        {"steering_angle": 30, "speed": 0.6},
        {"steering_angle": 0, "speed": 0.6},
    ],
    "action_space_type": "discrete",
    "sensor": ["STEREO_CAMERAS", "LIDAR"],
}
TURN, STRAIGHT = 0, 1
# The car covers a few centimeters per step; anything larger between the reset
# and the first step means the reset reported a pose it was not at.
MAX_FIRST_STEP_TRAVEL = 0.3  # meters
MAX_START_PROGRESS = 5.0  # percent


def _resets(obstacles: int, bots: int):
    """Yield (reward params at reset, reward params after the first action)."""
    import deepracer  # noqa: F401  (registers deepracer-v0)
    import gymnasium as gym

    env = gym.make(
        "deepracer-v0",
        agent_config=AGENT,
        track_config={
            "WORLD_NAME": WORLD,
            "NUMBER_OF_OBSTACLES": str(obstacles),
            "NUMBER_OF_BOT_CARS": str(bots),
        },
    )
    try:
        for _ in range(RESETS):
            _, info = env.reset()
            start = info["reward_params"]
            _, _, terminated, truncated, info = env.step(STRAIGHT)
            yield start, info["reward_params"]
            # leave the start area so the next reset comes from somewhere else
            while not (terminated or truncated):
                _, _, terminated, truncated, _ = env.step(TURN)
    finally:
        env.close()


def _check_start(start: dict, first: dict):
    assert not first["is_crashed"], "crashed on the first action after a reset"
    travelled = math.hypot(first["x"] - start["x"], first["y"] - start["y"])
    assert travelled < MAX_FIRST_STEP_TRAVEL, "reset reported a stale car pose"
    assert 0.0 <= start["progress"] < MAX_START_PROGRESS


def test_obstacle_resets_are_safe_and_spaced():
    obstacles = 6
    spacing = float(default_track_config()["MIN_DISTANCE_BETWEEN_OBSTACLES"]) / 100.0
    layouts = set()
    for start, first in _resets(obstacles=obstacles, bots=0):
        _check_start(start, first)
        # distance of every obstacle along the track, in meters
        along = sorted(start["objects_distance"])
        assert len(along) == obstacles
        gaps = [b - a for a, b in zip(along, along[1:], strict=False)]
        # 10% slack: obstacles sit on a lane, the spacing is set on the center line
        assert min(gaps) >= 0.9 * spacing * start["track_length"]
        layouts.add(tuple(round(d, 1) for d in along))
    assert len(layouts) > 1, "obstacle positions were never randomized"


def test_bot_car_resets_are_safe():
    for start, first in _resets(obstacles=0, bots=3):
        _check_start(start, first)
