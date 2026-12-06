"""Diagnose video lateness independently of its contribution to a cue."""

from light_engine.models import VideoColorInput


class VideoPresentation:
    def __init__(self, sample_period):
        self._fresh_age = 2 * sample_period
        self._hold_age = 4 * sample_period
        self._fade_duration = 2 * sample_period
        self.reset()

    def reset(self):
        self._visible = None
        self.color_input = None
        self.position = None
        self.sampled_at = None
        self.age_s = None
        self.phase = "stale"
        self.features = None
        self.weight = 0.0
        self.ended = False

    def update(self, position, sample=None, *, error=None):
        if sample is not None and sample.ended:
            self.reset()
            self.ended = True
            self.phase = "ended"
            return

        end_age = self._hold_age + self._fade_duration
        if self._visible is not None and position >= self._visible.position + end_age:
            self._visible = None
            self.color_input = None
        if sample is not None:
            self.ended = False
            self.position = sample.position
            self.sampled_at = sample.sampled_at
            # The old sample can expire between render ticks, before this result arrives.
            if self._visible is not None or position - sample.position <= self._fresh_age:
                if sample is not self._visible:
                    self.color_input = VideoColorInput(position, sample.position + self._hold_age,
                                                       sample.position + end_age)
                self._visible = sample
        self.age_s = None if self.position is None else max(0.0, position - self.position)
        if self.ended:
            self.phase = "ended"
        elif error is not None:
            self.phase = "unavailable"
        else:
            self.phase = "fresh" if self.age_s is not None and self.age_s <= self._fresh_age else "stale"

        self.weight = 0.0
        if self._visible is not None:
            visible_age = max(0.0, position - self._visible.position)
            self.weight = max(0.0, min(1.0, (end_age - visible_age) / self._fade_duration))
            if self.weight <= 1e-9:
                self._visible = None
                self.color_input = None
                self.weight = 0.0
        self.features = self._visible.features if self._visible is not None else None
