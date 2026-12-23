import asyncio
import hmac
import json
import threading
import websockets


class UIServer:
    def __init__(self, token, host="127.0.0.1", port=8765):
        """Initialize the UI WebSocket server and client state."""
        self.host = host
        self.port = port
        self._authorization = f"Bearer {token}".encode("utf-8")

        self.clients = set()
        self.pending = []

        self.loop = None
        self.thread = None
        self._ready = threading.Event()
        self._startup_error = None

        self.message_callback = None

    def set_message_callback(self, callback):
        """Set the handler for messages received from the UI."""
        self.message_callback = callback

    async def _handler(self, websocket):
        """Track a UI connection and dispatch its incoming messages."""
        authorization = websocket.request.headers.get("Authorization", "")
        if not hmac.compare_digest(authorization.encode("utf-8"), self._authorization):
            await websocket.close(code=1008, reason="Unauthorized desktop connection")
            return

        self.clients.add(websocket)
        print("Electron UI connected.")

        if self.pending:
            queued = list(self.pending)
            self.pending.clear()
            for message in queued:
                try:
                    await websocket.send(message)
                except Exception as e:
                    print(f"Failed to flush queued UI message: {e}")
                    break

        try:
            if self.message_callback:
                self.message_callback({"type": "UI_CONNECTED"})
            async for message in websocket:
                try:
                    data = json.loads(message)
                except json.JSONDecodeError:
                    print("Invalid UI JSON message.")
                    continue

                if not isinstance(data, dict):
                    continue

                if self.message_callback:
                    try:
                        self.message_callback(data)
                    except Exception:
                        print("UI message callback failed.")

        except websockets.exceptions.ConnectionClosed:
            pass

        finally:
            self.clients.discard(websocket)
            print("Electron UI disconnected.")

    async def _start(self):
        """Start serving UI WebSocket connections on the event loop."""
        self.loop = asyncio.get_running_loop()

        async with websockets.serve(
            self._handler,
            self.host,
            self.port,
            origins=[None],
        ):
            self._ready.set()
            print(f"UI WebSocket server running on ws://{self.host}:{self.port}")
            await asyncio.Future()

    def start(self):
        """Start the UI server on a background thread."""
        self.thread = threading.Thread(
            target=self._run,
            name="UIServer",
            daemon=True,
        )
        self.thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("Timed out starting the local UI socket.")
        if self._startup_error is not None:
            raise RuntimeError("Could not start the local UI socket.") from self._startup_error

    def _run(self):
        """Run the server's asynchronous event loop."""
        try:
            asyncio.run(self._start())
        except OSError as error:
            self._startup_error = error
            self._ready.set()

    def send(self, message):
        """Send a message to connected UI clients or queue it."""
        if isinstance(message, dict):
            payload = json.dumps(message)
        else:
            payload = message

        if not self.loop:
            print("UI server not ready — queuing message.")
            self.pending.append(payload)
            return

        if not self.clients:
            print("Electron UI not connected — queuing message.")
            self.pending.append(payload)
            if len(self.pending) > 20:
                self.pending = self.pending[-20:]
            return

        asyncio.run_coroutine_threadsafe(
            self._broadcast(payload),
            self.loop,
        )

    async def _broadcast(self, message):
        """Send a message to all clients and discard failed connections."""
        dead_clients = set()

        for client in list(self.clients):
            try:
                await client.send(message)
            except Exception as e:
                print(f"Failed to send UI message: {e}")
                dead_clients.add(client)

        self.clients.difference_update(dead_clients)
