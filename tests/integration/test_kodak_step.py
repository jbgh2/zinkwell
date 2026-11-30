"""Integration tests for Kodak Step printer.

Tests the full flow of printer operations. MockTransport simulates single
responses; RecordedKodakStep answers the way a real Kodak Step did.
"""

import time

import pytest

from tests.mocks import MockTransport, RecordedKodakStep
from zinkwell.devices.kodak_step import KodakStepPrinter
from zinkwell.devices.kodak_step.protocol import (
    PACKET_SIZE,
    HEADER,
    CMD_GET_ACCESSORY_INFO,
    CMD_GET_BATTERY_LEVEL,
    CMD_GET_PAGE_TYPE,
    CMD_GET_AUTO_POWER_OFF,
    CMD_PRINT_READY,
    FLAG_STANDARD_DEVICE,
    FLAG_SLIM_DEVICE,
    ERR_SUCCESS,
    ERR_NO_PAPER,
    ERR_COVER_OPEN,
)
from zinkwell.exceptions import (
    LowBatteryError,
    CoverOpenError,
    NoPaperError,
    PrintError,
)


def build_accessory_info_response(battery: int = 80, error_code: int = ERR_SUCCESS) -> bytes:
    """Build an accessory info response with battery level and error code."""
    data = bytearray(PACKET_SIZE)
    data[0:4] = HEADER
    data[6] = CMD_GET_ACCESSORY_INFO
    data[8] = error_code
    data[12] = battery
    return bytes(data)


def build_auto_power_off_response(minutes: int = 5) -> bytes:
    """Build an auto power off response."""
    data = bytearray(PACKET_SIZE)
    data[0:4] = HEADER
    data[6] = CMD_GET_AUTO_POWER_OFF
    data[8] = minutes
    return bytes(data)


def get_accessory_info_prefix(is_slim: bool = False) -> bytes:
    """Get the 8-byte prefix for GET_ACCESSORY_INFO command."""
    prefix = bytearray(8)
    prefix[0:4] = HEADER
    prefix[4] = 0x00
    prefix[5] = FLAG_SLIM_DEVICE if is_slim else FLAG_STANDARD_DEVICE
    prefix[6] = CMD_GET_ACCESSORY_INFO
    prefix[7] = 0x00
    return bytes(prefix)


def get_auto_power_off_prefix() -> bytes:
    """Get the 8-byte prefix for GET_AUTO_POWER_OFF command."""
    prefix = bytearray(8)
    prefix[0:4] = HEADER
    prefix[4] = 0x00
    prefix[5] = 0x00
    prefix[6] = CMD_GET_AUTO_POWER_OFF
    prefix[7] = 0x00
    return bytes(prefix)


@pytest.fixture
def image_path(tmp_path):
    """A small image file to print."""
    from PIL import Image

    path = tmp_path / "test.jpg"
    Image.new("RGB", (100, 100), "red").save(path)
    return str(path)


def commands_sent(transport) -> list:
    """(byte 6, byte 7) of every command packet the client sent."""
    return [(cmd[6], cmd[7]) for cmd in transport.sent_commands]


class TestKodakStepConnection:
    """Tests for connection flow."""

    def test_connect_establishes_session(self):
        """Connect should establish session and get battery."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(battery=75),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()

        assert printer.is_connected
        assert len(mock.sent_commands) == 1
        printer.disconnect()

    def test_connect_slim_device(self):
        """Connect should use slim variant for Step Slim."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(is_slim=True): build_accessory_info_response(battery=75),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock, is_slim=True)
        printer.connect()

        assert printer.is_connected
        # Verify slim flag was used
        sent_cmd = mock.sent_commands[0]
        assert sent_cmd[5] == FLAG_SLIM_DEVICE
        printer.disconnect()

    def test_disconnect_cleans_up(self):
        """Disconnect should clean up client."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()
        assert printer.is_connected

        printer.disconnect()
        assert not printer.is_connected


class TestKodakStepStatus:
    """Tests for get_status flow."""

    def test_get_status_returns_battery(self):
        """get_status should return battery level."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(battery=65),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()
        mock.clear()

        status = printer.get_status()

        assert status.battery_level == 65
        assert status.is_ready
        printer.disconnect()

    def test_get_status_cover_open(self):
        """get_status should detect cover open."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(
                battery=80, error_code=ERR_COVER_OPEN
            ),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()
        mock.clear()

        status = printer.get_status()

        assert status.is_cover_open
        assert not status.is_ready
        assert status.error == "Cover is open"
        printer.disconnect()

    def test_get_status_no_paper(self):
        """get_status should detect no paper."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(
                battery=80, error_code=ERR_NO_PAPER
            ),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()
        mock.clear()

        status = printer.get_status()

        assert not status.is_ready
        assert status.error == "No paper"
        printer.disconnect()

    def test_get_status_asks_only_for_accessory_info(self):
        """get_status should not send the battery level or page type queries."""
        transport = RecordedKodakStep()

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()
        printer.get_status()

        sent = [command for command, _ in commands_sent(transport)]
        assert CMD_GET_BATTERY_LEVEL not in sent
        assert CMD_GET_PAGE_TYPE not in sent
        printer.disconnect()


class TestKodakStepPrintChecks:
    """Tests for pre-print validation."""

    def test_print_rejects_cover_open(self, image_path):
        """Print should raise CoverOpenError if cover is open."""
        transport = RecordedKodakStep(accessory_error=ERR_COVER_OPEN)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        with pytest.raises(CoverOpenError):
            printer.print(image_path)

        printer.disconnect()

    def test_print_rejects_no_paper(self, image_path):
        """Print should raise NoPaperError if no paper."""
        transport = RecordedKodakStep(accessory_error=ERR_NO_PAPER)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        with pytest.raises(NoPaperError):
            printer.print(image_path)

        printer.disconnect()

    def test_print_rejects_low_battery(self, image_path):
        """Print should raise LowBatteryError if battery below 30%."""
        transport = RecordedKodakStep(battery=20)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        with pytest.raises(LowBatteryError):
            printer.print(image_path)

        assert transport.image_bytes == 0
        printer.disconnect()

    def test_print_raises_when_print_ready_is_refused(self, image_path):
        """An error in the PRINT_READY reply should stop the print before any image data."""
        transport = RecordedKodakStep(print_ready_error=ERR_NO_PAPER)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        with pytest.raises(NoPaperError):
            printer.print(image_path)

        assert transport.image_bytes == 0
        printer.disconnect()

    def test_print_raises_print_error_for_other_refusals(self, image_path):
        """Any other PRINT_READY error should raise PrintError."""
        transport = RecordedKodakStep(print_ready_error=0x09)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        with pytest.raises(PrintError, match="Printer busy"):
            printer.print(image_path)

        printer.disconnect()


class TestKodakStepRealPrinterReplies:
    """The client against the replies a real Kodak Step gave."""

    def test_connects_on_channel_2_by_default(self):
        """The printer's Serial Port service is on RFCOMM channel 2."""
        transport = RecordedKodakStep()

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        assert transport.port == 2
        printer.disconnect()

    def test_status_is_ready_with_charging_unknown(self):
        """A loaded, unplugged printer is ready; charging cannot be read."""
        transport = RecordedKodakStep(battery=56)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()

        status = printer.get_status()

        assert status.is_ready
        assert status.error is None
        assert status.battery_level == 56
        assert status.is_charging is None
        printer.disconnect()

    def test_print_sends_the_whole_image(self, image_path):
        """print() should return only after every image byte has been sent."""
        transport = RecordedKodakStep()

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()
        printer.print(image_path)
        printer.disconnect()

        print_ready = [cmd for cmd in transport.sent_commands if (cmd[6], cmd[7]) == (CMD_PRINT_READY, 0)]
        assert len(print_ready) == 1
        announced = int.from_bytes(print_ready[0][8:11], "big")
        assert announced > 0
        assert transport.image_bytes == announced

    def test_print_sends_only_handshake_and_print_ready(self, image_path):
        """The sequence that printed: accessory info, then PRINT_READY, then the image."""
        transport = RecordedKodakStep()

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()
        printer.print(image_path)
        printer.disconnect()

        assert commands_sent(transport) == [
            (CMD_GET_ACCESSORY_INFO, 0),  # connect
            (CMD_GET_ACCESSORY_INFO, 0),  # readiness check
            (CMD_PRINT_READY, 0),
        ]

    def test_status_after_print_ignores_the_printers_own_packets(self, image_path):
        """The packets the printer sends after an image must not be read as replies."""
        transport = RecordedKodakStep(battery=56)

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.connect()
        printer.print(image_path)

        status = printer.get_status()

        assert status.battery_level == 56
        assert status.is_ready
        printer.disconnect()

    def test_late_packet_is_not_read_as_accessory_info(self, image_path):
        """A packet that arrives after print() gave up waiting is skipped by type."""
        transport = RecordedKodakStep(battery=56, after_image_delays=(0.05, 1.5))

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=transport)
        printer.after_image_wait = 0.2
        printer.connect()
        printer.print(image_path)

        time.sleep(1.6)  # the last packet is now waiting, unread
        status = printer.get_status()

        assert status.battery_level == 56
        printer.disconnect()


class TestKodakStepSettings:
    """Tests for settings flow."""

    def test_get_settings_returns_values(self):
        """get_settings should return auto power off; print count is unknown."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(),
            get_auto_power_off_prefix(): build_auto_power_off_response(minutes=10),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()
        mock.clear()

        settings = printer.get_settings()

        assert settings["auto_power_off"] == 10
        assert settings["print_count"] is None
        assert len(mock.sent_commands) == 1
        printer.disconnect()


class TestKodakStepInfo:
    """Tests for printer info."""

    def test_info_standard_device(self):
        """Info should show standard device name."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock, is_slim=False)
        printer.connect()

        info = printer.info

        assert info.name == "Kodak Step"
        assert info.model == "kodak_step"
        printer.disconnect()

    def test_info_slim_device(self):
        """Info should show slim device name."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(is_slim=True): build_accessory_info_response(),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock, is_slim=True)
        printer.connect()

        info = printer.info

        assert info.name == "Kodak Step Slim"
        printer.disconnect()


class TestKodakStepCapabilities:
    """Tests for printer capabilities."""

    def test_capabilities_property(self):
        """Printer should expose capabilities."""
        mock = MockTransport(responses={
            get_accessory_info_prefix(): build_accessory_info_response(),
        })

        printer = KodakStepPrinter("AA:BB:CC:DD:EE:FF", transport=mock)
        printer.connect()

        caps = printer.capabilities

        assert caps.can_get_status is True
        assert caps.can_get_battery is True
        assert caps.can_configure_settings is True
        assert caps.can_reboot is False
        assert caps.supports_multiple_copies is True
        assert caps.min_battery_for_print == 30
        printer.disconnect()
