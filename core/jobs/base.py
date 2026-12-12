"""Frame-by-frame execution shared by scripted and interactive jobs."""

from ...i18n import msg


class JobError(ValueError):
    """An expected failure that can be reported directly to the user."""


class Job:
    """Sample one frame per step. Only finish writes the result; cancel releases temporary state."""

    frames = ()
    index = 0

    @property
    def done(self):
        return self.index >= len(self.frames)

    @property
    def progress(self):
        return self.index / max(len(self.frames), 1)

    @property
    def frame(self):
        return self.frames[min(self.index, len(self.frames) - 1)] if self.frames else 0

    def run(self, context):
        """Run synchronously, releasing scene state even if writing the result fails."""
        try:
            while not self.done:
                self.step(context)
            return self.finish(context)
        except Exception:
            self.cancel(context)
            raise

    def step(self, context):
        raise NotImplementedError

    def finish(self, context):
        raise NotImplementedError

    def cancel(self, context):
        raise NotImplementedError


def format_frames(frames, limit=8):
    text = ", ".join(str(frame) for frame in frames[:limit])
    return msg("{frames} and {count} more", frames=text, count=len(frames) - limit) if len(frames) > limit else text
