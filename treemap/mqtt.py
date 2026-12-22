"""Home Assistant, through an MQTT broker: ``treemap serve`` with ``mqtt.host`` set.

Each device that has a LED count shows up in Home Assistant by itself (MQTT discovery),
as one HA device with:

- a **light** (JSON schema): on/off, brightness, and an effect list of the favourites.
  "On" with no effect resumes what played last (see :meth:`treemap.player.Player.resume`);
- a **select**, "Playlist": "None" and the playlists. "None" ends the playlist and keeps
  its current favourite playing;
- a **binary sensor**, "Controller": whether its WLED controller answers.

Topics (``base`` is ``mqtt.base_topic``, ``prefix`` ``mqtt.discovery_prefix``):

==========================================  ==============================================
``base/status``                             ``online``, or ``offline`` (the last will):
                                            every entity's availability
``base/<id>/state``                         the light's JSON state
``base/<id>/attributes``                    the effect, favourite, playlist, error, scan
``base/<id>/playlist``, ``base/<id>/online`` the select's and the sensor's state
``base/<id>/light/set``                     commands: ``{"state", "brightness"?, "effect"?}``
``base/<id>/playlist/set``                  commands: a playlist's name, or ``None``
``prefix/<component>/treemap_<id>/<object>/config``  discovery, all retained
==========================================  ==============================================

Nothing in the server calls in here. Once a second this looks at every device (what it
plays, whether it answers) and at the favourites and playlists, and publishes whatever
changed. So a change made on the server's page, a new favourite or a renamed device shows
in Home Assistant within a second, and HA keeps the same entities (their ``unique_id``
don't change). A device taken off the list has its discovery cleared, which removes it
from HA.

Effects and playlists are named in HA by their names; two with the same name get " (2)"
and so on after the second.
"""

from __future__ import annotations

import json
import logging
import socket
import threading
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from treemap import __version__
from treemap.api.http import HttpError
from treemap.config import MqttConfig

if TYPE_CHECKING:
    from treemap.api.app import Api, Device

log = logging.getLogger(__name__)

SYNC_S = 1.0  # how often devices are looked at for changes
NO_PLAYLIST = "None"


def unique_names(items: Iterable[dict[str, Any]], reserved: Iterable[str] = ()) -> dict[str, str]:
    """id → a name no other item (nor ``reserved``) has: "Snow", "Snow (2)", ..."""
    taken = set(reserved)
    out: dict[str, str] = {}
    for item in items:
        name, n = item["name"], 2
        while name in taken:
            name, n = f"{item['name']} ({n})", n + 1
        taken.add(name)
        out[item["id"]] = name
    return out


class HomeAssistant:
    """The bridge. ``client`` is a paho-mqtt client, made from ``cfg`` when not given
    (tests give a recorder)."""

    def __init__(self, api: Api, cfg: MqttConfig, url: str | None = None,
                 client: Any = None, sync_s: float = SYNC_S) -> None:
        self.api = api
        self.cfg = cfg
        self.url = url  # the server's page, for HA's "Visit device"
        self.base = cfg.base_topic
        self.status_topic = f"{self.base}/status"
        self._lock = threading.RLock()
        self._sent: dict[str, str] = {}  # retained topic → payload last published
        self._topics: dict[str, set[str]] = {}  # device id → its retained topics
        self._errors: dict[str, str] = {}  # device id → its last command's error
        self._connected = False
        self._stop = threading.Event()
        self._sync_s = sync_s
        self._own_client = client is None
        self.client = client if client is not None else self._make_client()
        self.client.on_connect = self._on_connect
        self.client.on_disconnect = self._on_disconnect
        self.client.on_message = self._on_message
        self._thread: threading.Thread | None = None

    def _make_client(self) -> Any:
        import paho.mqtt.client as mqtt

        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,
                             client_id=f"treemap-{socket.gethostname()}"[:64])
        if self.cfg.username:
            client.username_pw_set(self.cfg.username, self.cfg.secret)
        client.will_set(self.status_topic, "offline", qos=1, retain=True)
        client.reconnect_delay_set(1, 30)
        return client

    # -- running --------------------------------------------------------------------

    def start(self) -> HomeAssistant:
        if self._own_client:
            self.client.connect_async(self.cfg.host, self.cfg.port)
            self.client.loop_start()  # connects, and reconnects, on its own thread
        self._thread = threading.Thread(target=self._run, name="mqtt-sync", daemon=True)
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._connected:
            self.client.publish(self.status_topic, "offline", qos=1, retain=True)
        if self._own_client:
            self.client.disconnect()
            self.client.loop_stop()

    def _run(self) -> None:
        while not self._stop.wait(self._sync_s):
            try:
                self.sync()
            except Exception:  # keep going: the next second may work
                log.exception("Home Assistant: sync failed")

    def _on_connect(self, client: Any, userdata: Any, flags: Any, reason_code: Any,
                    properties: Any = None) -> None:
        if getattr(reason_code, "is_failure", False):
            log.warning("MQTT broker %s refused the connection: %s", self.cfg.host, reason_code)
            return
        log.info("connected to the MQTT broker %s", self.cfg.host)
        client.subscribe([(f"{self.base}/+/light/set", 1), (f"{self.base}/+/playlist/set", 1),
                          (f"{self.cfg.discovery_prefix}/status", 1)])
        with self._lock:
            self._connected = True
            self._sent.clear()  # the broker may have lost them: publish everything again
            client.publish(self.status_topic, "online", qos=1, retain=True)
            self.sync()

    def _on_disconnect(self, client: Any, userdata: Any, flags: Any = None,
                       reason_code: Any = None, properties: Any = None) -> None:
        with self._lock:
            if self._connected:
                log.warning("lost the MQTT broker %s (%s); reconnecting", self.cfg.host,
                            reason_code)
            self._connected = False

    # -- what's published -----------------------------------------------------------

    def sync(self) -> None:
        """Publish whatever changed since the last time, for every device."""
        with self._lock:
            if not self._connected:
                return
            library = self.api.library
            favourites = unique_names(library.favourites())
            playlists = unique_names(library.playlists(), reserved=[NO_PLAYLIST])
            with self.api._lock:
                devices = [d for d in self.api.devices.values() if d.api is not None]
            seen: set[str] = set()
            for device in devices:
                seen.add(device.record.id)
                self._sync_device(device, favourites, playlists)
            for dev_id in set(self._topics) - seen:  # taken off the list: out of HA too
                for topic in self._topics.pop(dev_id):
                    self._publish(topic, "")
                    self._sent.pop(topic, None)
                self._errors.pop(dev_id, None)

    def _sync_device(self, device: Device, favourites: dict[str, str],
                     playlists: dict[str, str]) -> None:
        rec, dev_api = device.record, device.api
        t = f"{self.base}/{rec.id}"
        node = f"treemap_{rec.id}"
        common = {
            "availability": [{"topic": self.status_topic}],
            "device": {
                "identifiers": [node],
                "name": rec.name,
                "manufacturer": "treemap",
                "model": "virtual WLED" if rec.virtual else "WLED",
                "sw_version": __version__,
                **({"configuration_url": self.url} if self.url else {}),
            },
            "origin": {"name": "treemap", "sw_version": __version__},
        }
        prefix = self.cfg.discovery_prefix
        published = {
            f"{prefix}/light/{node}/light/config": {
                **common,
                "name": None,  # the entity is the device itself
                "unique_id": f"{node}_light",
                "schema": "json",
                "command_topic": f"{t}/light/set",
                "state_topic": f"{t}/state",
                "json_attributes_topic": f"{t}/attributes",
                "supported_color_modes": ["brightness"],
                "brightness_scale": 255,
                "effect": True,
                "effect_list": list(favourites.values()),
                "icon": "mdi:pine-tree",
            },
            f"{prefix}/select/{node}/playlist/config": {
                **common,
                "name": "Playlist",
                "unique_id": f"{node}_playlist",
                "command_topic": f"{t}/playlist/set",
                "state_topic": f"{t}/playlist",
                "options": [NO_PLAYLIST, *playlists.values()],
                "icon": "mdi:playlist-play",
            },
            f"{prefix}/binary_sensor/{node}/online/config": {
                **common,
                "name": "Controller",
                "unique_id": f"{node}_online",
                "device_class": "connectivity",
                "entity_category": "diagnostic",
                "state_topic": f"{t}/online",
            },
        }
        st = dev_api.player.state()
        on = st["effect"] is not None
        pl = st["playlist"]
        favourite = favourites.get(st["favourite"]) if st["favourite"] else None
        published[f"{t}/state"] = {
            "state": "ON" if on else "OFF",
            "brightness": round(st["brightness"] * 255),
            "color_mode": "brightness",
            "effect": favourite if on else None,
        }
        published[f"{t}/attributes"] = {
            "effect": st["effect"],
            "favourite": favourite,
            "playlist": playlists.get(pl["id"], pl["name"]) if pl else None,
            "error": self._errors.get(rec.id) or st["error"],
            "scanning": dev_api.jobs.uses_leds,
        }
        published[f"{t}/playlist"] = playlists.get(pl["id"], NO_PLAYLIST) if pl else NO_PLAYLIST
        if device.alive is not None:
            published[f"{t}/online"] = "ON" if device.alive else "OFF"

        self._topics.setdefault(rec.id, set()).update(published)
        for topic, payload in published.items():
            text = payload if isinstance(payload, str) else json.dumps(payload, sort_keys=True)
            if self._sent.get(topic) != text:
                self._publish(topic, text)

    def _publish(self, topic: str, text: str) -> None:
        self.client.publish(topic, text, qos=1, retain=True)
        self._sent[topic] = text

    # -- commands -------------------------------------------------------------------

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        topic = msg.topic
        text = msg.payload.decode("utf-8", "replace")
        if topic == f"{self.cfg.discovery_prefix}/status":
            if text == "online":  # HA restarted: it wants the discovery again
                with self._lock:
                    self._sent.clear()
                    self.sync()
            return
        parts = topic.split("/")
        dev_id, what = parts[-3], "/".join(parts[-2:])
        with self.api._lock:
            device = self.api.devices.get(dev_id)
        if device is None or device.api is None:
            log.warning("Home Assistant: no device %s for %s", dev_id, topic)
            return
        try:
            if what == "light/set":
                self.light_command(device, text)
            elif what == "playlist/set":
                self.playlist_command(device, text)
            self._errors.pop(dev_id, None)
        except HttpError as e:
            log.warning("Home Assistant: %s on %s: %s", text, device.record.name, e.message)
            self._errors[dev_id] = e.message
        self.sync()

    def light_command(self, device: Device, text: str) -> None:
        """``{"state": "ON" | "OFF", "brightness"?: 0-255, "effect"?: name}``. Raises
        HttpError."""
        try:
            cmd = json.loads(text)
        except ValueError:
            cmd = {"state": text.strip().upper()}  # a plain ON / OFF
        if not isinstance(cmd, dict):
            raise HttpError(400, f"not a light command: {text!r}")
        dev_api = device.api
        if cmd.get("state") == "OFF":
            dev_api.turn_off()
            return
        if cmd.get("state") != "ON":
            raise HttpError(400, f"state must be ON or OFF, not {cmd.get('state')!r}")
        was_on = dev_api.player.state()["effect"] is not None
        if "brightness" in cmd:
            b = cmd["brightness"]
            dev_api.set_brightness(b / 255 if isinstance(b, (int, float))
                                   and not isinstance(b, bool) else b)
        if "effect" in cmd:
            names = unique_names(self.api.library.favourites())
            fav_id = next((i for i, n in names.items() if n == cmd["effect"]), None)
            if fav_id is None:
                raise HttpError(404, f"there's no favourite called {cmd['effect']!r}")
            dev_api.play_body({"favourite": fav_id})
        elif not was_on:
            dev_api.turn_on()

    def playlist_command(self, device: Device, name: str) -> None:
        """A playlist's name: play it. ``None``: end the playlist, keeping its current
        favourite playing. Raises HttpError."""
        dev_api = device.api
        if name == NO_PLAYLIST:
            st = dev_api.player.state()
            if st["playlist"] is None:
                return
            if st["favourite"]:
                dev_api.play_body({"favourite": st["favourite"]})
            else:
                dev_api.turn_off()
            return
        names = unique_names(self.api.library.playlists(), reserved=[NO_PLAYLIST])
        pl_id = next((i for i, n in names.items() if n == name), None)
        if pl_id is None:
            raise HttpError(404, f"there's no playlist called {name!r}")
        dev_api.play_body({"playlist": pl_id})
