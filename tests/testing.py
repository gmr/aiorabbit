import asyncio
import functools
import logging
import os
import pathlib
import unittest
import uuid

import aiorabbit
from aiorabbit import client

LOGGER = logging.getLogger(__name__)


def async_test(*func):
    if func:
        @functools.wraps(func[0])
        def wrapper(*args, **kwargs):
            loop = asyncio.get_event_loop()
            LOGGER.debug('Starting test')
            loop.run_until_complete(func[0](*args, **kwargs))
            LOGGER.debug('Test completed')
        return wrapper


class AsyncTestCase(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        """Ensure the test environment variables are set"""
        test_env = pathlib.Path('build/test-environment')
        if not test_env.is_file():
            test_env = pathlib.Path('../build/test-environment')
            if not test_env.is_file():
                raise RuntimeError('Could not find test-environment')
        with test_env.open('r') as handle:
            for line in handle:
                if line.startswith('export '):
                    line = line[7:]
                name, _, value = line.strip().partition('=')
                os.environ[name] = value

    def setUp(self) -> None:
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.loop.set_debug(True)
        self.timeout = int(os.environ.get('ASYNC_TIMEOUT', '5'))
        self.timeout_handle = self.loop.call_later(
            self.timeout, self.on_timeout)

    def tearDown(self):
        LOGGER.debug('In AsyncTestCase.tearDown')
        if not self.timeout_handle.cancelled():
            self.timeout_handle.cancel()
        self.loop.run_until_complete(self.loop.shutdown_asyncgens())
        if self.loop.is_running:
            self.loop.close()
        super().tearDown()

    def on_timeout(self):
        self.loop.stop()
        raise TimeoutError(
            'Test duration exceeded {} seconds'.format(self.timeout))
        pass


class ClientTestCase(AsyncTestCase):

    def setUp(self) -> None:
        super().setUp()
        self.rabbitmq_url = os.environ['RABBITMQ_URI']
        self.client = client.Client(self.rabbitmq_url, loop=self.loop)
        self.test_finished = asyncio.Event()
        self.cleanup_queues = []

    def tearDown(self) -> None:
        LOGGER.debug('In ClientTestCase.tearDown')
        try:
            if not self.client.is_closed:
                LOGGER.debug('Closing on tearDown')
                self.loop.run_until_complete(self.client.close())
            if self.cleanup_queues:
                # The cleanup has its own timeout, so stop the test timer
                self.timeout_handle.cancel()
                self.loop.run_until_complete(
                    asyncio.wait_for(self.delete_queues(), self.timeout))
        finally:
            super().tearDown()

    async def delete_queues(self):
        """Delete the test queues with a new connection, because the test
        can leave self.client in a closed or failed state.

        """
        errors = []
        async with aiorabbit.connect(
                self.rabbitmq_url, loop=self.loop) as rabbitmq:
            for queue in self.cleanup_queues:  # Try to delete all, then raise
                try:
                    await rabbitmq.queue_delete(queue)
                except Exception as exc:
                    errors.append(exc)
        if errors:
            raise errors[0]

    def assert_state(self, *state):
        self.assertIn(
            self.client.state, [self.client.STATE_MAP[s] for s in state])

    async def connect(self):
        LOGGER.debug('Client connecting')
        self.assert_state(client.STATE_DISCONNECTED, client.STATE_CLOSED)
        await self.client.connect()
        self.assert_state(client.STATE_CHANNEL_OPENOK_RECEIVED)
        self.assertFalse(self.client.is_closed)

    async def close(self):
        LOGGER.debug('Client closing')
        await self.client.close()
        self.assert_state(client.STATE_CLOSED)

    @staticmethod
    def uuid4() -> str:
        return str(uuid.uuid4())
