"""Tests against a simulated receiver inside a real Home Assistant."""
import asyncio
import time

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.lexicon_av import lexicon_protocol, media_player
from custom_components.lexicon_av.lexicon_protocol import FrameParser

from .fake_receiver import App, FakeReceiver

ENTITY = "media_player.lexicon_av_receiver"
MAPPINGS = {"PVR": "BLUESOUNDa", "DISPLAY": "TV ARC"}


@pytest.fixture(autouse=True)
def setup(enable_custom_integrations, socket_enabled, monkeypatch):
    """Allow the integration and local sockets, shorten all times."""
    for name, value in {
        "APP_PAUSE": 0.8, "RECONNECT_DELAYS": (0.1, 0.1), "REPLY_TIMEOUT": 0.4,
        "POWER_TIMEOUT": 0.3,
    }.items():
        monkeypatch.setattr(lexicon_protocol, name, value)
    for name, value in {
        "BOOT_TIME": 0.3, "BOOT_LIMIT": 1.5, "BOOT_RETRY": 0.1, "CHECK_INTERVAL": 3600,
    }.items():
        monkeypatch.setattr(media_player, name, value)


@pytest.fixture
async def receiver(socket_enabled):
    fake = FakeReceiver()
    await fake.start()
    yield fake
    await fake.stop()


@pytest.fixture
async def start(hass, receiver):
    entries = []

    async def _start():
        entry = MockConfigEntry(
            domain="lexicon_av",
            data={"host": "127.0.0.1", "port": receiver.port, "input_mappings": MAPPINGS},
        )
        entry.add_to_hass(hass)
        assert await hass.config_entries.async_setup(entry.entry_id)
        entries.append(entry)
        return entry

    yield _start
    for entry in entries:
        await hass.config_entries.async_unload(entry.entry_id)


async def until(condition, limit=3.0):
    end = time.monotonic() + limit
    while not condition():
        assert time.monotonic() < end, "condition not reached"
        await asyncio.sleep(0.01)


async def call(hass, service, **data):
    await hass.services.async_call(
        "media_player", service, {"entity_id": ENTITY, **data}, blocking=True
    )


def attr(hass, name):
    return hass.states.get(ENTITY).attributes.get(name)


def is_ready(hass):
    return lambda: bool(attr(hass, "ready"))


def entity(hass):
    return hass.data["entity_components"]["media_player"].get_entity(ENTITY)


async def test_initial_state(hass, start):
    await start()
    await until(is_ready(hass))
    state = hass.states.get(ENTITY)
    assert state.state == "on"
    assert state.attributes["volume_int"] == 50
    assert state.attributes["source"] == "TV ARC (DISPLAY)"
    assert state.attributes["decode_mode"] == "Stereo"
    assert state.attributes["connection_status"] == "OK"


async def test_reports_need_no_new_connection(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    receiver.set_volume(49)
    receiver.select(0x05)
    await until(lambda: attr(hass, "source") == "BLUESOUNDa (PVR)")
    assert attr(hass, "volume_int") == 49
    assert receiver.connections == 1


async def test_remote_power_cycle(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    receiver.power(False)
    await until(lambda: hass.states.get(ENTITY).state == "off")
    receiver.volume = 33
    receiver.power(True)
    await until(lambda: hass.states.get(ENTITY).state == "on")
    assert not attr(hass, "ready")
    await until(is_ready(hass))
    assert attr(hass, "volume_int") == 33  # not reported, must be asked for


async def test_app_is_left_alone_then_resync(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    app = App()
    await app.open(receiver)
    await until(lambda: attr(hass, "connection_status") == "App active")
    assert hass.states.get(ENTITY).state == "on"
    receiver.volume = 42
    assert not await app.kicked_out(0.5)
    app.close()
    await until(lambda: attr(hass, "volume_int") == 42)
    assert attr(hass, "connection_status") == "OK"


async def test_command_has_priority_over_app(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    app = App()
    await app.open(receiver)
    await until(lambda: attr(hass, "connection_status") == "App active")
    await call(hass, "volume_up")
    assert receiver.volume == 51
    assert await app.kicked_out(0.2)
    app.close()


async def test_turn_on_when_already_on_does_not_toggle(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    await call(hass, "turn_on")
    assert receiver.toggles == 0 and receiver.on
    assert attr(hass, "ready")


async def test_turn_on_during_report_burst_does_not_toggle(hass, start, receiver):
    """Regression: a late answer must not be taken for standby."""
    await start()
    await until(is_ready(hass))
    burst = asyncio.create_task(receiver.report_burst(count=8, gap=0.1))
    await asyncio.sleep(0.02)
    await call(hass, "turn_on")
    await burst
    assert receiver.toggles == 0 and receiver.on
    assert hass.states.get(ENTITY).state == "on"


async def test_script_sequence_from_standby(hass, start, receiver):
    receiver.on = False
    await start()
    await until(lambda: attr(hass, "last_update"))
    await call(hass, "turn_on")
    assert hass.states.get(ENTITY).state == "on" and not attr(hass, "ready")
    await call(hass, "turn_on")  # double tap must not turn it off again
    await until(is_ready(hass))
    await call(hass, "select_source", source="BLUESOUNDa")
    assert attr(hass, "source") == "BLUESOUNDa (PVR)"
    assert receiver.toggles == 1 and receiver.on


async def test_turn_on_with_silent_standby(hass, start, receiver):
    receiver.on, receiver.silent_in_standby = False, True
    await start()
    await asyncio.sleep(0.5)
    assert hass.states.get(ENTITY).state == "off"
    await call(hass, "turn_on")
    await until(is_ready(hass))
    assert receiver.toggles == 1


async def test_turn_on_while_app_state_is_stale(hass, start, receiver):
    """Turned on by the app during the pause: HA still thinks it is off."""
    receiver.on = False
    await start()
    await until(lambda: attr(hass, "last_update"))
    app = App()
    await app.open(receiver)
    await until(lambda: attr(hass, "connection_status") == "App active")
    receiver.on = True
    assert hass.states.get(ENTITY).state == "off"
    await call(hass, "turn_on")
    await until(is_ready(hass))
    assert receiver.toggles == 0 and receiver.on
    app.close()


async def test_failed_power_on(hass, start, receiver):
    receiver.on, receiver.boot_delay = False, 60
    await start()
    await until(lambda: attr(hass, "last_update"))
    await call(hass, "turn_on")
    await until(lambda: hass.states.get(ENTITY).state == "off")
    assert receiver.toggles == 1


async def test_turn_off(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    await call(hass, "turn_off")
    assert hass.states.get(ENTITY).state == "off" and not receiver.on
    await call(hass, "turn_off")
    assert receiver.toggles == 1 and not receiver.on


async def test_turn_off_during_boot(hass, start, receiver):
    receiver.on = False
    await start()
    await until(lambda: attr(hass, "last_update"))
    await call(hass, "turn_on")
    await call(hass, "turn_off")
    assert receiver.toggles == 2 and not receiver.on
    assert hass.states.get(ENTITY).state == "off"


async def test_volume_and_mute(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    for level in (0, 49, 58, 99):
        await call(hass, "volume_set", volume_level=level / 99)
        assert receiver.volume == level == attr(hass, "volume_int")
    await call(hass, "volume_mute", is_volume_muted=True)
    assert receiver.muted and attr(hass, "is_volume_muted")
    await call(hass, "volume_mute", is_volume_muted=False)
    assert not receiver.muted and not attr(hass, "is_volume_muted")


async def test_same_source_is_not_switched_again(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    await call(hass, "select_source", source="TV ARC")
    assert receiver.rc5 == []


async def test_receiver_gone_and_back(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    await receiver.stop()
    await until(lambda: attr(hass, "connection_status") == "Unreachable")
    await until(lambda: hass.states.get(ENTITY).state == "off")
    await receiver.start()
    await until(is_ready(hass))
    assert hass.states.get(ENTITY).state == "on"


async def test_dead_connection_is_replaced(hass, start, receiver, monkeypatch):
    """No answer without a closed connection, e.g. after a power cut."""
    await start()
    await until(is_ready(hass))
    receiver.freeze_connection()
    await entity(hass)._async_check(None)
    await until(lambda: receiver.connections == 2)
    await until(is_ready(hass))
    # The same just before a command, if it was quiet for a while
    monkeypatch.setattr(lexicon_protocol, "IDLE_VERIFY", 0)
    receiver.freeze_connection()
    await call(hass, "volume_up")
    assert receiver.connections == 3 and receiver.volume == 51


async def test_check_is_a_single_power_query(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    for on in (True, False):
        receiver.power(on)
        await asyncio.sleep(0.05)
        receiver.queries.clear()
        await entity(hass)._async_check(None)
        assert receiver.queries == [0x00]
    assert receiver.connections == 1


async def test_check_corrects_a_missed_power_on(hass, start, receiver):
    receiver.on = False
    await start()
    await until(lambda: attr(hass, "last_update"))
    receiver.on = True  # without a report
    await entity(hass)._async_check(None)
    assert hass.states.get(ENTITY).state == "on"
    await until(is_ready(hass))
    assert receiver.toggles == 0


async def test_check_never_interrupts_app(hass, start, receiver):
    await start()
    await until(is_ready(hass))
    app = App()
    await app.open(receiver)
    await until(lambda: attr(hass, "connection_status") == "App active")
    await entity(hass)._async_check(None)
    assert not await app.kicked_out(0.3)
    app.close()


async def test_unload_closes_connection(hass, start, receiver):
    entry = await start()
    await until(is_ready(hass))
    assert await hass.config_entries.async_unload(entry.entry_id)
    await asyncio.sleep(1)
    assert receiver.connections == 1
    assert await hass.config_entries.async_setup(entry.entry_id)
    await until(is_ready(hass))


def test_parser_with_fragments_and_garbage():
    raw = bytes.fromhex("00ff" "21010d0001320d" "210143000200020d" "2101408501000d")
    whole = FrameParser().feed(raw)
    parser = FrameParser()
    assert [f for b in raw for f in parser.feed(bytes([b]))] == whole
    assert [(f.command, f.ok, f.data) for f in whole] == [
        (0x0D, True, b"\x32"), (0x43, True, b"\x00\x02"), (0x40, False, b"\x00"),
    ]
