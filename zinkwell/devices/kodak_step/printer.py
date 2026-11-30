"""Kodak Step printer implementation."""

import queue
import time
from typing import Any, Dict, Optional, Union

from loguru import logger

from ..base import Printer
from ...models import PrinterStatus, PrinterInfo, PrinterCapabilities
from ...bluetooth import get_transport, BluetoothTransport
from ...utils import ThreadedClient
from ...exceptions import (
    ConnectionError,
    PrintError,
    ProtocolError,
    LowBatteryError,
    CoverOpenError,
    NoPaperError,
    TimeoutError,
)

from .protocol import (
    PACKET_SIZE,
    CHUNK_SIZE,
    INTER_CHUNK_DELAY_MS,
    MIN_BATTERY_LEVEL,
    DEFAULT_RFCOMM_CHANNEL,
    AFTER_IMAGE_LAST_PACKET,
    ERR_SUCCESS,
    ERR_NO_PAPER,
    ERR_COVER_OPEN,
    ERR_LOW_BATTERY,
    get_error_message,
    parse_response,
    ParsedResponse,
    GetAccessoryInfoTask,
    GetAutoPowerOffTask,
    PrintReadyTask,
    BaseTask,
)
from .image import prepare_image


class KodakStepPrinter(Printer):
    """Kodak Step Series Mini Photo Printer.

    Supports Kodak Step, Step Touch, Step Slim, and Snap 2 printers.
    These are compact Zink-based photo printers that connect via Bluetooth SPP.

    Example:
        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF")
        printer.connect()

        status = printer.get_status()
        if status.is_ready:
            printer.print("photo.jpg")

        printer.disconnect()
    """

    # Class-level printer info (for registry)
    _info = PrinterInfo(
        name="Kodak Step",
        model="kodak_step",
        print_width=640,
        print_height=960,
        supported_formats=["JPEG", "PNG", "BMP", "GIF"],
    )

    _capabilities = PrinterCapabilities(
        can_get_status=True,
        can_get_battery=True,
        can_configure_settings=True,
        can_reboot=False,
        supports_multiple_copies=True,
        min_battery_for_print=MIN_BATTERY_LEVEL,
    )

    # Seconds to wait for the packets the printer sends once it has the whole image.
    # A Kodak Step sends the last of them about 3 s after the final chunk.
    after_image_wait: float = 5.0

    def __init__(
        self,
        address: str,
        port: Optional[int] = None,
        transport: Optional[Union[str, BluetoothTransport]] = None,
        is_slim: bool = False,
    ):
        """Initialize Kodak Step printer.

        Args:
            address: Bluetooth MAC address.
            port: RFCOMM channel of the printer's Serial Port service. Defaults to 2,
                the channel found on a Kodak Step; channel 1 is a different service
                on that printer. Look the channel up with SDP if yours differs.
            transport: Transport type ("native", "pybluez"), transport instance,
                or None for auto-detection.
            is_slim: True for Step Slim or Snap 2 devices.
        """
        self._address = address
        self._port = DEFAULT_RFCOMM_CHANNEL if port is None else port
        self._is_slim = is_slim
        # Store transport instance or type string
        if isinstance(transport, BluetoothTransport):
            self._transport_instance = transport
            self._transport_type = None
        else:
            self._transport_instance = None
            self._transport_type = transport
        self._client: Optional[ThreadedClient] = None
        self._battery_level: int = 0
        self._rx_buffer = bytearray()

    @property
    def capabilities(self) -> PrinterCapabilities:
        return self._capabilities

    @property
    def info(self) -> PrinterInfo:
        name = "Kodak Step Slim" if self._is_slim else "Kodak Step"
        return PrinterInfo(
            name=name,
            model=self._info.model,
            print_width=self._info.print_width,
            print_height=self._info.print_height,
            supported_formats=self._info.supported_formats,
        )

    @property
    def is_connected(self) -> bool:
        return self._client is not None and self._client.alive.is_set()

    def connect(self) -> None:
        """Connect to the printer and initialize session."""
        if self.is_connected:
            return

        # Use provided transport instance or create one
        if self._transport_instance is not None:
            transport = self._transport_instance
        else:
            transport = get_transport(self._transport_type)

        self._rx_buffer.clear()
        self._client = ThreadedClient(
            transport,
            receive_size=4096,
            auto_disconnect_timeout=30,
        )
        self._client.connect(self._address, self._port)

        # Initialize session with GET_ACCESSORY_INFO
        battery_level, _ = self._perform_task(
            GetAccessoryInfoTask(is_slim=self._is_slim)
        )
        self._battery_level = battery_level

        logger.debug(f"Connected to Kodak Step; Battery: {battery_level}%")

        # Required delay after initialization
        time.sleep(0.5)

    def disconnect(self) -> None:
        """Disconnect from the printer."""
        if self._client is not None:
            self._client.disconnect()
            self._client = None

    def print(
        self,
        image_path: str,
        auto_crop: bool = True,
        quality: int = 100,
        copies: int = 1,
        transfer_timeout: int = 60,
        **options,
    ) -> None:
        """Print an image.

        Returns once the printer has the whole image; the print itself takes longer.

        Args:
            image_path: Path to image file.
            auto_crop: If True, crop to fill. If False, fit with letterboxing.
            quality: JPEG quality (1-100).
            copies: Number of copies to print (1-255).
            transfer_timeout: Seconds to wait for transfer completion.
            **options: Additional options (ignored).

        Raises:
            PrintError: If print fails.
            LowBatteryError: If battery too low.
            CoverOpenError: If cover is open.
            NoPaperError: If no paper.
            TimeoutError: If the image is not sent within transfer_timeout.
        """
        # Prepare image data
        image_data = prepare_image(image_path, auto_crop=auto_crop, quality=quality)
        image_length = len(image_data)

        # Check printer is ready
        self._check_print_worthiness()

        # Required delay after GET_ACCESSORY_INFO, which the check above just sent
        time.sleep(0.5)

        # Prepare printer for image transfer. Paper and cover problems show up here:
        # there is no separate paper query the printer answers reliably.
        error_code = self._perform_task(PrintReadyTask(image_length, num_copies=copies))
        self._raise_for_print_error(error_code)

        # Required delay after PRINT_READY
        time.sleep(0.1)

        # Send image data in chunks
        start_index = 0
        while start_index < image_length:
            end_index = min(start_index + CHUNK_SIZE, image_length)
            chunk = image_data[start_index:end_index]
            self._client.outbound_q.put(chunk)
            start_index = end_index

            # Inter-chunk delay
            time.sleep(INTER_CHUNK_DELAY_MS / 1000.0)

        self._finish_transfer(transfer_timeout)

        logger.debug("Image sent, printer should start printing...")

    def get_status(self) -> PrinterStatus:
        """Get current printer status.

        Everything comes from the GET_ACCESSORY_INFO reply. Charging is reported as
        unknown: byte 8 of the GET_BATTERY_LEVEL reply read 1 on an unplugged Kodak
        Step. The paper query is not used either: that printer answers it with 1 in
        byte 8 while loaded and ready, so the byte is not an error code.
        """
        battery_level, error_code = self._perform_task(
            GetAccessoryInfoTask(is_slim=self._is_slim)
        )
        self._battery_level = battery_level

        # Determine error message
        error = None
        is_cover_open = False
        if error_code == ERR_COVER_OPEN:
            error = "Cover is open"
            is_cover_open = True
        elif error_code == ERR_NO_PAPER:
            error = "No paper"
        elif error_code != ERR_SUCCESS:
            error = get_error_message(error_code)

        is_ready = error is None and battery_level >= MIN_BATTERY_LEVEL

        return PrinterStatus(
            battery_level=battery_level,
            is_ready=is_ready,
            error=error,
            is_cover_open=is_cover_open,
            is_charging=None,
        )

    def get_settings(self) -> Dict[str, Any]:
        """Get printer settings.

        print_count is None: a Kodak Step did not answer the print count packet.
        """
        auto_off = self._perform_task(GetAutoPowerOffTask())

        return {
            "auto_power_off": auto_off,
            "print_count": None,
        }

    def _check_print_worthiness(self) -> None:
        """Check if printer is ready to print, raise appropriate error if not."""
        status = self.get_status()

        if status.is_cover_open:
            raise CoverOpenError()

        if status.error == "No paper":
            raise NoPaperError()

        if status.battery_level < MIN_BATTERY_LEVEL:
            raise LowBatteryError(
                f"Battery at {status.battery_level}%, need {MIN_BATTERY_LEVEL}%",
                level=status.battery_level,
            )

        if status.error:
            raise PrintError(status.error)

    def _raise_for_print_error(self, error_code: int) -> None:
        """Raise the matching error if the printer refused PRINT_READY."""
        if error_code == ERR_SUCCESS:
            return
        if error_code == ERR_COVER_OPEN:
            raise CoverOpenError()
        if error_code == ERR_NO_PAPER:
            raise NoPaperError()
        if error_code == ERR_LOW_BATTERY:
            raise LowBatteryError(level=self._battery_level)
        raise PrintError(get_error_message(error_code), device_error=str(error_code))

    def _finish_transfer(self, timeout: float) -> None:
        """Wait until the image is sent, then collect what the printer sends back.

        The printer sends packets of its own after the image. Left in the queue they
        would be read as the reply to the next command.
        """
        if not self._client.wait_until_sent(timeout):
            if not self.is_connected:
                raise ConnectionError("Connection lost during image transfer")
            raise TimeoutError(f"Image not sent within {timeout} seconds")

        deadline = time.time() + self.after_image_wait
        try:
            while True:
                packet = self._next_packet(deadline - time.time())
                if packet is None:
                    return
                logger.debug(
                    f"After image: type={packet.command}, sub_type={packet.sub_type}, "
                    f"byte8={packet.error_code}"
                )
                if (packet.command, packet.sub_type) == AFTER_IMAGE_LAST_PACKET:
                    return
        except (ConnectionError, ProtocolError) as e:
            # The printer already has the image, so this does not fail the print.
            logger.debug(f"Stopped waiting for the printer after the image: {e}")

    def _perform_task(self, task: BaseTask):
        """Execute a protocol task and return the result."""
        self._discard_pending()
        self._send_message(task.get_message())
        response = self._receive_message(expected_command=task.response_command)

        return task.process_response(response)

    def _send_message(self, message: bytes) -> None:
        """Send a message via the client queue."""
        if not self.is_connected:
            raise ConnectionError("Not connected")

        self._client.outbound_q.put(message)

    def _discard_pending(self) -> None:
        """Drop anything the printer sent that no command is waiting for."""
        self._rx_buffer.clear()
        if self._client is None:
            return
        while True:
            try:
                self._client.inbound_q.get_nowait()
            except queue.Empty:
                return

    def _next_packet(self, timeout: float) -> Optional[ParsedResponse]:
        """Return the next 34-byte packet from the printer, or None on timeout."""
        deadline = time.time() + timeout

        while len(self._rx_buffer) < PACKET_SIZE:
            remaining = deadline - time.time()
            if remaining <= 0:
                return None
            if not self.is_connected:
                raise ConnectionError("Connection lost")
            try:
                self._rx_buffer += self._client.inbound_q.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue

        data = bytes(self._rx_buffer[:PACKET_SIZE])
        del self._rx_buffer[:PACKET_SIZE]
        try:
            return parse_response(data)
        except ValueError as e:
            self._rx_buffer.clear()
            raise ProtocolError(str(e))

    def _receive_message(
        self, timeout: int = 5, expected_command: Optional[int] = None
    ) -> ParsedResponse:
        """Wait for and parse a response message.

        Args:
            timeout: Seconds to wait.
            expected_command: Byte 6 the reply must carry. Packets of another type
                are skipped. None accepts the next packet.
        """
        deadline = time.time() + timeout

        while True:
            response = self._next_packet(deadline - time.time())
            if response is None:
                raise TimeoutError(f"No response within {timeout} seconds")

            logger.debug(
                f"Received: cmd={response.command}, error={response.error_code}"
            )
            if expected_command is not None and response.command != expected_command:
                continue
            return response
