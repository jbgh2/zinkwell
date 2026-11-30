"""Mock implementations for testing."""

import threading
import time
from typing import Dict, List, Optional, Tuple

from zinkwell.bluetooth.base import BluetoothTransport


class MockTransport(BluetoothTransport):
    """Mock Bluetooth transport for testing.

    Simulates printer responses without actual Bluetooth hardware.
    Records all sent commands for verification.

    Example:
        mock = MockTransport(responses={
            b"\\x43\\x0f...": b"response_bytes...",
        })
        printer = CanonIvy2Printer("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()

        # Verify commands sent
        assert len(mock.sent_commands) == 1
    """

    def __init__(self, responses: Optional[Dict[bytes, bytes]] = None):
        """Initialize mock transport.

        Args:
            responses: Mapping of command prefixes to response bytes.
                       When send() is called, looks up response by first 8 bytes.
        """
        self.responses = responses or {}
        self.sent_commands: List[bytes] = []
        self._connected = False
        self._blocking = True
        self._pending_response: Optional[bytes] = None
        self._address: Optional[str] = None
        self._port: Optional[int] = None

    def connect(self, address: str, port: int) -> None:
        """Simulate connection."""
        self._address = address
        self._port = port
        self._connected = True

    def disconnect(self) -> None:
        """Simulate disconnection."""
        self._connected = False
        self._address = None
        self._port = None

    def send(self, data: bytes) -> int:
        """Record sent data and queue response.

        Looks up response by command prefix (first 8 bytes).
        """
        self.sent_commands.append(data)

        # Look up response by command prefix
        cmd_prefix = data[:8] if len(data) >= 8 else data
        self._pending_response = self.responses.get(cmd_prefix)

        return len(data)

    def recv(self, size: int) -> bytes:
        """Return queued response."""
        if not self._blocking and self._pending_response is None:
            raise BlockingIOError("No data available")

        response = self._pending_response or b""
        self._pending_response = None
        return response[:size]

    def set_blocking(self, blocking: bool) -> None:
        """Set blocking mode."""
        self._blocking = blocking

    def is_connected(self) -> bool:
        """Check connection state."""
        return self._connected

    def get_peer_name(self) -> Tuple[str, int]:
        """Return simulated peer address."""
        if not self._connected:
            raise OSError("Not connected")
        return (self._address or "AA:BB:CC:DD:EE:FF", self._port or 1)

    def clear(self) -> None:
        """Clear recorded commands and pending responses."""
        self.sent_commands.clear()
        self._pending_response = None


class RecordedKodakStep(BluetoothTransport):
    """Transport that answers the way a real Kodak Step did (recorded 2026-11-29).

    - GET_ACCESSORY_INFO: type 0x01 / 0x02 reply, battery in byte 12.
    - GET_BATTERY_LEVEL and GET_PAGE_TYPE: the same type 0x04 reply with 1 in byte 8.
    - The print count packet (byte 6 = 0x00, byte 7 = 0x01): no reply.
    - PRINT_READY: type 0x04 reply with 0 in byte 8.
    - After the last image byte: a 0x02 / 0x01 packet, then a 0x00 / 0x02 packet.
      The real delays were 0.4 s and 3.3 s; they are shorter here to keep tests fast.

    Commands never tried on the real printer get no reply.
    """

    HEADER = bytes([0x1B, 0x2A, 0x43, 0x41])

    def __init__(
        self,
        battery: int = 56,
        accessory_error: int = 0,
        print_ready_error: int = 0,
        after_image_delays: Tuple[float, float] = (0.05, 0.3),
    ):
        self.battery = battery
        self.accessory_error = accessory_error
        self.print_ready_error = print_ready_error
        self.after_image_delays = after_image_delays
        self.sent_commands: List[bytes] = []
        self.image_bytes = 0
        self.port: Optional[int] = None
        self._expected_image_bytes = 0
        self._connected = False
        self._due: List[Tuple[float, bytes]] = []
        self._lock = threading.Lock()

    def _packet(self, body: bytes) -> bytes:
        return (self.HEADER + body).ljust(34, b"\x00")

    def connect(self, address: str, port: int) -> None:
        self.port = port
        self._connected = True

    def disconnect(self) -> None:
        self._connected = False

    def send(self, data: bytes) -> int:
        now = time.time()
        with self._lock:
            if self._expected_image_bytes:
                self.image_bytes += len(data)
                if self.image_bytes >= self._expected_image_bytes:
                    self._expected_image_bytes = 0
                    first, last = self.after_image_delays
                    self._due.append((now + first, self._packet(bytes([0x01, 0x11, 0x02, 0x01]))))
                    self._due.append((now + last, self._packet(bytes([0x01, 0x11, 0x00, 0x02]))))
                return len(data)

            self.sent_commands.append(data)
            command, flag = data[6], data[7]
            if command == 0x01:
                reply = bytearray(self._packet(bytes([0x01, 0x11, 0x01, 0x02])))
                reply[8] = self.accessory_error
                reply[10:12] = bytes([0x18, 0x02])
                reply[12] = self.battery
                self._due.append((now, bytes(reply)))
            elif command in (0x0D, 0x0E):
                self._due.append((now, self._packet(bytes([0x01, 0x11, 0x04, 0x00, 0x01]))))
            elif command == 0x00 and flag == 0x00:
                if self.print_ready_error == 0:
                    self._expected_image_bytes = int.from_bytes(data[8:11], "big")
                    self.image_bytes = 0
                self._due.append(
                    (now, self._packet(bytes([0x01, 0x11, 0x04, 0x00, self.print_ready_error])))
                )
        return len(data)

    def recv(self, size: int) -> bytes:
        with self._lock:
            for index, (when, packet) in enumerate(self._due):
                if when <= time.time():
                    del self._due[index]
                    return packet
        raise BlockingIOError("No data available")

    def set_blocking(self, blocking: bool) -> None:
        pass

    def is_connected(self) -> bool:
        return self._connected

    def get_peer_name(self) -> Tuple[str, int]:
        if not self._connected:
            raise OSError("Not connected")
        return ("AA:BB:CC:DD:EE:FF", self.port or 0)
