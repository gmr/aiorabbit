"""The connection status is one field, apart from the frame state.
See https://github.com/gmr/aiorabbit/issues/31

"""
from pamqp import commands, heartbeat
import yarl

from aiorabbit import client
from . import testing

Status = client._ConnectionStatus


class ConnectionStatusTestCase(testing.ClientTestCase):

    def tearDown(self) -> None:
        try:
            if self.client.is_closed:
                # Release the transport of an injected terminal status
                self.client._reset()
        finally:
            super().tearDown()

    def assert_status(self, value: Status) -> None:
        self.assertEqual(self.client._status, value)
        self.assertEqual(self.client.is_closed, value != Status.OPEN)
        self.assertEqual(self.client.is_connected, value == Status.OPEN)

    def test_new_client_is_disconnected(self):
        self.assert_status(Status.DISCONNECTED)

    @testing.async_test
    async def test_connect_and_close(self):
        await self.connect()
        self.assert_status(Status.OPEN)
        await self.close()
        self.assert_status(Status.CLOSED)

    @testing.async_test
    async def test_failed_connect_is_closed(self):
        self.client = client.Client(
            str(yarl.URL(self.rabbitmq_url).with_port(1)), loop=self.loop)
        with self.assertRaises(OSError):
            await self.client.connect()
        self.assert_status(Status.CLOSED)

    @testing.async_test
    async def test_socket_lost(self):
        await self.connect()
        self.client._on_disconnected(self.client._protocol, None)
        self.assert_status(Status.FAILED)
        await self.client.connect()
        self.assert_status(Status.OPEN)

    @testing.async_test
    async def test_remote_close_normal(self):
        await self.connect()
        self.client._on_remote_close(200, 'Normal')
        self.assert_status(Status.CLOSED)

    @testing.async_test
    async def test_remote_close_heartbeat_timeout(self):
        await self.connect()
        self.client._on_remote_close(599, 'Too many missed heartbeats')
        self.assert_status(Status.CLOSED)

    @testing.async_test
    async def test_remote_close_error(self):
        await self.connect()
        self.client._on_remote_close(320, 'CONNECTION_FORCED')
        self.assert_status(Status.FAILED)
        await self.client.connect()
        self.assert_status(Status.OPEN)

    @testing.async_test
    async def test_unsupported_frame(self):
        await self.connect()
        self.client._process_frame(1, heartbeat.Heartbeat())
        self.assert_status(Status.FAILED)

    @testing.async_test
    async def test_unsupported_channel0_frame(self):
        await self.connect()
        self.client._process_frame(0, commands.Channel.Open())
        self.assert_status(Status.FAILED)
