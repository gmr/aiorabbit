"""Tests for connection and channel lifecycle defects found by a review of
the client state handling. Each test case names the defect it covers.

"""
import asyncio
from unittest import mock

from pamqp import body, commands, header

from aiorabbit import channel0, client, exceptions, state
from . import testing


class LifecycleTestCase(testing.ClientTestCase):
    """Declare durable queues. ClientTestCase.tearDown deletes them after
    each test, also when the test fails or the test client is closed

    """
    async def declare(self, name: str = None) -> str:
        name = name or self.uuid4()
        self.cleanup_queues.append(name)
        await self.client.queue_declare(name, durable=True)
        return name


class ClosedClientRequestTestCase(LifecycleTestCase):
    """D1: a request on a closed client must raise, not return stale data"""

    @testing.async_test
    async def test_queue_declare_raises_when_closed(self):
        await self.connect()
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        self.assertTrue(self.client.is_closed)
        with self.assertRaises(exceptions.ConnectionClosedException):
            await self.declare()


class LoopExceptionHandlerTestCase(LifecycleTestCase):
    """D2: the client must not take over the loop exception handler"""

    @testing.async_test
    async def test_unrelated_exception_does_not_close_client(self):
        await self.connect()
        self.assertIsNone(self.loop.get_exception_handler())
        self.loop.call_exception_handler({
            'message': 'Unrelated failure',
            'exception': RuntimeError('Unrelated failure')})
        self.assertFalse(self.client.is_closed)
        await self.declare()


class TransportCleanupTestCase(LifecycleTestCase):
    """D3: an old socket must be closed when the client drops it"""

    @testing.async_test
    async def test_reset_closes_transport(self):
        await self.connect()
        transport = self.client._transport
        self.client._reset()
        self.assertTrue(transport.is_closing())

    @testing.async_test
    async def test_reset_cancels_heartbeat_timer(self):
        await self.connect()
        timer = self.client._channel0._heartbeat_timer
        self.assertIsNotNone(timer)
        self.client._reset()
        self.assertTrue(timer.cancelled())

    @testing.async_test
    async def test_close_when_closed_closes_transport(self):
        await self.connect()
        transport = self.client._transport
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        await self.client.close()
        self.assertTrue(transport.is_closing())


class PublisherConfirmsLifecycleTestCase(LifecycleTestCase):
    """D4 and D5: publisher confirms must work on every new channel"""

    async def publish(self) -> bool:
        return await asyncio.wait_for(
            self.client.publish('', self.uuid4(), self.uuid4()), 2)

    @testing.async_test
    async def test_publish_after_channel_error(self):
        await self.connect()
        await self.client.confirm_select()
        with self.assertRaises(exceptions.NotFound):
            await self.client.publish(self.uuid4(), self.uuid4(), b'')
        self.assertTrue(await self.publish())

    @testing.async_test
    async def test_publish_after_reconnect(self):
        await self.connect()
        await self.client.confirm_select()
        self.assertTrue(await self.publish())
        await self.client._reconnect()
        self.assertTrue(await self.publish())

    @testing.async_test
    async def test_publish_after_rpc_channel_error(self):
        await self.connect()
        await self.client.confirm_select()
        self.assertTrue(await self.publish())
        with self.assertRaises(exceptions.NotFound):
            await self.client.queue_declare(self.uuid4(), passive=True)
        self.assertTrue(await self.publish())

    @testing.async_test
    async def test_close_ends_publish_that_waits_on_confirmation(self):
        await self.connect()
        await self.client.confirm_select()
        on_frame = self.client._on_frame

        def drop_ack(channel, value):  # The confirmation never arrives
            if not isinstance(value, commands.Basic.Ack):
                on_frame(channel, value)

        self.client._on_frame = drop_ack
        task = asyncio.ensure_future(self.publish())
        deadline = self.loop.time() + 2
        while not self.client._delivery_tags:
            if task.done():
                await task  # Raise the error of a publish that failed early
            self.assertLess(self.loop.time(), deadline)
            await asyncio.sleep(0.01)
        await self.client.close()
        with self.assertRaises(exceptions.ConnectionClosedException):
            await task

    @testing.async_test
    async def test_cancelled_close_keeps_confirms(self):
        await self.connect()
        await self.client.confirm_select()
        async with self.client._rpc_lock:  # close waits on the lock
            task = asyncio.ensure_future(self.client.close())
            await asyncio.sleep(0.01)
            task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertTrue(await self.publish())

    @testing.async_test
    async def test_publish_raises_when_never_connected(self):
        with self.assertRaises(exceptions.ConnectionClosedException):
            await self.client.publish('', self.uuid4(), b'test')


class TransactionLifecycleTestCase(LifecycleTestCase):
    """D6: a new channel is not in a transaction"""

    @testing.async_test
    async def test_rollback_after_channel_error(self):
        await self.connect()
        await self.client.tx_select()
        with self.assertRaises(exceptions.NotFound):
            await self.client.queue_declare(self.uuid4(), passive=True)
        with self.assertRaises(exceptions.NoTransactionError):
            await self.client.tx_rollback()


class ConsumerLifecycleTestCase(LifecycleTestCase):
    """D7, D8 and D11: consumers end with their channel"""

    def setUp(self) -> None:
        super().setUp()
        self.queue = self.uuid4()

    @testing.async_test
    async def test_basic_consume_after_failed_consume(self):
        """D7"""
        await self.connect()
        with self.assertRaises(exceptions.NotFound):
            await self.client.basic_consume(self.queue, callback=id)
        await self.declare(self.queue)
        received = asyncio.Future()
        await asyncio.wait_for(self.client.basic_consume(
            self.queue, no_ack=True, callback=received.set_result), 2)
        await self.client.publish('', self.queue, b'test')
        msg = await asyncio.wait_for(received, 2)
        self.assertEqual(msg.body, b'test')

    @testing.async_test
    async def test_consume_ends_after_channel_error(self):
        """D8"""
        await self.connect()
        await self.declare(self.queue)
        await self.client.publish('', self.queue, b'test')

        async def consume():
            async for _msg in self.client.consume(self.queue, no_ack=True):
                with self.assertRaises(exceptions.NotFound):
                    await self.client.queue_declare(
                        self.uuid4(), passive=True)

        await asyncio.wait_for(consume(), 2)
        self.assertFalse(self.client.is_closed)

    @testing.async_test
    async def test_consume_closed_while_client_closes(self):
        """A loop that breaks out of consume() does not close the
        generator. The event loop closes it later, which can be while
        close() runs. See https://github.com/gmr/aiorabbit/issues/32

        """
        await self.connect()
        await self.declare(self.queue)
        await self.client.publish('', self.queue, b'test')
        consumer = self.client.consume(self.queue)
        await asyncio.wait_for(consumer.__anext__(), 2)
        closing = asyncio.ensure_future(self.client.close())
        await asyncio.sleep(0)  # close() holds the RPC lock
        await asyncio.wait_for(consumer.aclose(), 2)
        await asyncio.wait_for(closing, 2)
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_consume_drops_unacked_deliveries_of_closed_channel(self):
        await self.connect()
        await self.declare(self.queue)
        await self.client.publish('', self.queue, b'first')
        await self.client.publish('', self.queue, b'second')
        received = []

        async def consume():
            async for msg in self.client.consume(self.queue):
                received.append(msg.body)
                await asyncio.sleep(0.1)  # The second delivery is buffered
                with self.assertRaises(exceptions.NotFound):
                    await self.client.queue_declare(
                        self.uuid4(), passive=True)

        await asyncio.wait_for(consume(), 2)
        self.assertEqual(received, [b'first'])

    @testing.async_test
    async def test_consume_drops_delivery_of_channel_closed_at_start(self):
        await self.connect()
        await self.declare(self.queue)
        await self.client.publish('', self.queue, b'first')
        basic_consume = self.client.basic_consume

        async def close_channel_before_return(*args):
            delivered = asyncio.Event()
            callback = args[-1]

            def on_message(msg):
                callback(msg)
                delivered.set()

            tag = await basic_consume(*args[:-1], on_message)
            await asyncio.wait_for(delivered.wait(), 2)
            with self.assertRaises(exceptions.NotFound):
                await self.client.queue_declare(self.uuid4(), passive=True)
            return tag

        self.client.basic_consume = close_channel_before_return
        received = []
        async for msg in self.client.consume(self.queue):
            received.append(msg.body)  # pragma: nocover
        self.assertEqual(received, [])

    @testing.async_test
    async def test_consume_ends_on_server_cancel(self):
        """D11"""
        await self.connect()
        await self.declare(self.queue)
        other = client.Client(self.rabbitmq_url, loop=self.loop)
        await other.connect()

        async def consume():
            async for _msg in self.client.consume(self.queue):
                pass  # pragma: nocover

        task = asyncio.ensure_future(consume())
        try:
            await asyncio.sleep(0.1)
            await other.queue_delete(self.queue)
            await asyncio.wait_for(task, 2)
        finally:
            task.cancel()  # Does nothing when the task is done
            await other.close()
        self.assertFalse(self.client.is_closed)
        await self.declare()

    @testing.async_test
    async def test_callback_error_does_not_close_client(self):
        await self.connect()
        await self.declare(self.queue)
        received = []

        def on_message(msg):
            received.append(msg)
            if len(received) == 1:
                raise RuntimeError('Callback failure')

        await self.client.basic_consume(
            self.queue, no_ack=True, callback=on_message)
        await self.client.publish('', self.queue, b'first')
        await self.client.publish('', self.queue, b'second')
        while len(received) < 2:
            await asyncio.sleep(0.01)
        self.assertFalse(self.client.is_closed)
        self.assertEqual(received[1].body, b'second')


class ConcurrentBasicGetTestCase(LifecycleTestCase):
    """D9: each basic_get must receive its own reply"""

    @testing.async_test
    async def test_concurrent_basic_get(self):
        await self.connect()
        full, empty = self.uuid4(), self.uuid4()
        await self.declare(full)
        await self.declare(empty)
        await self.client.publish('', full, b'test')
        await asyncio.sleep(0.1)
        msg, nothing = await asyncio.wait_for(asyncio.gather(
            self.client.basic_get(full, no_ack=True),
            self.client.basic_get(empty)), 2)
        self.assertEqual(msg.body, b'test')
        self.assertIsNone(nothing)


class InterleavedFrameTestCase(LifecycleTestCase):
    """D10: frames the broker pushes, and frames sent without a reply, must
    not break a request that is waiting for its reply

    """
    @testing.async_test
    async def test_publish_waits_for_pending_request(self):
        await self.connect()
        declare = asyncio.ensure_future(self.declare())
        await asyncio.sleep(0)  # The request is sent and waits for a reply
        publish = asyncio.ensure_future(
            self.client.publish('', self.uuid4(), b'test'))
        await asyncio.sleep(0)
        self.assert_state(client.STATE_QUEUE_DECLARE_SENT)
        self.assertFalse(publish.done())
        await asyncio.wait_for(asyncio.gather(declare, publish), 2)
        self.assertFalse(self.client.is_closed)

    @testing.async_test
    async def test_delivery_while_request_is_waiting(self):
        await self.connect()
        received = []
        self.client._consumers['ctag'] = received.append
        task = asyncio.ensure_future(self.declare())
        await asyncio.sleep(0)  # The request is sent and waits for a reply
        self.assert_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._on_frame(1, commands.Basic.Deliver('ctag', 1))
        self.client._on_frame(1, header.ContentHeader(body_size=4))
        self.client._on_frame(1, body.ContentBody(b'test'))
        await asyncio.wait_for(task, 2)
        self.assertEqual(received[0].body, b'test')
        self.assertFalse(self.client.is_closed)


class IdleChannelCloseTestCase(LifecycleTestCase):
    """D12: a channel that the broker closes while no request waits must
    open again before the next request

    """
    @testing.async_test
    async def test_request_after_idle_channel_close(self):
        await self.connect()
        await self.client.basic_ack(999)  # The broker closes the channel
        while self.client._channel_open.is_set():
            await asyncio.sleep(0.01)
        with self.assertRaises(exceptions.ChannelError):
            await self.client.basic_ack(1)
        await asyncio.wait_for(self.declare(), 2)
        self.assertFalse(self.client.is_closed)


class SimultaneousChannelCloseTestCase(LifecycleTestCase):
    """The broker and the client can close the channel at the same time.
    See https://github.com/gmr/aiorabbit/issues/33

    """
    @testing.async_test
    async def test_close_after_publish_to_missing_exchange(self):
        await self.connect()
        # The broker closes the channel while close() sends Channel.Close
        await self.client.publish(self.uuid4(), 'routing-key', b'body')
        await asyncio.wait_for(self.close(), 3)

    @testing.async_test
    async def test_channel_close_while_close_sent(self):
        await self.connect()
        self.client._set_state(client.STATE_CHANNEL_CLOSE_SENT)
        with mock.patch.object(self.client, '_write_frames') as write:
            self.client._on_frame(
                1, commands.Channel.Close(404, 'NOT_FOUND', 60, 40))
        write.assert_not_called()  # No Channel.CloseOk, see issue #33
        self.assert_state(client.STATE_CHANNEL_CLOSE_SENT)
        self.client._on_frame(1, commands.Channel.CloseOk())
        self.assert_state(client.STATE_CHANNEL_CLOSEOK_RECEIVED)


class CancelledRequestTestCase(LifecycleTestCase):
    """D13: a request cancelled before it is sent must not take the reply
    of the next request

    """
    def setUp(self) -> None:
        super().setUp()
        self.queue = self.uuid4()

    async def cancel_while_locked(self, coro) -> None:
        async with self.client._rpc_lock:
            task = asyncio.ensure_future(coro)
            await asyncio.sleep(0)  # The task waits for the lock
            task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

    @testing.async_test
    async def test_basic_get_after_cancelled_basic_get(self):
        await self.connect()
        await self.declare(self.queue)
        await self.client.publish('', self.queue, b'test')
        await asyncio.sleep(0.1)
        await self.cancel_while_locked(self.client.basic_get(self.queue))
        msg = await asyncio.wait_for(
            self.client.basic_get(self.queue, no_ack=True), 2)
        self.assertEqual(msg.body, b'test')

    @testing.async_test
    async def test_basic_consume_after_cancelled_basic_consume(self):
        await self.connect()
        await self.declare(self.queue)
        await self.cancel_while_locked(
            self.client.basic_consume(self.queue, callback=id))
        received = asyncio.Future()
        await asyncio.wait_for(self.client.basic_consume(
            self.queue, no_ack=True, callback=received.set_result), 2)
        await self.client.publish('', self.queue, b'test')
        msg = await asyncio.wait_for(received, 2)
        self.assertEqual(msg.body, b'test')

    @testing.async_test
    async def test_channel_reset_ends_pending_basic_get(self):
        await self.connect()
        future = self.loop.create_future()
        self.client._get_futures.append(future)
        self.client._reset_channel_state()
        self.assertIsNone(future.result())
        self.assertEqual(len(self.client._get_futures), 0)


class PublishReconnectLockTestCase(LifecycleTestCase):
    """D14: a reconnect that publish starts must hold the RPC lock, so that
    a concurrent RPC does not use the connection while it opens

    """
    async def start_publish_that_waits(self) -> asyncio.Future:
        await self.connect()
        await self.client.confirm_select()
        on_frame = self.client._on_frame

        def drop_ack(channel, value):  # The confirmation never arrives
            if not isinstance(value, commands.Basic.Ack):
                on_frame(channel, value)

        self.client._on_frame = drop_ack
        task = asyncio.ensure_future(
            self.client.publish('', self.uuid4(), b'test'))
        deadline = self.loop.time() + 2
        while not self.client._delivery_tags:
            if task.done():
                await task  # Raise the error of a publish that failed early
            self.assertLess(self.loop.time(), deadline)
            await asyncio.sleep(0.01)
        return task

    @testing.async_test
    async def test_rpc_waits_for_publish_reconnect(self):
        task = await self.start_publish_that_waits()
        reconnect = self.client._reconnect
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_reconnect():
            started.set()
            await release.wait()
            await reconnect()

        self.client._reconnect = slow_reconnect
        self.client._transport.close()  # The socket fails
        await asyncio.wait_for(started.wait(), 2)
        declare = asyncio.ensure_future(self.declare())
        await asyncio.sleep(0.05)
        try:
            self.assertFalse(declare.done())  # The RPC waits on the lock
        finally:
            release.set()
        with self.assertRaises(exceptions.AIORabbitException):
            await asyncio.wait_for(task, 2)
        await asyncio.wait_for(declare, 2)
        self.assertFalse(self.client.is_closed)

    @testing.async_test
    async def test_failed_connect_in_publish_reconnect_does_not_deadlock(self):
        task = await self.start_publish_that_waits()
        original_open = channel0.Channel0.open
        opens = []

        async def fail_first_open(ch0, transport):
            result = await original_open(ch0, transport)
            opens.append(ch0)
            if len(opens) > 1:
                return result
            # The connect of the reconnect fails while publish holds the
            # lock, so a second reconnect starts with the lock held
            self.client._set_state(
                state.STATE_EXCEPTION,
                exceptions.ConnectionClosedException('Test failure'))
            return False

        with mock.patch.object(channel0.Channel0, 'open', fail_first_open):
            self.client._transport.close()  # The socket fails
            with self.assertRaises(exceptions.AIORabbitException):
                await asyncio.wait_for(task, 2)
        self.assertEqual(len(opens), 2)
        self.assertFalse(self.client._rpc_lock.locked())
        await asyncio.wait_for(self.declare(), 2)
        self.assertFalse(self.client.is_closed)
