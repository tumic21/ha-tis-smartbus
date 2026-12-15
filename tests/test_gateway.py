"""Exercise relay acknowledgments through the gateway's UDP receive path."""

import asyncio
from unittest import IsolatedAsyncioTestCase
from unittest.mock import Mock, patch

from tis_smartbus import OpCode, frame

from custom_components.tis_smartbus.gateway import (
    OUTPUT_STATUS_REPLY,
    READ_OUTPUT_STATUS,
    RELAY_WRITE_REPLY,
    TISAPI_CONSOLE_ADDRESS,
    TISGatewayClient,
)

HOST = "192.0.2.1"
RELAY = (1, 46)
OTHER_RELAY = (1, 47)
RELAY_TYPE = 0x01A8
BROADCAST = (255, 255)
ON_ACK = bytes.fromhex("01f8640401")


class RelayAcknowledgmentTests(IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.packets = asyncio.Queue()

        async def receive(_socket, _size):
            packet = await self.packets.get()
            if isinstance(packet, OSError):
                raise packet
            return packet

        self.enterContext(patch.object(asyncio.get_running_loop(), "sock_recvfrom", side_effect=receive))
        self.client = TISGatewayClient(HOST)
        self.client._socket = Mock()
        self.client._listener = asyncio.create_task(self.client._receive(self.client._socket))
        self.client._device_types[RELAY] = self.client._device_types[OTHER_RELAY] = RELAY_TYPE
        self.addAsyncCleanup(self.client.close)

    def reply(
        self, opcode, payload, *, address=RELAY, target=BROADCAST, device_type=RELAY_TYPE, sender=HOST, bad_crc=False,
    ) -> None:
        packet = frame(
            opcode, *target, payload, src_ip=sender,
            src_subnet=address[0], src_device=address[1], src_type=device_type,
        )
        if bad_crc:
            packet = packet[:-1] + bytes([packet[-1] ^ 1])
        self.packets.put_nowait((packet, (sender, 6000)))

    def status(self, levels, *, address=RELAY) -> None:
        self.reply(
            OUTPUT_STATUS_REPLY, bytes((len(levels), *levels)), address=address, target=TISAPI_CONSOLE_ADDRESS,
        )

    async def test_matching_ack_returns_complete_snapshot(self) -> None:
        def send(_sock, opcode, _address, _console, _source_ip, payload):
            self.assertEqual(opcode, OpCode.SINGLE_CHANNEL)
            ack = ON_ACK if payload[1] else bytes.fromhex("01f8000402")
            self.reply(RELAY_WRITE_REPLY, ack)

        with patch.object(self.client, "_send", side_effect=send) as send_mock:
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [100, 0, 0, 0])
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 0), [0, 100, 0, 0])
        self.assertEqual(send_mock.await_count, 2)
        self.assertFalse(self.client._pending)
        self.assertFalse(self.client._waiters)

    async def test_invalid_and_late_acknowledgments_fall_back_to_status(self) -> None:
        def send(_sock, opcode, _address, _console, _source_ip, _payload=b""):
            if opcode == OpCode.SINGLE_CHANNEL:
                self.reply(RELAY_WRITE_REPLY, ON_ACK, address=OTHER_RELAY)
                self.reply(RELAY_WRITE_REPLY, ON_ACK, target=TISAPI_CONSOLE_ADDRESS)
                self.reply(RELAY_WRITE_REPLY, ON_ACK, device_type=0x01B8)
                self.reply(RELAY_WRITE_REPLY, ON_ACK, sender="192.0.2.2")
                self.reply(RELAY_WRITE_REPLY, ON_ACK, bad_crc=True)
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("02f8640402"))
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("01f8000400"))
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("01f8640400"))
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("01f8640501"))
                self.reply(RELAY_WRITE_REPLY, ON_ACK[:-1])
            else:
                self.reply(RELAY_WRITE_REPLY, ON_ACK)
                self.status([0, 100, 0, 0])

        with (
            patch.object(self.client, "_ack_window", 0.02),
            patch.object(self.client, "_send", side_effect=send) as send_mock,
        ):
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [0, 100, 0, 0])
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL, READ_OUTPUT_STATUS])
        self.assertFalse(self.client._pending)
        self.assertFalse(self.client._waiters)

    async def test_failure_ack_starts_status_read_immediately(self) -> None:
        def send(_sock, opcode, _address, _console, _source_ip, _payload=b""):
            if opcode == OpCode.SINGLE_CHANNEL:
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("01f5000400"))
            else:
                self.status([0, 0, 0, 0])

        self.enterContext(patch.object(self.client, "_ack_window", 10))
        send_mock = self.enterContext(patch.object(self.client, "_send", side_effect=send))
        async with asyncio.timeout(2):
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [0, 0, 0, 0])
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL, READ_OUTPUT_STATUS])

    async def test_unverified_module_uses_status_immediately(self) -> None:
        self.client._device_types[RELAY] = 0x01B8

        def send(_sock, opcode, _address, _console, _source_ip, *_payload):
            if opcode == READ_OUTPUT_STATUS:
                self.status([100, 0, 0, 0])

        self.enterContext(patch.object(self.client, "_ack_window", 10))
        send_mock = self.enterContext(patch.object(self.client, "_send", side_effect=send))
        async with asyncio.timeout(2):
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [100, 0, 0, 0])
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL, READ_OUTPUT_STATUS])

    async def test_zero_ack_window_goes_directly_to_status_readback(self) -> None:
        def send(_sock, opcode, _address, _console, _source_ip, *_payload):
            if opcode == OpCode.SINGLE_CHANNEL:
                self.reply(RELAY_WRITE_REPLY, ON_ACK)
            else:
                self.status([100, 100, 0, 0])

        with (
            patch.object(self.client, "_ack_window", 0),
            patch.object(self.client, "_send", side_effect=send) as send_mock,
        ):
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [100, 100, 0, 0])
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL, READ_OUTPUT_STATUS])

    async def test_status_read_uses_configured_initial_retry_interval(self) -> None:
        with (
            patch.object(self.client, "_retry_interval", 0.15),
            patch.object(self.client, "_send", side_effect=lambda *args: self.status([0, 0, 0, 0])),
            patch("custom_components.tis_smartbus.gateway.asyncio.wait", wraps=asyncio.wait) as wait,
        ):
            self.assertEqual(await self.client.read_outputs([RELAY]), {RELAY: [0, 0, 0, 0]})
        self.assertEqual(wait.await_args.kwargs["timeout"], 0.15)

    async def test_ack_wait_respects_original_write_deadline(self) -> None:
        with (
            patch.object(self.client, "_ack_window", 10),
            patch.object(self.client, "_send") as send_mock,
        ):
            self.assertIsNone(await self.client.write_output_and_read_levels(RELAY, 1, 100, timeout=0.1))
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL])
        self.assertFalse(self.client._pending)
        self.assertFalse(self.client._waiters)

    async def test_receive_error_retires_ack_waiter(self) -> None:
        error = OSError("receiver disconnected")
        with (
            patch.object(self.client, "_send", side_effect=lambda *args: self.packets.put_nowait(error)),
            self.assertRaisesRegex(OSError, "receiver disconnected"),
        ):
            await self.client.write_output_and_read_levels(RELAY, 1, 100)
        self.assertFalse(self.client._pending)
        self.assertFalse(self.client._waiters)

    async def test_batch_polls_only_module_with_missing_acknowledgment(self) -> None:
        def send(_sock, opcode, address, _console, _source_ip, payload=b""):
            if opcode == READ_OUTPUT_STATUS:
                self.assertEqual(address, OTHER_RELAY)
                self.status([100, 0, 0, 0], address=OTHER_RELAY)
            elif address == RELAY and payload[0] == 2:
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("02f8640403"))
                self.reply(RELAY_WRITE_REPLY, ON_ACK)

        with patch.object(self.client, "_send", side_effect=send) as send_mock:
            levels = await self.client.write_outputs_and_read_levels({RELAY: {1: 100, 2: 100}, OTHER_RELAY: {1: 100}})
        self.assertEqual(levels, {RELAY: [100, 100, 0, 0], OTHER_RELAY: [100, 0, 0, 0]})
        self.assertEqual(
            [(call.args[1], call.args[2]) for call in send_mock.await_args_list],
            [(OpCode.SINGLE_CHANNEL, RELAY), (OpCode.SINGLE_CHANNEL, RELAY),
             (OpCode.SINGLE_CHANNEL, OTHER_RELAY), (READ_OUTPUT_STATUS, OTHER_RELAY)],
        )

    async def test_batch_ack_checks_requested_channels_already_at_target(self) -> None:
        def send(_sock, opcode, _address, _console, _source_ip, *_payload):
            if opcode == OpCode.SINGLE_CHANNEL:
                self.reply(RELAY_WRITE_REPLY, ON_ACK)
            else:
                self.status([100, 100, 0, 0])

        with patch.object(self.client, "_send", side_effect=send) as send_mock:
            levels = await self.client.write_outputs_and_read_levels(
                {RELAY: {1: 100}}, expected={RELAY: {1: 100, 2: 100}},
            )
        self.assertEqual(levels, {RELAY: [100, 100, 0, 0]})
        self.assertEqual([call.args[1] for call in send_mock.await_args_list], [OpCode.SINGLE_CHANNEL, READ_OUTPUT_STATUS])

    async def test_cancellation_retires_waiter_before_next_write(self) -> None:
        sent = asyncio.Event()

        with (
            patch.object(self.client, "_ack_window", 10),
            patch.object(self.client, "_send", side_effect=lambda *args: sent.set()),
        ):
            async with asyncio.timeout(2):
                command = asyncio.create_task(self.client.write_output_and_read_levels(RELAY, 1, 100))
                await sent.wait()
                command.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await command

        self.assertFalse(self.client._pending)
        self.assertFalse(self.client._waiters)
        with patch.object(self.client, "_send", side_effect=lambda *args: self.reply(RELAY_WRITE_REPLY, ON_ACK)):
            self.assertEqual(await self.client.write_output_and_read_levels(RELAY, 1, 100), [100, 0, 0, 0])

    async def test_batch_keeps_same_module_reserved_until_confirmation(self) -> None:
        sent = asyncio.Event()

        def send(_sock, opcode, _address, _console, _source_ip, payload):
            self.assertEqual(opcode, OpCode.SINGLE_CHANNEL)
            if payload[1] == 100:
                sent.set()
            else:
                self.reply(RELAY_WRITE_REPLY, bytes.fromhex("01f8000400"))

        self.enterContext(patch.object(self.client, "_ack_window", 10))
        send_mock = self.enterContext(patch.object(self.client, "_send", side_effect=send))
        async with asyncio.timeout(2):
            batch = asyncio.create_task(self.client.write_outputs_and_read_levels({RELAY: {1: 100}}))
            await sent.wait()
            single = asyncio.create_task(self.client.write_output_and_read_levels(RELAY, 1, 0))
            await asyncio.sleep(0)
            try:
                self.assertEqual(send_mock.await_count, 1)
            finally:
                self.reply(RELAY_WRITE_REPLY, ON_ACK)
                results = await asyncio.gather(batch, single)

        self.assertEqual(results, [{RELAY: [100, 0, 0, 0]}, [0, 0, 0, 0]])
