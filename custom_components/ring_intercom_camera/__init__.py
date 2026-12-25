"""Ring Intercom Video Camera integration.

Adds a WebRTC live-stream camera entity for Ring Intercom Video
(intercom_handset_video) devices. The official Ring integration only creates
lock/ding entities for intercoms; this component adds the missing camera.

Architecture:
- Hooks into the existing Ring integration's data/auth
- Monkey-patches RingOther to add WebRTC stream methods (same as RingDoorBell)
- Exposes a native HA WebRTC camera entity (browser does the WebRTC, no aiortc needed)
- When user opens the camera in Lovelace, the browser establishes WebRTC directly
- Exposes a binary_sensor reporting whether a live view is open, because the
  device's single analog capture path allows only one consumer at a time
- Optionally keeps a ding history (snapshot per ding, N days), exposed as an
  image and a sensor entity — see history.py — plus a dashboard card for it
  (frontend/ring-ding-history-card.js), served by this integration
- Adds a doorbell camera for notifications such as HomeKit's: it holds a
  picture request right after a ding until that ding's capture is done
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import voluptuous as vol

from homeassistant.components.frontend import add_extra_js_url
from homeassistant.components.http import StaticPathConfig
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, discovery

from .const import CONF_DAYS, CONF_DING_ENTITY, CONF_HISTORY, DATA_CONFIG, DOMAIN

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CAMERA, Platform.BINARY_SENSOR, Platform.IMAGE, Platform.SENSOR]

CARD_FILE = Path(__file__).parent / "frontend" / "ring-ding-history-card.js"
CARD_URL = f"/{DOMAIN}/ring-ding-history-card.js"

HISTORY_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_DAYS, default=14): vol.All(int, vol.Range(min=1)),
        # Override for when the Ring ding entity can't be found automatically.
        vol.Optional(CONF_DING_ENTITY): cv.entity_id,
    }
)

CONFIG_SCHEMA = vol.Schema(
    {
        DOMAIN: vol.Any(
            None,
            vol.Schema({vol.Optional(CONF_HISTORY): vol.Any(None, HISTORY_SCHEMA)}),
        )
    },
    extra=vol.ALLOW_EXTRA,
)


def _patch_ring_other() -> None:
    """Add WebRTC stream methods to RingOther (intercom) class.

    RingOther doesn't inherit from RingDoorBell so it lacks WebRTC methods,
    even though the intercom_handset_video hardware supports WebRTC live view
    via the exact same signaling protocol.
    """
    from ring_doorbell.other import RingOther
    from ring_doorbell.webrtcstream import RingWebRtcStream

    if hasattr(RingOther, "generate_async_webrtc_stream"):
        return  # Already patched

    def _get_streams(self):
        """Lazy-init _webrtc_streams for already-instantiated objects."""
        if not hasattr(self, "_webrtc_streams"):
            self._webrtc_streams = {}
        return self._webrtc_streams

    async def generate_async_webrtc_stream(self, sdp_offer, session_id,
                                            on_message_callback, *,
                                            keep_alive_timeout=60 * 5):
        streams = _get_streams(self)

        async def _close_callback():
            # Called by RingWebRtcStream._close(), usually from its own reader
            # task, when Ring ends the session. The stream is already closing
            # itself, so only forget it: closing it again from here makes older
            # ring-doorbell versions await the reader task from within itself
            # ("Task cannot await on itself") and the browser never learns that
            # the session ended (upstream #6). Those versions do the same right
            # after this callback, hence the detached reader task.
            streams.pop(session_id, None)
            if stream.read_task is asyncio.current_task():
                stream.read_task = None

        stream = RingWebRtcStream(
            self._ring,
            self.device_api_id,
            on_message_callback=on_message_callback,
            keep_alive_timeout=keep_alive_timeout,
            on_close_callback=_close_callback,
        )
        streams[session_id] = stream
        await stream.generate(sdp_offer)

    async def on_webrtc_candidate(self, session_id, candidate, multi_line_index):
        streams = _get_streams(self)
        if stream := streams.get(session_id):
            await stream.on_ice_candidate(candidate, multi_line_index)

    async def close_webrtc_stream(self, session_id):
        streams = _get_streams(self)
        stream = streams.pop(session_id, None)
        if stream:
            await stream.close()

    def sync_close_webrtc_stream(self, session_id):
        streams = _get_streams(self)
        stream = streams.pop(session_id, None)
        if stream:
            stream.sync_close()
    RingOther.generate_async_webrtc_stream = generate_async_webrtc_stream
    RingOther.on_webrtc_candidate = on_webrtc_candidate
    RingOther.close_webrtc_stream = close_webrtc_stream
    RingOther.sync_close_webrtc_stream = sync_close_webrtc_stream

    _LOGGER.info("Patched RingOther with WebRTC stream methods")


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Ring Intercom Camera component from configuration.yaml."""
    conf = dict(config.get(DOMAIN) or {})
    if CONF_HISTORY in conf and conf[CONF_HISTORY] is None:
        # "history:" with no options means "on, with defaults".
        conf[CONF_HISTORY] = HISTORY_SCHEMA({})
    hass.data.setdefault(DOMAIN, {})[DATA_CONFIG] = conf

    _patch_ring_other()
    await _async_register_card(hass)

    # The platforms look up their per-device LiveSessionTracker and
    # DingHistory from hass.data, so they can be loaded in any order.
    for platform in PLATFORMS:
        hass.async_create_task(
            discovery.async_load_platform(hass, platform, DOMAIN, {}, config)
        )
    return True


async def _async_register_card(hass: HomeAssistant) -> None:
    """Serve the ding history card and load it in every dashboard.

    Served from the integration's own folder rather than /config/www, so it
    ships and updates with the integration. The file's mtime in the URL makes
    browsers fetch a new version after an update.
    """
    mtime = await hass.async_add_executor_job(lambda: int(CARD_FILE.stat().st_mtime))
    await hass.http.async_register_static_paths(
        [StaticPathConfig(CARD_URL, str(CARD_FILE), False)]
    )
    add_extra_js_url(hass, f"{CARD_URL}?v={mtime}")
