"""Unit tests for ThreadedClient."""

import time
from unittest.mock import MagicMock

import pytest

from zinkwell.utils.threading import ThreadedClient
from zinkwell.exceptions import TransportError


class TestThreadedClientTransportErrors:
    """Tests for transport error handling in the I/O thread."""

    def test_transport_error_clears_alive_flag(self):
        """Transport error during send should clear alive flag."""
        mock_transport = MagicMock()
        mock_transport.is_connected.return_value = True
        mock_transport.send.side_effect = TransportError("Connection lost")

        client = ThreadedClient(mock_transport)
        client.alive.set()
        client.start()

        # Queue a message to trigger send
        client.outbound_q.put(b"test")

        # Wait for thread to process and exit
        client.join(timeout=1)

        # alive should be cleared after transport error
        assert not client.alive.is_set()

    def test_os_error_clears_alive_flag(self):
        """OSError during send should clear alive flag."""
        mock_transport = MagicMock()
        mock_transport.is_connected.return_value = True
        mock_transport.send.side_effect = OSError("Bluetooth disconnected")

        client = ThreadedClient(mock_transport)
        client.alive.set()
        client.start()

        # Queue a message to trigger send
        client.outbound_q.put(b"test")

        # Wait for thread to process and exit
        client.join(timeout=1)

        assert not client.alive.is_set()

    def test_normal_disconnect_clears_alive_flag(self):
        """Normal disconnect should clear alive flag."""
        mock_transport = MagicMock()
        mock_transport.is_connected.return_value = False

        client = ThreadedClient(mock_transport)
        client.alive.set()
        client.start()

        # Thread should exit because is_connected returns False
        client.join(timeout=1)

        assert not client.alive.is_set()


class TestThreadedClientWaitUntilSent:
    """Tests for wait_until_sent."""

    def test_returns_true_once_queue_is_sent(self):
        """wait_until_sent should return True after every message went out."""
        mock_transport = MagicMock()
        mock_transport.is_connected.return_value = True
        mock_transport.recv.side_effect = BlockingIOError

        client = ThreadedClient(mock_transport)
        client.alive.set()
        client.start()

        for _ in range(3):
            client.outbound_q.put(b"chunk")

        assert client.wait_until_sent(timeout=2)
        assert mock_transport.send.call_count == 3

        client.alive.clear()
        client.join(timeout=1)

    def test_returns_false_when_connection_is_lost(self):
        """wait_until_sent should give up when the I/O thread has stopped."""
        mock_transport = MagicMock()
        mock_transport.is_connected.return_value = True
        mock_transport.send.side_effect = TransportError("Connection lost")

        client = ThreadedClient(mock_transport)
        client.alive.set()
        client.start()

        client.outbound_q.put(b"first")
        client.outbound_q.put(b"second")

        assert not client.wait_until_sent(timeout=2)
