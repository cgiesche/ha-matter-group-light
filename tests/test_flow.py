"""Creating, changing and deleting groups in the UI."""

from homeassistant.data_entry_flow import FlowResultType as T
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant_custom_component.common import MockModule, mock_integration

from custom_components.matter_group_light.const import DOMAIN
from custom_components.matter_group_light.provision import device_name

from .conftest import is_clean, is_member

ALL = ["light.l20", "light.l21", "light.l22"]


async def _run(hass, manager, result):
    """Follow the progress step."""
    while result["type"] is T.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await manager.async_configure(result["flow_id"])
    return result


async def _start(hass, lights, name="Lichter großer Flur"):
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is T.FORM
    return await _run(hass, flow, await flow.async_configure(result["flow_id"], {"name": name, "lights": lights}))


async def _change(hass, entry, lights, interface="auto"):
    flow = hass.config_entries.options
    result = await flow.async_init(entry.entry_id)
    assert result["type"] is T.FORM
    result = await flow.async_configure(result["flow_id"], {"lights": lights, "interface": interface})
    return await _run(hass, flow, result)


async def _create(hass, lights):
    result = await _start(hass, lights)
    assert result["type"] is T.CREATE_ENTRY
    await hass.async_block_till_done()
    return result["result"]


async def test_create_and_delete(hass, client, lights, sent):
    entry = await _create(hass, ALL)
    group_id = entry.data["group_id"]
    assert all(is_member(node, group_id) for node in lights)
    assert lights[0].names == ["Lichter großer "]  # 16 bytes, ß counts twice
    state = hass.states.get("light.lichter_grosser_flur")
    assert state.state == "off"
    assert state.attributes["entity_id"] == ALL
    assert state.attributes["min_color_temp_kelvin"] == 2202

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert all(is_clean(node) for node in lights)
    assert hass.states.get("light.lichter_grosser_flur") is None


def test_device_name():
    for name in ("Lichter großer Flur", "ääääääääää", "💡💡💡💡💡", "kurz"):
        assert len(device_name(name).encode()) <= 16
        assert name.startswith(device_name(name))


async def test_change_members(hass, client, lights, sent):
    entry = await _create(hass, ALL[:2])
    group_id = entry.data["group_id"]
    assert is_clean(lights[2])
    result = await _change(hass, entry, ALL[1:])
    assert result["type"] is T.CREATE_ENTRY
    await hass.async_block_till_done()
    assert is_clean(lights[0])
    assert is_member(lights[1], group_id)
    assert is_member(lights[2], group_id)
    assert hass.states.get("light.lichter_grosser_flur").attributes["entity_id"] == ALL[1:]


async def test_other_groups_are_kept(hass, client, lights, sent):
    other_map = {"1": 2, "2": 257, "254": 2}
    other_acl = {"1": 3, "2": 3, "3": [2], "4": [{"0": None, "1": 1, "2": None}], "254": 2}
    node = lights[0]
    node.key_sets.add(257)
    node.attributes["0/63/0"] = [other_map]
    node.attributes["0/31/0"].append(other_acl)
    entry = await _create(hass, ALL)
    assert is_member(node, entry.data["group_id"])
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert node.attributes["0/63/0"] == [other_map]
    assert node.attributes["0/31/0"][-1] == other_acl
    assert node.key_sets == {0, 257}


async def test_failure_then_retry(hass, client, lights, sent):
    lights[1].online = False
    result = await _start(hass, ALL)
    assert result["type"] is T.MENU
    assert result["menu_options"] == ["retry", "finish"]
    assert "l21" in result["description_placeholders"]["lights"]
    lights[1].online = True
    flow = hass.config_entries.flow
    result = await _run(hass, flow, await flow.async_configure(result["flow_id"], {"next_step_id": "retry"}))
    assert result["type"] is T.CREATE_ENTRY
    assert all(is_member(node, result["result"].data["group_id"]) for node in lights)


async def test_continue_with_failed_light_then_repair(hass, client, lights, sent):
    lights[1].key_sets |= {256, 257}  # full
    result = await _start(hass, ALL)
    assert result["type"] is T.MENU
    flow = hass.config_entries.flow
    result = await flow.async_configure(result["flow_id"], {"next_step_id": "finish"})
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data["provisioned"] == ["20/1", "22/1"]
    issue = f"not_set_up_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue)

    lights[1].key_sets.discard(256)
    result = await _change(hass, entry, ALL)
    assert result["type"] is T.CREATE_ENTRY
    await hass.async_block_till_done()
    assert is_member(lights[1], entry.data["group_id"])
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None


async def test_only_retry_if_nothing_worked(hass, client, lights, sent):
    for node in lights:
        node.online = False
    result = await _start(hass, ALL)
    assert result["menu_options"] == ["retry"]


async def test_closing_the_dialog_undoes(hass, client, lights, sent):
    lights[1].online = False
    result = await _start(hass, ALL)
    hass.config_entries.flow.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert is_clean(lights[0])
    assert is_clean(lights[2])


async def test_closing_the_options_keeps_the_old_group(hass, client, lights, sent):
    entry = await _create(hass, ALL[:1])
    group_id = entry.data["group_id"]
    lights[1].online = False
    result = await _change(hass, entry, ALL[1:])
    assert result["type"] is T.MENU
    hass.config_entries.options.async_abort(result["flow_id"])
    await hass.async_block_till_done()
    assert is_member(lights[0], group_id)
    assert is_clean(lights[2])


async def test_no_admin_entry_means_no_write(hass, client, lights, sent):
    node = lights[0]
    node.attributes["0/31/0"] = [{"254": 1}]
    result = await _start(hass, ALL[:1])
    assert result["type"] is T.MENU
    assert node.attributes["0/31/0"] == [{"254": 1}]
    assert node.key_sets == {0}


async def test_wrong_lights(hass, client, lights, sent):
    result = await _start(hass, [])
    assert result["errors"] == {"lights": "no_lights"}
    result = await _start(hass, ["light.other"])
    assert result["errors"] == {"lights": "not_matter"}
    lights[0].attributes["1/29/1"] = [6]
    result = await _start(hass, ALL)
    assert result["errors"] == {"lights": "no_groups"}


async def test_delete_with_unreachable_light(hass, client, lights, sent):
    entry = await _create(hass, ALL)
    lights[0].online = False
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert is_clean(lights[1])
    assert ir.async_get(hass).async_get_issue(DOMAIN, f"cleanup_failed_{entry.entry_id}")


async def test_matter_missing(hass):
    mock_integration(hass, MockModule("matter"))
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    assert result["type"] is T.ABORT
    assert result["reason"] == "matter_not_running"


async def test_failure_reason_is_translated(hass, client, lights, sent):
    hass.config.language = "de"
    lights[1].online = False
    result = await _start(hass, ALL)
    assert result["description_placeholders"]["lights"] == "- l21: nicht erreichbar"
