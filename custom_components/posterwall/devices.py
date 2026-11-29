"""Screens a wall can be sent to, found automatically.

Only public actions of the other integrations are used:
- Google Cast (Nest Hub, Chromecast, Google TV, Cast TVs): cast.show_lovelace_view
- Fully Kiosk Browser: fully_kiosk.load_url (and set_config startURL to keep it)
- Browser Mod: browser_mod.navigate
- Echo Show with the TECHO5 firmware (ESPHome): its own selects "Dashboard" = Streamed and
  "Dashboard to show" = the wall's display page (the Echo streams it from its dashboard server)
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_IDLE, STATE_OFF
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import slugify

from .const import CONF_DEVICES, DOMAIN

_LOGGER = logging.getLogger(__name__)

VIEW_PATH = "wall"
KIND_CAST = "cast"
KIND_FULLY = "fully_kiosk"
KIND_BROWSER_MOD = "browser_mod"
KIND_TECHO5 = "techo5"
TECHO5_SHOW = "_dashboard_to_show"
TECHO5_MODE = "_dashboard"
TECHO5_IDLE = "_dashboard_when_idle"
STREAMED = "Streamed"
TECHO5_OFF = "Off"
# A dashboard server (dashcast) keeps a page it no longer streams warm for 5 minutes and hands the
# very same page back when the Echo asks again - also after the Echo restarted. A page that broke
# while loading (a card that could not load) would come back broken every time. The Echo's dashboard
# is switched off for longer than that (its stream ends a minute after it is not shown), so the next
# start loads the page anew.
FRESH_WAIT = timedelta(minutes=7)
RESTING = "resting"  # hass.data[DOMAIN]: screens whose dashboard is off for a fresh start


@dataclass(slots=True)
class Screen:
    """A screen that can show a wall."""

    id: str  # "<kind>:<entity_id or device_id>"
    kind: str
    name: str
    state: str | None
    area: str | None
    model: str | None

    def as_dict(self) -> dict[str, Any]:
        return {"id": self.id, "kind": self.kind, "name": self.name, "state": self.state, "area": self.area, "model": self.model}


def dashboard_path(entry_id: str) -> str:
    """URL path of the dashboard that shows a wall (created by the PosterWall panel)."""
    return f"posterwall-{entry_id[:8].lower()}"


def dashboard_title(title: str) -> str:
    """Title of the display page; TECHO5 Echos list pages by this title."""
    return f"PosterWall {title}"


def cast_ready(hass: HomeAssistant) -> bool:
    """Google Cast needs Home Assistant reachable over HTTPS."""
    try:
        get_url(hass, require_ssl=True, prefer_external=True)
    except NoURLAvailableError:
        return False
    return True


def find_screens(hass: HomeAssistant) -> list[Screen]:
    """Every screen of the supported integrations."""
    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)
    area_reg = ar.async_get(hass)

    def area_name(area_id: str | None) -> str | None:
        return a.name if area_id and (a := area_reg.async_get_area(area_id)) else None

    screens: list[Screen] = []
    if "cast" in hass.config.components:
        for ent in ent_reg.entities.values():
            if ent.platform != "cast" or ent.domain != "media_player" or ent.disabled:
                continue
            dev = dev_reg.async_get(ent.device_id) if ent.device_id else None
            state = hass.states.get(ent.entity_id)
            name = (state.name if state else None) or ent.name or ent.original_name or ent.entity_id
            screens.append(Screen(f"{KIND_CAST}:{ent.entity_id}", KIND_CAST, name, state.state if state else None,
                                  area_name(ent.area_id or (dev.area_id if dev else None)), dev.model if dev else None))
    for kind in (KIND_FULLY, KIND_BROWSER_MOD):
        if kind not in hass.config.components:
            continue
        for dev in dev_reg.devices.values():
            if dev.disabled or not any(i[0] == kind for i in dev.identifiers):
                continue
            screens.append(Screen(f"{kind}:{dev.id}", kind, dev.name_by_user or dev.name or dev.id, None,
                                  area_name(dev.area_id), dev.model))
    if "esphome" in hass.config.components:
        for ent in ent_reg.entities.values():
            if ent.platform != "esphome" or ent.domain != "select" or ent.disabled or not ent.entity_id.endswith(TECHO5_SHOW):
                continue
            mode = hass.states.get(ent.entity_id.removesuffix(TECHO5_SHOW) + TECHO5_MODE)
            if mode is None or STREAMED not in (mode.attributes.get("options") or []):
                continue
            dev = dev_reg.async_get(ent.device_id) if ent.device_id else None
            echo_name: str | None = (dev.name_by_user or dev.name) if dev else None
            state = hass.states.get(ent.entity_id)
            screens.append(Screen(f"{KIND_TECHO5}:{ent.entity_id}", KIND_TECHO5, echo_name or ent.entity_id,
                                  state.state if state else None, area_name(ent.area_id or (dev.area_id if dev else None)),
                                  dev.model if dev else None))
    screens.sort(key=lambda s: (s.area or "~", s.name.lower()))
    return screens


def _wall_url(hass: HomeAssistant, entry_id: str) -> str:
    try:
        base = get_url(hass, prefer_external=False)
    except NoURLAvailableError as err:
        raise HomeAssistantError("No URL of Home Assistant is known (Settings → System → Network)") from err
    return f"{base}/{dashboard_path(entry_id)}/{VIEW_PATH}"


async def async_show(hass: HomeAssistant, entry_id: str, screen_id: str, *, keep: bool = False) -> None:
    """Send a wall to a screen."""
    kind, _, target = screen_id.partition(":")
    if not target:
        raise ServiceValidationError("Unknown screen", translation_domain=DOMAIN, translation_key="unknown_screen")
    path = dashboard_path(entry_id)
    if kind == KIND_CAST:
        await hass.services.async_call("cast", "show_lovelace_view",
                                       {"entity_id": target, "dashboard_path": path, "view_path": VIEW_PATH}, blocking=True)
    elif kind == KIND_FULLY:
        url = _wall_url(hass, entry_id)
        if keep:
            await hass.services.async_call("fully_kiosk", "set_config", {"device_id": target, "key": "startURL", "value": url},
                                           blocking=True)
        await hass.services.async_call("fully_kiosk", "load_url", {"device_id": target, "url": url}, blocking=True)
    elif kind == KIND_TECHO5:
        await _techo5_show(hass, entry_id, target)
    elif kind == KIND_BROWSER_MOD:
        dev = dr.async_get(hass).async_get(target)
        browser_ids = [i[1] for i in dev.identifiers if i[0] == KIND_BROWSER_MOD] if dev else []
        if not browser_ids:
            raise ServiceValidationError("Unknown screen", translation_domain=DOMAIN, translation_key="unknown_screen")
        await hass.services.async_call("browser_mod", "navigate", {"path": f"/{path}/{VIEW_PATH}", "browser_id": browser_ids},
                                       blocking=True)
    else:
        raise ServiceValidationError("Unknown screen", translation_domain=DOMAIN, translation_key="unknown_screen")


async def _techo5_show(hass: HomeAssistant, entry_id: str, show_select: str) -> None:
    """Echo Show with TECHO5: stream the wall's display page, also when the Echo is idle."""
    entry = hass.config_entries.async_get_entry(entry_id)
    state = hass.states.get(show_select)
    if entry is None or state is None:
        raise ServiceValidationError("Unknown screen", translation_domain=DOMAIN, translation_key="unknown_screen")
    option = dashboard_title(entry.title)
    if option not in (state.attributes.get("options") or []):
        # the Echo reads the list of dashboards again every few minutes
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="echo_not_ready",
                                 translation_placeholders={"page": option})
    base = show_select.removesuffix(TECHO5_SHOW)
    mode = hass.states.get(base + TECHO5_MODE)
    if mode is not None and mode.state != STREAMED:
        await hass.services.async_call("select", "select_option", {"entity_id": base + TECHO5_MODE, "option": STREAMED},
                                       blocking=True)
    if state.state != option:
        await hass.services.async_call("select", "select_option", {"entity_id": show_select, "option": option}, blocking=True)
    idle = hass.states.get(f"switch.{base.split('.', 1)[1]}{TECHO5_IDLE}")
    if idle is not None and idle.state == STATE_OFF:
        await hass.services.async_call("switch", "turn_on", {"entity_id": idle.entity_id}, blocking=True)


def _techo5_node(hass: HomeAssistant, show_select: str) -> str | None:
    """ESPHome node name of an Echo (its actions are named "<node>_dashboard_show")."""
    ent = er.async_get(hass).async_get(show_select)
    if ent is None:
        return None
    names: list[str] = []
    entry = hass.config_entries.async_get_entry(ent.config_entry_id) if ent.config_entry_id else None
    if entry is not None:
        info = getattr(getattr(entry, "runtime_data", None), "device_info", None)
        names += [str(n) for n in (getattr(info, "name", None), entry.data.get("device_name")) if n]
    dev = dr.async_get(hass).async_get(ent.device_id) if ent.device_id else None
    if dev is not None and dev.name:
        names.append(slugify(dev.name))
    for name in names:
        node = name.replace("-", "_")
        if hass.services.has_service("esphome", f"{node}_dashboard_show"):
            return node
    return None


def _restart_button(hass: HomeAssistant, device_id: str | None) -> str | None:
    """The restart button of a device (Echo with TECHO5: "Restart")."""
    if not device_id:
        return None
    return next((e.entity_id for e in er.async_entries_for_device(er.async_get(hass), device_id)
                 if e.domain == "button" and (e.device_class or e.original_device_class) == "restart" and not e.disabled), None)


def resting(hass: HomeAssistant, screen_id: str) -> bool:
    """The screen's dashboard is off for a while so its page loads anew (async_fresh_screen)."""
    return screen_id in hass.data.get(DOMAIN, {}).get(RESTING, {})


async def async_fresh_screen(hass: HomeAssistant, entry_id: str, screen_id: str) -> bool:
    """Echo with TECHO5: dashboard off for FRESH_WAIT, then on again and the Echo restarted.

    The page then loads anew on the dashboard server instead of coming back from its warm tabs.
    False when the screen cannot do that (not an Echo, no "Off" choice): restart it the usual way.
    """
    kind, _, target = screen_id.partition(":")
    mode_id = target.removesuffix(TECHO5_SHOW) + TECHO5_MODE
    mode = hass.states.get(mode_id)
    if kind != KIND_TECHO5 or mode is None or TECHO5_OFF not in (mode.attributes.get("options") or []):
        return False
    waiting: dict[str, Any] = hass.data.setdefault(DOMAIN, {}).setdefault(RESTING, {})
    if screen_id in waiting:
        return True
    await hass.services.async_call("select", "select_option", {"entity_id": mode_id, "option": TECHO5_OFF}, blocking=True)

    async def back(_now: datetime) -> None:
        waiting.pop(screen_id, None)
        try:
            await async_show(hass, entry_id, screen_id)
            await async_reload_screen(hass, entry_id, screen_id, device=True)
        except Exception as err:  # the keep-alive check brings it back otherwise
            _LOGGER.warning("PosterWall: %s could not be started again: %s", screen_id, err)

    waiting[screen_id] = async_call_later(hass, FRESH_WAIT, back)
    return True


async def async_reload_screen(hass: HomeAssistant, entry_id: str, screen_id: str, *, device: bool = False) -> None:
    """Load the wall on a screen from scratch (a hung page or stream); device=True restarts the device itself."""
    kind, _, target = screen_id.partition(":")
    if kind == KIND_TECHO5 and device:
        ent = er.async_get(hass).async_get(target)
        if (button := _restart_button(hass, ent.device_id if ent else None)) is not None:
            await hass.services.async_call("button", "press", {"entity_id": button}, blocking=True)
            return
    if kind == KIND_TECHO5:
        node = _techo5_node(hass, target)
        if node is not None:
            # closing and opening the dashboard makes the Echo stream the page anew
            await hass.services.async_call("esphome", f"{node}_dashboard_hide", {}, blocking=True)
            await asyncio.sleep(3)
            await hass.services.async_call("esphome", f"{node}_dashboard_show", {}, blocking=True)
        await _techo5_show(hass, entry_id, target)
    elif kind == KIND_BROWSER_MOD and hass.services.has_service("browser_mod", "refresh"):
        dev = dr.async_get(hass).async_get(target)
        browser_ids = [i[1] for i in dev.identifiers if i[0] == KIND_BROWSER_MOD] if dev else []
        if browser_ids:
            await hass.services.async_call("browser_mod", "refresh", {"browser_id": browser_ids}, blocking=True)
    else:
        # Cast and Fully Kiosk load the page again when it is sent again
        await async_show(hass, entry_id, screen_id)


def needs_restart(hass: HomeAssistant, screen_id: str) -> bool:
    """A kept screen shows something else (Cast: only when it is free – never interrupts music or a video)."""
    kind, _, target = screen_id.partition(":")
    if resting(hass, screen_id):
        return False
    if kind == KIND_TECHO5:
        state = hass.states.get(target)
        mode = hass.states.get(target.removesuffix(TECHO5_SHOW) + TECHO5_MODE)
        entry_title = _kept_title(hass, screen_id)
        return bool(state and entry_title and (state.state != dashboard_title(entry_title)
                                               or (mode is not None and mode.state != STREAMED))
                    and dashboard_title(entry_title) in (state.attributes.get("options") or []))
    if kind != KIND_CAST:
        return False
    state = hass.states.get(target)
    return state is not None and state.state in (STATE_OFF, STATE_IDLE)


def _kept_title(hass: HomeAssistant, screen_id: str) -> str | None:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (entry.options.get(CONF_DEVICES) or {}).get(screen_id, {}).get("keep"):
            return entry.title
    return None


@callback
def async_set_keep(hass: HomeAssistant, entry: ConfigEntry, screen: str, keep: bool) -> None:
    """Remember (or forget) a screen that always shows this wall."""
    devices: dict[str, Any] = dict(entry.options.get(CONF_DEVICES) or {})
    if keep:
        devices[screen] = {"keep": True}
    else:
        devices.pop(screen, None)
    if devices != (entry.options.get(CONF_DEVICES) or {}):
        hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_DEVICES: devices})
