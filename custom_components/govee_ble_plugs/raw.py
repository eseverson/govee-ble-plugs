"""A service that sends raw protocol frames to a Govee BLE device.

Why this exists: reverse-engineering and recovery work needs to send frames the entity
platforms do not model, such as an opcode being tried for the first time. Doing that from a
script means a second Bluetooth client fighting Home Assistant for the adapter; a proxied
adapter usually serves one client at a time, so the script wins only if Home Assistant is made
to let go of the radio. Going through Home Assistant instead reuses the connection path it
already owns, including remote adapters it reaches through a proxy.

The device does not have to be a configured entry: give any address Home Assistant can see.
It does have to be *advertising*, because that is how Home Assistant knows which adapter can
reach it -- an address nothing has heard has no route, and the service says so rather than
hanging.

The frames are sent exactly as given, in order. This is deliberately a sharp tool: it asks
for no opcode to be known or safe, so a wrong frame can write settings, trigger a factory
path, or brick a device. Byte 19 is the usual XOR check byte, filled in by default.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Iterable

import voluptuous as vol
from bleak import BleakClient
from bleak_retry_connector import establish_connection
from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN
from .session import GoveeBleSession, SessionError

_LOGGER = logging.getLogger(__name__)

SERVICE_SEND_RAW_FRAMES = "send_raw_frames"

ATTR_ADDRESS = "address"
ATTR_FRAMES = "frames"
ATTR_TOKEN = "token"
ATTR_DELAY = "delay"
ATTR_WAIT = "wait"
ATTR_CHECKSUM = "checksum"

FRAME_LEN = 20
CHECK_POS = 19
SEND_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
RECV_UUID = "00010203-0405-0607-0809-0a0b0c0d2b10"

SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_ADDRESS): cv.string,
        vol.Required(ATTR_FRAMES): vol.Any(cv.string, [cv.string]),
        vol.Optional(ATTR_TOKEN): cv.string,
        vol.Optional(ATTR_DELAY, default=0.3): vol.All(vol.Coerce(float), vol.Range(min=0, max=10)),
        vol.Optional(ATTR_WAIT, default=0.0): vol.All(vol.Coerce(float), vol.Range(min=0, max=30)),
        vol.Optional(ATTR_CHECKSUM, default=True): cv.boolean,
    }
)


def with_checksum(frame: bytes) -> bytes:
    """Pad to 20 bytes and set byte 19 to the XOR of the rest, as every Govee frame carries."""
    out = bytearray(frame[:FRAME_LEN].ljust(FRAME_LEN, b"\0"))
    out[CHECK_POS] = 0
    value = 0
    for byte in out:
        value ^= byte
    out[CHECK_POS] = value
    return bytes(out)


def parse_frames(value: str | Iterable[str], checksum: bool = True) -> list[bytes]:
    """Turn what the caller wrote into frames.

    Accepts one string or a list of them; separators inside a frame (spaces, colons, dashes)
    are ignored, so ``"33 01 00 01"`` and ``"3301 0001"`` are the same frame. A multi-line
    string is one frame per line, which is how a multi-frame sequence is usually pasted.
    """
    if isinstance(value, str):
        items = [line for line in value.splitlines() if line.strip()]
    else:
        items = [item for item in value if item.strip()]
    if not items:
        raise vol.Invalid("no frames given")

    frames = []
    for index, item in enumerate(items):
        cleaned = re.sub(r"[\s:\-_]", "", item)
        if cleaned.lower().startswith("0x"):
            cleaned = cleaned[2:]
        if len(cleaned) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", cleaned):
            raise vol.Invalid(f"frame {index} is not whole hex bytes: {item!r}")
        raw = bytes.fromhex(cleaned)
        if not raw:
            raise vol.Invalid(f"frame {index} is empty")
        if len(raw) > FRAME_LEN:
            raise vol.Invalid(f"frame {index} is {len(raw)} bytes; the limit is {FRAME_LEN}")
        frames.append(with_checksum(raw) if checksum else raw.ljust(FRAME_LEN, b"\0"))
    return frames


async def async_send_raw_frames(
    hass: HomeAssistant,
    address: str,
    frames: list[bytes],
    *,
    token: str | None = None,
    delay: float = 0.3,
    wait: float = 0.0,
) -> dict[str, Any]:
    """Open a session to ``address`` and write ``frames``, then collect whatever comes back."""
    device = bluetooth.async_ble_device_from_address(hass, address.upper(), connectable=True)
    if device is None:
        raise HomeAssistantError(
            f"{address} is not reachable: no adapter has heard it advertise. A plug that is "
            "joined to Wi-Fi may have stopped advertising; power-cycle it, or press its button, "
            "and try again while it is awake."
        )

    name = f"{device.name} ({device.address})"
    try:
        client = await establish_connection(
            BleakClient, device, name, max_attempts=2, connection_timeout=10.0
        )
    except Exception as error:
        # Log the real error: BleakOutOfConnectionSlotsError does not reliably mean slot
        # exhaustion, and its text carries habluetooth's reachability diagnostics.
        raise HomeAssistantError(f"could not connect to {name}: {error}") from error

    replies: list[bytes] = []
    encrypted = False
    try:
        session = GoveeBleSession(client, SEND_UUID, RECV_UUID)
        await session.start()
        try:
            await session.open_session(timeout=5.0)
            encrypted = True
        except SessionError:
            session.set_plaintext()

        if token:
            if not await session.authenticate(bytes.fromhex(token)):
                raise HomeAssistantError(f"{name} rejected the token, or did not answer the auth")

        for index, frame in enumerate(frames):
            await session.write(frame)
            _LOGGER.debug("%s: sent frame %d/%d %s", name, index + 1, len(frames), frame.hex())
            if delay and index < len(frames) - 1:
                await asyncio.sleep(delay)

        if wait:
            replies = await session.collect(wait)
    finally:
        await client.disconnect()

    return {
        "address": device.address,
        "sent": [frame.hex() for frame in frames],
        "encrypted_session": encrypted,
        "replies": [bytes(reply).hex() for reply in replies],
    }


async def _handle(call: ServiceCall) -> ServiceResponse:
    frames = parse_frames(call.data[ATTR_FRAMES], call.data[ATTR_CHECKSUM])
    return await async_send_raw_frames(
        call.hass,
        call.data[ATTR_ADDRESS],
        frames,
        token=call.data.get(ATTR_TOKEN),
        delay=call.data[ATTR_DELAY],
        wait=call.data[ATTR_WAIT],
    )


def async_register(hass: HomeAssistant) -> None:
    """Register the service once, whether or not any entry is configured."""
    if hass.services.has_service(DOMAIN, SERVICE_SEND_RAW_FRAMES):
        return
    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_RAW_FRAMES,
        _handle,
        schema=SERVICE_SCHEMA,
        supports_response=SupportsResponse.OPTIONAL,
    )
