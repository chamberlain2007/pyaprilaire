# pylint: disable=redefined-outer-name,missing-function-docstring,missing-module-docstring,protected-access
import asyncio
import logging
from asyncio import Protocol
from unittest.mock import AsyncMock, Mock, patch

import pytest

from pyaprilaire.client import SocketClient


@pytest.fixture
def client():
    return SocketClient(None, None, None)


def patch_socket(func):
    async def wrapper(client, *args, **kwargs):
        state_changed_mock = Mock()
        create_connection_mock = AsyncMock(return_value=(Mock(), Mock()))
        create_protocol_mock = Mock(spec=Protocol)

        with (
            patch(
                "asyncio.BaseEventLoop.create_connection",
                new=create_connection_mock,
            ),
            patch(
                "pyaprilaire.socket_client.SocketClient.state_changed",
                new=state_changed_mock,
            ),
            patch(
                "pyaprilaire.socket_client.SocketClient.create_protocol",
                new=create_protocol_mock,
            ),
        ):
            await func(client, *args, **kwargs)

    return wrapper


@patch_socket
async def test_client_status(client: SocketClient):
    await client.start_listen()

    assert not client.stopped
    assert client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting

    client._disconnect()

    assert not client.stopped
    assert not client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting

    client.stop_listen()

    assert client.stopped
    assert not client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting


@patch_socket
async def test_auto_reconnect_loop(client: SocketClient):
    client.reconnect_interval = 0.01

    first_call = True

    async def _reconnect_nowait(*args, **kwargs):  # pylint: disable=unused-arguments
        if not first_call:
            assert client.auto_reconnecting

        client.connected = True
        client.reconnecting = False
        client.auto_reconnecting = False

    with patch(
        "pyaprilaire.socket_client.SocketClient._reconnect", new=_reconnect_nowait
    ):
        await client.start_listen()
        await client._auto_reconnect_loop()

    assert not client.stopped
    assert client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting


@patch_socket
async def test_auto_reconnect_loop_cancelled(client: SocketClient):
    client.reconnect_interval = 0.01

    async def _reconnect_nowait(self: SocketClient):
        self.connected = True
        self.reconnecting = False

    wait_for_mock = AsyncMock(side_effect=asyncio.CancelledError)

    with (
        patch(
            "pyaprilaire.socket_client.SocketClient._reconnect", new=_reconnect_nowait
        ),
        patch("asyncio.wait_for", new=wait_for_mock),
    ):
        await client.start_listen()
        await client._auto_reconnect_loop()

    assert not client.stopped
    assert client.connected
    assert not client.reconnecting


@patch_socket
async def test_auto_reconnect_loop_stopped(client: SocketClient):
    client.reconnect_interval = 0.01
    client.connected = False
    client.stopped = True

    await client._auto_reconnect_loop()

    assert client.stopped
    assert not client.connected
    assert not client.reconnecting


@patch_socket
async def test_cancel_auto_reconnect_loop(client: SocketClient):
    client.reconnect_interval = 1
    client.connected = True
    client.stopped = False

    async def cancel_auto_reconnect_loop():
        while not client.reconnect_break_future:
            await asyncio.sleep(0.01)
        client._cancel_auto_reconnect_loop()

    await asyncio.gather(cancel_auto_reconnect_loop(), client._auto_reconnect_loop())


@patch_socket
async def test_cancel_auto_reconnect_loop_state_error(client: SocketClient):
    loop = asyncio.get_event_loop()
    future = loop.create_future()

    client.reconnect_break_future = future

    future.set_result(None)

    client._cancel_auto_reconnect_loop()


@patch_socket
async def test_reconnect(client: SocketClient):
    client.stopped = False

    sleep_mock = AsyncMock()

    with patch("asyncio.sleep", new=sleep_mock):
        await client._reconnect(10)

    assert sleep_mock.await_count == 1
    assert not client.stopped
    assert client.connected
    assert not client.reconnecting


async def test_reconnect_exception(client: SocketClient):
    client.stopped = False

    sleep_mock = AsyncMock()

    def create_connection(*args, **kwargs):  # pylint: disable=unused-arguments
        client.cancelled = True
        raise Exception("Test failure")  # pylint: disable=broad-exception-raised

    create_connection_mock = AsyncMock(side_effect=create_connection)

    with (
        patch("asyncio.sleep", new=sleep_mock),
        patch("asyncio.BaseEventLoop.create_connection", new=create_connection_mock),
    ):
        await client._reconnect(10)

    assert sleep_mock.await_count == 1
    assert not client.stopped
    assert not client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting


@patch_socket
async def test_reconnect_reconnecting(client: SocketClient):
    client.stopped = False
    client.connected = True
    client.reconnecting = True

    sleep_mock = AsyncMock()

    with patch("asyncio.sleep", new=sleep_mock):
        await client._reconnect(10)

    assert sleep_mock.await_count == 0
    assert not client.stopped
    assert client.connected
    assert client.reconnecting


@patch_socket
async def test_reconnect_stopped(client: SocketClient):
    client.stopped = True

    sleep_mock = AsyncMock()

    with patch("asyncio.sleep", new=sleep_mock):
        await client._reconnect(10)

    assert sleep_mock.await_count == 0
    assert client.stopped
    assert not client.connected
    assert not client.reconnecting


async def test_reconnect_exception_no_retry_when_stopped(client: SocketClient):
    client.stopped = False

    sleep_mock = AsyncMock()

    def create_connection(*args, **kwargs):  # pylint: disable=unused-arguments
        # Simulate stop_listen() being called while the connection attempt
        # is in flight (e.g. from another task).
        client.stopped = True
        raise Exception("Test failure")  # pylint: disable=broad-exception-raised

    create_connection_mock = AsyncMock(side_effect=create_connection)
    ensure_future_mock = Mock()

    with (
        patch("asyncio.sleep", new=sleep_mock),
        patch("asyncio.BaseEventLoop.create_connection", new=create_connection_mock),
        patch("asyncio.ensure_future", new=ensure_future_mock),
    ):
        await client._reconnect(10)

    assert sleep_mock.await_count == 1
    assert client.stopped
    assert not client.connected
    assert not client.reconnecting
    ensure_future_mock.assert_not_called()


@patch_socket
async def test_reconnect_noop_after_stop_listen(client: SocketClient):
    """A reconnect triggered after stop_listen() (e.g. by the protocol's
    connection_lost handler firing once the transport actually closes) must
    not open a new connection."""

    await client.start_listen()

    assert client.connected
    assert not client.stopped

    client.stop_listen()

    assert client.stopped
    assert not client.connected

    await client._reconnect()

    assert client.stopped
    assert not client.connected
    assert not client.reconnecting


@patch_socket
async def test_reconnect_once(client: SocketClient):
    await client._reconnect_once()

    assert client.connected
    assert not client.reconnecting
    assert not client.auto_reconnecting


def test_connection_established_logged(client: SocketClient, caplog):
    with caplog.at_level(logging.INFO, logger="pyaprilaire.socket_client"):
        client._connection_established()

    assert "AprilAire connection made" in caplog.text
    assert client.connected


def test_connection_established_silent_for_auto_reconnect(client: SocketClient, caplog):
    client.auto_reconnecting = True

    with caplog.at_level(logging.INFO, logger="pyaprilaire.socket_client"):
        client._connection_established()

    assert "AprilAire connection made" not in caplog.text
    assert client.connected
    assert not client.auto_reconnecting


def gated_sleep(gate: asyncio.Event, sleeps: list):
    """Hold the 10 second reconnect backoff on `gate`, leaving every other
    sleep real"""
    real_sleep = asyncio.sleep

    async def sleep(seconds, *args, **kwargs):
        if seconds != 10:
            return await real_sleep(seconds, *args, **kwargs)

        sleeps.append(seconds)
        await gate.wait()

    return sleep


async def wait_until(condition):
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("condition never became true")


@patch_socket
async def test_stop_during_reconnect_backoff(client: SocketClient):
    await client.start_listen()

    gate = asyncio.Event()
    sleeps = []

    with patch("asyncio.sleep", new=gated_sleep(gate, sleeps)):
        task = asyncio.ensure_future(client._reconnect(10))
        await wait_until(lambda: sleeps)

        client.stop_listen()
        create_connection = asyncio.BaseEventLoop.create_connection
        create_connection.reset_mock()

        gate.set()
        await task

    create_connection.assert_not_awaited()
    assert client.stopped
    assert not client.connected
    assert not client.reconnecting


@patch_socket
async def test_restart_during_reconnect_backoff(client: SocketClient):
    await client.start_listen()

    gate = asyncio.Event()
    sleeps = []

    with patch("asyncio.sleep", new=gated_sleep(gate, sleeps)):
        stale = asyncio.ensure_future(client._reconnect(10))
        await wait_until(lambda: sleeps)

        client.stop_listen()
        await client.start_listen()
        current_protocol = client.protocol
        create_connection = asyncio.BaseEventLoop.create_connection
        create_connection.reset_mock()

        gate.set()
        await stale

    create_connection.assert_not_awaited()
    assert client.protocol is current_protocol
    assert client.connected
    assert not client.reconnecting


@patch_socket
async def test_start_listen_once_during_reconnect_backoff(client: SocketClient):
    await client.start_listen()

    gate = asyncio.Event()
    sleeps = []

    with patch("asyncio.sleep", new=gated_sleep(gate, sleeps)):
        stale = asyncio.ensure_future(client._reconnect(10))
        await wait_until(lambda: sleeps)

        await client.start_listen_once()
        current_protocol = client.protocol
        create_connection = asyncio.BaseEventLoop.create_connection
        create_connection.reset_mock()

        gate.set()
        await stale

    create_connection.assert_not_awaited()
    assert client.protocol is current_protocol
    assert client.connected


@patch_socket
async def test_cancel_during_reconnect_backoff(client: SocketClient):
    await client.start_listen()

    gate = asyncio.Event()
    sleeps = []

    with patch("asyncio.sleep", new=gated_sleep(gate, sleeps)):
        task = asyncio.ensure_future(client._reconnect(10))
        await wait_until(lambda: sleeps)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert not client.stopped
    assert not client.reconnecting

    await client._reconnect()

    assert client.connected


async def test_stop_during_dial(client: SocketClient):
    dialing = asyncio.Event()
    release = asyncio.Event()
    transport = Mock()

    async def create_connection(*args, **kwargs):  # pylint: disable=unused-argument
        dialing.set()
        await release.wait()
        return transport, Mock()

    with (
        patch("asyncio.BaseEventLoop.create_connection", new=create_connection),
        patch("pyaprilaire.socket_client.SocketClient.state_changed", new=Mock()),
        patch(
            "pyaprilaire.socket_client.SocketClient.create_protocol",
            new=Mock(spec=Protocol),
        ),
        patch("asyncio.ensure_future") as ensure_future,
    ):
        client.stopped = False
        task = asyncio.get_running_loop().create_task(client._reconnect())
        await dialing.wait()

        client.stop_listen()
        release.set()
        await task

    transport.close.assert_called_once()
    ensure_future.assert_not_called()
    assert client.stopped
    assert not client.connected
    assert not client.reconnecting


async def test_stale_dial_failure_does_not_retry(client: SocketClient):
    dialing = asyncio.Event()
    release = asyncio.Event()

    async def create_connection(*args, **kwargs):  # pylint: disable=unused-argument
        dialing.set()
        await release.wait()
        raise OSError("Test failure")

    with (
        patch("asyncio.BaseEventLoop.create_connection", new=create_connection),
        patch("pyaprilaire.socket_client.SocketClient.state_changed", new=Mock()),
        patch(
            "pyaprilaire.socket_client.SocketClient.create_protocol",
            new=Mock(spec=Protocol),
        ),
    ):
        client.stopped = False
        task = asyncio.get_running_loop().create_task(client._reconnect())
        await dialing.wait()

        client.stop_listen()
        client.stopped = False
        client.reconnecting = True

        with patch("asyncio.ensure_future") as ensure_future:
            release.set()
            await task

    ensure_future.assert_not_called()
    assert client.reconnecting


async def test_reconnect_once_failure_clears_reconnecting(client: SocketClient):
    with (
        patch(
            "asyncio.BaseEventLoop.create_connection",
            new=AsyncMock(side_effect=OSError("refused")),
        ),
        patch("pyaprilaire.socket_client.SocketClient.state_changed", new=Mock()),
        patch(
            "pyaprilaire.socket_client.SocketClient.create_protocol",
            new=Mock(spec=Protocol),
        ),
        pytest.raises(OSError),
    ):
        await client._reconnect_once()

    assert not client.reconnecting


@patch_socket
async def test_auto_reconnect_loop_hands_off_after_reconnect(client: SocketClient):
    client.reconnect_interval = 0.01
    await client.start_listen()

    # Like a real reconnect, clear the break future the loop waits on.
    with patch(
        "pyaprilaire.socket_client.SocketClient._reconnect",
        new=AsyncMock(side_effect=lambda _: client._cancel_auto_reconnect_loop()),
    ) as reconnect:
        await asyncio.wait_for(client._auto_reconnect_loop(), 1)

    reconnect.assert_awaited_once_with(10)


@pytest.mark.parametrize("reconnect", ["_reconnect", "_reconnect_once"])
async def test_reconnect_clears_reconnecting_when_state_callback_fails(
    client: SocketClient, reconnect: str
):
    client.stopped = False

    with (
        patch(
            "pyaprilaire.socket_client.SocketClient.state_changed",
            new=Mock(side_effect=[RuntimeError("callback"), None]),
        ),
        pytest.raises(RuntimeError),
    ):
        await getattr(client, reconnect)()

    assert not client.reconnecting
