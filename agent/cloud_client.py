import asyncio
import json
import os
import threading
from collections import deque
from pathlib import Path

import websockets
from dotenv import load_dotenv

from timing_log import TIMING


load_dotenv(Path(__file__).resolve().parent / ".env")

MAX_PENDING_MESSAGES = 500


class CloudClient:
    def __init__(
        self,
        url=None,
        reconnect_delay=3,
    ):
        """Initialize the cloud connection and pending-message buffer."""
        self.url = url or os.getenv(
            "CLOUD_WS_URL",
            "ws://127.0.0.1:8080/ws",
        )

        self.reconnect_delay = reconnect_delay
        self.message_callback = None

        # JWT from the cloud's /auth/login — sent as a Bearer header on every
        # (re)connect. None until the desktop UI signs in.
        self.token = None
        self._auth_failed = False

        self.loop = None
        self.thread = None
        self.ws = None
        self.connected = False
        self._stop = threading.Event()

        # The current meeting. Kept here (not only sent) so a connection
        # that drops mid-meeting can reopen the same meeting on reconnect.
        self.meeting_id = None

        self._pending = deque()
        self._buffer_lock = threading.Lock()
        self._send_lock = None
        self._drain_socket = None
        self._attached_meeting_id = None
        self._drain_scheduled = False

    def set_message_callback(self, callback):
        """Set the handler for messages received from the cloud."""
        self.message_callback = callback

    def set_token(self, token, discard_pending=False):
        """Store the auth token and reconnect so it takes effect right away.

        Called when the desktop UI signs in — including while the connect
        loop is stuck waiting after a rejected token.
        """

        if self.loop is None:
            self.token = token
            return

        future = asyncio.run_coroutine_threadsafe(
            self._replace_token(token, discard_pending), self.loop
        )
        if discard_pending:
            future.result(timeout=15)

    async def _replace_token(self, token, discard_pending):
        if discard_pending:
            self.token = None
            await self._close()
            async with self._send_lock:
                with self._buffer_lock:
                    self._pending.clear()
                    self.meeting_id = None
        elif self.token != token:
            self.token = token
            await self._close()

        self.token = token
        self._auth_failed = False

    def start(self):
        """Start the background cloud connection thread."""
        self._stop.clear()

        self.thread = threading.Thread(
            target=self._run,
            name="CloudClient",
            daemon=True,
        )

        self.thread.start()

    def stop(self):
        """Stop the connection loop and close its active WebSocket."""
        self._stop.set()

        if self.loop and self.ws:
            future = asyncio.run_coroutine_threadsafe(
                self._resume(),
                self.loop,
            )

            try:
                future.result(timeout=2)
            except Exception:
                pass

            asyncio.run_coroutine_threadsafe(
                self._close(),
                self.loop,
            )

    async def _close(self):
        """Close the active WebSocket if one is open."""
        if self.ws:
            await self.ws.close()

    # =================================================
    # MEETING LIFECYCLE
    # =================================================

    def start_meeting(self, meeting_id):
        """Announce a meeting. Idempotent — safe to repeat on reconnect."""

        self.send(
            {
                "type": "START_MEETING",
                "meeting_id": meeting_id,
            }
        )

    def end_meeting(self):
        """End the current meeting and clear its active identifier."""
        meeting_id = self.meeting_id

        if not meeting_id:
            return

        # Send first, then forget: the frame still carries its own meeting
        # id even if it has to wait in the buffer.
        self.send(
            {
                "type": "END_MEETING",
                "meeting_id": meeting_id,
            }
        )

    def send_segments(self, segments, key=None, meeting_id=None):
        """Send transcript segments and record their delivery status."""
        # Record whether the message was sent immediately or buffered.
        TIMING.event(
            "cloud_sent",
            key=key,
            delivered=bool(self.connected),
        )

        self.send(
            {
                "type": "SEGMENTS",
                "meeting_id": meeting_id or self.meeting_id,
                "segments": segments,
            }
        )

    def send_help_me(self, meeting_id):
        """Ask the cloud for help with the current meeting."""
        self.send(
            {
                "type": "HELP_ME",
                "meeting_id": meeting_id,
            }
        )

    # =================================================
    # SENDING
    # =================================================

    def send(self, message: dict):
        """Queue a message for ordered delivery on the current socket."""
        with self._buffer_lock:
            if message["type"] == "START_MEETING":
                self.meeting_id = message["meeting_id"]
            elif message["type"] == "END_MEETING":
                self.meeting_id = None
            elif not self.meeting_id or message.get("meeting_id") != self.meeting_id:
                return

            self._buffer(message)
            if not self.connected or self._drain_scheduled:
                return
            self._drain_scheduled = True

        asyncio.run_coroutine_threadsafe(
            self._drain_connected(),
            self.loop,
        )

    def _buffer(self, message):
        """Queue while offline so a reconnect does not lose transcript."""

        if len(self._pending) >= MAX_PENDING_MESSAGES:
            for index, pending in enumerate(self._pending):
                # The head can be in flight. Keep START and END in order.
                if index and pending["type"] in ("SEGMENTS", "HELP_ME"):
                    del self._pending[index]
                    print(f"Cloud buffer full — dropped queued {pending['type']} message.")
                    break
            else:
                if message["type"] in ("SEGMENTS", "HELP_ME"):
                    print(f"Cloud buffer full — dropped incoming {message['type']} message.")
                    return

        self._pending.append(message)

    async def _send(self, socket, message: dict):
        """Serialize and send a message over the active WebSocket."""
        await socket.send(json.dumps(message))

    async def _drain_connected(self):
        socket = self.ws
        try:
            if socket is not None:
                await self._resume()
        except Exception as error:
            print(f"Cloud send failed; keeping queued frames for reconnect: {error}")
            if socket is self.ws:
                await socket.close()

    # =================================================
    # CONNECTION
    # =================================================

    def _run(self):
        """Run the asynchronous connection loop in this thread."""
        asyncio.run(self._connect_loop())

    async def _connect_loop(self):
        """Connect, process incoming messages, and retry after disconnects."""
        self.loop = asyncio.get_running_loop()
        self._send_lock = asyncio.Lock()

        while not self._stop.is_set():
            if not self.token:
                await asyncio.sleep(0.5)
                continue

            try:
                print(f"Connecting to cloud backend at {self.url}...")

                token = self.token
                headers = {"Authorization": f"Bearer {token}"}

                async with websockets.connect(
                    self.url,
                    additional_headers=headers,
                ) as ws:
                    if token != self.token or self._stop.is_set():
                        continue

                    # The server accepts before closing rejected connections
                    # with 4401. Wait for its authenticated greeting before replay.
                    greeting = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    if greeting.get("type") != "STATUS" or greeting.get("text") != "LISTENING":
                        raise ConnectionError("Cloud did not confirm the authenticated session.")
                    if token != self.token or self._stop.is_set():
                        continue
                    self.ws = ws

                    print("Connected to cloud backend.")

                    await self._resume()

                    if self.message_callback:
                        self.message_callback(
                            {
                                "type": "CLOUD_STATUS",
                                "text": "connected",
                            }
                        )

                    async for raw in ws:
                        try:
                            if isinstance(raw, bytes):
                                raw = raw.decode("utf-8")
                            message = json.loads(raw)
                        except json.JSONDecodeError:
                            print("Invalid cloud message:", raw)
                            continue

                        if self.message_callback:
                            try:
                                self.message_callback(message)
                            except Exception as callback_error:
                                print(
                                    "Cloud message callback error:",
                                    callback_error,
                                )

            except websockets.exceptions.ConnectionClosed as e:
                close = getattr(e, "rcvd", None)

                if token == self.token and close is not None and close.code == 4401:
                    print("Cloud rejected the credentials (close 4401).")
                    self._auth_failed = True

                    if self.message_callback:
                        self.message_callback(
                            {
                                "type": "CLOUD_STATUS",
                                "text": "unauthorized",
                            }
                        )
                else:
                    print(f"Cloud connection lost: {e}")

            except Exception as e:
                print(f"Cloud connection lost: {e}")

            finally:
                with self._buffer_lock:
                    self.connected = False
                    self._drain_scheduled = False

                self.ws = None

                if self.message_callback and not self._stop.is_set():
                    self.message_callback(
                        {
                            "type": "CLOUD_STATUS",
                            "text": "disconnected",
                        }
                    )

            if self._stop.is_set():
                break

            if self._auth_failed:
                # Do not hammer the server with the same bad token. Wait
                # here — set_token() flips the flag and we reconnect at once.
                print("Waiting for new credentials before reconnecting...")

                while self._auth_failed and not self._stop.is_set():
                    await asyncio.sleep(0.5)

                continue

            print(f"Retrying in {self.reconnect_delay}s...")

            await asyncio.sleep(self.reconnect_delay)

    async def _resume(self):
        """Reattach each meeting before replaying its queued operations."""
        async with self._send_lock:
            socket = self.ws
            if socket is not self._drain_socket:
                self._drain_socket = socket
                self._attached_meeting_id = None
            while socket is not None and socket is self.ws:
                with self._buffer_lock:
                    message = self._pending[0] if self._pending else None
                    meeting_id = message["meeting_id"] if message else self.meeting_id
                    if not message and meeting_id == self._attached_meeting_id:
                        self.connected = True
                        self._drain_scheduled = False
                        return

                if meeting_id != self._attached_meeting_id:
                    if not message or message["type"] != "START_MEETING":
                        await self._send(socket, {"type": "START_MEETING", "meeting_id": meeting_id})
                        self._attached_meeting_id = meeting_id

                if message:
                    await self._send(socket, message)
                    if message["type"] == "START_MEETING":
                        self._attached_meeting_id = meeting_id
                    elif message["type"] == "END_MEETING":
                        self._attached_meeting_id = None
                    with self._buffer_lock:
                        self._pending.popleft()
