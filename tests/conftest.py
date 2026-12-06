"""Shared fixtures for the Switch Port Card Pro tests."""
# Imported first on purpose: the Home Assistant test plugin ships its own empty
# `custom_components` package, and whichever one is imported first wins.
import custom_components.switch_port_card_pro  # noqa: F401, I001

import pytest


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load integrations from custom_components."""
    return


@pytest.fixture(autouse=True)
def frontend_loaded(hass):
    """Mark the card's dependencies as loaded (the test env has no frontend files)."""
    hass.config.components.update({"frontend", "lovelace"})
