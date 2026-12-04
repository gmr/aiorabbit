import asyncio
import logging
import os
from unittest import mock

from pamqp import commands

import aiorabbit
from aiorabbit import client, exceptions
from tests import testing

LOGGER = logging.getLogger(__name__)


class ContextManagerTestCase(testing.AsyncTestCase):

    @testing.async_test
    async def test_context_manager_open(self):
        async with aiorabbit.connect(
                os.environ['RABBITMQ_URI'], loop=self.loop) as client_:
            await client_.confirm_select()
            self.assertEqual(client_._state,
                             client.STATE_CONFIRM_SELECTOK_RECEIVED)
        self.assertEqual(client_._state, client.STATE_CLOSED)

    @testing.async_test
    async def test_context_manager_exception(self):
        async with aiorabbit.connect(
                os.environ['RABBITMQ_URI'], loop=self.loop) as client_:
            await client_.confirm_select()
            with self.assertRaises(RuntimeError):
                await client_.confirm_select()
        self.assertEqual(client_._state, client.STATE_CLOSED)

    @testing.async_test
    async def test_context_manager_remote_close(self):
        async with aiorabbit.connect(
                os.environ['RABBITMQ_URI'], loop=self.loop) as client_:
            LOGGER.debug('Sending admin shutdown frame')
            client_._on_frame(
                0, commands.Connection.Close(200, 'Admin Shutdown'))
            while not client_.is_closed:
                await asyncio.sleep(0.1)
        self.assertEqual(client_._state, client.STATE_CLOSED)

    @testing.async_test
    async def test_context_manager_already_closed_on_exit(self):
        async with aiorabbit.connect(
                os.environ['RABBITMQ_URI'], loop=self.loop) as client_:
            self.assertFalse(client_.is_closed)
            client_._status = client._ConnectionStatus.CLOSED
        self.assertTrue(client_.is_closed)
        async with aiorabbit.connect(
                os.environ['RABBITMQ_URI'], loop=self.loop) as client_:
            self.assertFalse(client_.is_closed)
        self.assertTrue(client_.is_closed)


class IntegrationTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_channel_recycling(self):
        await self.connect()
        self.assertEqual(self.client._channel, 1)
        await self.close()
        await self.connect()
        self.assertEqual(self.client._channel, 1)
        await self.close()

    @testing.async_test
    async def test_double_close(self):
        await self.connect()
        await self.close()
        await self.close()

    @testing.async_test
    async def test_confirm_select(self):
        await self.connect()
        await self.client.confirm_select()
        self.assert_state(client.STATE_CONFIRM_SELECTOK_RECEIVED)
        await self.close()

    @testing.async_test
    async def test_connect_timeout(self):
        with mock.patch.object(self.loop, 'create_connection') as create_conn:
            create_conn.side_effect = asyncio.TimeoutError()
            with self.assertRaises(asyncio.TimeoutError):
                await self.connect()

    @testing.async_test
    async def test_client_close_error(self):
        await self.connect()
        with mock.patch.object(self.client, 'close') as close:
            close.side_effect = RuntimeError('Faux Exception')
            with self.assertRaises(RuntimeError):
                await self.close()

    @testing.async_test
    async def test_update_secret_raises(self):
        await self.connect()
        with self.assertRaises(exceptions.CommandInvalid):
            self.client._write_frames(
                commands.Connection.UpdateSecret('foo', 'bar'))
            await self.client._wait_on_state(
                client.STATE_UPDATE_SECRETOK_RECEIVED)


class ReconnectPublisherConfirmsTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_confirm_select_already_invoked_on_reconnect(self):
        await self.connect()
        await self.client.confirm_select()
        self.assertTrue(self.client._publisher_confirms)
        with self.assertRaises(exceptions.PreconditionFailed):
            await self.client.exchange_declare(self.uuid4(), self.uuid4())
        self.assertTrue(self.client._publisher_confirms)


class QosPrefetchTestCase(testing.ClientTestCase):

    @testing.async_test
    async def test_basic_qos(self):
        await self.connect()
        await self.client.qos_prefetch(100, False)
        await self.client.qos_prefetch(125, True)

    @testing.async_test
    async def test_validation_errors(self):
        await self.connect()
        with self.assertRaises(TypeError):
            await self.client.qos_prefetch('foo')
        with self.assertRaises(TypeError):
            await self.client.qos_prefetch(0, 'foo')


class ConsumeTestCase(testing.ClientTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.queue = self.uuid4()
        self.cleanup_queues.append(self.queue)
        self.exchange = 'amq.topic'

    async def rmq_setup(self):
        await self.connect()
        await self.client.queue_declare(self.queue, durable=True)
        await self.client.queue_bind(self.queue, self.exchange, '#')
        await self.client.qos_prefetch(1, True)
        messages = [self.uuid4().encode('utf-8') for _offset in range(0, 5)]
        for message in messages:
            await self.client.publish(self.exchange, self.queue, message)

        msgs, _consumers = await self.client.queue_declare(
            self.queue, durable=True)
        while msgs < len(messages):
            await asyncio.sleep(0.5)
            msgs, consumers = await self.client.queue_declare(
                self.queue, durable=True)
        return messages

    @testing.async_test
    async def test_consume(self):
        messages = await self.rmq_setup()
        async for message in self.client.consume(self.queue):
            messages.remove(message.body)
            await self.client.basic_ack(message.delivery_tag)
            if not messages:
                break
        msgs, _consumers = await self.client.queue_declare(
            self.queue, durable=True)
        self.assertEqual(msgs, 0)


class ContextManagerConsumeTestCase(ConsumeTestCase):

    @testing.async_test
    async def test_consume(self):
        messages = await self.rmq_setup()
        async with aiorabbit.connect(self.rabbitmq_url) as rabbitmq:
            async for message in rabbitmq.consume(self.queue):
                messages.remove(message.body)
                await rabbitmq.basic_ack(message.delivery_tag)
                if not messages:
                    break
        msgs, _consumers = await self.client.queue_declare(
            self.queue, durable=True)
        self.assertEqual(msgs, 0)

    @testing.async_test
    async def test_emulated_heartbeat_timeout_while_consuming(self):
        messages = await self.rmq_setup()

        async def consume_messages():
            async with aiorabbit.connect(self.rabbitmq_url) as rabbitmq:
                async for message in rabbitmq.consume(self.queue):
                    messages.remove(message.body)
                    await rabbitmq.basic_ack(message.delivery_tag)
                    if not messages:
                        rabbitmq._on_remote_close(599, 'Test Close')

        with self.assertRaises(exceptions.ConnectionClosedException):
            await consume_messages()

        msgs, _consumers = await self.client.queue_declare(
            self.queue, durable=True)
        self.assertEqual(msgs, 0)

    @testing.async_test
    async def test_disconnected_while_consuming(self):
        messages = await self.rmq_setup()

        async def consume_messages():
            async with aiorabbit.connect(self.rabbitmq_url) as rabbitmq:
                async for message in rabbitmq.consume(self.queue):
                    messages.remove(message.body)
                    await rabbitmq.basic_ack(message.delivery_tag)
                    if not messages:
                        rabbitmq._on_disconnected(rabbitmq._protocol, None)

        with self.assertRaises(exceptions.ConnectionClosedException):
            await consume_messages()

        msgs, _consumers = await self.client.queue_declare(
            self.queue, durable=True)
        self.assertEqual(msgs, 0)
