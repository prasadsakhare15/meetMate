import threading
from collections import deque


class MeetingContext:

    def __init__(
        self,
        recent_seconds=300,
        max_summary_items=20
    ):
        self.lock = threading.Lock()
        self.recent_seconds = recent_seconds
        self.max_summary_items = max_summary_items

        self.latest_end = 0.0
        self.recent_segments = deque()
        self.pending_summary = []
        self.summary = []

    def add_segments(self, segments):
        with self.lock:
            for segment in segments:
                self.recent_segments.append(segment)
                self.latest_end = max(self.latest_end, segment["end"])

            self._move_old_segments()

    def _move_old_segments(self):

        if not self.recent_segments:
            return

        cutoff = self.latest_end - self.recent_seconds
        recent = deque()
        for segment in sorted(self.recent_segments, key=lambda item: item["start"]):
            if segment["end"] < cutoff:
                self.pending_summary.append(segment)
            else:
                recent.append(segment)
        self.recent_segments = recent

    def get_pending_summary(self):
        return list(self.pending_summary)

    def clear_pending_summary(self, count):
        del self.pending_summary[:count]

    def add_summary_item(self, text):

        text = text.strip()

        if not text:
            return

        self.summary.append(text)

        if len(self.summary) > self.max_summary_items:
            self.summary = self.summary[-self.max_summary_items:]

    def get_recent_conversation(self):
        return list(self.recent_segments)

    def snapshot(self):
        """Return everything needed to rebuild this context later."""

        with self.lock:
            return {
                "summary": list(self.summary),
                "recent_segments": list(self.recent_segments),
                "pending_summary": list(self.pending_summary),
                "latest_end": self.latest_end,
            }

    def restore(self, data):
        """Rebuild this context from a previous snapshot()."""

        with self.lock:
            self.summary = list(data.get("summary", []))
            self.recent_segments = deque(
                data.get("recent_segments", [])
            )
            self.pending_summary = list(
                data.get("pending_summary", [])
            )
            self.latest_end = data.get("latest_end")
            if self.latest_end is None:
                self.latest_end = max(
                    (segment["end"] for segment in self.recent_segments), default=0.0
                )

    def build_context(self):
        with self.lock:
            output = []

            if self.summary:
                output.append("MEETING SUMMARY:")
                for item in self.summary:
                    output.append(f"- {item}")
                output.append("")

            output.append("RECENT CONVERSATION:")

            for segment in self.recent_segments:
                timestamp = self._format_time(segment["start"])
                output.append(
                    f"[{timestamp}] "
                    f"{segment['speaker']}: "
                    f"{segment['text']}"
                )

            return "\n".join(output)

    @staticmethod
    def _format_time(seconds):

        minutes = int(seconds // 60)
        seconds = int(seconds % 60)

        return f"{minutes:02d}:{seconds:02d}"
