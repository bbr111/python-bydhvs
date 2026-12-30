"""Tests for the timestamp of the last complete poll."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_poll import PollTestCase

from bydhvs import BYDHVSProtocolError


class TestLastSuccessfulPoll(PollTestCase):

    def assert_timestamp(self, expected):
        """The attribute and get_data() must report the same timestamp."""
        self.assertEqual(self.battery.last_successful_poll, expected)
        self.assertEqual(self.battery.get_data()["last_successful_poll"], expected)

    async def fail_poll(self):
        self.fake.add_fault("read_cell_volt_temp", "corrupt")
        with self.assertRaises(BYDHVSProtocolError):
            await self.battery.poll()

    async def test_none_until_first_successful_poll(self):
        self.assert_timestamp(None)

        # A failed first poll must leave the timestamp empty.
        await self.fail_poll()
        self.assert_timestamp(None)

    async def test_successful_poll_sets_utc_timestamp(self):
        before = datetime.now(timezone.utc)
        await self.battery.poll()
        after = datetime.now(timezone.utc)

        timestamp = self.battery.last_successful_poll
        self.assertIsInstance(timestamp, datetime)
        self.assertEqual(timestamp.utcoffset(), timedelta(0))
        self.assertEqual(timestamp.tzinfo, timezone.utc)
        self.assertLessEqual(before, timestamp)
        self.assertLessEqual(timestamp, after)
        self.assert_timestamp(timestamp)

    async def test_failed_poll_keeps_timestamp_until_next_success(self):
        # Use a controlled clock so the two success times are always different.
        first = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        second = first + timedelta(minutes=5)

        with patch("bydhvs.datetime") as clock:
            clock.now.return_value = first
            await self.battery.poll()
            clock.now.assert_called_once_with(timezone.utc)
            self.assert_timestamp(first)

            clock.now.return_value = second
            await self.fail_poll()
            self.assert_timestamp(first)

            # The next complete poll records the new time.
            await self.battery.poll()
            self.assert_timestamp(second)
            self.assertGreater(self.battery.last_successful_poll, first)
