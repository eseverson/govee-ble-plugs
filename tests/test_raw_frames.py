"""The raw-frame service: what it builds, and what it does on the wire.

Runs against the real Home Assistant package (as CI installs it, see tests/requirements.txt);
only the Bluetooth half is faked, because that is the part with no hardware here. The
component directory is mounted as a package so the package ``__init__`` never runs.
"""
import asyncio
import importlib
import os
import sys
import types

import pytest

PKG = "govee_ble_plugs"
_PKGDIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "custom_components", "govee_ble_plugs")
)

if PKG not in sys.modules:
    _pkg = types.ModuleType(PKG)
    _pkg.__path__ = [_PKGDIR]
    sys.modules[PKG] = _pkg

raw = importlib.import_module(f"{PKG}.raw")
HomeAssistantError = raw.HomeAssistantError


# --- frame building ---------------------------------------------------------

def test_checksum_is_the_xor_of_the_frame():
    frame = raw.with_checksum(bytes.fromhex("33010006"))
    assert len(frame) == 20
    assert frame[:4] == bytes.fromhex("33010006")
    assert frame[4:19] == bytes(15)            # padded with zeros
    assert frame[19] == 0x33 ^ 0x01 ^ 0x00 ^ 0x06
    # Re-checksumming an already-checksummed frame is a no-op, which is what makes the
    # service's default safe for frames pasted from a capture.
    assert raw.with_checksum(frame) == frame


def test_separators_and_line_breaks_are_how_a_sequence_is_pasted():
    frames = raw.parse_frames("33 01 00 06\n33:01:01:04\n0x3301ff")
    assert [f[:4].hex() for f in frames] == ["33010006", "33010104", "3301ff00"]
    assert all(len(f) == 20 for f in frames)


def test_a_list_works_too_and_blank_entries_are_ignored():
    assert len(raw.parse_frames(["3301 0006", "", "  ", "3301ff"])) == 2


@pytest.mark.parametrize(
    "bad",
    [
        "33010",                               # half a byte
        "33 01 zz",                            # not hex
        "00" * 21,                             # longer than a frame
        "",                                    # nothing at all
    ],
)
def test_malformed_input_is_refused_before_anything_connects(bad):
    with pytest.raises(Exception):
        raw.parse_frames(bad)


def test_checksum_can_be_left_alone_for_a_deliberately_wrong_one():
    frame = raw.parse_frames("33010006 ff", checksum=False)[0]
    assert frame[4] == 0xFF and frame[19] == 0x00


# --- the wire ---------------------------------------------------------------

class _FakeDevice:
    name = "ihoment_H5080_0001"
    address = "D4:AD:FC:00:00:01"


class _FakeSession:
    """Stands in for GoveeBleSession: records writes, answers the handshake."""

    def __init__(self, *_args, encrypted=True, authed=True, replies=()):
        self.writes: list[bytes] = []
        self.plaintext = False
        self.tokens: list[bytes] = []
        self._encrypted = encrypted
        self._authed = authed
        self._replies = list(replies)

    async def start(self):
        pass

    async def open_session(self, timeout=0):
        if not self._encrypted:
            raise raw.SessionError("no reply")

    def set_plaintext(self):
        self.plaintext = True

    async def authenticate(self, token):
        self.tokens.append(token)
        return self._authed

    async def write(self, data):
        self.writes.append(bytes(data))

    async def collect(self, timeout, idle=0.4):
        return self._replies


class _FakeClient:
    def __init__(self):
        self.disconnected = False

    async def disconnect(self):
        self.disconnected = True


@pytest.fixture
def wired(monkeypatch):
    """Wire the module to fakes and hand back the pieces the tests assert on."""
    state = {"client": _FakeClient(), "session": None, "device": _FakeDevice()}

    def _make_session(*args, **kwargs):
        state["session"] = _FakeSession(*args, **state.get("session_kwargs", {}))
        return state["session"]

    async def _connect(_cls, device, _name, **_kwargs):
        state["connected_to"] = device
        return state["client"]

    bluetooth = types.SimpleNamespace(
        async_ble_device_from_address=lambda _hass, address, connectable: state["device"]
    )
    monkeypatch.setattr(raw, "bluetooth", bluetooth)
    monkeypatch.setattr(raw, "establish_connection", _connect)
    monkeypatch.setattr(raw, "GoveeBleSession", _make_session)
    monkeypatch.setattr(raw.asyncio, "sleep", lambda _d: asyncio.sleep(0))
    return state


def test_frames_go_out_in_order_and_the_link_is_closed(wired):
    frames = raw.parse_frames("33 01 00 02\n33 01 01 04\n33 01 ff")
    result = asyncio.run(raw.async_send_raw_frames(None, "d4:ad:fc:00:00:01", frames, delay=0))

    assert wired["session"].writes == frames
    assert result["sent"] == [f.hex() for f in frames]
    assert result["encrypted_session"] is True
    assert wired["client"].disconnected is True


def test_an_address_nothing_has_heard_is_refused_with_a_reason(wired):
    wired["device"] = None
    with pytest.raises(HomeAssistantError) as error:
        asyncio.run(raw.async_send_raw_frames(None, "D4:AD:FC:00:00:01", raw.parse_frames("33 01 01")))
    assert "advertise" in str(error.value)


def test_a_legacy_plug_falls_back_to_plaintext_rather_than_failing(wired):
    wired["session_kwargs"] = {"encrypted": False}
    result = asyncio.run(raw.async_send_raw_frames(None, "x", raw.parse_frames("33 01 01"), delay=0))
    assert wired["session"].plaintext is True
    assert result["encrypted_session"] is False


def test_the_token_is_only_sent_when_given(wired):
    frames = raw.parse_frames("33 01 01")
    asyncio.run(raw.async_send_raw_frames(None, "x", frames, delay=0))
    assert wired["session"].tokens == []

    wired["session_kwargs"] = {}
    asyncio.run(raw.async_send_raw_frames(None, "x", frames, token="01020304", delay=0))
    assert wired["session"].tokens == [bytes.fromhex("01020304")]


def test_a_rejected_token_is_an_error_not_a_silent_no_op(wired):
    wired["session_kwargs"] = {"authed": False}
    with pytest.raises(HomeAssistantError):
        asyncio.run(raw.async_send_raw_frames(None, "x", raw.parse_frames("33 01 01"), token="00"))
    assert wired["client"].disconnected is True


def test_replies_come_back_when_asked_for(wired):
    wired["session_kwargs"] = {"replies": [bytes.fromhex("aa110102"), bytearray(b"\x01\x02")]}
    result = asyncio.run(
        raw.async_send_raw_frames(None, "x", raw.parse_frames("aa 11"), wait=1.0, delay=0)
    )
    assert result["replies"] == ["aa110102", "0102"]


def test_nothing_is_collected_when_wait_is_zero(wired):
    wired["session_kwargs"] = {"replies": [b"\xaa"]}
    result = asyncio.run(raw.async_send_raw_frames(None, "x", raw.parse_frames("aa 11"), delay=0))
    assert result["replies"] == []
