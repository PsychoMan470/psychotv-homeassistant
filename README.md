<img src="custom_components/psychotv/brand/icon.png" alt="Psycho TV" width="96">

# Psycho TV for Home Assistant

Connects a TV that runs the Psycho TV launcher to Home Assistant. You set it up on screen: no YAML, no files to copy and no restart when you change something.

- **Home panel on the TV:** up to 12 of your devices, controlled with the remote.
- **Notifications over any app:** with a picture, buttons, and read aloud if you like.
- **Status texts** in the top bar of the TV.
- **Media player** in Home Assistant: what is playing, its cover, and the controls that work right now.
- **Sleep timer:** started on the TV or in Home Assistant.

It needs Home Assistant 2026.11 or newer, and a version of the Psycho TV app that shows a code under **Settings → Home Assistant**.

<!-- ha-marketplace:exclude-start -->
## Install

1. In Home Assistant, open the **Marketplace**.
2. Open its menu, select **Add from link** and enter `https://github.com/PsychoMan470/psychotv-homeassistant` as an integration.
3. Open **Psycho TV** in the list and install it.
4. Restart Home Assistant. This is only needed after installing or updating.
<!-- ha-marketplace:exclude-end -->

## Connect a TV

1. On the TV, open **Settings → Home Assistant**. It shows a code of 7 characters, for 5 minutes.
2. In Home Assistant, open **Settings → Devices & services**. The TV is there as discovered: select **Add**. If it isn't, use the button below or select **Add integration → Psycho TV**, and enter the address of the TV.
3. Enter the code.
4. Choose the devices for the Home panel.

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=psychotv)

Both have to be on the same home network. The TV must be able to open Home Assistant's own address there: check **Settings → System → Network → Home Assistant URL → Local network**. Use an address with numbers, like `http://192.0.2.10:8123`. Many TVs can't open names that end in `.local`.

**Home Assistant in Docker:** the container needs host networking (`network_mode: host`) to discover the TV. Without it, enter the address of the TV yourself, and set the local network address as above. The address Home Assistant finds by itself is then one inside Docker, which the TV can't open.

## Devices on the TV

Open **Settings → Devices & services → Psycho TV** and select **Configure** on the TV.

- **Devices:** up to 12, in the order you put them. Once you move devices on the TV itself, the TV keeps its own order. Climate, light, switch, fan, cover and helper switches can be controlled. Sensors and binary sensors are only shown. So is the temperature of a thermostat that keeps it between two values: the TV can turn it on and off, but not change the range.
- **This TV in Home Assistant:** optional. A media player of another integration that can turn this TV off, for example [Android TV Remote](https://www.home-assistant.io/integrations/androidtv_remote/). The launcher can't turn off a TV by itself, so without it the sleep timer only shows its message, and the media player has no button to turn the TV off.
- **Names and icons:** on the next page, for each device.
- **Buttons instead of the switch:** also there, for devices that are only on or off. See below.

Changes are on the TV within seconds.

### Buttons for a device

A device that is only on or off can have one or two buttons of your choice on the TV. They are there **while the device is on, instead of the switch**. While it is off, the TV shows the switch as usual, and that turns it on.

For example a PC, with a switch that wakes it (like [Wake on LAN](https://www.home-assistant.io/integrations/wake_on_lan/)) and shows if it is on:

1. Make sure Home Assistant can hibernate the PC and shut it down, with a button, a script or a scene for each.
2. Open **Configure** on the TV, and choose the switch of the PC under **Devices**.
3. On the next page, open the PC and turn on **Buttons instead of the switch**.
4. On the page after that, fill in the buttons:

| Field | Example |
| --- | --- |
| Button 1: text | `Hibernate` |
| Button 1: what it does | `button.office_pc_hibernate` |
| Button 2: text | `Shut down` |
| Button 2: what it does | `script.shut_down_office_pc` |
| Ask "Sure?" first | On |

The PC now has a switch on the TV while it is off, and the two buttons while it is on. To turn it off from the TV, use the buttons: the switch isn't shown then.

A text has at most 16 characters. The TV can only run what you chose here. To go back to the switch, turn off **Buttons instead of the switch**. This needs a version of the Psycho TV app that knows these buttons; an older one keeps showing the switch.

## Actions

### Show a notification: `psychotv.notify`

```yaml
action: psychotv.notify
data:
  device_id: 0123456789abcdef0123456789abcdef
  title: "Front door"
  message: "Someone is at the door"
  image_entity: camera.front_door
  duration: 20
  speak: true
  actions:
    - id: open_gate
      label: "Open the gate"
    - id: ignore
      label: "Ignore"
```

It is easiest to make this in the automation editor, where you choose the TV from a list.

| Field | |
| --- | --- |
| `device_id` | The TV, or a list of TVs. |
| `title`, `message` | At least one of them. Longer than 120 and 500 characters is cut. |
| `image_entity` | A camera or an image. The TV gets a snapshot of this moment. If there is none, the notification is shown without it. |
| `image` | Or the address of a picture. See below. |
| `duration` | 3 to 120 seconds, 10 if you don't say. |
| `speak` | Read the notification aloud. Reading aloud also has to be on in the settings of the TV. |
| `speak_text` | Read this text instead. |
| `actions` | At most two buttons, each with an `id` (32 characters) and a `label` (24). |

When the TV is off, nothing happens and your automation goes on.

A button fires the event `psychotv_action`:

```yaml
triggers:
  - trigger: event
    event_type: psychotv_action
    event_data:
      id: open_gate
actions:
  - action: cover.open_cover
    target:
      entity_id: cover.gate
```

The event also has the `device_id` of the TV.

**Where `image` may lead.** The TV fetches this address by itself and without a login. It has to start with `http://`, `https://` or `/local/` (the `www` folder of Home Assistant), without a user name and password in it, and it can't point to the TV itself. Other addresses on your network are allowed, since that is where cameras are.

For a camera of Home Assistant, use `image_entity`. The address of a camera in Home Assistant shows the camera live to anyone who knows it, so it is not sent over the network. The TV gets one snapshot, at a random address that works for 5 minutes and only at home.

There is also a plain notify entity, for `notify.send_message` with a title and a message.

### Set a status text: `psychotv.status`

```yaml
action: psychotv.status
data:
  device_id: 0123456789abcdef0123456789abcdef
  id: washer
  text: "Washer is done"
  level: warn
```

It stays in the top bar until you send the same `id` without a `text`, also when the TV or Home Assistant restarts. At most 4 at a time and 40 characters each. `level` is `ok`, `warn` or `alert`.

## Entities

| Entity | |
| --- | --- |
| Media player | What is playing, with the controls that work right now. *Off* when the screen is off. |
| Notification | Shows a title and a message. |
| Sleep timer | Set the minutes to start it, 0 to stop it. |
| Sleep timer end | When the TV turns off. |

The sleep timer runs in Home Assistant and goes on after a restart. A minute before the end, the TV shows a message. Turning off the TV yourself stops the timer.

## Moving over from the YAML file

Did you use the package file that the Psycho TV app made? Connect the TV first, then remove the file: the new connection replaces the old one on the TV right away.

1. Connect the TV and choose your devices, as above.
2. Delete the package file, and restart Home Assistant.
3. Change your own automations and dashboards:

| Before | Now |
| --- | --- |
| `script.psychotv_notify` | `psychotv.notify`, with the same fields and a `device_id` |
| `rest_command.psychotv_status` | `psychotv.status`, with the same fields and a `device_id` |
| `script.psychotv_media` | The actions of the media player, for example `media_player.media_pause` |
| `sensor.psychotv_now_playing`, `image.psychotv_now_playing` | The media player |
| `timer.psychotv_sleep` | The sleep timer entities |
| Event `psychotv_action` | The same event with the same `id` |

If you kept the token of the TV in `secrets.yaml`, you can delete it there.

## Security

- **What the code does:** while connecting, the TV and Home Assistant agree on a secret key. The code proves to both that no other device sits in between. The key itself never goes over the network.
- **What is signed:** every message and every answer. Without the key, nobody on your network can control your home through the TV, show things on the TV, or change, repeat or make up messages. The TV can only control the devices you chose, and only in the ways the panel offers.
- **What is not encrypted:** the messages. Someone who listens on your home network can read them: the names and states of the devices on the panel, notifications, the snapshots in them, and what is playing. Don't send things to the TV that nobody at home may see.
- **Where the key is kept:** in the settings of Home Assistant, like the passwords of other integrations, so it is also in Home Assistant's backups. Keep those private. The key is never in logs or in the diagnostics.

## When something doesn't work

- **The TV isn't discovered:** its Home Assistant screen has to be open. Discovery doesn't cross to another network or VLAN. Enter the address yourself.
- **"The TV doesn't answer" while connecting:** the TV only listens while it shows the code, or when it is connected already.
- **The TV works in Home Assistant, but nothing happens when you press something on the TV:** the TV can't open the address of Home Assistant. Check the local network address, see [Connect a TV](#connect-a-tv).
- **The TV has a new address:** Home Assistant follows it by itself when discovery works. Otherwise, open the menu of the TV and select **Reconfigure**.
- **Home Assistant asks for a new code:** the TV was disconnected on its own screen, or its app was installed again. Enter the new code there. Your devices stay as they were.

To report a problem, download the diagnostics from the menu of the TV and add them. They hold no keys, addresses, names or titles.

## Remove

1. Open **Settings → Devices & services → Psycho TV**, open the menu of the TV and select **Delete**. The TV is told, and forgets Home Assistant. Was the TV off? Then also disconnect on the TV, under **Settings → Home Assistant**.
2. To remove the integration too, open it in the Marketplace, select **Remove** in its menu and restart Home Assistant.

## Development

```bash
uv venv --python 3.14 && uv pip install -r requirements_test.txt
.venv/bin/pytest
.venv/bin/ruff check custom_components tests
.venv/bin/mypy custom_components/psychotv
```

The tests use a simulated TV with its own code for the signatures. [docs/protocol.md](docs/protocol.md) says how the TV and Home Assistant talk to each other.
