"""Home Assistant over MQTT: discovery, state, and HA's commands, with a client that
records what it publishes instead of a broker."""

from __future__ import annotations

import json
from types import SimpleNamespace

from tests.test_api import call, serve  # noqa: F401  (serve is a fixture)
from treemap.config import MqttConfig
from treemap.mqtt import HomeAssistant


class FakeClient:
    def __init__(self) -> None:
        self.retained: dict[str, str] = {}

    def subscribe(self, topics) -> None:
        pass

    def publish(self, topic, payload, qos=0, retain=False) -> None:
        self.retained[topic] = payload

    def json(self, topic):
        return json.loads(self.retained[topic])


def connect(serve) -> tuple[HomeAssistant, FakeClient]:  # noqa: F811
    """A bridge for the latest server ``serve`` started, connected to a fake broker."""
    client = FakeClient()
    ha = HomeAssistant(serve.servers[-1][1], MqttConfig(host="broker"), client=client)
    ha._on_connect(client, None, None, SimpleNamespace(is_failure=False))
    return ha, client


def command(ha, client, dev_id, what, payload) -> None:
    ha._on_message(client, None, SimpleNamespace(
        topic=f"treemap/{dev_id}/{what}/set", payload=payload.encode()))


def test_discovery_follows_favourites_and_playlists(serve):  # noqa: F811
    dev, base = serve(engine={"crossfade": 0})
    root = base.rsplit("/devices/", 1)[0]
    ha, client = connect(serve)
    node = f"treemap_{dev.record.id}"
    light = client.json(f"homeassistant/light/{node}/light/config")
    assert light["effect_list"] == [] and light["unique_id"] == f"{node}_light"
    assert light["availability"] == [{"topic": "treemap/status"}]
    assert client.retained["treemap/status"] == "online"

    fav = call(root + "/favourites", {"name": "Snow", "effect": "rainbow", "params": {}})[2]
    call(root + "/favourites", {"name": "Snow", "effect": "solid", "params": {}})
    call(root + "/playlists", {"name": "Evening", "items": [{"favourite": fav["id"]}]})
    ha.sync()
    light = client.json(f"homeassistant/light/{node}/light/config")
    assert light["effect_list"] == ["Snow", "Snow (2)"]
    select = client.json(f"homeassistant/select/{node}/playlist/config")
    assert select["options"] == ["None", "Evening"]

    # Taken off the server's list: out of Home Assistant too.
    assert call(base, method="DELETE")[0] == 200
    ha.sync()
    assert client.retained[f"homeassistant/light/{node}/light/config"] == ""


def test_commands_and_state(serve):  # noqa: F811
    dev, base = serve(engine={"crossfade": 0})
    root = base.rsplit("/devices/", 1)[0]
    ha, client = connect(serve)
    dev_id = dev.record.id
    state = lambda: client.json(f"treemap/{dev_id}/state")  # noqa: E731

    # ON with nothing to play: an error in the attributes, the lights stay off.
    command(ha, client, dev_id, "light", '{"state": "ON"}')
    assert state()["state"] == "OFF"
    assert "no favourites" in client.json(f"treemap/{dev_id}/attributes")["error"]

    red = call(root + "/favourites", {"name": "Red", "effect": "solid", "params": {}})[2]
    call(root + "/favourites", {"name": "Bow", "effect": "rainbow", "params": {}})
    command(ha, client, dev_id, "light", '{"state": "ON", "effect": "Bow", "brightness": 51}')
    assert state() == {"state": "ON", "effect": "Bow", "brightness": 51, "color_mode": "brightness"}
    assert client.json(f"treemap/{dev_id}/attributes")["error"] is None

    command(ha, client, dev_id, "light", '{"state": "OFF"}')
    assert state()["state"] == "OFF" and not dev.output.frame.any()
    command(ha, client, dev_id, "light", '{"state": "ON"}')  # resumes the last one
    assert state()["effect"] == "Bow"

    # A change on the server's page shows on the next sync.
    call(base + "/play", {"favourite": red["id"]})
    ha.sync()
    assert state()["effect"] == "Red"

    # The favourite it would resume is deleted: ON plays the first favourite.
    command(ha, client, dev_id, "light", '{"state": "OFF"}')
    call(root + f"/favourites/{red['id']}", method="DELETE")
    command(ha, client, dev_id, "light", '{"state": "ON"}')
    assert state()["effect"] == "Bow"
