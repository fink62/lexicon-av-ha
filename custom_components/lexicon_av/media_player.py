"""Lexicon AV Receiver Media Player entity."""
import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time

from homeassistant.components.media_player import (
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from . import const
from .const import (
    AUDIO_FORMAT,
    BOOT_LIMIT,
    BOOT_RETRY,
    BOOT_TIME,
    CHECK_INTERVAL,
    CONF_INPUT_MAPPINGS,
    CONF_PORT,
    DECODE_MODE_2CH,
    DECODE_MODE_MCH,
    DEFAULT_NAME,
    DEFAULT_PORT,
    DOMAIN,
    LEXICON_INPUTS,
    PROTOCOL_CMD_AUDIO_FORMAT,
    PROTOCOL_CMD_CURRENT_SOURCE,
    PROTOCOL_CMD_DECODE_2CH,
    PROTOCOL_CMD_DECODE_MCH,
    PROTOCOL_CMD_DIRECT_MODE,
    PROTOCOL_CMD_MUTE,
    PROTOCOL_CMD_POWER,
    PROTOCOL_CMD_SAMPLE_RATE,
    PROTOCOL_CMD_VOLUME,
    RC5_MUTE_OFF,
    RC5_MUTE_ON,
    RC5_POWER_TOGGLE,
    RC5_VOLUME_DOWN,
    RC5_VOLUME_UP,
    SAMPLE_RATE,
    SOURCE_CODES,
)
from .lexicon_protocol import Frame, LexiconClient, LexiconError, Link

# Everything except power; only asked for while the receiver is on
STATUS_COMMANDS = (
    PROTOCOL_CMD_VOLUME,
    PROTOCOL_CMD_MUTE,
    PROTOCOL_CMD_CURRENT_SOURCE,
    PROTOCOL_CMD_AUDIO_FORMAT,
    PROTOCOL_CMD_DECODE_2CH,
    PROTOCOL_CMD_DECODE_MCH,
    PROTOCOL_CMD_SAMPLE_RATE,
    PROTOCOL_CMD_DIRECT_MODE,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Lexicon media player."""
    async_add_entities(
        [
            LexiconMediaPlayer(
                config_entry,
                config_entry.data[CONF_HOST],
                config_entry.data.get(CONF_PORT, DEFAULT_PORT),
                config_entry.data.get(CONF_INPUT_MAPPINGS, {}),
            )
        ]
    )


class LexiconMediaPlayer(MediaPlayerEntity):
    """Representation of a Lexicon AV Receiver Media Player."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_should_poll = False  # The receiver reports changes on its own

    def __init__(
        self, entry: ConfigEntry, host: str, port: int, input_mappings: dict
    ) -> None:
        """Initialize the media player."""
        self._entry = entry
        self._client = LexiconClient(host, port, self._on_frame, self._on_link)

        # Build reverse mapping: custom_name -> physical_input
        # input_mappings from config has: physical_input -> custom_name
        # We need: custom_name -> physical_input for lookups
        self._name_to_physical = {}
        if input_mappings:
            for physical, custom_name in input_mappings.items():
                if custom_name:  # Only if user provided a custom name
                    self._name_to_physical[custom_name] = physical
        
        # Also build physical_name -> custom_name for displaying current source
        self._physical_to_name = {}
        if input_mappings:
            for physical, custom_name in input_mappings.items():
                if custom_name:
                    self._physical_to_name[physical] = custom_name
        
        # Build source list from custom names, or physical names if no mapping
        # Format: "Custom Name (PHYSICAL)" or just "PHYSICAL"
        if self._name_to_physical:
            # Show custom names with physical in brackets
            self._source_list = [f"{custom} ({physical})" for custom, physical in self._name_to_physical.items()]
            # Also add any unmapped physical inputs
            for physical in LEXICON_INPUTS.keys():
                if physical not in self._physical_to_name:
                    self._source_list.append(physical)
        else:
            # No mappings - show only physical names
            self._source_list = list(LEXICON_INPUTS.keys())
        
        # Receiver state
        self._state = MediaPlayerState.OFF  # Until the first answer
        self._volume: int | None = None  # 0-99
        self._is_volume_muted = False
        self._source: str | None = None  # Physical input name
        self._audio_format: str | None = None
        self._decode_2ch: str | None = None
        self._decode_mch: str | None = None
        self._sample_rate: str | None = None
        self._direct_mode: bool | None = None

        self._ready = False  # Receiver is fully operational
        self._synced = False  # Full status was read on this connection
        self._last_check: datetime | None = None
        self._failed_connects = 0

        self._command_lock = asyncio.Lock()  # One command at a time
        self._boot_task: asyncio.Task | None = None
        self._boot_commanded = False
        self._sync_task: asyncio.Task | None = None

        # Set unique ID
        self._attr_unique_id = f"lexicon_av_{host}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, host)},
            "name": DEFAULT_NAME,
            "manufacturer": "Lexicon",
            "model": "AV Receiver",
        }

    # ==================== Lifecycle ====================

    async def async_added_to_hass(self) -> None:
        """Start listening when the entity is added."""
        await super().async_added_to_hass()
        listener = self._start_task(self._client.run(), "listen")
        self.async_on_remove(listener.cancel)
        self.async_on_remove(
            async_track_time_interval(
                self.hass, self._async_check, timedelta(seconds=CHECK_INTERVAL)
            )
        )

    async def async_will_remove_from_hass(self) -> None:
        """Stop the helper tasks; the listener ends through async_on_remove."""
        self._cancel_boot()
        if self._sync_task:
            self._sync_task.cancel()

    def _start_task(self, coro, name: str) -> asyncio.Task:
        return self._entry.async_create_background_task(
            self.hass, coro, f"{DOMAIN} {name}"
        )

    # ==================== Messages from the receiver ====================

    def _on_link(self, link: Link) -> None:
        """Handle a change of the connection."""
        if link is Link.CONNECTED:
            self._failed_connects = 0
            self._synced = False
            if self._sync_task:
                self._sync_task.cancel()
            self._sync_task = self._start_task(self._async_sync(), "sync")
        elif link is Link.UNREACHABLE:
            self._failed_connects += 1
            if self._failed_connects == 2:
                _LOGGER.warning("Receiver %s is not reachable", self._client.host)
                self._set_off()
        # While the app is active, the last known state is kept
        self.async_write_ha_state()

    def _on_frame(self, frame: Frame) -> None:
        """Take over a value, no matter if it was asked for or reported."""
        if not frame.data:
            return
        value = frame.data[0]
        match frame.command:
            case const.PROTOCOL_CMD_POWER:
                self._on_power(value == 0x01)
            case const.PROTOCOL_CMD_VOLUME:
                self._volume = value
            case const.PROTOCOL_CMD_MUTE:
                self._is_volume_muted = value == 0x00  # 0x00 = muted
            case const.PROTOCOL_CMD_CURRENT_SOURCE:
                self._source = SOURCE_CODES.get(value, f"UNKNOWN_0x{value:02X}")
            case const.PROTOCOL_CMD_AUDIO_FORMAT:
                self._audio_format = AUDIO_FORMAT.get(value, f"UNKNOWN_0x{value:02X}")
            case const.PROTOCOL_CMD_DECODE_2CH:
                self._decode_2ch = DECODE_MODE_2CH.get(value)
            case const.PROTOCOL_CMD_DECODE_MCH:
                self._decode_mch = DECODE_MODE_MCH.get(value, f"UNKNOWN_0x{value:02X}")
            case const.PROTOCOL_CMD_SAMPLE_RATE:
                self._sample_rate = SAMPLE_RATE.get(value, f"UNKNOWN_0x{value:02X}")
            case const.PROTOCOL_CMD_DIRECT_MODE:
                self._direct_mode = value == 0x01
            case _:
                return  # Display, tone controls, echoes etc. are not used
        # Home Assistant drops this if nothing has changed
        self.async_write_ha_state()

    def _on_power(self, is_on: bool) -> None:
        if not is_on:
            # After our own power ON the receiver may still say standby
            if not self._boot_commanded:
                self._set_off()
        elif self._state != MediaPlayerState.ON:
            if self._synced:
                _LOGGER.debug("Receiver was turned on")
                self._start_boot(commanded=False)
            else:
                # First status on a new connection: it has been on for a while
                self._state = MediaPlayerState.ON

    def _set_off(self) -> None:
        self._cancel_boot()
        self._state = MediaPlayerState.OFF
        self._ready = False
        self._volume = None
        self._source = None
        self._audio_format = None
        self._decode_2ch = None
        self._decode_mch = None
        self._sample_rate = None
        self._direct_mode = None

    # ==================== Status and boot sequence ====================

    async def _async_refresh(self) -> bool:
        """Ask for the full status. Return False if the receiver is silent.

        The values themselves arrive through _on_frame.
        """
        is_on = await self._client.query_power()
        if is_on is None:
            return False
        if is_on:
            for command in STATUS_COMMANDS:
                await self._client.query(command)
        self._last_check = datetime.now()
        if self._boot_task is None:
            self._update_ready()
        self.async_write_ha_state()
        return True

    def _update_ready(self) -> None:
        self._ready = (
            self._state == MediaPlayerState.ON
            and self._volume is not None
            and self._source is not None
        )

    async def _async_sync(self) -> None:
        """Read the status after connecting."""
        try:
            if not await self._async_refresh() and not self._boot_commanded:
                _LOGGER.debug("Connected, but no answer: receiver is off")
                self._set_off()
                self.async_write_ha_state()
        except LexiconError:
            return
        self._synced = True

    async def _async_check(self, _now: datetime) -> None:
        """Make sure the receiver is still there; it reports all changes itself.

        A receiver that lost power or network does not close the connection.
        One power query over the open connection is enough to notice that, and
        it neither interrupts the app nor resets the auto standby timer.
        """
        if self._client.link is not Link.CONNECTED or self._boot_task:
            return
        try:
            is_on = await self._client.query_power()
            if is_on is None:
                self._client.reconnect()
            elif is_on and not self._ready and self._boot_task is None:
                await self._async_refresh()
        except LexiconError:
            pass

    def _start_boot(self, commanded: bool) -> None:
        self._cancel_boot()
        self._state = MediaPlayerState.ON
        self._ready = False
        self._boot_commanded = commanded
        self._boot_task = self._start_task(self._async_boot(), "boot")

    def _cancel_boot(self) -> None:
        if self._boot_task and self._boot_task is not asyncio.current_task():
            self._boot_task.cancel()
        self._boot_task = None
        self._boot_commanded = False

    async def _async_boot(self) -> None:
        """Wait until the receiver is usable, then set the ready flag."""
        deadline = time.monotonic() + BOOT_LIMIT
        await asyncio.sleep(BOOT_TIME)
        while True:
            is_on = None
            try:
                if self._boot_commanded:
                    await self._client.ensure_connected()
                is_on = await self._client.query_power()
                if is_on:
                    await self._async_refresh()
                    self._update_ready()
            except LexiconError:
                if not self._boot_commanded:
                    break  # The app took over; the next sync sets ready
            if self._ready:
                _LOGGER.debug("Receiver is ready")
                break
            if time.monotonic() >= deadline:
                if not is_on:
                    _LOGGER.error("Receiver did not turn on")
                    self._set_off()
                break
            await asyncio.sleep(BOOT_RETRY)
        self._boot_task = None
        self._boot_commanded = False
        self.async_write_ha_state()

    # ==================== Properties ====================

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        """Flag media player features that are supported."""
        return (
            MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.VOLUME_STEP
            | MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.SELECT_SOURCE
        )

    @property
    def state(self) -> MediaPlayerState:
        """Return the state of the device."""
        return self._state

    @property
    def volume_level(self) -> float | None:
        """Volume level of the media player (0..1)."""
        return None if self._volume is None else round(self._volume / 99, 2)

    @property
    def source(self) -> str | None:
        """Return the current input source."""
        if custom_name := self._physical_to_name.get(self._source):
            return f"{custom_name} ({self._source})"
        return self._source

    @property
    def source_list(self) -> list[str]:
        """List of available input sources."""
        return self._source_list

    @property
    def is_volume_muted(self) -> bool:
        """Boolean if volume is currently muted."""
        return self._is_volume_muted

    @property
    def extra_state_attributes(self) -> dict:
        """Return additional state attributes."""
        attrs = {
            "ready": self._ready,  # Always include ready status
            "connection_status": self._client.link.value,
        }
        if self._last_check:
            attrs["last_update"] = self._last_check.strftime("%H:%M:%S")
        # Integer volume (0-99) for easier use in automations
        if self._volume is not None:
            attrs["volume_int"] = self._volume
        if self._audio_format:
            attrs["audio_format"] = self._audio_format
        if decode_mode := self._decode_2ch or self._decode_mch:
            attrs["decode_mode"] = decode_mode
        if self._sample_rate:
            attrs["sample_rate"] = self._sample_rate
        if self._direct_mode is not None:
            attrs["direct_mode"] = self._direct_mode
        return attrs

    # ==================== Commands ====================

    async def _async_command(self, name: str, action: Callable) -> None:
        """Run a command. It has priority over the Lexicon app."""
        async with self._command_lock:
            try:
                await self._client.ensure_connected()
                if not await action():
                    _LOGGER.error("%s was not confirmed by the receiver", name)
            except LexiconError as err:
                _LOGGER.error("%s failed: %s", name, err)

    async def _async_wait_until(self, condition: Callable[[], bool], limit: float) -> bool:
        """Wait until reports from the receiver fulfil the condition."""
        end = time.monotonic() + limit
        while not condition():
            if time.monotonic() >= end:
                return False
            await asyncio.sleep(0.05)
        return True

    async def _async_is_on(self) -> bool:
        """Ask for the power state; the receiver only knows a power TOGGLE."""
        # A receiver that is on always answers, so silence means off
        return bool(await self._client.query_power())

    async def async_turn_on(self) -> None:
        """Turn the media player on."""

        async def action() -> bool:
            if self._boot_task:
                _LOGGER.debug("Power ON ignored: receiver is already starting")
                return True
            if await self._async_is_on():
                if self._boot_task is None and not self._ready:
                    await self._async_refresh()
                _LOGGER.debug("Power ON skipped: receiver is already on")
                return True
            self._start_boot(commanded=True)
            self.async_write_ha_state()
            # The boot sequence verifies the result, so never toggle twice
            if not await self._client.send_rc5(RC5_POWER_TOGGLE, PROTOCOL_CMD_POWER):
                _LOGGER.warning("Power ON not confirmed, checking after the boot time")
            return True

        await self._async_command("Power ON", action)

    async def async_turn_off(self) -> None:
        """Turn the media player off."""
        if self._boot_task:
            # A toggle during the boot sequence would not be reliable
            await self._async_wait_until(lambda: self._boot_task is None, BOOT_LIMIT + 5)

        async def action() -> bool:
            if not await self._async_is_on():
                _LOGGER.debug("Power OFF skipped: receiver is already off")
                self._set_off()
                self.async_write_ha_state()
                return True
            await self._client.send_rc5(RC5_POWER_TOGGLE, PROTOCOL_CMD_POWER)
            if await self._async_wait_until(
                lambda: self._state == MediaPlayerState.OFF, 5
            ):
                return True
            # No report: ask, but never toggle a second time
            if await self._async_is_on():
                return False
            self._set_off()
            self.async_write_ha_state()
            return True

        await self._async_command("Power OFF", action)

    async def async_volume_up(self) -> None:
        """Volume up the media player."""
        await self._async_command(
            "Volume up",
            lambda: self._client.send_rc5(RC5_VOLUME_UP, PROTOCOL_CMD_VOLUME),
        )

    async def async_volume_down(self) -> None:
        """Volume down the media player."""
        await self._async_command(
            "Volume down",
            lambda: self._client.send_rc5(RC5_VOLUME_DOWN, PROTOCOL_CMD_VOLUME),
        )

    async def async_set_volume_level(self, volume: float) -> None:
        """Set volume level, range 0..1."""
        await self._async_command(
            "Set volume",
            lambda: self._client.set_value(PROTOCOL_CMD_VOLUME, round(volume * 99)),
        )

    async def async_mute_volume(self, mute: bool) -> None:
        """Mute the volume."""

        async def action() -> bool:
            code = RC5_MUTE_ON if mute else RC5_MUTE_OFF
            confirmed = await self._client.send_rc5(code, PROTOCOL_CMD_MUTE)
            await self._client.query(PROTOCOL_CMD_MUTE)
            return confirmed

        await self._async_command("Mute", action)

    async def async_select_source(self, source: str) -> None:
        """Select input source."""
        # Parse source string
        physical_input = None
        
        # Check if format is "Custom (PHYSICAL)"
        if "(" in source and source.endswith(")"):
            # Extract physical name from brackets
            physical_input = source.split("(")[1].rstrip(")")
            _LOGGER.debug("Parsed source: '%s' -> physical: '%s'", source, physical_input)
        elif source in self._name_to_physical:
            # Old format: just custom name
            physical_input = self._name_to_physical[source]
        elif source in LEXICON_INPUTS:
            # Direct physical input name
            physical_input = source
        else:
            _LOGGER.error("Unknown source: %s (available: %s)", source, self._source_list)
            return
        
        # Validate and get RC5 code
        if physical_input not in LEXICON_INPUTS:
            _LOGGER.error("Physical input %s not found in LEXICON_INPUTS", physical_input)
            return
        
        input_code = LEXICON_INPUTS[physical_input]
        _LOGGER.debug("Selecting source %s (physical: %s, code: 0x%02X)", source, physical_input, input_code)
        
        # RADIO switches between the two tuner inputs
        targets = ("FM", "DAB") if physical_input == "RADIO" else (physical_input,)

        async def action() -> bool:
            if physical_input != "RADIO":
                await self._client.query(PROTOCOL_CMD_CURRENT_SOURCE, timeout=1.0)
                if self._source == physical_input:
                    _LOGGER.debug("Source %s is already selected", physical_input)
                    return True
            confirmed = await self._client.send_rc5(
                input_code, PROTOCOL_CMD_CURRENT_SOURCE
            )
            if confirmed and await self._async_wait_until(
                lambda: self._source in targets, 3
            ):
                return True
            await self._client.query(PROTOCOL_CMD_CURRENT_SOURCE)
            return self._source in targets

        await self._async_command(f"Source {physical_input}", action)
