"""Module for communicating with the BYD HVS Battery system.

This module provides the BYDHVS class, which handles communication with
the BYD HVS Battery over TCP/IP sockets. It implements methods to connect
to the battery, send requests, receive and parse responses, and retrieve
data for use in Home Assistant.
"""

import asyncio
import copy
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Optional, Dict, List, Tuple

import crcmod

_LOGGER = logging.getLogger(__name__)


class BatteryType(Enum):
    """Battery type enumeration."""
    LVS = "LVS"
    HVM = "HVM"
    HVS = "HVS"
    UNKNOWN = "Unknown"


class GridType(Enum):
    """Grid type enumeration."""
    OFFGRID = "OffGrid"
    ONGRID = "OnGrid"
    BACKUP = "Backup"
    UNKNOWN = "Unknown"


@dataclass
class BatteryConfig:
    """Configuration for a battery type."""
    type_name: str
    cell_count_per_module: int
    temp_count_per_module: int
    hardware_codes: tuple
    inverter_list: List[str]


class BYDHVSError(Exception):
    """Base exception for BYD HVS Battery errors."""


class BYDHVSConnectionError(BYDHVSError):
    """Exception raised when there is a connection error."""


class BYDHVSTimeoutError(BYDHVSError):
    """Exception raised when a timeout occurs during communication."""


class BYDHVSProtocolError(BYDHVSConnectionError):
    """The battery answered, but not with the expected data.

    Raised e.g. for a broken CRC, a Modbus exception or an answer that
    does not match the request. It is a subclass of BYDHVSConnectionError,
    so code that already catches BYDHVSConnectionError handles it too.
    """


CRC16 = crcmod.predefined.mkCrcFun('modbus')


# Battery configuration constants
BATTERY_CONFIGS = {
    BatteryType.LVS: BatteryConfig(
        type_name="LVS",
        cell_count_per_module=8,
        temp_count_per_module=4,
        hardware_codes=(49, 50),  # Hardware type codes from serial
        inverter_list=[
            'Fronius HV', 'Goodwe HV', 'Goodwe HV', 'Kostal HV',
            'Selectronic LV', 'SMA SBS3.7/5.0', 'SMA LV', 'Victron LV',
            'Suntech LV', 'Sungrow HV', 'Kaco HV', 'Studer LV',
            'Solar Edge LV', 'Ingeteam HV', 'Sungrow LV', 'Schneider LV',
            'SMA SBS2.5 HV', 'Solar Edge LV', 'Solar Edge LV', 'Solar Edge LV',
            'unknown',
        ]
    ),
    BatteryType.HVM: BatteryConfig(
        type_name="HVM",
        cell_count_per_module=16,
        temp_count_per_module=8,
        hardware_codes=(),  # Determined by data[5] == 1
        inverter_list=[
            "Fronius HV", "Goodwe HV", "Fronius HV", "Kostal HV",
            "Goodwe HV", "SMA SBS3.7/5.0", "Kostal HV", "SMA SBS3.7/5.0",
            "Sungrow HV", "Sungrow HV", "Kaco HV", "Kaco HV",
            "Ingeteam HV", "Ingeteam HV", "SMA SBS 2.5 HV", "undefined",
            "SMA SBS 2.5 HV", "Fronius HV", "undefined", "SMA STP",
        ]
    ),
    BatteryType.HVS: BatteryConfig(
        type_name="HVS",
        cell_count_per_module=32,
        temp_count_per_module=12,
        hardware_codes=(51,),  # Hardware type code from serial
        inverter_list=[
            "Fronius HV", "Goodwe HV", "Fronius HV", "Kostal HV",
            "Goodwe HV", "SMA SBS3.7/5.0", "Kostal HV", "SMA SBS3.7/5.0",
            "Sungrow HV", "Sungrow HV", "Kaco HV", "Kaco HV",
            "Ingeteam HV", "Ingeteam HV", "SMA SBS 2.5 HV", "undefined",
            "SMA SBS 2.5 HV", "Fronius HV", "undefined", "SMA STP",
        ]
    ),
}

# Grid type mapping
GRID_TYPE_MAP = {
    0: GridType.OFFGRID,
    1: GridType.ONGRID,
    2: GridType.BACKUP,
}


class BYDHVS:
    """Class to communicate with the BYD HVS Battery system."""
    # Hardware limits
    MAX_CELLS = 160
    MAX_TEMPS = 64
    # Communication settings
    # Wait time in seconds after the start-measurement command, used only
    # in states 5 and 12. 4 s occasionally was too short: the BMS returned
    # Modbus exception 0x04 on the first cell read in state 7/14
    # (see bbr111/byd_hvs#66). 6 s adds about 4 s per tower and poll
    # (2 s for towers with only the first pass).
    SLEEP_TIME = 6
    READ_TIMEOUT = 15
    CONNECT_TIMEOUT = 15
    BUFFER_SIZE = 1024  # unused since responses are read frame by frame
    # Packet structure constants
    MIN_PACKET_LENGTH = 5
    MODBUS_EXCEPTION_PACKET_LENGTH = 5
    # Request needs at least address and function code bytes
    MIN_MODBUS_REQUEST_LENGTH = 2
    PACKET_HEADER_SIZE = 3
    PACKET_CRC_SIZE = 2
    PACKET5_MIN_LENGTH = 133
    MODBUS_ADDRESS = 1
    MODBUS_EXCEPTION_FLAG = 0x80
    FUNCTION_CODE_READ = 3
    FUNCTION_CODE_WRITE = 16
    # Home Assistant rejects states longer than 255 characters; the
    # warning/error texts are used as sensor states.
    MAX_TEXT_LENGTH = 255
    # See self._retry_requests in __init__ for why only these.
    RETRY_REQUEST_NAMES = (
        'read_serial_number',
        'read_status_information',
        'read_battery_info',
        'read_measurement_status',
    )

    def __init__(self, ip_address: str, port: int = 8080) -> None:
        """Initialize the BYDHVS communication class.

        Args:
            ip_address: IP address of the BYD HVS Battery system
            port: TCP port number (default: 8080)

        Raises:
            ValueError: If ip_address is empty or port is out of valid range
        """
        if not ip_address or not ip_address.strip():
            raise ValueError("IP address cannot be empty")
        if not 1 <= port <= 65535:
            raise ValueError(f"Port must be between 1 and 65535, got {port}")

        self._ip_address = ip_address.strip()
        self._port = port
        self._reader: Optional[asyncio.StreamReader] = None
        self._writer: Optional[asyncio.StreamWriter] = None
        self._state = 0
        # Set by poll(): True only if the whole polling sequence finished,
        # otherwise _poll_error tells what went wrong.
        self._poll_complete = False
        self._poll_error: Optional[BYDHVSError] = None
        # The state machine can finish before socket cleanup does.
        self._poll_running = False
        self._last_receive_error: Optional[str] = None

        # UTC time of the last complete poll; None until the first one succeeds.
        # Public attributes are part of the snapshot, so a failed poll keeps
        # the old timestamp together with the last complete data.
        self.last_successful_poll: Optional[datetime] = None

        # Initialize battery parameters
        self.hvs_soc = 0
        self.hvs_max_volt = 0.0
        self.hvs_min_volt = 0.0
        self.hvs_soh = 0
        self.hvs_serial = ""
        self.hvs_bmu = ""
        self.hvs_bmu_a = ""
        self.hvs_bmu_b = ""
        self.hvs_bms = ""
        self.hvs_modules = 0
        self.hvs_module_cell_count = 0
        self.hvs_module_cell_temp_count = 0
        self.hvs_towers = 0
        self.hvs_grid = ""
        self.hvs_current = 0
        self.hvs_batt_volt = 0.0
        self.hvs_max_temp = 0
        self.hvs_min_temp = 0
        self.hvs_batt_temp = 0
        self.hvs_error = 0
        self.hvs_param_t = ""
        self.hvs_out_volt = 0.0
        self.hvs_power = 0.0
        self.hvs_diff_volt = 0.0
        self.hvs_error_string = ""
        self.hvs_error_messages: List[str] = []
        self.hvs_charge_total = 0.0
        self.hvs_discharge_total = 0.0
        self.hvs_eta = 0.0
        self.hvs_batt_type_from_serial = ""
        self.hvs_batt_type = ""
        self.hvs_batt_type_string = ""
        self.hvs_inv_type = ""
        self.hvs_num_cells = 0
        self.hvs_num_temps = 0
        self.tower_attributes: List[Dict] = []
        self.hvs_inv_type_string = ""
        self.balancing_status = ""
        self.balancing_count = 0
        self.max_cell_voltage_mv = 0
        self.min_cell_voltage_mv = 0
        self.max_cell_voltage_cell = 0
        self.min_cell_voltage_cell = 0
        self.max_cell_temp_cell = 0
        self.min_cell_temp_cell = 0
        self.current_tower = 0
        self.state_action_list = []

        self._requests = {
            # Request 0
            'read_serial_number': bytes.fromhex("010300000066c5e0"),
            # Request 1
            'read_status_information': bytes.fromhex("01030500001984cc"),
            # Request 2
            'read_battery_info': bytes.fromhex("010300100003040e"),
            # Request 3 and 10
            'start_measure_box_1': bytes.fromhex("0110055000020400018100f853"),
            # Request 4 and 11
            'read_measurement_status': bytes.fromhex("010305510001d517"),
            # Requests 5-8 and 12-15
            'read_cell_volt_temp': bytes.fromhex("01030558004104e5"),
            # Request 9
            'switch_pass': bytes.fromhex("01100100000306444542554700176f"),
            # Request 16
            'start_measure_box_2': bytes.fromhex("01100550000204000281000853"),
            'start_measure_box_3': bytes.fromhex("01100550000204000381005993"),
            # BMU
            'EVT_MSG_0_0': bytes.fromhex("011005a000020400008100A6D7"),
            # BMS tower 1
            'EVT_MSG_0_1': bytes.fromhex("011005a000020400018100f717"),
            # BMS tower 2
            'EVT_MSG_0_2': bytes.fromhex("011005a0000204000281000717"),
            # BMS tower 3
            'EVT_MSG_0_3': bytes.fromhex("011005a00002040003810056D7"),
        }

        self._errors = [
            "High temperature during charging (cells)",
            "Low temperature during charging (cells)",
            "Overcurrent during discharging",
            "Overcurrent during charging",
            "Main circuit failure",
            "Short circuit alarm",
            "Cell imbalance",
            "Current sensor error",
            "Battery overvoltage",
            "Battery undervoltage",
            "Cell overvoltage",
            "Cell undervoltage",
            "Voltage sensor error",
            "Temperature sensor error",
            "High temperature during discharging (cells)",
            "Low temperature during discharging (cells)",
        ]

        self._stat_tower = [
            "Battery Over Voltage",                         # Bit 0
            "Battery Under Voltage",                        # Bit 1
            "Cells OverVoltage",                            # Bit 2
            "Cells UnderVoltage",                           # Bit 3
            "Cells Imbalance",                              # Bit 4
            "Charging High Temperature(Cells)",             # Bit 5
            "Charging Low Temperature(Cells)",              # Bit 6
            "DisCharging High Temperature(Cells)",          # Bit 7
            "DisCharging Low Temperature(Cells)",           # Bit 8
            "Charging OverCurrent(Cells)",                  # Bit 9
            "DisCharging OverCurrent(Cells)",               # Bit 10
            "Charging OverCurrent(Hardware)",               # Bit 11
            "Short Circuit",                                # Bit 12
            "Inversly Connection",                          # Bit 13
            "Interlock switch Abnormal",                    # Bit 14
            "AirSwitch Abnormal"                            # Bit 15
        ]

        # Requests that may be sent a second time when the first answer is
        # missing or broken. They only read values, and reading them twice
        # returns the same data. Deliberately NOT included:
        # - read_cell_volt_temp: every read returns the NEXT cell packet
        #   (5, 6, 7, 8, ...), so a repeat would silently skip one packet.
        # - all writes (start_measure_box_*, switch_pass): they are never
        #   sent more often than in the normal polling sequence.
        self._retry_requests = {
            self._requests[name] for name in self.RETRY_REQUEST_NAMES
        }

        # Battery configuration (set during parsing)
        self._battery_config: Optional[BatteryConfig] = None

    async def _connect(self, *, set_initial_state: bool = True) -> None:
        """Establish a connection to the battery.

        Opens an async TCP connection to the battery system.

        Raises:
            BYDHVSTimeoutError: If connection times out
            BYDHVSConnectionError: If OS-level connection error occurs
        """
        try:
            self._reader, self._writer = await asyncio.wait_for(
                asyncio.open_connection(self._ip_address, self._port),
                timeout=self.CONNECT_TIMEOUT,
            )
            _LOGGER.debug("Connected to %s:%s", self._ip_address, self._port)
            if set_initial_state:
                self._state = 2  # Initial state after opening a connection
        except (TimeoutError, asyncio.TimeoutError) as e:
            _LOGGER.error(
                "Timeout connecting to %s:%s - %s",
                self._ip_address, self._port, e
            )
            raise BYDHVSTimeoutError(
                f"Timeout connecting to {self._ip_address}:{self._port}"
            ) from e
        except OSError as e:
            _LOGGER.error(
                "OS error connecting to %s:%s - %s",
                self._ip_address, self._port, e
            )
            raise BYDHVSConnectionError(
                f"OS error connecting to {self._ip_address}:{self._port}"
            ) from e

    async def _send_request(self, request: bytes) -> bool:
        """Send a request to the battery.

        Args:
            request: Raw bytes to send over TCP connection

        Returns:
            True if the request was sent, False on connection errors.
            The caller decides how to continue (see _send_and_receive).
        """
        if not self._writer:
            _LOGGER.error("No connection available")
            return False
        try:
            self._writer.write(request)
            await self._writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError) as e:
            _LOGGER.error("Error sending data: %s", e)
            return False
        _LOGGER.debug("Sent: %s", request.hex())
        return True

    def _remaining_frame_length(self, header: bytes) -> Optional[int]:
        """Return how many bytes follow the 3 header bytes of a frame.

        The battery answers in Modbus RTU format. The first 3 bytes tell
        how long the whole frame is:

            read (function 3):   addr, 3, byte_count,
                                 <byte_count data bytes>, crc_lo, crc_hi
            write (function 16): addr, 16, reg_hi, reg_lo, count_hi,
                                 count_lo, crc_lo, crc_hi   (8 bytes)
            exception:           addr, function | 0x80, code,
                                 crc_lo, crc_hi             (5 bytes)

        Returns None for an unknown function code.
        """
        function_code = header[1]
        if function_code == self.FUNCTION_CODE_READ:
            return header[2] + self.PACKET_CRC_SIZE
        if function_code == self.FUNCTION_CODE_WRITE:
            return 8 - self.PACKET_HEADER_SIZE
        if function_code & self.MODBUS_EXCEPTION_FLAG:
            return self.MODBUS_EXCEPTION_PACKET_LENGTH - self.PACKET_HEADER_SIZE
        return None

    async def _read_frame(self, reader: asyncio.StreamReader) -> bytes:
        """Read exactly one response frame from the connection.

        TCP does not keep message boundaries, so a frame can arrive in
        several pieces (or together with the next one). Reading the
        header first and then exactly the announced number of bytes
        always returns one complete frame.

        Raises:
            asyncio.IncompleteReadError: If the connection closes early
        """
        header = await reader.readexactly(self.PACKET_HEADER_SIZE)
        remaining = self._remaining_frame_length(header)
        if remaining is None:
            # Unknown frame layout: return the header only, the packet
            # check rejects it.
            return header
        return header + await reader.readexactly(remaining)

    async def _receive_response(self) -> Optional[bytes]:
        """Receive one complete response frame from the battery.

        Returns:
            Response bytes if successful, None on timeout or error.
            The caller decides how to continue (see _send_and_receive).
        """
        self._last_receive_error = None
        if not self._reader:
            self._last_receive_error = 'connection'
            _LOGGER.error("No connection available")
            return None
        try:
            data = await asyncio.wait_for(
                self._read_frame(self._reader), timeout=self.READ_TIMEOUT
            )
        # asyncio.TimeoutError is a separate class before Python 3.11
        # (on 3.11+ it is the same as TimeoutError).
        except (TimeoutError, asyncio.TimeoutError):
            _LOGGER.error("Socket timeout")
            self._last_receive_error = 'timeout'
            return None
        except asyncio.IncompleteReadError as e:
            _LOGGER.error(
                "Connection closed after %d bytes of a response",
                len(e.partial),
            )
            self._last_receive_error = 'connection'
            return None
        except (ConnectionResetError, OSError) as e:
            _LOGGER.error("Error receiving data: %s", e)
            self._last_receive_error = 'connection'
            return None
        _LOGGER.debug("Received: %s", data.hex())
        return data

    def _check_packet(self, data: bytes) -> bool:
        """Check if the received packet is valid.

        Validates packet structure and CRC checksum.

        Args:
            data: Raw packet bytes received from battery

        Returns:
            True if packet valid (correct structure and CRC), False otherwise
        """
        if len(data) < self.MIN_PACKET_LENGTH:
            return False
        if data[0] != self.MODBUS_ADDRESS:
            return False
        function_code = data[1]
        data_length = data[2]
        packet_length = (
            data_length + self.PACKET_HEADER_SIZE + self.PACKET_CRC_SIZE
        )

        if function_code == self.FUNCTION_CODE_READ:
            if packet_length != len(data):
                return False
        elif function_code == self.FUNCTION_CODE_WRITE:
            if len(data) != 8:
                return False
        else:
            return False
        crc = CRC16(data)
        return crc == 0

    @staticmethod
    def _active_flags(flags: int, names: List[str]) -> List[str]:
        """Return all active warning names without truncation."""
        return [
            name for bit, name in enumerate(names) if flags & (1 << bit)
        ]

    @classmethod
    def _flags_to_text(cls, flags: int, names: List[str]) -> str:
        """Return the names of all set bits, joined with "; ".

        Bit 0 maps to names[0], bit 1 to names[1], and so on. Returns
        "No Error" if no bit is set. The text is cut to MAX_TEXT_LENGTH
        characters (ending with "...") so it always fits a sensor state.
        """
        text = "; ".join(cls._active_flags(flags, names)) or "No Error"
        if len(text) > cls.MAX_TEXT_LENGTH:
            text = text[:cls.MAX_TEXT_LENGTH - 3] + "..."
        return text

    @staticmethod
    def _buf2int16_si(data: bytes, pos: int) -> int:
        """Convert buffer to signed 16-bit integer."""
        return int.from_bytes(data[pos:pos + 2], byteorder='big', signed=True)

    @staticmethod
    def _buf2int16_us(data: bytes, pos: int) -> int:
        """Convert buffer to unsigned 16-bit integer."""
        return int.from_bytes(data[pos:pos + 2], byteorder='big', signed=False)

    @staticmethod
    def _buf2int32_us(data: bytes, pos: int) -> int:
        """Convert buffer to unsigned 32-bit integer."""
        return (
            data[pos + 2] * 16777216
            + data[pos + 3] * 65536
            + data[pos] * 256
            + data[pos + 1]
        )

    def _parse_packet0(self, data: bytes) -> None:
        """Parse packet 0 containing serial number and firmware versions."""
        try:
            self.hvs_serial = data[3:22].decode('ascii').strip()
        except UnicodeDecodeError as e:
            _LOGGER.error("Invalid ASCII in battery serial number")
            raise BYDHVSProtocolError("Invalid battery serial number") from e

        # Detect battery type from hardware code in serial
        hardware_type = data[5]
        self.hvs_batt_type_from_serial = BatteryType.UNKNOWN.value

        for batt_type, config in BATTERY_CONFIGS.items():
            if hardware_type in config.hardware_codes:
                self.hvs_batt_type_from_serial = batt_type.value
                break

        # Firmware versions
        self.hvs_bmu_a = f"V{data[27]}.{data[28]}"
        self.hvs_bmu_b = f"V{data[29]}.{data[30]}"
        if data[33] == 0:
            self.hvs_bmu = self.hvs_bmu_a + "-A"
        else:
            self.hvs_bmu = self.hvs_bmu_b + "-B"
        self.hvs_bms = f"V{data[31]}.{data[32]}-{chr(data[34] + 65)}"

        # Number of towers and modules
        self.hvs_modules = data[36] % 16
        self.hvs_towers = data[36] // 16

        # Grid type
        grid_type_enum = GRID_TYPE_MAP.get(data[38], GridType.UNKNOWN)
        self.hvs_grid = grid_type_enum.value

    def _parse_packet1(self, data: bytes) -> None:
        """Parse packet 1 containing battery status information."""
        self.hvs_soc = self._buf2int16_si(data, 3)
        self.hvs_max_volt = round(self._buf2int16_si(data, 5) / 100.0, 2)
        self.hvs_min_volt = round(self._buf2int16_si(data, 7) / 100.0, 2)
        self.hvs_soh = self._buf2int16_si(data, 9)
        self.hvs_current = round(self._buf2int16_si(data, 11) / 10.0, 1)
        self.hvs_batt_volt = round(self._buf2int16_us(data, 13) / 100.0, 1)
        self.hvs_max_temp = self._buf2int16_si(data, 15)
        self.hvs_min_temp = self._buf2int16_si(data, 17)
        self.hvs_batt_temp = self._buf2int16_si(data, 19)
        self.hvs_error = self._buf2int16_si(data, 29)
        self.hvs_param_t = f"{data[31]}.{data[32]}"
        self.hvs_out_volt = round(self._buf2int16_us(data, 35) / 100.0, 1)
        self.hvs_power = round(self.hvs_current * self.hvs_out_volt, 2)
        self.hvs_diff_volt = round(self.hvs_max_volt - self.hvs_min_volt, 2)

        # Construct error string based on error codes
        self.hvs_error_messages = self._active_flags(
            self.hvs_error, self._errors
        )
        self.hvs_error_string = self._flags_to_text(
            self.hvs_error, self._errors
        )

        self.hvs_charge_total = self._buf2int32_us(data, 37) / 10
        self.hvs_discharge_total = self._buf2int32_us(data, 41) / 10
        if self.hvs_charge_total:
            self.hvs_eta = (
                100 * self.hvs_discharge_total / self.hvs_charge_total
            )
        else:
            self.hvs_eta = 0

    def _parse_packet2(self, data: bytes) -> None:
        """Parse packet 2 containing battery type and inverter information."""
        batt_type_code = data[5]
        self.hvs_inv_type = data[3]

        # Map battery type code to enum
        type_map = {0: BatteryType.LVS, 1: BatteryType.HVM, 2: BatteryType.HVS}
        detected_type = type_map.get(batt_type_code, BatteryType.UNKNOWN)

        # Override with serial detection for LVS (more reliable)
        if self.hvs_batt_type_from_serial == BatteryType.LVS.value:
            detected_type = BatteryType.LVS

        # Get configuration for detected type
        self._battery_config = BATTERY_CONFIGS.get(
            detected_type,
            BATTERY_CONFIGS[BatteryType.HVS]  # Default to HVS
        )

        # Set battery type information
        self.hvs_batt_type = detected_type.value
        self.hvs_batt_type_string = self._battery_config.type_name
        self.hvs_module_cell_count = (
            self._battery_config.cell_count_per_module
        )
        self.hvs_module_cell_temp_count = (
            self._battery_config.temp_count_per_module
        )

        # Calculate totals
        self.hvs_num_cells = self.hvs_modules * self.hvs_module_cell_count
        self.hvs_num_temps = self.hvs_modules * self.hvs_module_cell_temp_count

        # Apply limits
        self.hvs_num_cells = min(self.hvs_num_cells, self.MAX_CELLS)
        self.hvs_num_temps = min(self.hvs_num_temps, self.MAX_TEMPS)

        # Get inverter type string from configuration
        inverter_list = self._battery_config.inverter_list
        if 0 <= self.hvs_inv_type < len(inverter_list):
            self.hvs_inv_type_string = inverter_list[self.hvs_inv_type]
        else:
            self.hvs_inv_type_string = "undefined"

        _LOGGER.debug(
            "Battery: %s, Cells: %s, Temps: %s, Modules: %s",
            self.hvs_batt_type_string,
            self.hvs_num_cells,
            self.hvs_num_temps,
            self.hvs_modules,
        )

    @property
    def battery_type(self) -> BatteryType:
        """Get the battery type as enum."""
        if self.hvs_batt_type == "LVS":
            return BatteryType.LVS
        elif self.hvs_batt_type == "HVM":
            return BatteryType.HVM
        elif self.hvs_batt_type == "HVS":
            return BatteryType.HVS
        return BatteryType.UNKNOWN

    @property
    def is_connected(self) -> bool:
        """Check if currently connected to battery."""
        return self._writer is not None and not self._writer.is_closing()

    def _parse_packet5(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 5 containing cell voltage and balancing status."""
        if len(data) < self.PACKET5_MIN_LENGTH:
            _LOGGER.warning(
                "Packet 5 too short for tower %d (len=%d): %s",
                # Log towers counted from 1 (tower_number is a 0-based index).
                tower_number + 1, len(data), data.hex()
            )
            return  # Skip parsing if data is too short

        tower = self.tower_attributes[tower_number]

        tower['no'] = tower_number
        tower['max_cell_voltage_mv'] = self._buf2int16_si(data, 5)
        tower['min_cell_voltage_mv'] = self._buf2int16_si(data, 7)
        tower['max_cell_voltage_cell'] = data[9]
        tower['min_cell_voltage_cell'] = data[10]
        tower['max_cell_temp'] = self._buf2int16_si(data, 11)
        tower['min_cell_temp'] = self._buf2int16_si(data, 13)
        tower['max_cell_temp_cell'] = data[15]
        tower['min_cell_temp_cell'] = data[16]

        # Balancing flags (Bytes 17 to 32)
        tower['balancing_status'] = data[17:33].hex()
        tower['balancing_count'] = bin(int(data[17:33].hex(), 16)).count('1')

        tower['charge_total'] = self._buf2int32_us(data, 33) / 1000
        tower['discharge_total'] = self._buf2int32_us(data, 37) / 1000
        if tower["charge_total"]:
            tower["eta"] = (
                100 * tower["discharge_total"] / tower["charge_total"]
            )
        else:
            tower['eta'] = 0
        tower['battery_volt'] = round(self._buf2int16_si(data, 45) / 10.0, 1)
        tower['out_volt'] = round(self._buf2int16_si(data, 51) / 10.0, 1)
        tower['hvs_soc_diagnosis'] = round(
            self._buf2int16_si(data, 53) / 10.0, 1
            )
        tower['soh'] = round(self._buf2int16_si(data, 55), 1)
        tower['current'] = round(self._buf2int16_si(data, 57) / 10.0, 1)
        # Bytes 59-60 hold the tower warning flags as one 16-bit register
        # (big-endian, like every Modbus register): bit 0 is the lowest bit
        # of byte 60, bit 8 the lowest bit of byte 59. Bit names see
        # self._stat_tower. Earlier versions concatenated the two bytes as
        # decimal text (e.g. 1 and 0 -> "10"), which decoded every flag in
        # byte 59 wrongly.
        state_code = int.from_bytes(data[59:61], byteorder='big')
        tower['state_code'] = state_code
        tower['state'] = f"{state_code:04X}"  # e.g. "0100" for bit 8
        tower['state_string'] = self._flags_to_text(
            state_code, self._stat_tower
        )
        tower['state_messages'] = self._active_flags(
            state_code, self._stat_tower
        )

        # Cell voltages (Bytes 101 to 132) for cells 1 to 16
        tower['cell_voltages'] = [
            self._buf2int16_si(data, 101 + i * 2) for i in range(16)
        ]

    def _parse_packet6(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 6 containing additional cell voltages."""
        tower = self.tower_attributes[tower_number]
        max_cells = max(0, min(self.hvs_num_cells - 16, 64))
        tower['cell_voltages'].extend([
            self._buf2int16_si(data, 5 + i * 2) for i in range(max_cells)
        ])

    def _parse_packet7(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 7 containing more cell voltages and temperatures."""
        tower = self.tower_attributes[tower_number]
        max_cells = max(0, min(self.hvs_num_cells - 80, 48))
        tower['cell_voltages'].extend([
            self._buf2int16_si(data, 5 + i * 2) for i in range(max_cells)
        ])

        max_temps = max(0, min(self.hvs_num_temps, 30))
        tower['cell_temperatures'] = list(data[103:103 + max_temps])

    def _parse_packet8(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 8 containing additional cell temperatures."""
        tower = self.tower_attributes[tower_number]
        # Clamp to 0: with <= 30 temperatures a negative value would turn
        # the slice below into data[5:-n] and append garbage bytes.
        max_temps = max(0, min(self.hvs_num_temps - 30, 34))
        tower['cell_temperatures'].extend(list(data[5:5 + max_temps]))

    def _parse_packet12(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 12 for systems with more than 128 cells.

        Packet 12 is the second-pass equivalent of packet 5: its cell
        voltages (bytes 101-132) are cells 129-144 and its balancing flags
        (bytes 17-32) start at cell 129. Only the bytes covering the cells
        beyond 128 are appended to the first-pass balancing status, so a
        5-module HVS (160 cells) yields 40 hex characters (160 bits).
        """
        tower = self.tower_attributes[tower_number]
        extra_cells = max(0, min(self.hvs_num_cells - 128, 128))
        extra_flags = data[17:17 + (extra_cells + 7) // 8]
        if 'balancing_status' in tower:
            tower['balancing_status'] += extra_flags.hex()
            tower['balancing_count'] += bin(
                int.from_bytes(extra_flags, 'big')
            ).count('1')
        else:
            _LOGGER.debug(
                "Tower %d: first-pass balancing status missing, not "
                "appending second-pass flags",
                # Log towers counted from 1 (tower_number is a 0-based index).
                tower_number + 1,
            )

        tower['cell_voltages'].extend([
            self._buf2int16_si(data, 101 + i * 2) for i in range(16)
        ])

    def _parse_packet13(self, data: bytes, tower_number: int = 0) -> None:
        """Parse packet 13 for systems with more than 144 cells."""
        tower = self.tower_attributes[tower_number]
        start_cell = 144
        max_cells = max(0, min(self.hvs_num_cells - start_cell, 16))
        tower['cell_voltages'].extend([
            self._buf2int16_si(data, 5 + i * 2) for i in range(max_cells)
        ])

    async def _close(self) -> None:
        """Close the connection, clearing references even if close fails."""
        writer = self._writer
        self._reader = None
        self._writer = None
        if writer:
            writer.close()
            await writer.wait_closed()
            _LOGGER.debug("Connection closed")

    async def _send_and_receive(
        self,
        request: bytes,
        state_name: str
    ) -> Optional[bytes]:
        """Send request and receive response with error handling.

        If the answer is missing or invalid, requests from
        RETRY_REQUEST_NAMES are sent a second time; all other requests
        are never repeated. On failure the state is set to 0, which ends
        the poll.

        Args:
            request: The request bytes to send
            state_name: Name of the current state for logging

        Returns:
            Response data if successful, None otherwise
        """
        data, sent = await self._send_and_receive_once(request, state_name)
        if data is None and sent and request in self._retry_requests:
            # A timed-out frame may still be arriving. Retry only on a
            # fresh TCP stream, so late bytes cannot become the next reply.
            _LOGGER.warning("Retrying %s once on a new connection", state_name)
            try:
                await self._close()
            except (OSError, asyncio.IncompleteReadError) as e:
                _LOGGER.debug("Error closing socket before retry: %s", e)
            await self._connect(set_initial_state=False)
            data, sent = await self._send_and_receive_once(
                request, state_name
            )
        if data is None:
            self._poll_error = self._communication_error(state_name, sent)
            self._state = 0
        return data

    def _communication_error(
        self, state_name: str, sent: bool
    ) -> BYDHVSError:
        """Return the exception poll() raises after a failed request."""
        where = f"{state_name} (tower {self.current_tower + 1})"
        if not sent:
            return BYDHVSConnectionError(
                f"Connection lost in {where}"
            )
        if self._last_receive_error == 'timeout':
            return BYDHVSTimeoutError(f"No answer from the battery in {where}")
        if self._last_receive_error == 'connection':
            return BYDHVSConnectionError(f"Connection lost while reading {where}")
        return BYDHVSProtocolError(f"Invalid answer from the battery in {where}")

    def _finish_poll(self) -> None:
        """End the state machine after the last step of a full poll."""
        self._poll_complete = True
        self._state = 0

    async def _send_and_receive_once(
        self,
        request: bytes,
        state_name: str
    ) -> Tuple[Optional[bytes], bool]:
        """Send a request once and return (response, sent).

        response is None if the answer is missing or invalid. sent is
        False if the request could not be sent at all (connection
        broken), in which case a retry makes no sense.
        """
        if not await self._send_request(request):
            return None, False
        data = await self._receive_response()
        if data and self._check_packet(data):
            if self._matches_request(data, request):
                return data, True
            _LOGGER.error(
                "Response in %s for tower %d does not match the request "
                "(request=%s, response length=%d)",
                state_name,
                # Log towers counted from 1, like the exception messages.
                self.current_tower + 1,
                request.hex(),
                len(data),
            )
            return None, True

        if data and self._is_modbus_exception_response(data, request):
            exception_code = data[2]
            _LOGGER.warning(
                "Modbus exception response in %s for tower %d "
                "(exception=0x%02X, len=%d)",
                state_name,
                # Log towers counted from 1, like the exception messages.
                self.current_tower + 1,
                exception_code,
                len(data),
            )
            return None, True

        if data:
            _LOGGER.error(
                "Invalid CRC or malformed packet in %s for tower %d (len=%d)",
                state_name,
                # Log towers counted from 1, like the exception messages.
                self.current_tower + 1,
                len(data),
            )
        else:
            _LOGGER.error("Invalid or no data received in %s", state_name)
        return None, True

    def _matches_request(self, data: bytes, request: bytes) -> bool:
        """Check that a (valid) response belongs to the request.

        The response must have the same function code. For a read
        (function 3), the request asks for a number of 16-bit registers
        (request bytes 4-5), so the response must carry exactly twice as
        many data bytes (response byte 2). This catches a late answer to
        an earlier request being taken for the answer to this one.
        """
        if data[0] != request[0] or data[1] != request[1]:
            return False
        if request[1] == self.FUNCTION_CODE_READ:
            register_count = int.from_bytes(request[4:6], byteorder='big')
            return data[2] == 2 * register_count
        if request[1] == self.FUNCTION_CODE_WRITE:
            # Modbus function 16 replies echo register and register count.
            return len(data) == 8 and data[2:6] == request[2:6]
        return False

    def _is_modbus_exception_response(self, data: bytes, request: bytes) -> bool:
        """Check if response is a valid Modbus exception packet.

        A valid Modbus exception response is 5 bytes:
        address, function|0x80, exception_code, crc_lo, crc_hi.
        """
        if (
            len(data) != self.MODBUS_EXCEPTION_PACKET_LENGTH
            or len(request) < self.MIN_MODBUS_REQUEST_LENGTH
        ):
            return False
        if request[0] != self.MODBUS_ADDRESS:
            return False
        if data[0] != self.MODBUS_ADDRESS:
            return False
        if data[1] != (request[1] | self.MODBUS_EXCEPTION_FLAG):
            return False
        return CRC16(data) == 0

    async def __aenter__(self) -> 'BYDHVS':
        """Async context manager entry."""
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> bool:
        """Async context manager exit - ensures connection is closed."""
        await self._close()
        return False

    def _snapshot_data(self) -> Dict[str, any]:
        """Return a deep copy of all collected battery data.

        All collected values are stored in attributes without a leading
        underscore (hvs_soc, tower_attributes, ...), plus the battery
        configuration. Connection and polling state (_reader, _state,
        _poll_running, ...) is not part of the snapshot.
        """
        snapshot = {
            name: value
            for name, value in self.__dict__.items()
            if not name.startswith('_')
        }
        snapshot['_battery_config'] = self._battery_config
        return copy.deepcopy(snapshot)

    def _restore_data(self, snapshot: Dict[str, any]) -> None:
        """Put back the data saved by _snapshot_data()."""
        for name, value in snapshot.items():
            setattr(self, name, value)

    async def poll(self) -> None:
        """Perform a polling cycle to retrieve data from the battery.

        Executes a full state machine cycle to:
        1. Connect to battery
        2. Read serial number and firmware versions
        3. Read battery status and configuration
        4. Read detailed cell voltages and temperatures for all towers

        Raises:
            BYDHVSConnectionError: If the connection fails or breaks
            BYDHVSTimeoutError: If connecting or an answer times out
            BYDHVSProtocolError: If the battery sends an invalid answer
                (subclass of BYDHVSConnectionError)
            BYDHVSError: For other battery communication errors, or if
                poll() is called while a poll is still running

        Note:
            Call get_data() after a successful poll() to retrieve the data.
            poll() only returns normally if ALL steps succeeded. If it
            raises an exception, the data of the last complete poll is
            kept, so get_data() never returns a mix of old and new values
            (e.g. only 128 of 160 cells). If no poll succeeded yet,
            get_data() still returns the initial empty values.
            The "last_successful_poll" key of get_data() (also the attribute
            of the same name) is a timezone-aware datetime in UTC of the
            last complete poll. It is None until the first poll succeeds
            and stays unchanged when a poll fails.
            (Up to 0.4.14, poll() returned normally even if a step failed.)
        """
        if self._poll_running:
            # A previous poll stays active until its socket has been closed.
            raise BYDHVSError("poll() is already running")
        self._poll_running = True
        # Keep the data of the last complete poll, so it can be restored
        # if this poll fails halfway (see the finally block).
        previous_data = self._snapshot_data()
        self._state = 1
        self.current_tower = 0
        self.state_action_list = []
        self._poll_complete = False
        self._poll_error = None

        try:
            await self._connect()

            # State machine for polling process
            state_actions = {
                2: self._state2_send_request0,
                3: self._state3_send_request1,
                4: self._state4_send_request2,
                5: self._state5_start_measurement,
                6: self._state6_send_request4,
                7: self._state7_send_request5,
                8: self._state8_send_request6,
                9: self._state9_send_request7,
                10: self._state10_send_request8,
                11: self._state11_send_request9,
                12: self._state12_send_request10,
                13: self._state13_send_request11,
                14: self._state14_send_request12,
                15: self._state15_send_request13,
            }

            while self._state != 0:
                action = state_actions.get(self._state)
                self.state_action_list.append(self._state)
                if action:
                    await action()
                else:
                    _LOGGER.error("Unknown state: %s", self._state)
                    self._poll_error = BYDHVSError(
                        f"Unknown polling state {self._state}"
                    )
                    self._state = 0

            if not self._poll_complete:
                # A step failed and stopped the state machine. Report it
                # instead of returning as if the poll had succeeded.
                raise self._poll_error or BYDHVSError(
                    "Polling stopped before all data was read"
                )

            # Record when this poll finished, only after every step succeeded.
            self.last_successful_poll = datetime.now(timezone.utc)

        except BYDHVSError:
            # Expected communication problem: the details were already
            # logged where it happened, and the caller gets the exception.
            # No traceback, it would only repeat the message.
            raise
        except Exception as e:
            # Anything else is a bug: log it with the traceback.
            _LOGGER.error("Error during polling: %s", e, exc_info=True)
            raise
        finally:
            try:
                try:
                    await self._close()
                except (OSError, ConnectionResetError,
                        asyncio.IncompleteReadError, asyncio.CancelledError) as e:
                    _LOGGER.debug("Error closing connection: %s", e)
            finally:
                if not self._poll_complete:
                    # The poll failed: throw away the partly updated
                    # values and keep the last complete data.
                    self._restore_data(previous_data)
                self._state = 0
                self._poll_running = False

    async def _state2_send_request0(self) -> None:
        """State 2: Send request 0 and parse packet 0."""
        data = await self._send_and_receive(
            self._requests['read_serial_number'], 'state 2'
        )
        if data:
            self._parse_packet0(data)

            # Initialize tower attributes after knowing hvsTowers
            self.tower_attributes = [{} for _ in range(self.hvs_towers or 1)]
            for tower in self.tower_attributes:
                tower['cell_voltages'] = []
                tower['cell_temperatures'] = []
            self._state = 3

    async def _state3_send_request1(self) -> None:
        """State 3: Send request 1 and parse packet 1."""
        data = await self._send_and_receive(
            self._requests['read_status_information'], 'state 3'
        )
        if data:
            self._parse_packet1(data)
            self._state = 4

    async def _state4_send_request2(self) -> None:
        """State 4: Send request 2 and parse packet 2."""
        data = await self._send_and_receive(
            self._requests['read_battery_info'], 'state 4'
        )
        if data:
            self._parse_packet2(data)
            # Decide whether to continue with detailed query
            if self.hvs_num_cells > 0 and self.hvs_num_temps > 0:
                self._state = 5
            else:
                # No cell data for this battery type: nothing more to read.
                self._finish_poll()

    def _start_measure_request(self) -> Optional[bytes]:
        """Return the 'start measurement' request for the current tower.

        This request is a write (function 16) that tells the BMS of tower
        1, 2 or 3 to collect its cell data. Requests exist for 3 towers
        only; for more towers None is returned and polling stops.
        """
        requests = {
            0: self._requests['start_measure_box_1'],
            1: self._requests['start_measure_box_2'],
            2: self._requests['start_measure_box_3'],
        }
        request = requests.get(self.current_tower)
        if request is None:
            _LOGGER.error(
                "Cell data of tower %d is not supported (max. 3 towers)",
                self.current_tower + 1,
            )
        return request

    async def _state5_start_measurement(self) -> None:
        """State 5: Start measurement and proceed with detailed queries."""
        request = self._start_measure_request()
        if request is None:
            self._poll_error = BYDHVSError(
                f"Cell data of tower {self.current_tower + 1} not supported"
            )
            self._state = 0
            return
        data = await self._send_and_receive(request, 'state 5')
        if data:
            # Give the BMS time to collect the cell data.
            await asyncio.sleep(self.SLEEP_TIME)
            self._state = 6

    async def _state6_send_request4(self) -> None:
        """State 6: Send request 4"""
        data = await self._send_and_receive(
            self._requests['read_measurement_status'], 'state 6'
        )
        if data:
            self._state = 7

    async def _state7_send_request5(self) -> None:
        """State 7: Send request 5 and parse with parse_packet5 for tower 0"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 7'
        )
        if data:
            self._parse_packet5(data, self.current_tower)

            tower = self.tower_attributes[self.current_tower]
            if 'balancing_status' not in tower:
                _LOGGER.warning(
                    "Tower %d parsed, but balancing_status missing "
                    "(keys: %s)",
                    # Log towers counted from 1, like the exception messages.
                    self.current_tower + 1,
                    list(tower.keys())
                )
            else:
                _LOGGER.debug(
                    "Tower %d parsed successfully (balancing_status=%s)",
                    # Log towers counted from 1, like the exception messages.
                    self.current_tower + 1,
                    tower['balancing_status']
                )
            self._state = 8

    async def _state8_send_request6(self) -> None:
        """ State 8: Send request 6 and parse with parse_packet6 for tower 0"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 8'
        )
        if data:
            self._parse_packet6(data, self.current_tower)
            self._state = 9

    async def _state9_send_request7(self) -> None:
        """State 9: Send request 7 and parse with parse_packet7 for tower 0"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 9'
        )
        if data:
            self._parse_packet7(data, self.current_tower)
            self._state = 10

    async def _state10_send_request8(self) -> None:
        """State 10: Send request 8 and parse with parse_packet8 for tower 0"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 10'
        )
        if data:
            self._parse_packet8(data, self.current_tower)
            # Check if we have more than 128 cells
            if self.hvs_num_cells > 128:
                self._state = 11
            else:
                if self.current_tower + 1 < self.hvs_towers:
                    self.current_tower += 1
                    self._state = 5
                else:
                    self._finish_poll()  # last tower done

    async def _state11_send_request9(self) -> None:
        """Handle additional cells for more than 128 cells (e.g., 5 modules)"""
        # State 11: Send request 9 - Switch to second pass
        data = await self._send_and_receive(
            self._requests['switch_pass'], 'state 11'
        )
        if data:
            self._state = 12

    async def _state12_send_request10(self) -> None:
        """State 12: Send request 10 - Start measurement"""
        request = self._start_measure_request()
        if request is None:
            self._poll_error = BYDHVSError(
                f"Cell data of tower {self.current_tower + 1} not supported"
            )
            self._state = 0
            return
        data = await self._send_and_receive(request, 'state 12')
        if data:
            # Give the BMS time to collect the cell data.
            await asyncio.sleep(self.SLEEP_TIME)
            self._state = 13

    async def _state13_send_request11(self) -> None:
        """State 13: Send request 11"""
        data = await self._send_and_receive(
            self._requests['read_measurement_status'], 'state 13'
        )
        if data:
            self._state = 14

    async def _state14_send_request12(self) -> None:
        """State 14: Send request 12 and parse with parse_packet12"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 14'
        )
        if data:
            self._parse_packet12(data, self.current_tower)
            self._state = 15

    async def _state15_send_request13(self) -> None:
        """State 15: Send request 13 and parse with parse_packet13"""
        data = await self._send_and_receive(
            self._requests['read_cell_volt_temp'], 'state 15'
        )
        if data:
            self._parse_packet13(data, self.current_tower)
            if self.current_tower + 1 < self.hvs_towers:
                self.current_tower += 1
                self._state = 5
            else:
                self._finish_poll()  # last tower done

    def get_data(self) -> Dict[str, any]:
        """Retrieve the collected data.

        Returns:
            Dictionary containing all collected battery data
        """
        return {
            "serial_number": self.hvs_serial,
            "bmu_firmware": self.hvs_bmu,
            "bmu_firmware_a": self.hvs_bmu_a,
            "bmu_firmware_b": self.hvs_bmu_b,
            "bms_firmware": self.hvs_bms,
            "modules": self.hvs_modules,
            "module_cell_count": self.hvs_module_cell_count,
            "module_cell_temp_count": self.hvs_module_cell_temp_count,
            "towers": self.hvs_towers,
            "grid_type": self.hvs_grid,
            "soc": self.hvs_soc,
            "max_voltage": self.hvs_max_volt,
            "min_voltage": self.hvs_min_volt,
            "soh": self.hvs_soh,
            "current": self.hvs_current,
            "battery_voltage": self.hvs_batt_volt,
            "max_temperature": self.hvs_max_temp,
            "min_temperature": self.hvs_min_temp,
            "battery_temperature": self.hvs_batt_temp,
            "voltage_difference": self.hvs_diff_volt,
            "power": self.hvs_power,
            "error_number": self.hvs_error,
            "error_string": self.hvs_error_string,
            "error_messages": self.hvs_error_messages,
            "param_t": self.hvs_param_t,
            "output_voltage": self.hvs_out_volt,
            "charge_total": self.hvs_charge_total,
            "discharge_total": self.hvs_discharge_total,
            "eta": self.hvs_eta,
            "battery_type_from_serial": self.hvs_batt_type_from_serial,
            "battery_type": self.hvs_batt_type,
            "battery_type_string": self.hvs_batt_type_string,
            "inverter_type": self.hvs_inv_type_string,
            "number_of_cells": self.hvs_num_cells,
            "number_of_temperatures": self.hvs_num_temps,
            "tower_attributes": self.tower_attributes,
            "state_action_list": self.state_action_list,
            "last_successful_poll": self.last_successful_poll,
        }
