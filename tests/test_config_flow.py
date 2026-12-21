"""Setup dialog and options, including the connection test."""
import pytest

from homeassistant.data_entry_flow import FlowResultType

from .fake_receiver import FakeReceiver


@pytest.fixture(autouse=True)
def setup(enable_custom_integrations, socket_enabled):
    """Allow the integration and local sockets."""


async def test_setup_and_options(hass):
    receiver = FakeReceiver()
    await receiver.start()
    flow = hass.config_entries.flow
    result = await flow.async_init("lexicon_av", context={"source": "user"})
    result = await flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "port": 1}
    )
    assert result["errors"] == {"base": "cannot_connect"}
    result = await flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "port": receiver.port}
    )
    result = await flow.async_configure(result["flow_id"], {"PVR": "Music"})
    assert result["type"] is FlowResultType.CREATE_ENTRY

    entry = hass.config_entries.async_entries("lexicon_av")[0]
    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"host": "127.0.0.1", "port": receiver.port, "PVR": "Bluesound"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["input_mappings"]["PVR"] == "Bluesound"
    assert await hass.config_entries.async_unload(entry.entry_id)
    await receiver.stop()
