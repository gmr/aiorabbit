"""Connect to the next URL when a node is not available.
See https://github.com/gmr/aiorabbit/issues/3

"""
import asyncio

import yarl

from aiorabbit import client, exceptions
from . import testing


class ClusterTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        super().setUp()
        # Port 1 refuses the connection, as a node that is down does
        self.down_url = str(yarl.URL(self.rabbitmq_url).with_port(1)
                            .update_query(connection_timeout='0.5'))
        self.up_port = yarl.URL(self.rabbitmq_url).port

    @testing.async_test
    async def test_connect_fails_when_no_url_is_available(self):
        self.client = client.Client(
            [self.down_url, self.down_url], loop=self.loop)
        with self.assertRaises(OSError):
            await self.client.connect()
        self.assertEqual(self.client._status, client._ConnectionStatus.CLOSED)

    @testing.async_test
    async def test_failed_connect_keeps_url_order(self):
        other_down_url = str(yarl.URL(self.down_url).with_port(2))
        self.client = client.Client(
            [self.down_url, other_down_url], loop=self.loop)
        with self.assertRaises(OSError):
            await self.client.connect()
        self.assertEqual([url.port for url in self.client._urls], [1, 2])

    @testing.async_test
    async def test_connect_and_reconnect_to_next_url(self):
        self.client = client.Client(
            [self.down_url, self.rabbitmq_url], loop=self.loop)
        await self.connect()
        self.assertEqual(self.client._url.port, self.up_port)
        self.assertEqual(self.client._status, client._ConnectionStatus.OPEN)
        # Reconnect starts with the URL that connected
        async with self.client._rpc_lock:
            await self.client._reconnect()
        self.assertEqual(self.client._url.port, self.up_port)
        await self.client.queue_declare(self.uuid4(), exclusive=True)

    def test_no_urls(self):
        with self.assertRaises(ValueError):
            client.Client([], loop=self.loop)

    async def silent_server(self) -> asyncio.AbstractServer:
        """A node that accepts the TCP connection, then sends nothing"""
        server = await asyncio.start_server(
            lambda _reader, _writer: None, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        self.silent_url = str(
            yarl.URL(self.rabbitmq_url).with_host('127.0.0.1')
            .with_port(port).update_query(connection_timeout='0.5'))
        return server

    @testing.async_test
    async def test_connect_after_node_that_does_not_answer(self):
        server = await self.silent_server()
        self.client = client.Client(
            [self.silent_url, self.rabbitmq_url], loop=self.loop)
        try:
            await self.connect()
        finally:
            server.close()
        self.assertEqual(self.client._url.port, self.up_port)

    @testing.async_test
    async def test_failed_reconnect_closes_last_attempt(self):
        server = await self.silent_server()
        self.client = client.Client([self.silent_url], loop=self.loop)
        try:
            async with self.client._rpc_lock:
                with self.assertRaises(asyncio.TimeoutError):
                    await self.client._reconnect()
        finally:
            server.close()
        self.assertIsNone(self.client._transport)
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_close_ends_pending_connect(self):
        """A connect that close() ended must not reset a newer connection
        when its timeout expires (#39)

        """
        server = await self.silent_server()
        self.client = client.Client([self.silent_url], loop=self.loop)
        try:
            pending = self.loop.create_task(self.client.connect())
            await asyncio.sleep(0.1)
            await self.client.close()
            self.client._urls = [yarl.URL(self.rabbitmq_url)]
            await self.client.connect()
            with self.assertRaises(exceptions.ConnectionClosedException):
                await pending
        finally:
            server.close()
        self.assertTrue(self.client.is_connected)
        await self.client.queue_declare(self.uuid4(), exclusive=True)

    @testing.async_test
    async def test_close_ends_connect_after_tcp_setup(self):
        """A cancel that arrives as the TCP connect ends must still end the
        connect. On Python 3.11, asyncio.wait_for drops that cancel (#39)

        """
        server = await self.silent_server()
        self.client = client.Client([self.silent_url], loop=self.loop)
        create_connection = self.loop.create_connection

        async def connect_then_cancel(*args, **kwargs):
            result = await create_connection(*args, **kwargs)
            self.client._connect_task.cancel()
            return result

        self.loop.create_connection = connect_then_cancel
        try:
            start = self.loop.time()
            with self.assertRaises(exceptions.ConnectionClosedException):
                await self.client.connect()
        finally:
            del self.loop.create_connection
            server.close()
        # Less than the 0.5 second handshake timeout
        self.assertLess(self.loop.time() - start, 0.4)

    @testing.async_test
    async def test_close_ends_connect_after_tcp_error(self):
        """A cancel that arrives as the TCP connect fails must not try the
        next URL. On Python 3.11, asyncio.wait_for gives the error (#39)

        """
        server = await self.silent_server()
        self.client = client.Client(
            [self.down_url, self.silent_url], loop=self.loop)
        create_connection = self.loop.create_connection
        ports = []

        async def cancel_then_fail(*args, **kwargs):
            ports.append(self.client._url.port)
            if self.client._url.port == 1:
                self.client._connect_task.cancel()
                raise ConnectionRefusedError()
            return await create_connection(*args, **kwargs)

        self.loop.create_connection = cancel_then_fail
        try:
            start = self.loop.time()
            with self.assertRaises(exceptions.ConnectionClosedException):
                await self.client.connect()
        finally:
            del self.loop.create_connection
            server.close()
        # Less than the 0.5 second handshake timeout of the next URL
        self.assertLess(self.loop.time() - start, 0.4)
        self.assertEqual(ports, [1], 'The next URL was not tried')
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_cancelled_close_still_closes_pending_connect(self):
        """A cancel of close() while it waits for the connect must not
        keep the socket of the connect open (#39)

        """
        server = await self.silent_server()
        self.client = client.Client([self.silent_url], loop=self.loop)
        try:
            pending = self.loop.create_task(self.client.connect())
            await asyncio.sleep(0.1)
            self.assertIsNotNone(self.client._transport)
            closing = self.loop.create_task(self.client.close())
            await asyncio.sleep(0)  # close() now waits for the connect
            closing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await closing
            with self.assertRaises(exceptions.ConnectionClosedException):
                await pending
        finally:
            server.close()
        self.assertIsNone(self.client._transport)
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_cancelled_connect_keeps_newer_connect(self):
        """A cancelled connect does not reset the client when a newer
        connect owns it (#39)

        """
        server = await self.silent_server()
        self.client = client.Client([self.silent_url], loop=self.loop)
        try:
            pending = self.loop.create_task(self.client.connect())
            await asyncio.sleep(0.1)
            stale = self.client._connect_task
            newer = self.loop.create_future()
            self.client._connect_task = newer  # As if connect() ran again
            stale.cancel()
            with self.assertRaises(exceptions.ConnectionClosedException):
                await pending
            self.assertIsNotNone(self.client._transport)
            self.assertIs(self.client._connect_task, newer)
        finally:
            self.client._connect_task = None
            self.client._reset()
            server.close()
