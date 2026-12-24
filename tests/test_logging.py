"""Expected errors must not be logged with a traceback."""

import logging

from fake_battery import FakeBattery
from test_poll import PollTestCase

from bydhvs import BYDHVS, BYDHVSProtocolError, BYDHVSTimeoutError


class TestPollLogging(PollTestCase):

    async def test_no_traceback_for_timeout(self):
        self.fake.add_fault("read_cell_volt_temp", "drop")
        with (
            self.assertLogs("bydhvs", level=logging.DEBUG) as logs,
            self.assertRaises(BYDHVSTimeoutError),
        ):
            await self.battery.poll()
        self.assertFalse(any(r.exc_info for r in logs.records))
        self.assertNotIn(
            "Error during polling", "\n".join(logs.output)
        )


class TestTowerLogNumbering(PollTestCase):
    """Log messages count towers from 1, like the exception messages.

    Internally towers are indexed from 0 (self.current_tower,
    tower_attributes[0]). The first tower must therefore appear as
    "tower 1" in the log, so log and exception text agree.
    """

    async def test_modbus_exception_log_names_first_tower_as_1(self):
        # start_measure_box_1 is sent while current_tower is 0.
        self.fake.add_fault("start_measure_box_1", "exception")
        with (
            self.assertLogs("bydhvs", level=logging.DEBUG) as logs,
            self.assertRaises(BYDHVSProtocolError),
        ):
            await self.battery.poll()
        output = "\n".join(logs.output)
        self.assertIn("Modbus exception response in state 5 for tower 1", output)
        self.assertNotIn("for tower 0", output)

    async def test_corrupt_packet_log_names_first_tower_as_1(self):
        # read_cell_volt_temp is the state 7 request of the first tower.
        self.fake.add_fault("read_cell_volt_temp", "corrupt")
        with (
            self.assertLogs("bydhvs", level=logging.DEBUG) as logs,
            self.assertRaises(BYDHVSProtocolError),
        ):
            await self.battery.poll()
        output = "\n".join(logs.output)
        self.assertIn(
            "Invalid CRC or malformed packet in state 7 for tower 1", output
        )
        self.assertNotIn("for tower 0", output)

    async def test_parsed_tower_log_names_first_tower_as_1(self):
        with self.assertLogs("bydhvs", level=logging.DEBUG) as logs:
            await self.battery.poll()
        output = "\n".join(logs.output)
        self.assertIn("Tower 1 parsed successfully", output)
        self.assertNotIn("Tower 0 parsed", output)

    async def test_second_tower_is_logged_as_2(self):
        """With two towers, an error on the second one is logged as tower 2."""
        await self.fake.stop()
        self.fake = FakeBattery(towers=2, modules=5)
        await self.fake.start()
        self.battery = BYDHVS("127.0.0.1", self.fake.port)
        self.battery.SLEEP_TIME = 0
        self.battery.READ_TIMEOUT = 0.3
        self.battery.CONNECT_TIMEOUT = 1

        # start_measure_box_2 is sent while current_tower is 1.
        self.fake.add_fault("start_measure_box_2", "exception")
        with (
            self.assertLogs("bydhvs", level=logging.DEBUG) as logs,
            self.assertRaises(BYDHVSProtocolError),
        ):
            await self.battery.poll()
        output = "\n".join(logs.output)
        self.assertIn("Tower 1 parsed successfully", output)
        self.assertIn("Modbus exception response in state 5 for tower 2", output)
        self.assertNotIn("for tower 0", output)
