"""Registering the card as a dashboard resource."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from homeassistant.components.http import StaticPathConfig
from homeassistant.components.lovelace.resources import ResourceStorageCollection
from homeassistant.exceptions import HomeAssistantError
from homeassistant.loader import async_get_integration
from homeassistant.setup import async_setup_component

from custom_components.switch_port_card_pro import (
    async_install_frontend_resource,
    async_register_card,
    async_serve_card_without_local,
)
from custom_components.switch_port_card_pro.const import DOMAIN

HACS = "/hacsfiles/switch_port_card_pro_card/switch-port-card-pro.js"
LOCAL = "/local/community/switch_port_card_pro_card/switch-port-card-pro.js"
OTHER = "/hacsfiles/mushroom/mushroom.js"


class StorageResources:
    """Stands in for Home Assistant's storage-mode resource collection."""

    def __init__(self, urls):
        self.loaded = False
        self.items = [{"id": str(i), "url": url, "type": "module"} for i, url in enumerate(urls)]
        self.updates = 0

    async def async_load(self):
        self.loaded = True

    def async_items(self):
        return list(self.items)

    async def async_create_item(self, data):
        self.items.append({"id": "new", "url": data["url"], "type": data["res_type"]})

    async def async_update_item(self, item_id, updates):
        self.updates += 1
        for item in self.items:
            if item["id"] == item_id:
                item.update(updates)

    async def async_delete_item(self, item_id):
        self.items = [item for item in self.items if item["id"] != item_id]


class YamlResources:
    """YAML-mode dashboards: the collection is read-only."""

    loaded = True

    def __init__(self, urls):
        self.items = [{"url": url} for url in urls]

    def async_items(self):
        return self.items


async def _register(hass, resources):
    hass.data["lovelace"] = SimpleNamespace(resources=resources)
    await async_register_card(hass, None)
    return [item["url"] for item in resources.items]


async def _version(hass) -> str:
    return str((await async_get_integration(hass, DOMAIN)).version)


async def test_new_install_registers_the_card_with_its_version(hass):
    version = await _version(hass)
    assert await _register(hass, StorageResources([OTHER])) == [OTHER, f"{LOCAL}?v={version}"]


async def test_existing_entry_gets_the_version_and_keeps_its_path(hass):
    """So browsers load the new card after an update instead of a cached one."""
    version = await _version(hass)
    assert await _register(hass, StorageResources([HACS])) == [f"{HACS}?v={version}"]
    assert await _register(hass, StorageResources([f"{LOCAL}?v=0.0.1"])) == [f"{LOCAL}?v={version}"]


async def test_restarts_do_not_add_or_rewrite_anything(hass):
    resources = StorageResources([OTHER])
    await _register(hass, resources)
    first = await _register(hass, resources)
    assert await _register(hass, resources) == first
    assert len(first) == 2
    assert resources.updates == 0


async def test_duplicates_from_earlier_versions_are_removed(hass):
    version = await _version(hass)
    assert await _register(hass, StorageResources([LOCAL, OTHER, LOCAL, HACS])) == [f"{LOCAL}?v={version}", OTHER]


async def test_yaml_mode_is_left_alone(hass):
    assert await _register(hass, YamlResources([OTHER])) == [OTHER]


async def test_with_home_assistants_own_resource_collection(hass):
    """The same, against the real storage collection instead of the stand-in."""
    version = await _version(hass)
    no_yaml = SimpleNamespace(async_load=AsyncMock(side_effect=HomeAssistantError("no dashboard yet")))
    resources = ResourceStorageCollection(hass, no_yaml)
    hass.data["lovelace"] = SimpleNamespace(resources=resources)

    await async_register_card(hass, None)  # new install
    assert [item["url"] for item in resources.async_items()] == [f"{LOCAL}?v={version}"]

    item_id = resources.async_items()[0]["id"]
    await resources.async_update_item(item_id, {"url": f"{HACS}?v=0.9"})  # as left by an old version
    await async_register_card(hass, None)
    assert [(item["id"], item["url"]) for item in resources.async_items()] == [(item_id, f"{HACS}?v={version}")]


# --------------------------------------------------------------------------
# Serving the card when Home Assistant does not serve /local
# --------------------------------------------------------------------------
async def _http_with_config_dir(hass, tmp_path):
    """Home Assistant's real HTTP server on an empty config folder holding the integration."""
    hass.config.config_dir = str(tmp_path)
    frontend = tmp_path / "custom_components" / DOMAIN / "frontend"
    frontend.mkdir(parents=True)
    (frontend / "switch-port-card-pro.js").write_text("// card")
    assert await async_setup_component(hass, "http", {})


async def test_card_is_served_when_www_did_not_exist_at_startup(hass, hass_client, tmp_path):
    """Home Assistant only serves /local if www/ was there when it started."""
    await _http_with_config_dir(hass, tmp_path)
    await async_install_frontend_resource(hass)  # creates www/ - too late for /local
    client = await hass_client()
    assert (await client.get(LOCAL)).status == 404

    await async_serve_card_without_local(hass)
    await async_serve_card_without_local(hass)  # a second switch, or a reload

    response = await client.get(LOCAL)
    assert response.status == 200
    assert await response.text() == "// card"


async def test_nothing_is_added_when_local_is_served(hass, tmp_path):
    (tmp_path / "www").mkdir()
    await _http_with_config_dir(hass, tmp_path)
    await hass.http.async_register_static_paths([StaticPathConfig("/local", str(tmp_path / "www"), False)])
    served = len(list(hass.http.app.router.resources()))

    await async_serve_card_without_local(hass)

    assert len(list(hass.http.app.router.resources())) == served


async def test_setup_works_without_the_http_component(hass):
    hass.http = None
    await async_serve_card_without_local(hass)
