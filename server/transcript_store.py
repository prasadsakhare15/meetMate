import json
import os
import time
from bisect import bisect_left, bisect_right
from datetime import datetime
from pathlib import Path


EXPORT_INTERVAL_SECONDS = 30


class TranscriptStore:

    def __init__(self, output_dir="transcripts", label=None):
        """`label` keeps two meetings started in the same second apart."""

        os.makedirs(output_dir, exist_ok=True)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        suffix = f"_{label}" if label else ""

        self.txt_file = os.path.join(
            output_dir,
            f"meeting_{timestamp}{suffix}.txt"
        )

        self.json_file = os.path.join(
            output_dir,
            f"meeting_{timestamp}{suffix}.json"
        )

        self.segments = []
        self._initialize_journal()

    def _initialize_journal(self):
        self.journal = Path(self.json_file).with_suffix(".jsonl")
        self._last_export = None
        self._dirty = False

    @classmethod
    def resume(cls, txt_file, json_file, context=None, saved_segment_count=None):
        """Reopen an existing transcript pair so a resumed meeting appends to it."""

        # Bypass __init__ on purpose: it would pick a new timestamp and
        # create a second set of files.
        store = cls.__new__(cls)

        store.txt_file = txt_file
        store.json_file = json_file
        store.segments = []
        store._initialize_journal()

        if store.journal.exists():
            with store.journal.open("rb+") as file:
                while line := file.readline():
                    if not line.endswith(b"\n"):
                        # A process that stopped mid-write can leave a partial batch.
                        file.truncate(file.tell() - len(line))
                        break
                    store.segments.extend(json.loads(line))
            store._dirty = bool(store.segments)
            if context is not None and saved_segment_count is not None:
                context.add_segments(store.segments[saved_segment_count:])
        elif os.path.exists(json_file):

            try:

                with open(json_file, encoding="utf-8") as file:
                    store.segments = json.load(file).get(
                        "segments", []
                    )

            except (OSError, json.JSONDecodeError) as e:
                print(f"Could not reload transcript {json_file}: {e}")

        store.segments.sort(key=lambda x: x["start"])

        return store

    def add_segments(self, segments):
        """Persist newly accepted segments and return them in input order."""
        if not segments:
            return []

        if not self.journal.exists() and self.segments:
            temporary = self.journal.with_suffix(".jsonl.tmp")
            temporary.write_text(json.dumps(self.segments, ensure_ascii=False) + "\n", encoding="utf-8")
            temporary.replace(self.journal)

        accepted = []
        for segment in segments:
            if not self._is_duplicate(segment):
                index = bisect_right(self.segments, segment["start"], key=lambda item: item["start"])
                self.segments.insert(index, segment)
                accepted.append(segment)

        if accepted:
            try:
                payload = json.dumps(accepted, ensure_ascii=False) + "\n"
                with self.journal.open("ab+") as file:
                    offset = file.tell()
                    try:
                        file.write(payload.encode("utf-8"))
                        file.flush()
                    except OSError:
                        file.truncate(offset)
                        raise
            except (OSError, UnicodeError):
                for segment in accepted:
                    self.segments.remove(segment)
                raise
            self._dirty = True

        return accepted

    def _is_duplicate(self, new_segment):

        new_text = new_segment["text"].lower().strip()

        start = new_segment["start"]
        left = bisect_left(self.segments, start - 10, key=lambda item: item["start"])
        right = bisect_right(self.segments, start + 10, key=lambda item: item["start"])
        for existing in self.segments[left:right]:

            old_text = existing["text"].lower().strip()

            if (
                new_segment["speaker"] == existing["speaker"]
                and new_text == old_text
            ):
                return True

            if (
                new_segment["speaker"] == existing["speaker"]
                and len(new_text) > 12
                and (
                    new_text in old_text
                    or old_text in new_text
                )
            ):
                return True

        return False

    def flush_exports(self, force=False):
        if not self._dirty:
            return
        if (
            not force and self._last_export is not None
            and time.monotonic() - self._last_export < EXPORT_INTERVAL_SECONDS
        ):
            return

        try:
            self._write_exports()
        except OSError as error:
            print(f"Could not update transcript exports: {error}")
            return

        self._last_export = time.monotonic()
        self._dirty = False

    def _write_exports(self):

        data = {
            "segments": [
                {
                    "speaker": segment["speaker"],
                    "start": round(segment["start"], 2),
                    "end": round(segment["end"], 2),
                    "text": segment["text"],
                }
                for segment in self.segments
            ]
        }

        json_temporary = self.json_file + ".tmp"
        txt_temporary = self.txt_file + ".tmp"
        with open(json_temporary, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2, ensure_ascii=False)

        with open(txt_temporary, "w", encoding="utf-8") as file:
            for segment in self.segments:
                start = self._format_time(segment["start"])
                file.write(
                    f"[{start}] "
                    f"{segment['speaker']}: "
                    f"{segment['text']}\n\n"
                )

        os.replace(json_temporary, self.json_file)
        os.replace(txt_temporary, self.txt_file)

    @staticmethod
    def _format_time(seconds):

        minutes = int(seconds // 60)
        seconds = int(seconds % 60)

        return f"{minutes:02d}:{seconds:02d}"
