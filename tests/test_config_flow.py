from ipaddress import IPv4Address
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant import config_entries
from homeassistant.const import CONF_DEVICE, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.foxtron_dali.config_flow import _probe_serial
from custom_components.foxtron_dali.const import CONF_BUSES, CONF_SCAN_DEVICES, DOMAIN
from foxdali import ConverterInfo, wire
from foxdali.discovery import NBURN, STM32, Converter
from foxdali.fake import FakeBus

FLOW = "custom_components.foxtron_dali.config_flow"

DALI2NET = Converter(host="192.0.2.30", kind=NBURN, mac="00:03:f4:00:00:01",
                     title="Foxtron DALI2net Setup")
OTHER = Converter(host="192.0.2.40", kind=NBURN, mac="00:03:f4:00:00:02", title="NetBurner Example")


@pytest.fixture
def found():
    """What the network search returns; tests set .return_value."""
    with patch(f"{FLOW}.discover", AsyncMock(return_value=[])) as mock, \
            patch(f"{FLOW}.network.async_get_ipv4_broadcast_addresses",
                  AsyncMock(return_value={IPv4Address("192.0.2.255")})):
        yield mock


@pytest.fixture(autouse=True)
def no_setup():
    with patch("custom_components.foxtron_dali.async_setup_entry", return_value=True) as mock:
        yield mock


@pytest.fixture
def reachable():
    with patch(f"{FLOW}._reachable", AsyncMock(return_value=True)) as mock:
        yield mock


async def start(hass: HomeAssistant, kind: str = "network"):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.MENU and result["menu_options"] == ["network", "serial"]
    return await hass.config_entries.flow.async_configure(result["flow_id"], {"next_step_id": kind})


async def test_pick_a_found_converter(hass: HomeAssistant, found, reachable) -> None:
    found.return_value = [DALI2NET, OTHER]
    result = await start(hass)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "network"
    found.assert_awaited_once_with(broadcasts=["192.0.2.255"])
    options = result["data_schema"].schema["converter"].config["options"]
    # Only Foxtron units are offered, plus manual entry.
    assert [o["value"] for o in options] == ["00:03:f4:00:00:01", "manual"]
    assert options[0]["label"] == "DALI2net 192.0.2.30"

    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"converter": "00:03:f4:00:00:01"})
    assert result["step_id"] == "manual"
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults == {"host": "192.0.2.30", "b0_port": 23, "b1_port": 24, "scan_devices": True}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.30", "b0_port": 23, "b1_port": 24, "scan_devices": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_HOST: "192.0.2.30", CONF_BUSES: {"b0": 23, "b1": 24}, CONF_SCAN_DEVICES: False}
    assert result["result"].unique_id == "00:03:f4:00:00:01"


async def test_nothing_found_goes_to_manual(hass: HomeAssistant, found, reachable) -> None:
    result = await start(hass)
    assert result["step_id"] == "manual"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": " 127.0.0.1 ", "b0_port": 23, "b1_port": 0, "scan_devices": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_BUSES] == {"b0": 23}
    assert result["result"].unique_id == "127.0.0.1"


async def test_manual_choice(hass: HomeAssistant, found) -> None:
    found.return_value = [DALI2NET]
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"converter": "manual"})
    assert result["step_id"] == "manual"
    assert {str(k): k.default() for k in result["data_schema"].schema}["host"] == ""


async def test_manual_errors(hass: HomeAssistant, found) -> None:
    result = await start(hass)
    with patch(f"{FLOW}._reachable", AsyncMock(return_value=False)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"host": "192.0.2.50", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    assert result["errors"] == {"base": "cannot_connect"}
    assert {str(k): k.default() for k in result["data_schema"].schema}["host"] == "192.0.2.50"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.50", "b0_port": 0, "b1_port": 0, "scan_devices": True})
    assert result["errors"] == {"base": "no_buses"}


async def test_configured_converters_are_not_offered(hass: HomeAssistant, found, reachable) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="00:03:f4:00:00:01", data={CONF_HOST: "192.0.2.30"}).add_to_hass(hass)
    MockConfigEntry(domain=DOMAIN, unique_id="192.0.2.31", data={CONF_HOST: "192.0.2.31"}).add_to_hass(hass)
    found.return_value = [DALI2NET, Converter(host="192.0.2.31", kind=NBURN, mac="00:03:f4:00:00:03",
                                              title="Foxtron DALI2net Setup")]
    result = await start(hass)
    assert result["step_id"] == "manual"


async def test_manual_host_already_configured(hass: HomeAssistant, found, reachable) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id="127.0.0.1", data={CONF_HOST: "127.0.0.1"}).add_to_hass(hass)
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "127.0.0.1", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_stm32_unit_by_serial(hass: HomeAssistant, found, reachable) -> None:
    # Newer firmware sends no chip ID; the serial number identifies the unit (D26).
    found.return_value = [Converter(host="192.0.2.32", kind=STM32, name="DALI2net", buses=2, serial=123456)]
    result = await start(hass)
    options = result["data_schema"].schema["converter"].config["options"]
    assert options[0] == {"value": "serial_123456", "label": "DALI2net 192.0.2.32"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"converter": options[0]["value"]})
    assert {str(k): k.default() for k in result["data_schema"].schema}["b1_port"] == 24
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.32", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    assert result["result"].unique_id == "serial_123456"


async def test_moved_converter_takes_its_entry_along(hass: HomeAssistant, found, reachable) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="00:03:f4:00:00:01", title="Foxtron DALI (192.0.2.30)",
                            data={CONF_HOST: "192.0.2.30", CONF_BUSES: {"b0": 23, "b1": 24}})
    entry.add_to_hass(hass)
    moved = Converter(host="192.0.2.35", kind=NBURN, mac="00:03:f4:00:00:01", title="Foxtron DALI2net Setup")
    found.return_value = [moved]
    result = await start(hass)
    options = result["data_schema"].schema["converter"].config["options"]
    assert options[0] == {"value": "00:03:f4:00:00:01", "label": "DALI2net 192.0.2.35 – Foxtron DALI (192.0.2.30)"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"converter": options[0]["value"]})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "host_updated"
    assert entry.data == {CONF_HOST: "192.0.2.35", CONF_BUSES: {"b0": 23, "b1": 24}}
    assert entry.title == "Foxtron DALI (192.0.2.35)"  # the default title follows; a renamed one stays
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_found_converter_reached_through_a_gateway(hass: HomeAssistant, found, reachable) -> None:
    # Picking the converter, then typing the gateway's address: the entry is the gateway's (D26),
    # so a later search does not offer the converter as moved and switch the entry around it.
    found.return_value = [DALI2NET]
    result = await start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"converter": "00:03:f4:00:00:01"})
    found.return_value = []  # the gateway does not answer the search
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.10", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "192.0.2.10" and result["data"][CONF_HOST] == "192.0.2.10"


async def test_manual_host_gets_the_converters_id(hass: HomeAssistant, found, reachable) -> None:
    result = await start(hass)  # the broadcast search finds nothing (another VLAN, say)
    found.return_value = [DALI2NET]  # but the unit answers a search sent to it alone
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.30", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    found.assert_awaited_with(1, broadcasts=(), hosts=["192.0.2.30"], titles=False)
    assert result["result"].unique_id == "00:03:f4:00:00:01"


async def test_manual_host_of_a_moved_converter(hass: HomeAssistant, found, reachable) -> None:
    entry = MockConfigEntry(domain=DOMAIN, unique_id="00:03:f4:00:00:01", data={CONF_HOST: "192.0.2.20"})
    entry.add_to_hass(hass)
    result = await start(hass)
    found.return_value = [DALI2NET]
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.30", "b0_port": 23, "b1_port": 24, "scan_devices": True})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "host_updated"
    assert entry.data[CONF_HOST] == "192.0.2.30"


async def test_manual_probe_fails(hass: HomeAssistant, found, reachable) -> None:
    result = await start(hass)
    found.side_effect = OSError("no network")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"host": "192.0.2.30", "b0_port": 23, "b1_port": 0, "scan_devices": True})
    assert result["result"].unique_id == "192.0.2.30"


@pytest.fixture
def probe():
    """What the converter on the port reports about itself (None: nothing answers)."""
    with patch(f"{FLOW}._probe_serial", AsyncMock(return_value=WITH_SERIAL)) as mock:
        yield mock


WITH_SERIAL = ConverterInfo(serial=4242, firmware="4.5", hardware="1.2")
DALIUSB = ConverterInfo(serial=None, firmware="4.7", hardware=None)


async def test_serial_converter(hass: HomeAssistant, probe) -> None:
    result = await start(hass, "serial")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "serial"
    probe.return_value = None
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "/dev/ttyUSB0", "scan_devices": True})
    assert result["errors"] == {"base": "no_converter"}
    probe.return_value = WITH_SERIAL
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "/dev/ttyUSB0", "scan_devices": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_DEVICE: "/dev/ttyUSB0", CONF_BUSES: {"b0": 0}, CONF_SCAN_DEVICES: False}
    assert result["result"].unique_id == "serial_4242"
    probe.assert_awaited_with("/dev/ttyUSB0")


async def test_serial_converter_on_a_new_port(hass: HomeAssistant, probe) -> None:
    """The same converter plugged into another port: the entry follows it."""
    entry = MockConfigEntry(domain=DOMAIN, unique_id="serial_4242", data={CONF_DEVICE: "/dev/ttyUSB0"})
    entry.add_to_hass(hass)
    result = await start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "/dev/ttyUSB1", "scan_devices": True})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    assert entry.data[CONF_DEVICE] == "/dev/ttyUSB1"


async def test_serial_converters_without_serial_number(hass: HomeAssistant, probe) -> None:
    """Two DALIusb units have no serial number: each gets an entry without a unique ID, kept apart
    by its port, and the same port is not added twice."""
    probe.return_value = DALIUSB
    for device in ("/dev/ttyUSB0", "/dev/ttyUSB1"):
        result = await start(hass, "serial")
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_DEVICE: device, "scan_devices": False})
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert result["result"].unique_id is None
    result = await start(hass, "serial")
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICE: "/dev/ttyUSB0", "scan_devices": False})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"
    entries = hass.config_entries.async_entries(DOMAIN)
    assert sorted(e.data[CONF_DEVICE] for e in entries) == ["/dev/ttyUSB0", "/dev/ttyUSB1"]


async def test_probe_serial_against_a_fake_converter() -> None:
    # Fresh PTY per probe: on Linux, closing the slave fd sends EIO to the PTY master.
    fake = FakeBus()
    try:
        assert await _probe_serial(fake.start_pty()) == WITH_SERIAL
    finally:
        await fake.stop()

    fake = FakeBus()
    fake.info[wire.ITEM_SERIAL] = fake.info[wire.ITEM_HARDWARE] = wire.NOT_AVAILABLE  # a DALIusb
    try:
        assert await _probe_serial(fake.start_pty()) == ConverterInfo(serial=None, firmware="4.5", hardware=None)
    finally:
        await fake.stop()

    fake = FakeBus()
    fake.info.clear()  # something that does not answer
    try:
        assert await _probe_serial(fake.start_pty()) is None
    finally:
        await fake.stop()

    assert await _probe_serial("/dev/does-not-exist") is None



async def test_dhcp_goes_on_only_for_a_foxtron_converter(hass: HomeAssistant, found, reachable) -> None:
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
    info = DhcpServiceInfo(ip="192.0.2.30", hostname="", macaddress="0003f4000001")
    found.return_value = [OTHER]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=info)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "not_foxtron"
    found.return_value = [DALI2NET]
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_DHCP}, data=info)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "manual"
    assert found.call_args.kwargs["hosts"] == ["192.0.2.30"]
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {
        CONF_HOST: "192.0.2.30", "b0_port": 23, "b1_port": 24, CONF_SCAN_DEVICES: False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].unique_id == "00:03:f4:00:00:01"


async def test_dhcp_stays_away_from_a_gateway_installation(hass: HomeAssistant, found) -> None:
    """An entry keyed by its host came through the gateway (D26): no direct offer of a converter."""
    from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
    MockConfigEntry(domain=DOMAIN, unique_id="192.0.2.5", data={CONF_HOST: "192.0.2.5", CONF_BUSES: {"b0": 23}}
                    ).add_to_hass(hass)
    found.return_value = [DALI2NET]
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_DHCP},
        data=DhcpServiceInfo(ip="192.0.2.30", hostname="", macaddress="0003f4000001"))
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "gateway_in_use"
    found.assert_not_called()
