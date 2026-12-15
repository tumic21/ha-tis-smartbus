"""Asynchronous operations on one TIS gateway and one UDP socket."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import AsyncExitStack, ExitStack, asynccontextmanager, contextmanager
from ipaddress import IPv4Address
from itertools import count
import socket
from typing import TYPE_CHECKING, Any, TypeVar

from .const import READ_RETRY_INTERVAL_MS, RELAY_ACK_WINDOW_MS

if TYPE_CHECKING:
    from tis_smartbus import DeviceType, DiscoveredDevice, Telegram


BusAddress = tuple[int, int]
Value = TypeVar("Value", int, str)
ShouldDefer = Callable[[BusAddress, bool], bool]
BeforeWrite = Callable[[BusAddress, int], None]
type ReplyCallback[T] = Callable[[BusAddress, list[T]], None]

TISAPI_CONSOLE_ADDRESS = (1, 254)
SMARTBUS_CONSOLE_ADDRESS = (200, 200)
DEFAULT_TIMEOUT = 45
MAX_OUTPUT_CHANNEL = 254  # Channel 255 addresses every output on the module.
FAST_POLL_DURATION = 3.0
FAST_REQUEST_INTERVAL = READ_RETRY_INTERVAL_MS / 1000
EXTENDED_REQUEST_INTERVAL = 0.3
RELAY_WRITE_INTERVAL = 0.02
RELAY_ACK_WINDOW = RELAY_ACK_WINDOW_MS / 1000

READ_INPUT_STATUS = 0x012C
INPUT_STATUS_REPLY = 0x012D
RELAY_WRITE_REPLY = 0x0032
READ_OUTPUT_STATUS = 0x0033
OUTPUT_STATUS_REPLY = 0x0034
RELAY_ACK_OUTPUT_COUNTS = {0x01A8: 4}  # Verified RLY-4CH-10A acknowledgment format.
INPUT_STATES = {0: "closed", 1: "open", 2: "disabled"}
INPUT_COUNTS = {0x0076: (4,), 0x2332: range(4)}


class _ReadDeferred(Exception):
    """An interactive relay command took precedence over this poll."""


def parse_gateway_host(value: str) -> str:
    """Normalize a gateway's unicast IPv4 address."""
    address = IPv4Address(value.strip())
    if address.is_unspecified or address.is_multicast or address.is_reserved:
        raise ValueError("expected a unicast gateway IPv4 address")
    return str(address)


def parse_bus_address(value: str) -> BusAddress:
    try:
        subnet, device = map(int, value.split("."))
    except ValueError:
        raise ValueError("expected a TIS bus address such as 1.212") from None
    if not (1 <= subnet <= 254 and 1 <= device <= 254):
        raise ValueError("subnet and device must each be between 1 and 254")
    return subnet, device


def decode_inputs(device_type: int, payload: bytes) -> list[str] | None:
    if len(payload) < 2 or payload[0] != 0xF8:
        return None

    count = payload[1]
    if count not in INPUT_COUNTS.get(device_type, ()):
        return None

    status_offset = 2 + count
    if len(payload) < status_offset + count:
        return None
    return [INPUT_STATES.get(state, "unknown") for state in payload[status_offset:status_offset + count]]


def decode_outputs(_device_type: int, payload: bytes) -> list[int] | None:
    from tis_smartbus.commands import decode_channel_levels

    if not payload or len(payload) < payload[0] + 1:
        return None
    levels = [channel.level for channel in decode_channel_levels(OUTPUT_STATUS_REPLY, payload)]
    if any(level > 100 for level in levels):
        return None
    return levels


def _validate_output_change(address: BusAddress, channel: int, level: int) -> None:
    if not isinstance(channel, int) or not 1 <= channel <= MAX_OUTPUT_CHANNEL:
        raise ValueError(f"channel must be between 1 and {MAX_OUTPUT_CHANNEL}")
    if not isinstance(level, int) or not 0 <= level <= 100:
        raise ValueError("level must be an integer between 0 and 100")
    if len(address) != 2 or not all(isinstance(part, int) and 1 <= part <= 254 for part in address):
        raise ValueError("subnet and device must each be between 1 and 254")


class TISGatewayClient:
    """Read and control a single gateway using one long-lived UDP listener."""

    def __init__(
        self, host: str, *, port: int | None = None, bind_port: int | None = None,
        retry_interval: float = FAST_REQUEST_INTERVAL, ack_window: float = RELAY_ACK_WINDOW,
    ) -> None:
        from tis_smartbus import DEFAULT_PORT

        self._host = parse_gateway_host(host)
        self._target = (self._host, DEFAULT_PORT if port is None else port)
        self._bind_port = DEFAULT_PORT if bind_port is None else bind_port
        self._retry_interval = retry_interval
        self._ack_window = ack_window
        self._local_ip = "0.0.0.0"
        self._socket: socket.socket | None = None
        self._connection_generation = 0
        self._listener: asyncio.Task[None] | None = None
        self._receive_error: OSError | None = None
        self._lifecycle_lock = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._discovery_lock = asyncio.Lock()
        self._request_locks: dict[tuple[int, BusAddress], asyncio.Lock] = defaultdict(asyncio.Lock)
        self._pending: dict[tuple[int, BusAddress] | tuple[int, BusAddress, int], Callable[[Telegram], None]] = {}
        self._deferred_output_deadlines: dict[BusAddress, float] = {}
        self._waiters: set[asyncio.Future[Any]] = set()
        self._discovery: Callable[[Telegram], None] | None = None
        self._device_types: dict[BusAddress, int] = {}

    async def __aenter__(self) -> TISGatewayClient:
        await self.connect()
        return self

    async def __aexit__(self, *_exception: object) -> None:
        await self.close()

    async def connect(self) -> None:
        from tis_smartbus.gateway import local_ip_for

        async with self._lifecycle_lock:
            if self._socket is not None:
                return

            loop = asyncio.get_running_loop()
            self._local_ip = await loop.run_in_executor(None, local_ip_for, self._host)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                sock.bind(("", self._bind_port))
                sock.setblocking(False)
            except OSError:
                sock.close()
                raise
            self._receive_error = None
            self._device_types.clear()
            self._socket = sock
            self._connection_generation += 1
            self._listener = asyncio.create_task(self._receive(sock))

    @property
    def connection_generation(self) -> int:
        """Identify the socket session that supplied a cached observation."""
        return self._connection_generation

    async def close(self) -> None:
        async with self._lifecycle_lock:
            sock = self._socket
            listener = self._listener
            if sock is None or listener is None:
                return

            self._socket = None
            self._listener = None
            listener.cancel()
            for waiter in self._waiters:
                waiter.cancel()
            self._pending.clear()
            try:
                await asyncio.gather(listener, return_exceptions=True)
            finally:
                sock.close()

    def _active_socket(self) -> socket.socket:
        if self._socket is None:
            raise OSError("TIS gateway client is not connected")
        if self._receive_error is not None:
            raise self._receive_error
        return self._socket

    async def _receive(self, sock: socket.socket) -> None:
        from tis_smartbus import parse

        loop = asyncio.get_running_loop()
        try:
            while True:
                packet, sender = await loop.sock_recvfrom(sock, 4096)
                # SmartBus has no peer authentication. The source address and CRC
                # filter unrelated traffic, so the listener needs a trusted network.
                if sender[0] != self._host:
                    continue
                reply = parse(packet)
                if reply is None or not reply.crc_ok:
                    continue
                if reply.opcode == RELAY_WRITE_REPLY and reply.content:
                    accept = self._pending.get((reply.opcode, reply.source, reply.content[0]))
                else:
                    accept = self._pending.get((reply.opcode, reply.source))
                if accept is not None:
                    accept(reply)
                if self._discovery is not None:
                    self._discovery(reply)
        except OSError as error:
            self._receive_error = error
            for waiter in self._waiters:
                if not waiter.done():
                    waiter.set_exception(error)

    async def _send(
        self, sock: socket.socket, opcode: int, address: BusAddress,
        console: BusAddress, source_ip: str, content: bytes = b"",
    ) -> None:
        from tis_smartbus import frame

        if sock is not self._active_socket():
            raise OSError("TIS gateway client was closed during the request")
        packet = frame(
            opcode, *address, content, src_ip=source_ip,
            src_subnet=console[0], src_device=console[1],
        )
        await asyncio.get_running_loop().sock_sendto(sock, packet, self._target)

    async def discover(self, timeout: float = 3.0) -> list[DiscoveredDevice]:
        from tis_smartbus import BROADCAST, DiscoveredDevice, OpCode, lookup
        from tis_smartbus.commands import decode_remark
        from tis_smartbus.protocol import CONSOLE_DEVICE_TYPE

        sock = self._active_socket()
        async with self._discovery_lock:
            found: dict[BusAddress, DiscoveredDevice] = {}

            def collect(reply: Telegram) -> None:
                if reply.device_type == CONSOLE_DEVICE_TYPE:
                    return
                if not all(1 <= part <= 254 for part in reply.source):
                    return
                device = found.get(reply.source)
                if device is None:
                    device = DiscoveredDevice(*reply.source, lookup(reply.device_type))
                    found[reply.source] = device
                if reply.opcode == OpCode.REMARK_REPLY:
                    device.name = decode_remark(reply.content) or device.name

            ended = asyncio.get_running_loop().create_future()
            self._waiters.add(ended)
            self._discovery = collect
            try:
                for opcode in (OpCode.DEVICE_TYPE_ADDR, OpCode.REMARK) * 2:
                    async with self._send_lock:
                        await self._send(
                            sock, opcode, (BROADCAST, BROADCAST),
                            SMARTBUS_CONSOLE_ADDRESS, self._local_ip,
                        )
                    await asyncio.wait((ended,), timeout=timeout / 4)
                    if ended.done():
                        ended.result()
            finally:
                self._discovery = None
                self._waiters.discard(ended)
                ended.cancel()
            return sorted(found.values(), key=lambda device: device.address)

    def device_type_at(self, address: BusAddress) -> DeviceType | None:
        """Return the device type observed in a valid status reply."""
        from tis_smartbus import lookup

        code = self._device_types.get(address)
        return lookup(code) if code is not None else None

    async def read_inputs(
        self, addresses: list[BusAddress], timeout: float = DEFAULT_TIMEOUT, *,
        should_defer: ShouldDefer | None = None,
        on_reply: ReplyCallback[str] | None = None,
    ) -> dict[BusAddress, list[str] | None]:
        return await self.read_status(
            addresses, READ_INPUT_STATUS, INPUT_STATUS_REPLY, decode_inputs, timeout,
            should_defer=should_defer, on_reply=on_reply,
        )

    async def read_outputs(
        self, addresses: list[BusAddress], timeout: float = DEFAULT_TIMEOUT, *,
        should_defer: ShouldDefer | None = None,
        on_reply: ReplyCallback[int] | None = None,
    ) -> dict[BusAddress, list[int] | None]:
        return await self.read_status(
            addresses, READ_OUTPUT_STATUS, OUTPUT_STATUS_REPLY, decode_outputs, timeout,
            should_defer=should_defer, on_reply=on_reply,
        )

    async def read_status(
        self, addresses: list[BusAddress], request_opcode: int, reply_opcode: int,
        decode: Callable[[int, bytes], list[Value] | None], timeout: float, *,
        should_defer: ShouldDefer | None = None,
        on_reply: ReplyCallback[Value] | None = None,
    ) -> dict[BusAddress, list[Value] | None]:
        """Read a batch under a shared deadline, retaining replies from healthy modules."""
        sock = self._active_socket()
        loop = asyncio.get_running_loop()
        if reply_opcode == OUTPUT_STATUS_REPLY:
            now = loop.time()
            self._deferred_output_deadlines = {
                address: until for address, until in self._deferred_output_deadlines.items() if until > now
            }
            if should_defer is None:
                # A later relay command may target a module whose earlier poll was interrupted.
                # Its status replies do not carry a request ID, so let that request expire first.
                until = max((self._deferred_output_deadlines.get(address, now) for address in addresses), default=now)
                if until > now:
                    await asyncio.sleep(until - now)
        deadline = loop.time() + timeout
        console = TISAPI_CONSOLE_ADDRESS
        if console in addresses:
            console = SMARTBUS_CONSOLE_ADDRESS

        async def read_one(address: BusAddress) -> tuple[BusAddress, list[Value] | None] | None:
            address_console = TISAPI_CONSOLE_ADDRESS if address == console else console
            async with self._reserve(reply_opcode, address, deadline) as reserved:
                if not reserved:
                    return address, None
                try:
                    levels = await self._poll(
                        sock, address, address_console, request_opcode, reply_opcode, decode, deadline,
                        should_defer=should_defer, on_reply=on_reply,
                    )
                except _ReadDeferred:
                    return None
                return address, levels

        tasks = [asyncio.create_task(read_one(address)) for address in dict.fromkeys(addresses)]
        try:
            results = await asyncio.gather(*tasks)
            return dict(result for result in results if result is not None)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    @asynccontextmanager
    async def _reserve(
        self, reply_opcode: int, address: BusAddress, deadline: float,
    ) -> AsyncIterator[bool]:
        lock = self._request_locks[reply_opcode, address]
        try:
            async with asyncio.timeout_at(deadline):
                await lock.acquire()
        except TimeoutError:
            yield False
            return
        try:
            yield True
        finally:
            lock.release()

    async def _poll(
        self, sock: socket.socket, address: BusAddress, console: BusAddress, request_opcode: int,
        reply_opcode: int, decode: Callable[[int, bytes], list[Value] | None], deadline: float, *,
        should_defer: ShouldDefer | None = None,
        on_reply: ReplyCallback[Value] | None = None,
    ) -> list[Value] | None:
        loop = asyncio.get_running_loop()
        fast_until = loop.time() + FAST_POLL_DURATION
        key = (reply_opcode, address)
        result: asyncio.Future[list[Value]] = loop.create_future()

        def accept(reply: Telegram) -> None:
            if result.done() or loop.time() >= deadline:
                return
            if (reply.tgt_subnet, reply.tgt_device) != console:
                return
            try:
                reading = decode(reply.device_type, reply.content)
                if reading is None:
                    return
                self._device_types[address] = reply.device_type
                if on_reply is not None:
                    on_reply(address, reading)
            except Exception as error:
                result.set_exception(error)
            else:
                result.set_result(reading)

        self._waiters.add(result)
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in count():
                    # Pace one send. Replies for other active modules can still arrive here.
                    async with self._send_lock:
                        if result.done():
                            return result.result()
                        if should_defer is not None and should_defer(address, attempt > 0):
                            if attempt and reply_opcode == OUTPUT_STATUS_REPLY:
                                self._deferred_output_deadlines[address] = deadline
                            raise _ReadDeferred
                        now = loop.time()
                        if now >= deadline:
                            return None
                        self._pending[key] = accept
                        source_ip = self._local_ip if attempt % 2 == 0 else "0.0.0.0"
                        await self._send(sock, request_opcode, address, console, source_ip)
                        interval = self._retry_interval if now < fast_until else EXTENDED_REQUEST_INTERVAL
                        await asyncio.wait((result,), timeout=min(interval, deadline - now))
                        if result.done():
                            return result.result()
        except TimeoutError:
            # The reply may already have arrived while this request was waiting for the send lock.
            return result.result() if result.done() else None
        finally:
            self._pending.pop(key, None)
            self._waiters.discard(result)
            result.cancel()

    @contextmanager
    def _expect_relay_ack(
        self, address: BusAddress, channel: int, level: int,
    ) -> Iterator[asyncio.Future[list[int] | None] | None]:
        device_type = self._device_types.get(address, 0)
        count = RELAY_ACK_OUTPUT_COUNTS.get(device_type, 0)
        if not self._ack_window or channel > count or level not in (0, 100):
            yield None
            return

        key = (RELAY_WRITE_REPLY, address, channel)
        result: asyncio.Future[list[int] | None] = asyncio.get_running_loop().create_future()

        def accept(reply: Telegram) -> None:
            if result.done() or reply.device_type != device_type or (reply.tgt_subnet, reply.tgt_device) != (255, 255):
                return
            payload = reply.content
            if len(payload) != 4 + (count + 7) // 8 or payload[3] != count:
                return
            if payload[1] == 0xF5:
                result.set_result(None)
            elif payload[1] == 0xF8 and payload[2] == level:
                bitmap = int.from_bytes(payload[4:], "little")
                levels = [100 if bitmap & (1 << bit) else 0 for bit in range(count)]
                if levels[channel - 1] == level:
                    result.set_result(levels)

        self._pending[key] = accept
        self._waiters.add(result)
        try:
            yield result
        finally:
            self._pending.pop(key, None)
            self._waiters.discard(result)
            if not result.cancel() and not result.cancelled():
                result.exception()  # Retrieve any receive error if the caller exited before waiting.

    async def write_output(
        self, address: BusAddress, channel: int, level: int, timeout: float = DEFAULT_TIMEOUT,
    ) -> int | None:
        """Send one command, then return the module's reported level for that channel."""
        levels = await self.write_output_and_read_levels(address, channel, level, timeout)
        if levels is None or len(levels) < channel:
            return None
        return levels[channel - 1]

    async def write_output_and_read_levels(
        self, address: BusAddress, channel: int, level: int, timeout: float = DEFAULT_TIMEOUT,
        *, before_send: BeforeWrite | None = None,
    ) -> list[int] | None:
        """Send one command and return the module's resulting output status."""
        from tis_smartbus import OpCode
        from tis_smartbus.commands import single_channel

        _validate_output_change(address, channel, level)

        sock = self._active_socket()
        console = SMARTBUS_CONSOLE_ADDRESS if address == TISAPI_CONSOLE_ADDRESS else TISAPI_CONSOLE_ADDRESS
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        async with (
            self._reserve(RELAY_WRITE_REPLY, address, deadline) as write_reserved,
            self._reserve(OUTPUT_STATUS_REPLY, address, deadline) as read_reserved,
        ):
            if not (write_reserved and read_reserved):
                return None
            with ExitStack() as acknowledgments:
                try:
                    async with asyncio.timeout_at(deadline):
                        async with self._send_lock:
                            if loop.time() >= deadline:
                                return None
                            if before_send is not None:
                                before_send(address, channel)
                            ack = acknowledgments.enter_context(self._expect_relay_ack(address, channel, level))
                            await self._send(
                                sock, OpCode.SINGLE_CHANNEL, address, console,
                                self._local_ip, single_channel(channel, level),
                            )
                except TimeoutError:
                    return None
                if ack is not None:
                    remaining = min(self._ack_window, deadline - loop.time())
                    await asyncio.wait((ack,), timeout=remaining)
                    if ack.done() and (levels := ack.result()) is not None:
                        return levels
            return await self._poll(
                sock, address, console, READ_OUTPUT_STATUS, OUTPUT_STATUS_REPLY, decode_outputs, deadline,
            )

    async def write_outputs_and_read_levels(
        self, changes: dict[BusAddress, dict[int, int]], timeout: float = DEFAULT_TIMEOUT,
        *, before_send: BeforeWrite | None = None, expected: dict[BusAddress, dict[int, int]] | None = None,
    ) -> dict[BusAddress, list[int] | None]:
        """Send each requested write once, then read status for the affected modules."""
        from tis_smartbus import OpCode
        from tis_smartbus.commands import single_channel

        commands = []
        for address, channels in changes.items():
            console = SMARTBUS_CONSOLE_ADDRESS if address == TISAPI_CONSOLE_ADDRESS else TISAPI_CONSOLE_ADDRESS
            for channel, level in channels.items():
                _validate_output_change(address, channel, level)
                commands.append((address, channel, level, console, single_channel(channel, level)))
        if not commands:
            return {}

        sock = self._active_socket()
        addresses = [address for address, channels in changes.items() if channels]
        confirmed: dict[BusAddress, list[int] | None] = {}
        acks: dict[BusAddress, list[asyncio.Future[list[int] | None]]] = defaultdict(list)
        async with AsyncExitStack() as reservations:
            # Keep each module's command and confirmation together, including overlapping batches.
            for address in sorted(addresses):
                await reservations.enter_async_context(self._request_locks[RELAY_WRITE_REPLY, address])
            with ExitStack() as acknowledgments:
                async with self._send_lock:
                    for index, (address, channel, level, console, content) in enumerate(commands):
                        if index:
                            await asyncio.sleep(RELAY_WRITE_INTERVAL)
                        async with asyncio.timeout(timeout):
                            if before_send is not None:
                                before_send(address, channel)
                            ack = acknowledgments.enter_context(self._expect_relay_ack(address, channel, level))
                            if ack is not None:
                                acks[address].append(ack)
                            await self._send(sock, OpCode.SINGLE_CHANNEL, address, console, self._local_ip, content)
                if acks:
                    loop = asyncio.get_running_loop()
                    deadline = loop.time() + timeout
                    await asyncio.wait(
                        [ack for replies in acks.values() for ack in replies],
                        timeout=min(self._ack_window, timeout),
                    )
                    for address, replies in acks.items():
                        if len(replies) != len(changes[address]):
                            continue
                        snapshots = [reply.result() if reply.done() else None for reply in replies]
                        final = snapshots[-1]
                        targets = (expected or {}).get(address, {}) | changes[address]
                        if final is not None and None not in snapshots and all(
                            1 <= channel <= len(final) and final[channel - 1] == level
                            for channel, level in targets.items()
                        ):
                            confirmed[address] = final
                    timeout = max(0, deadline - loop.time())
            unconfirmed = [address for address in addresses if address not in confirmed]
            if unconfirmed:
                confirmed.update(await self.read_outputs(unconfirmed, timeout))
        return {address: confirmed.get(address) for address in addresses}
