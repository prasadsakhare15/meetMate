import os
import sys
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode

from dotenv import load_dotenv

import auth_client
from audio_capture import DualAudioCapture
from cloud_client import CloudClient
from segmenter import Segmenter
from segment_worker import SegmentWorker
from transcriber import Transcriber
from timing_log import TIMING
from transcription_worker import TranscriptionWorker
from ui_server import UIServer


load_dotenv(Path(__file__).resolve().parent / ".env")

# "vad"   = ~30 ms frames + speech-based segmentation (default).
# "chunk" = fixed 30 s chunks (available as an alternative).
SEGMENTATION_MODE = os.getenv("SEGMENTATION_MODE", "vad").strip().lower()

if SEGMENTATION_MODE not in ("chunk", "vad"):
    raise SystemExit(
        f"Invalid SEGMENTATION_MODE={SEGMENTATION_MODE!r} — use 'chunk' or 'vad'."
    )

CHUNK_DURATION = 30
OVERLAP = 5

# At end of meeting the worker is given this long to finish the tail
# segment before the pending backlog is discarded.
DRAIN_TIMEOUT_S = 15.0


class MeetingAgent:
    def __init__(self):
        """Create the capture, UI, cloud, and transcription components."""
        ui_token = os.getenv("MEETING_ASSISTANT_UI_TOKEN")
        if not ui_token:
            raise SystemExit("Set MEETING_ASSISTANT_UI_TOKEN for the local desktop connection.")

        self.capture = DualAudioCapture(
            chunk_duration=CHUNK_DURATION,
            overlap=OVERLAP,
            mode=SEGMENTATION_MODE,
        )

        self.ui_server = UIServer(ui_token)
        self.cloud_client = CloudClient()
        self.transcriber = None
        self.worker = None

        self._transcriber_lock = threading.Lock()
        self._segmenter_lock = threading.Lock()
        self._running = True

        # VAD frame counts are reported about every 10 seconds.
        self._vad_counts = {"YOU": 0, "OTHERS": 0}
        self._vad_report_start = time.monotonic()

        # VAD-only segmentation state and error bookkeeping.
        self.segmenter = None
        self._vad_segment_number = 0
        self._vad_errors = 0

        # Meeting-relative time base for sent timestamps (the server
        # renders mm:ss from segment["start"] — epochs would break it).
        self._meeting_epoch = time.time()

        # False until the desktop UI signs in; all UI pushes except auth
        # messages wait for it.
        self.authenticated = False
        self.user_id = None
        self.username = None
        self.cloud_status = "disconnected"
        self.capture_started_at = None
        self._next_level_update = 0.0

    def start(self):
        """Start services and process captured audio until shutdown."""
        self.ui_server.set_message_callback(self.handle_ui_message)
        self.ui_server.start()

        self.cloud_client.set_message_callback(self.handle_cloud_message)
        self.cloud_client.start()

        if os.getenv("MEETING_ASSISTANT_MANAGED") == "1":
            threading.Thread(target=self._wait_for_desktop_exit, daemon=True).start()

        self._send_status("Loading Whisper...")
        threading.Thread(
            target=self._load_transcriber,
            name="WhisperLoader",
            daemon=True,
        ).start()

        print("\nLocal agent ready. Waiting for Electron UI.")
        print(f"Cloud backend : {self.cloud_client.url}")
        print(f"Segmentation  : {SEGMENTATION_MODE}")
        print("Select devices in the desktop app, then start capture.")
        print("Press Ctrl+C to stop.\n")

        try:
            while self._running:
                self._publish_audio_levels()
                if SEGMENTATION_MODE == "vad":
                    self._process_vad_frames()
                    time.sleep(0.05)
                    continue

                if (
                    self.capture.capture_started
                    and self.worker is not None
                    and self.capture.chunk_ready()
                ):
                    result = self.capture.record_chunk()

                    if result is not None:
                        system_file, mic_file, chunk_number = result
                        TIMING.event(
                            "audio_captured",
                            key=f"chunk-{chunk_number}",
                            chunk=chunk_number,
                        )
                        print(f"\n========== CHUNK {chunk_number} queued ==========")
                        self.worker.submit(
                            system_file,
                            mic_file,
                            chunk_number,
                        )
                else:
                    time.sleep(0.1)

        except KeyboardInterrupt:
            print("\n\nCtrl+C detected.")

        finally:
            self.shutdown()

    def _wait_for_desktop_exit(self):
        """Electron closes the child stdin pipe when it quits."""
        sys.stdin.read()
        self.ui_server.loop.call_soon_threadsafe(self._stop_running)

    def _stop_running(self):
        self._running = False

    def _load_transcriber(self):
        """Load Whisper in the background and report readiness to the UI."""
        try:
            # Explicit thread budget: leave 1-2 cores for capture/VAD/UI.
            cpu_threads = int(os.getenv("WHISPER_CPU_THREADS", "0") or 0)
            if cpu_threads <= 0:
                cpu_threads = max(1, (os.cpu_count() or 2) - 2)

            transcriber = Transcriber(
                model_size=os.getenv("WHISPER_MODEL", "small"),
                device=os.getenv("WHISPER_DEVICE", "cpu"),
                compute_type=os.getenv("WHISPER_COMPUTE", "int8"),
                cpu_threads=cpu_threads,
            )

            with self._transcriber_lock:
                self.transcriber = transcriber

            self._send_status("Ready")
            self.send_devices()
            print(f"Whisper model ready ({cpu_threads} CPU threads).")

        except Exception as e:
            print(f"Failed to load Whisper: {e}")
            self._send_error(f"Whisper failed to load: {e}")

    def handle_ui_message(self, message):
        """Handle a command received from the desktop UI."""
        msg_type = message.get("type")

        if msg_type in ("UI_CONNECTED", "LIST_DEVICES"):
            self.send_devices()
            return

        if msg_type == "START_CAPTURE":
            self.start_capture(
                message.get("output_index"),
                message.get("mic_index"),
                message.get("meeting_id"),
            )
            return

        if msg_type == "STOP_CAPTURE":
            self.stop_capture()
            return

        if msg_type == "TEST_AUDIO":
            self.test_audio(message)
            return

        if msg_type == "SIGN_OUT":
            self.stop_capture()
            self.authenticated = False
            self.username = None
            self.cloud_status = "disconnected"
            self.cloud_client.set_token(None)
            self.ui_server.pending.clear()
            self._send_to_ui({"type": "SIGNED_OUT"})
            return

        if msg_type == "AUTH":
            self._handle_auth(message)
            return

        if msg_type in ("SAVE_SETUP", "LIST_MEETINGS", "LIST_SETUPS", "LOAD_SETUP"):
            if not self.authenticated or not self.cloud_client.token:
                self._send_to_ui({"type": "AUTH_REQUIRED"})
                return
            threading.Thread(target=self._setup_request, args=(message, self.cloud_client.token),
                             daemon=True).start()
            return

        if msg_type == "ASK_CHAT":
            if not self.authenticated or not self.cloud_client.token:
                self._send_to_ui({"type": "AUTH_REQUIRED"})
                return
            token = self.cloud_client.token
            meeting_id = self.cloud_client.meeting_id
            threading.Thread(target=self._chat_request, args=(message, token, meeting_id),
                             daemon=True).start()
            return

        if msg_type == "WORKFLOW_REQUEST":
            if not self.authenticated or not self.cloud_client.token:
                self._send_to_ui({"type": "AUTH_REQUIRED"})
                return
            threading.Thread(target=self._workflow_request, args=(message, self.cloud_client.token), daemon=True).start()
            return

        if msg_type == "ACTION_REQUEST":
            if not self.authenticated or not self.cloud_client.token:
                self._send_to_ui({"type": "AUTH_REQUIRED"})
                return
            threading.Thread(target=self._action_request, args=(message, self.cloud_client.token), daemon=True).start()
            return

        if msg_type == "HELP_ME":
            if not self.authenticated:
                self._send_to_ui({"type": "AUTH_REQUIRED"})
                return
            if not self.cloud_client.meeting_id:
                self._send_error("Start the meeting first.")
                return

            threading.Thread(
                target=self._flush_and_request_help,
                name="HelpMeHandler",
                daemon=True,
            ).start()
            return

    def _flush_and_request_help(self):
        """Cut and flush open audio in the VAD segmenter on HELP_ME,
        wait for the worker to finish transcribing, then ask cloud for suggestions."""
        meeting_id = self.cloud_client.meeting_id
        if not meeting_id:
            self._send_error("Start the meeting first.")
            return

        print("\n" + "=" * 70)
        print("HELP ME requested")
        print("=" * 70)

        # Notify UI immediately that thinking has started
        self._send_status("Thinking...")

        # If in VAD mode and capturing, cut and drain whatever speech is in flight
        if SEGMENTATION_MODE == "vad" and getattr(
            self.capture, "capture_started", False
        ):
            lock = getattr(self, "_segmenter_lock", None)
            if lock is None:
                self._segmenter_lock = threading.Lock()
                lock = self._segmenter_lock

            with lock:
                if self.segmenter is not None:
                    # Drain any frames just captured
                    if hasattr(self.capture, "drain_frames"):
                        try:
                            frames = self.capture.drain_frames(max_items=512)
                            for frame in frames:
                                closed = self.segmenter.add_frame(frame)
                                for segment in closed:
                                    self._on_vad_segment(segment)
                        except Exception as e:
                            print(f"VAD error during help drain: {e}")

                    # Cut open segment right now
                    try:
                        flushed = self.segmenter.flush()
                        for segment in flushed:
                            print(
                                f"[help_me] Cut & flush segment: {segment['channel']} "
                                f"({segment['duration']:.2f}s)"
                            )
                            self._on_vad_segment(segment)
                    except Exception as e:
                        print(f"VAD flush error on HELP_ME: {e}")

            # Wait for worker to finish transcribing the cut segment (up to 3.0s)
            if self.worker is not None and isinstance(self.worker, SegmentWorker):
                drained = self.worker.drain(timeout=3.0)
                if not drained:
                    print(
                        "[help_me] Drain timeout; sending HELP_ME with available context."
                    )

        print("Forwarding HELP ME to cloud...")
        self.cloud_client.send_help_me(meeting_id)

    def handle_cloud_message(self, message):
        """Forward cloud status and results to the desktop UI."""
        msg_type = message.get("type")

        if msg_type == "CLOUD_STATUS":
            state = message.get("text", "disconnected")
            print(f"Cloud backend: {state}")
            self.cloud_status = state

            if state == "unauthorized":
                self.authenticated = False
                self._send_to_ui({"type": "AUTH_REQUIRED"})
            else:
                self._send_to_ui(message)
            return

        if msg_type == "MEETING_STARTED":
            print(
                f"Cloud meeting {'resumed' if message.get('resumed') else 'started'}"
                f" ({message.get('segment_count', 0)} segments so far)."
            )
            self._send_to_ui(message)
            return

        if msg_type in ("SUGGESTION", "SUGGESTION_ERROR", "STATUS", "ERROR"):
            if message.get("meeting_id") and message["meeting_id"] != self.cloud_client.meeting_id:
                return
            if (
                msg_type == "STATUS"
                and not self.capture.capture_started
                and str(message.get("text", "")).upper() == "LISTENING"
            ):
                return
            print(f"Forwarding {msg_type} to Electron UI...")

            if msg_type == "SUGGESTION":
                TIMING.event("llm_received")
                print("  question:", message.get("question", ""))
                print("  answer  :", message.get("answer", ""))

            self._send_to_ui(message)
            return

        if msg_type == "CHUNK_PROCESSED":
            print("\n" + "=" * 70)
            print("CLEAN CONVERSATION")
            print("=" * 70)
            print(message.get("conversation", ""))
            print("=" * 70)

    # =================================================
    # AUTHENTICATION
    # =================================================

    def _handle_auth(self, message):
        """Process login, registration, and password-change requests."""
        action = message.get("action")
        username = str(message.get("username", "")).strip()
        password = str(message.get("password", ""))

        if action not in ("login", "register", "update_password"):
            self._send_to_ui(
                {
                    "type": "AUTH_RESULT",
                    "ok": False,
                    "error": "Unknown auth action.",
                }
            )
            return

        if not username or not password:
            self._send_to_ui(
                {
                    "type": "AUTH_RESULT",
                    "ok": False,
                    "error": "Username and password are required.",
                }
            )
            return

        try:
            if action == "login":
                response = auth_client.login(username, password)
            elif action == "register":
                response = auth_client.register(username, password)
            elif action == "update_password":
                new_password = str(message.get("new_password", ""))
                if not new_password:
                    self._send_to_ui(
                        {
                            "type": "AUTH_RESULT",
                            "ok": False,
                            "error": "New password is required.",
                        }
                    )
                    return
                auth_client.update_password(username, password, new_password)
                self._send_to_ui(
                    {
                        "type": "AUTH_RESULT",
                        "ok": True,
                        "action": "update_password",
                    }
                )
                return

        except auth_client.AuthError as e:
            print("Account request failed.")
            self._send_to_ui(
                {
                    "type": "AUTH_RESULT",
                    "ok": False,
                    "error": str(e),
                }
            )
            return

        print(f"Signed in as {response.get('username', username)}.")

        user_id = response["user_id"]
        changed_user = self.user_id is not None and user_id != self.user_id
        if changed_user:
            self.stop_capture()
            self.cloud_status = "disconnected"
            try:
                self.cloud_client.set_token(response["token"], discard_pending=True)
            except TimeoutError:
                self.authenticated = False
                self._send_to_ui({"type": "AUTH_RESULT", "ok": False, "error": "Account switch timed out."})
                return
        self.user_id = user_id
        self.username = response.get("username", username)
        self.authenticated = True

        self._send_to_ui(
            {
                "type": "AUTH_RESULT",
                "ok": True,
                "username": self.username,
            }
        )
        if not changed_user:
            self.cloud_client.set_token(response["token"])

    # =================================================
    # UI
    # =================================================

    def _send_to_ui(self, message):
        """Push a message to the desktop UI.

        The renderer requests a fresh readiness and device snapshot after login.
        """

        if message.get("type") == "SUGGESTION":
            # queued=True means it is held until the desktop UI signs in.
            TIMING.event("ui_shown", queued=bool(not self.authenticated))

        if not self.authenticated and message.get("type") not in (
            "AUTH_RESULT",
            "AUTH_REQUIRED",
            "SIGNED_OUT",
        ):
            return

        self.ui_server.send(message)

    def send_devices(self):
        """Send audio devices and readiness state to the desktop UI."""
        self._send_to_ui(
            {
                "type": "DEVICES",
                "username": self.username,
                "outputs": self.capture.serialize_output_devices(),
                "microphones": self.capture.serialize_microphones(),
                "capturing": self.capture.capture_started and not self.capture.preview,
                "testing_audio": self.capture.preview and self.capture.capture_started,
                "started_at": self.capture_started_at,
                "whisper_ready": self.transcriber is not None,
                "cloud_connected": self.cloud_status == "connected",
            }
        )

    def _workflow_request(self, message, token):
        operation = message.get("operation")
        try:
            if operation == "dashboard":
                result = auth_client.authorized_request("/meeting-workflows/dashboard", token)
            elif operation == "run":
                body = {"kind": message.get("kind"), "meeting_ids": message.get("meeting_ids", [])}
                result = auth_client.authorized_request("/meeting-workflows/run", token, "POST", body, timeout=120)
            elif operation == "review":
                run_id = str(uuid.UUID(message["run_id"]))
                result = auth_client.authorized_request(f"/meeting-workflows/{run_id}/draft", token, "PATCH",
                                                         message["review"])
            else:
                raise ValueError("Unknown workflow operation.")
            response = {"type": "WORKFLOW_RESULT", "ok": True, "result": result}
        except (auth_client.AuthError, ValueError, TypeError, KeyError, OSError) as error:
            response = {"type": "WORKFLOW_RESULT", "ok": False, "error": str(error)}
        response.update(operation=operation, request_id=message.get("request_id"))
        if self.authenticated and self.cloud_client.token == token:
            self._send_to_ui(response)

    def _action_request(self, message, token):
        operation = message.get("operation")
        try:
            if operation == "list":
                query = {"limit": 100, "offset": max(0, int(message.get("offset", 0)))}
                if message.get("status"):
                    query["status"] = message["status"]
                if message.get("overdue"):
                    query["overdue"] = "true"
                result = auth_client.authorized_request("/action-items?" + urlencode(query), token)
            elif operation in ("update", "delete"):
                item_id = str(uuid.UUID(message["item_id"]))
                method = "PATCH" if operation == "update" else "DELETE"
                result = auth_client.authorized_request(f"/action-items/{item_id}", token, method,
                                                        message.get("changes") if operation == "update" else None)
            elif operation in ("extract", "status"):
                meeting_id = str(uuid.UUID(message["meeting_id"]))
                method = "POST" if operation == "extract" else "GET"
                result = auth_client.authorized_request(f"/action-items/meetings/{meeting_id}/{operation}", token, method)
            else:
                raise ValueError("Unknown action item operation.")
            response = {"type": "ACTION_RESULT", "ok": True, "result": result}
        except (auth_client.AuthError, ValueError, TypeError, KeyError, OSError) as error:
            response = {"type": "ACTION_RESULT", "ok": False, "error": str(error)}
        response.update(operation=operation, request_id=message.get("request_id"))
        if self.authenticated and self.cloud_client.token == token:
            self._send_to_ui(response)

    def _chat_request(self, message, token, active_meeting_id):
        try:
            scope = message.get("scope")
            if scope == "current" and not active_meeting_id:
                raise auth_client.AuthError("Start a meeting to ask about the current meeting.")
            body = {"question": message.get("question"), "scope": scope,
                    "meeting_id": active_meeting_id if scope == "current" else None,
                    "meeting_ids": message.get("meeting_ids", []), "turns": message.get("turns", [])}
            result = auth_client.authorized_request("/meeting-chat/ask", token, "POST", body, timeout=120)
            response = {"type": "CHAT_RESULT", "ok": True, **result}
        except (auth_client.AuthError, ValueError, TypeError, OSError) as error:
            response = {"type": "CHAT_RESULT", "ok": False, "error": str(error)}
        response["request_id"] = message.get("request_id")
        if self.authenticated and self.cloud_client.token == token:
            self._send_to_ui(response)

    def _setup_request(self, message, token):
        kind = message["type"]
        response_type = {"LIST_MEETINGS": "MEETING_LIST", "SAVE_SETUP": "SETUP_RESULT",
                         "LIST_SETUPS": "SETUP_LIST", "LOAD_SETUP": "SETUP_LOADED"}[kind]
        try:
            if kind == "LIST_MEETINGS":
                offset = max(0, int(message.get("offset", 0)))
                result = auth_client.authorized_request(f"/meetings?limit=100&offset={offset}", token)
            elif kind == "LIST_SETUPS":
                result = auth_client.authorized_request("/meeting-setups", token)
            elif kind == "LOAD_SETUP":
                meeting_id = str(uuid.UUID(message["meeting_id"]))
                result = auth_client.authorized_request(f"/meeting-setups/{meeting_id}", token)
            else:
                meeting_id = message.get("meeting_id") or str(uuid.uuid4())
                if str(uuid.UUID(meeting_id)) != meeting_id:
                    raise ValueError("Invalid meeting ID.")
                context = dict(message.get("context") or {})
                context["documents"] = auth_client.read_context_documents(message.get("paths", []))
                result = auth_client.authorized_request(f"/meeting-setups/{meeting_id}", token, "PUT", context)
            response = {"type": response_type, "ok": True, **result}
            if kind == "LIST_MEETINGS":
                response["offset"] = offset
        except (auth_client.AuthError, ValueError, TypeError, KeyError, OSError) as error:
            response = {"type": response_type, "ok": False, "error": str(error)}
        if self.authenticated and self.cloud_client.token == token:
            self._send_to_ui(response)

    def start_capture(self, output_index, mic_index, meeting_id=None):
        """Start capture and transcription with the selected devices."""
        if not self.authenticated:
            self._send_to_ui({"type": "AUTH_REQUIRED"})
            return
        if self.capture.preview:
            self.capture.stop()
            self._send_to_ui({"type": "AUDIO_TEST", "active": False})
        if self.capture.capture_started:
            self._send_error("Capture is already running.")
            return

        if output_index is None or mic_index is None:
            self._send_error("Select speakers and a microphone first.")
            return

        with self._transcriber_lock:
            transcriber = self.transcriber

        if transcriber is None:
            self._send_status("Loading Whisper...")
            return

        try:
            system_device = self.capture.resolve_loopback(output_index)
            microphone_device = self.capture.resolve_microphone(mic_index)

            if SEGMENTATION_MODE == "vad":
                # Load Silero before opening streams so a missing model
                # fails fast without starting capture.
                self.segmenter = Segmenter()
                self._vad_segment_number = 0
                self._vad_errors = 0
                print("VAD segmenter ready (Silero via onnxruntime).")

            self._meeting_epoch = time.time()

            if meeting_id is not None:
                if str(uuid.UUID(meeting_id)) != meeting_id:
                    raise ValueError("Invalid meeting ID.")
            else:
                meeting_id = str(uuid.uuid4())
            if self.worker is None:
                if SEGMENTATION_MODE == "vad":
                    self.worker = SegmentWorker(
                        transcriber=transcriber,
                        on_transcript=lambda items, key: self.on_vad_transcript(items, key, meeting_id),
                    )
                else:
                    self.worker = TranscriptionWorker(
                        transcriber=transcriber,
                        chunk_duration=CHUNK_DURATION,
                        overlap=OVERLAP,
                        on_segments_ready=lambda items, number: self.on_segments_ready(
                            items, number, meeting_id
                        ),
                    )
                self.worker.start()

            with self._segmenter_lock:
                self.capture.start(system_device, microphone_device)
                self.capture_started_at = self._meeting_epoch
                self.cloud_client.start_meeting(meeting_id)

            if SEGMENTATION_MODE == "vad":
                self._vad_counts = {"YOU": 0, "OTHERS": 0}
                self._vad_report_start = time.monotonic()
                print("VAD frame mode: segments transcribed as they close.")

            self._send_to_ui(
                {
                    "type": "CAPTURE_STARTED",
                    "started_at": self.capture_started_at,
                    "meeting_id": meeting_id,
                }
            )
            self._send_status("Listening")
            print("Audio capture started from UI.")

        except Exception as e:
            self.capture.stop()
            self.capture_started_at = None
            with self._segmenter_lock:
                self.segmenter = None
            if self.worker is not None:
                self.worker.stop()
                self.worker = None
            print(f"Failed to start capture: {e}")
            self._send_error(str(e))

    def stop_capture(self):
        """Stop capture, flush pending speech, and end the meeting."""
        if not self.capture.capture_started:
            return
        if getattr(self.capture, "preview", False):
            self.capture.stop()
            self._send_to_ui({"type": "AUDIO_TEST", "active": False})
            return

        if SEGMENTATION_MODE == "vad":
            lock = getattr(self, "_segmenter_lock", None)
            if lock is None:
                self._segmenter_lock = threading.Lock()
                lock = self._segmenter_lock

            with lock:
                self.capture.stop(keep_frames=self.segmenter is not None)
                if self.segmenter is not None:
                    try:
                        while frames := self.capture.drain_frames(max_items=512):
                            self._feed_vad_frames(frames)
                        if self.segmenter is not None:
                            for segment in self.segmenter.flush():
                                self._on_vad_segment(segment)
                    except Exception as e:
                        print(f"VAD flush error: {e}")

                    # Fresh segmenter per capture session; the worker's queue is
                    # dropped with it.
                    self.segmenter = None
        else:
            self.capture.stop()

        # Stop the worker before ending the meeting so an in-flight
        # segment still lands inside it (pending backlog is discarded).
        if self.worker is not None:
            if isinstance(self.worker, SegmentWorker):
                # Let the flushed tail segment reach the cloud.
                if not self.worker.drain(timeout=DRAIN_TIMEOUT_S):
                    print(
                        f"VAD drain timed out after {DRAIN_TIMEOUT_S:.0f}s "
                        f"— pending segments discarded."
                    )

            self.worker.stop()
            self.worker = None

        meeting_id = self.cloud_client.meeting_id
        self.cloud_client.end_meeting()
        self.capture_started_at = None

        self._send_to_ui({"type": "CAPTURE_STOPPED", "meeting_id": meeting_id})
        self._send_status("Ready")
        print("Audio capture stopped from UI.")

    def _process_vad_frames(self):
        """Send captured frames to the VAD segmenter and report frame counts."""

        lock = getattr(self, "_segmenter_lock", None)
        if lock is None:
            self._segmenter_lock = threading.Lock()
            lock = self._segmenter_lock

        with lock:
            frames = self.capture.drain_frames(max_items=512)
            self._feed_vad_frames(frames)

        for frame in frames:
            self._vad_counts[frame["channel"]] += 1

        now = time.monotonic()

        if now - self._vad_report_start < 10.0:
            return

        elapsed = now - self._vad_report_start

        print(
            f"[frames] {elapsed:.1f}s: "
            f"YOU={self._vad_counts['YOU']} "
            f"OTHERS={self._vad_counts['OTHERS']} "
            f"frames_dropped={self.capture.frames_dropped} "
            f"segments={self._vad_segment_number} "
            f"queued={self.worker.pending if self.worker is not None else 0} "
            f"segs_dropped={self.worker.dropped if self.worker is not None else 0}"
        )

        self._vad_counts = {"YOU": 0, "OTHERS": 0}
        self._vad_report_start = now

    def _feed_vad_frames(self, frames):
        for frame in frames:
            if self.segmenter is None:
                break
            try:
                closed = self.segmenter.add_frame(frame)
            except Exception as e:
                self._vad_errors += 1
                print(f"VAD segmenter error: {e}")
                if self._vad_errors >= 5:
                    self._send_error(f"VAD disabled: {e}")
                    self.segmenter = None
                break

            self._vad_errors = 0
            for segment in closed:
                self._on_vad_segment(segment)

    def _on_vad_segment(self, segment):
        """Timestamp a completed segment and queue it for transcription."""

        self._vad_segment_number += 1
        key = f"seg-{self._vad_segment_number}"

        # Meeting-relative seconds (server renders mm:ss from start).
        segment["start"] = max(0.0, segment["start"] - self._meeting_epoch)
        segment["end"] = segment["start"] + segment["duration"]

        TIMING.event(
            "segment_ready",
            key=key,
            channel=segment["channel"],
            duration_s=round(segment["duration"], 3),
        )
        print(f"[segment] {key} {segment['channel']} {segment['duration']:.2f}s")

        if self.worker is None:
            print(f"[segment] {key} dropped — no worker running.")
            return

        self.worker.submit(segment, key)

    def on_segments_ready(self, combined, chunk_number, meeting_id):
        """Send chunk-based transcript segments to the cloud."""
        print(f"Sending {len(combined)} segments to cloud (chunk {chunk_number})...")
        self.cloud_client.send_segments(combined, key=f"chunk-{chunk_number}", meeting_id=meeting_id)
        self._preview_transcript(combined, meeting_id)

    def on_vad_transcript(self, items, key, meeting_id):
        """One VAD segment transcribed → send it to the cloud now."""

        print(f"Transcript {key}: {len(items)} line(s)")
        for item in items:
            print(f"  {item['speaker']}: {item['text']}")

        self.cloud_client.send_segments(items, key=key, meeting_id=meeting_id)
        self._preview_transcript(items, meeting_id)

    def _preview_transcript(self, segments, meeting_id):
        if meeting_id == self.cloud_client.meeting_id:
            self._send_to_ui({"type": "TRANSCRIPT_PREVIEW", "segments": segments})

    def _publish_audio_levels(self):
        now = time.monotonic()
        if self.authenticated and self.capture.capture_started and now >= self._next_level_update:
            self._next_level_update = now + 0.12
            self._send_to_ui({"type": "AUDIO_LEVELS", "levels": dict(self.capture.levels)})

    def test_audio(self, message):
        if not self.authenticated or self.cloud_client.meeting_id:
            return
        try:
            if self.capture.preview:
                self.capture.stop()
            else:
                output = self.capture.resolve_loopback(message.get("output_index"))
                mic = self.capture.resolve_microphone(message.get("mic_index"))
                self.capture.start(output, mic, preview=True)
        except Exception as error:
            self.capture.stop()
            self._send_error(f"Could not test audio: {error}")
        self._send_to_ui({"type": "AUDIO_TEST", "active": self.capture.preview})

    def _send_status(self, text):
        """Send a status update to the desktop UI."""
        self._send_to_ui(
            {
                "type": "STATUS",
                "text": text,
            }
        )

    def _send_error(self, text):
        """Send an error message to the desktop UI."""
        self._send_to_ui(
            {
                "type": "ERROR",
                "text": text,
            }
        )

    def shutdown(self):
        """Stop background workers and close all agent services."""
        self._running = False

        try:
            self.stop_capture()
        finally:
            self.cloud_client.stop()
            self.capture.close()
            TIMING.close()
        print("\nLocal agent stopped.")


def main():
    """Create and run the meeting agent."""
    MeetingAgent().start()


if __name__ == "__main__":
    main()
