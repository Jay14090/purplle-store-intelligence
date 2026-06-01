"""
Stateful line-crossing detector.

Pure logic — no DB, no video, no Ultralytics. Trivially unit-testable.

Algorithm:
  1. Compute the signed cross product of (footpoint - line_p1) against the
     line direction. Sign tells us which side of the line we're on.
  2. Maintain per-track state. A real crossing requires the track to remain
     on the new side for HYSTERESIS_FRAMES consecutive frames.
  3. The track must be at least MIN_TRACK_AGE_FRAMES old to count.
  4. Cooldown prevents the same track from firing two events in quick succession.
"""
from dataclasses import dataclass
from typing import Optional


def _side_of_line(px, py, x1, y1, x2, y2):
    """Signed cross product. Positive on one side, negative on the other, 0 on the line."""
    return (x2 - x1) * (py - y1) - (y2 - y1) * (px - x1)


def _direction_to_target_side(in_direction, line_p1, line_p2):
    """Decide which sign of side_of_line means 'inside the store'."""
    if in_direction == "none":
        return None

    x1, y1 = line_p1
    x2, y2 = line_p2
    mx = (x1 + x2) / 2.0
    my = (y1 + y2) / 2.0
    delta = 50.0

    if in_direction == "negative_x":
        sx, sy = mx - delta, my
    elif in_direction == "positive_x":
        sx, sy = mx + delta, my
    elif in_direction == "negative_y":
        sx, sy = mx, my - delta
    elif in_direction == "positive_y":
        sx, sy = mx, my + delta
    else:
        return None

    side = _side_of_line(sx, sy, x1, y1, x2, y2)
    return 1 if side > 0 else -1


@dataclass
class TrackState:
    track_id: int
    age_frames: int = 0
    confirmed_side: int = 0
    candidate_side: int = 0
    candidate_consecutive: int = 0
    last_event_frame: int = -10000
    last_event_t: float = -10000.0


class LineCrossingDetector:
    """Stateful detector. Call update() once per (frame, track). Returns event dict or None."""

    def __init__(
        self,
        line_p1,
        line_p2,
        in_direction,
        hysteresis_frames,
        min_track_age_frames,
        cooldown_seconds,
        line_id,
    ):
        self.line_p1 = line_p1
        self.line_p2 = line_p2
        self.in_direction = in_direction
        self.hysteresis_frames = hysteresis_frames
        self.min_track_age_frames = min_track_age_frames
        self.cooldown_seconds = cooldown_seconds
        self.line_id = line_id

        self.inside_sign = _direction_to_target_side(in_direction, line_p1, line_p2)
        self._tracks = {}

    def is_active(self):
        return self.inside_sign is not None

    def update(self, track_id, footpoint, frame_idx, t_seconds):
        if self.inside_sign is None:
            return None

        st = self._tracks.get(track_id)
        if st is None:
            st = TrackState(track_id=track_id)
            self._tracks[track_id] = st
        st.age_frames += 1

        side_value = _side_of_line(
            footpoint[0], footpoint[1],
            self.line_p1[0], self.line_p1[1],
            self.line_p2[0], self.line_p2[1],
        )
        if side_value == 0:
            return None
        current_side = 1 if side_value > 0 else -1

        if st.confirmed_side == 0:
            st.confirmed_side = current_side
            st.candidate_side = 0
            st.candidate_consecutive = 0
            return None

        if st.age_frames < self.min_track_age_frames:
            return None

        if current_side == st.confirmed_side:
            st.candidate_side = 0
            st.candidate_consecutive = 0
            return None

        if current_side == st.candidate_side:
            st.candidate_consecutive += 1
        else:
            st.candidate_side = current_side
            st.candidate_consecutive = 1

        if st.candidate_consecutive < self.hysteresis_frames:
            return None

        if t_seconds - st.last_event_t < self.cooldown_seconds:
            st.confirmed_side = current_side
            st.candidate_side = 0
            st.candidate_consecutive = 0
            return None

        is_entering = (current_side == self.inside_sign)
        event_type = "entered" if is_entering else "exited"

        st.confirmed_side = current_side
        st.candidate_side = 0
        st.candidate_consecutive = 0
        st.last_event_frame = frame_idx
        st.last_event_t = t_seconds

        return {
            "type": event_type,
            "track_id": track_id,
            "line_id": self.line_id,
            "frame_idx": frame_idx,
            "t_seconds": t_seconds,
            "footpoint": [footpoint[0], footpoint[1]],
        }