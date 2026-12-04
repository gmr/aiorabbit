import asyncio
import os
from unittest import mock

from pamqp import base, body, commands, header

from aiorabbit import channel0, client, exceptions, state
from . import testing


class ClientCloseTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_close(self):
        await self.connect()
        await self.client.close()
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_close_without_channel0(self):
        await self.connect()
        self.client._channel0 = None
        await self.client.close()
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_close_when_in_exception(self):
        await self.connect()
        self.client._set_state(state.STATE_EXCEPTION)
        await self.client.close()
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_close_when_in_exception_with_closed_channel(self):
        await self.connect()
        self.client._channel_open.clear()
        await self.client.close()
        self.assertTrue(self.client.is_closed)

    @testing.async_test
    async def test_contemporaneous_double_close(self):
        await self.connect()
        await asyncio.gather(
            self.client.close(),
            self.client.close())
        self.assertTrue(self.client.is_closed)


class ChannelRotationTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_channel_exceeds_max_channels(self):
        await self.connect()
        self.client._write_frames(
            commands.Channel.Close(200, 'Client Requested', 0, 0))
        self.client._set_state(client.STATE_CHANNEL_CLOSE_SENT)
        await self.client._wait_on_state(client.STATE_CHANNEL_CLOSEOK_RECEIVED)
        self.client._channel = self.client._channel0.max_channels
        await self.client._open_channel()
        self.assertEqual(self.client._channel, 1)


class PopMessageTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_channel_exceeds_max_channels(self):
        await self.connect()
        with self.assertRaises(RuntimeError):
            self.client._pop_message()


class BasicNackReceivedTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_basic_nack_received(self):
        await self.connect()
        delivery_tag = 10
        future = self.loop.create_future()
        self.client._delivery_tags[delivery_tag] = future
        self.client._on_frame(1, commands.Basic.Nack(delivery_tag))
        self.assertFalse(await future)


class BasicRejectReceivedTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_basic_nack_received(self):
        await self.connect()
        delivery_tag = 10
        future = self.loop.create_future()
        self.client._delivery_tags[delivery_tag] = future
        self.client._on_frame(1, commands.Basic.Reject(delivery_tag))
        self.assertFalse(await future)


class SingleConfirmationTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_single_ack_leaves_lower_tags_pending(self):
        await self.connect()
        first, second = self.loop.create_future(), self.loop.create_future()
        self.client._delivery_tags.update({1: first, 2: second})
        self.client._on_frame(1, commands.Basic.Ack(2, multiple=False))
        self.assertTrue(await second)
        self.assertFalse(first.done())
        self.client._on_frame(1, commands.Basic.Nack(1, multiple=False))
        self.assertFalse(await first)

    @testing.async_test
    async def test_multiple_ack_resolves_lower_tags(self):
        await self.connect()
        first, second = self.loop.create_future(), self.loop.create_future()
        self.client._delivery_tags.update({1: first, 2: second})
        self.client._on_frame(1, commands.Basic.Ack(2, multiple=True))
        self.assertTrue(await first)
        self.assertTrue(await second)


class DeliveryDuringRPCTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_deliver_before_rpc_reply(self):
        await self.connect()
        channel, received = self.client._channel, []
        self.client._consumers['ctag'] = received.append
        with mock.patch.object(self.client, '_write_frames'):
            task = asyncio.ensure_future(
                self.client.queue_declare('test', passive=True))
            await asyncio.sleep(0.01)
            self.client._on_frame(channel, commands.Basic.Deliver('ctag', 1))
            self.client._on_frame(channel, header.ContentHeader(body_size=4))
            self.client._on_frame(channel, body.ContentBody(b'test'))
            self.assertFalse(task.done())
            self.client._on_frame(
                channel, commands.Queue.DeclareOk('test', 3, 1))
            self.assertEqual(await task, (3, 1))
        self.assertEqual(received[0].body, b'test')


class UnsupportedFrameOnFrameTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_unsupported_frame(self):
        await self.connect()
        self.loop.call_soon(self.client._on_frame, 1, base.Frame())
        with self.assertRaises(RuntimeError):
            await self.client._wait_on_state(state.STATE_EXCEPTION)


class TimeoutOnConnectTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        self._old_uri = os.environ['RABBITMQ_URI']
        os.environ['RABBITMQ_URI'] = '{}?connection_timeout=0.000001'.format(
            os.environ['RABBITMQ_URI'])
        super().setUp()

    def tearDown(self) -> None:
        os.environ['RABBITMQ_URI'] = self._old_uri
        super().tearDown()

    @testing.async_test
    async def test_timeout_error_on_connect_raises(self):
        with self.assertRaises(asyncio.TimeoutError):
            await self.connect()


class InvalidUsernameTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        self._old_uri = os.environ['RABBITMQ_URI']
        os.environ['RABBITMQ_URI'] = \
            os.environ['RABBITMQ_URI'].replace('guest', 'foo')
        super().setUp()

    def tearDown(self) -> None:
        os.environ['RABBITMQ_URI'] = self._old_uri
        super().tearDown()

    @testing.async_test
    async def test_error_on_connect_raises(self):
        with self.assertRaises(exceptions.AccessRefused):
            await self.connect()


class InvalidProtocolTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        self._old_uri = os.environ['RABBITMQ_URI']
        os.environ['RABBITMQ_URI'] = \
            os.environ['RABBITMQ_URI'].replace('amqp', 'amqps')
        super().setUp()

    def tearDown(self) -> None:
        os.environ['RABBITMQ_URI'] = self._old_uri
        super().tearDown()

    @testing.async_test
    async def test_error_on_connect_raises(self):
        with self.assertRaises(OSError):
            await self.connect()


class InvalidVHostTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        self._old_uri = os.environ['RABBITMQ_URI']
        os.environ['RABBITMQ_URI'] = \
            os.environ['RABBITMQ_URI'].replace('%2f', 'invalid')
        super().setUp()

    def tearDown(self) -> None:
        os.environ['RABBITMQ_URI'] = self._old_uri
        super().tearDown()

    @testing.async_test
    async def test_error_on_connect_raises(self):
        with self.assertRaises(exceptions.NotAllowed):
            await self.connect()


class ReconnectAfterWedgedStateTestCase(testing.ClientTestCase):
    """A client that is closed but left in a non-idle state must still be
    able to reconnect. See https://github.com/gmr/aiorabbit/issues/24

    """
    @testing.async_test
    async def test_reconnect_after_disconnect_while_published(self):
        """A drop recorded while ``is_closed`` is already ``True`` leaves
        ``STATE_EXCEPTION``, which has no transition to
        ``STATE_CONNECTING``.

        """
        await self.connect()
        self.client._set_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        self.assertTrue(self.client.is_closed)
        self.client._on_disconnected(self.client._protocol, None)
        self.assert_state(state.STATE_EXCEPTION)
        await self.client.connect()
        self.assert_state(client.STATE_CHANNEL_OPENOK_RECEIVED)

    @testing.async_test
    async def test_reconnect_when_state_was_never_updated(self):
        """A stale disconnect is ignored, so nothing moves ``_state``"""
        await self.connect()
        self.client._set_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        self.client._on_disconnected(object(), None)
        self.assert_state(client.STATE_QUEUE_DECLARE_SENT)
        await self.client.connect()
        self.assert_state(client.STATE_CHANNEL_OPENOK_RECEIVED)

    @testing.async_test
    async def test_reconnect_after_remote_close_exception(self):
        """``STATE_EXCEPTION`` has no transition to ``STATE_CONNECTING``"""
        await self.connect()
        self.client._on_remote_close(320, 'CONNECTION_FORCED - broker forced')
        self.assert_state(state.STATE_EXCEPTION)
        self.assertTrue(self.client.is_closed)
        await self.client.connect()
        self.assert_state(client.STATE_CHANNEL_OPENOK_RECEIVED)

    @testing.async_test
    async def test_publisher_confirms_survive_the_reset(self):
        """``_open_channel()`` must enable publisher confirms again after
        ``_reset()``, or ``publish()`` waits on an ack that never comes.

        """
        await self.connect()
        await self.client.confirm_select()
        self.client._set_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        self.assertTrue(self.client.is_closed)
        await self.client.connect()
        self.assertTrue(self.client._publisher_confirms)
        self.assertTrue(await self.client.publish(
            '', self.uuid4(), self.uuid4()))


class OnDisconnectedStateTestCase(testing.ClientTestCase):
    """A socket that drops must be recorded in the state, even when
    ``is_closed`` is already ``True``. See
    https://github.com/gmr/aiorabbit/issues/26

    """
    @testing.async_test
    async def test_exception_recorded_when_channel0_is_closed(self):
        await self.connect()
        self.client._set_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._channel0._state = channel0.STATE_CLOSEOK_SENT
        self.assertTrue(self.client.is_closed)
        self.client._on_disconnected(self.client._protocol, None)
        self.assert_state(state.STATE_EXCEPTION)
        self.assertIsInstance(
            self.client.exception, exceptions.ConnectionClosedException)

    @testing.async_test
    async def test_exception_recorded_when_transport_is_cleared(self):
        await self.connect()
        self.client._set_state(client.STATE_QUEUE_DECLARE_SENT)
        self.client._transport = None
        self.assertTrue(self.client.is_closed)
        self.client._on_disconnected(
            self.client._protocol,
            OSError('Connection reset by peer'))
        self.assert_state(state.STATE_EXCEPTION)
        self.assertEqual(
            str(self.client.exception), 'Connection reset by peer')

    @testing.async_test
    async def test_remote_close_exception_is_not_overwritten(self):
        """The broker's reason is more useful than 'Socket closed'"""
        await self.connect()
        self.client._on_remote_close(320, 'CONNECTION_FORCED - broker forced')
        self.client._on_disconnected(self.client._protocol, None)
        self.assert_state(state.STATE_EXCEPTION)
        self.assertIsInstance(
            self.client.exception, exceptions.ConnectionForced)

    @testing.async_test
    async def test_stale_protocol_disconnect_is_ignored(self):
        """The old socket closing must not poison a new connection"""
        await self.connect()
        self.client._on_disconnected(object(), OSError('Stale socket'))
        self.assert_state(client.STATE_CHANNEL_OPENOK_RECEIVED)
        self.assertIsNone(self.client.exception)

    @testing.async_test
    async def test_client_requested_close_is_not_an_exception(self):
        await self.connect()
        await self.client.close()
        self.assert_state(client.STATE_CLOSED)
        self.client._on_disconnected(self.client._protocol, None)
        self.assert_state(client.STATE_CLOSED)
        self.assertIsNone(self.client.exception)
