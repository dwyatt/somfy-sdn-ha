# Somfy SDN RS485 for Home Assistant

Direct RS485 control of Somfy SDN motors through an ESPHome serial proxy or USB-RS485 adapter. No UAI+ gateway needed.

Not to be confused with the UAI+-based *Somfy SDN* integration ([ajguerre1/ha-somfy](https://github.com/ajguerre1/ha-somfy)).

Controls Somfy motors on an **SDN (Somfy Digital Network, RS485)** bus from Home Assistant, such as the Sonesse 30 RS485. The custom integration `somfy_sdn_rs485` speaks the SDN protocol over a serial port. That port is usually an ESPHome **serial proxy** (an ESP32 with an RS485 transceiver that only passes bytes through), but a USB-RS485 adapter works too.

```
Home Assistant ──(ESPHome native API, encrypted)──> ESP32-S3-RS485-CAN ──RS485 4800 8O1──> Somfy power panel ──> SDN motors
  somfy_sdn_rs485 integration                                serial_proxy (pass-through)
```

Each motor becomes a cover with precise positioning in encoder pulses, plus its stored **intermediate positions (IP 1–16)**, limits, speed, label and direction. **Preset groups** move several motors to the same IP at once. Each motor goes to its own stored position for that IP, so a group preset can be a whole scene.

The worked example throughout is **projector screen masking**: four Sonesse 30 RS485 motors drive the top, bottom, left and right masking panels, and a "Screen Masking" preset group switches between aspect ratios. See [Example: projector screen masking](#example-projector-screen-masking).

This is an unofficial project, not affiliated with or endorsed by Somfy.

## What you get in Home Assistant

Positions are measured in **encoder pulses from the up limit**. The up limit is always 0 and the count increases downward to the down limit. The motor's percentage is the same scale, with the down limit as 100 %.

Each motor is a device named the way you named it during setup (below, `<motor>` is that name, e.g. `cover.living_room_left`):

| Entity | What it does |
|---|---|
| `cover.<motor>` | Open (up limit), close (down limit), stop, and set position (%). Attributes: `sdn_address`, `position_pulses`, `up_limit_pulses`, `down_limit_pulses`, `stored_ips` (every IP set in the motor, in % and pulses), `intermediate_position`, `last_stop_cause`. |
| `number.<motor>_position_pulses` | Current position in pulses. Typing a value moves the shade to exactly that count. |
| `number.<motor>_jog_step` | Step size in pulses for the jog buttons (default 50; remembered across restarts). |
| `button.<motor>_jog_up` / `_jog_down` | Move that shade by one jog step. |
| Configuration: Identify, Rolling speed, Slow speed, Motor label, Motor direction | See [Motor settings](#motor-settings). |

Each preset group is a device too:

| Entity | What it does |
|---|---|
| `select.<group>_preset` | Pick a preset and every motor in the group moves to that IP. Shows the active preset when every motor in the group reports it is stopped on the same IP. Attributes: `intermediate_position`, `motors`. |

And on the controller: `button.<entry>_stop_all` stops every motor.

### Actions

Most actions target one or more **covers**. `save_preset` targets a group's **Preset select**.

| Action | Fields | Notes |
|---|---|---|
| `somfy_sdn_rs485.move_to_pulses` | `pulses` | Absolute move to a pulse count (0 … down limit). |
| `somfy_sdn_rs485.jog` | `pulses` (signed) | Relative move: **positive = down**, negative = up. Stops at the limits. The motor refuses jogs below 10 pulses, so smaller ones are sent as an absolute move to the current position ± `pulses`. |
| `somfy_sdn_rs485.move_to_ip` | `ip` 1–16 | Move to one stored IP. |
| `somfy_sdn_rs485.set_ip` | `ip`, `mode`, `value` | `mode`: `current_position`, `percent` (value 0–100), `pulses` (value), or `delete` (`ip: 0` deletes all IPs). |
| `somfy_sdn_rs485.save_preset` | `preset` *or* `ip` | Stores the current position of **every motor in the group** as that preset's IP. |
| `somfy_sdn_rs485.set_limit` | `limit` (up/down) | Sets that limit at the motor's current position. Move there first (`limit_jog` can go past a limit). |
| `somfy_sdn_rs485.limit_jog` | `pulses` (signed) | Adjustment jog that **can move past the current limits**, for setting them. At least 10 pulses: the motor's minimum, and there is no absolute-move substitute past a limit. |
| `somfy_sdn_rs485.read_settings` | | Re-reads limits, stored IPs, speeds, direction and label. This also happens automatically at startup and after every change. |

Changing IPs or limits is only available as actions, not as dashboard controls, so a stray tap can't change them.

Positions are polled every 30 s while idle, and every second while anything is moving and for 45 s after a command.

## Requirements

- Home Assistant **2026.5 or newer**. Serial proxy support and the serial port picker arrived in 2026.5. Tested against 2026.10.
- For an ESPHome serial proxy: ESPHome **2026.5 or newer** with the `serial_proxy` component.

## 1. Wiring

These notes are for a Waveshare ESP32-S3-RS485-CAN on a Somfy power panel. Other RS485 boards and adapters work the same way.

- Connect the Waveshare's **RS485 A+ / B−** screw terminals to the SDN data pair of one of the power panel's **motor ports**. Check the panel's documentation for which RJ45 pins carry SDN+ and SDN−.
- **Don't use the bus-power input** (the port fed by a PoE injector). Its data pins don't reach the motor bus, so frames sent there never arrive and discovery finds nothing.
- Swapped A/B is another common reason motors don't answer. If discovery finds nothing on a motor port, swap them.
- Power the Waveshare from its 7–36 V terminal. The RS485 side is isolated on the board.
- Somfy power panels typically handle bus termination themselves. Don't add another terminator unless the panel's end-of-line indicator says the bus needs one.

## 2. Flash the ESP32

1. In ESPHome Device Builder, create a device and paste [`esphome/somfy-sdn.yaml`](esphome/somfy-sdn.yaml) into it. Rename it if you like; nothing depends on the name.
2. Add `wifi_ssid`, `wifi_password`, `somfy_sdn_api_key` and `somfy_sdn_ota_password` to your ESPHome secrets. You can generate the API key on the ESPHome encryption-key page.
3. Install the firmware over USB-C, then adopt the device in Home Assistant through the ESPHome integration.
4. Go to **Settings → Connectivity → Serial**. A port named **Somfy SDN** should appear under *Serial proxies*.

The board's RS485 transceiver doesn't switch direction by itself. Its DE/RE pins are on the `RS485_EN` net, which goes to GPIO21, so the YAML sets `flow_control_pin: GPIO21` and the UART drives it in RS485 half-duplex mode. Without that line the ESP logs its writes, but nothing reaches the bus.

To see every byte the ESP sends and receives, uncomment the `debug:` block under `uart:` and reflash.

## 3. (Optional) Bench test first

`tools/sdn_cli.py` talks to the motors directly through the proxy. It uses the integration's own protocol code (`custom_components/somfy_sdn_rs485/pysomfysdn/`) without needing Home Assistant. It needs exclusive use of the port, so disable the `somfy_sdn_rs485` integration while you run it.

### Set up a virtual environment

Install the CLI's one dependency, `serialx`, into a virtual environment in the repository root, not into your system Python. Run these from the repository root. `.venv/` is already in `.gitignore`.

macOS / Linux:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install "serialx[esphome]"
```

Windows (PowerShell):

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install "serialx[esphome]"
```

If PowerShell refuses to run `Activate.ps1` because scripts are disabled, allow local scripts for your user once with `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`, or skip activation and call the venv's interpreter directly: `.\.venv\Scripts\python.exe tools\sdn_cli.py ...`.

While the venv is active your prompt starts with `(.venv)` and `python` runs the venv's interpreter. Run `deactivate` when you're done. In a new terminal, activate it again (`source .venv/bin/activate` or `.\.venv\Scripts\Activate.ps1`) before using the CLI; there's no need to reinstall.

`--simulate` runs against simulated motors (`pysomfysdn/testing.py`), so you can try the commands below with no hardware attached.

### Run the CLI

With the venv active:

```bash
URL='esphome://somfy-sdn.local:6053/?port_name=Somfy+SDN&key=<your API encryption key>'

python3 tools/sdn_cli.py "$URL" discover            # every motor address + label
python3 tools/sdn_cli.py "$URL" sniff 10            # listen only, print raw bytes + frames
python3 tools/sdn_cli.py "$URL" ips 0B.11.01        # IP1-IP16 in % and pulses
python3 tools/sdn_cli.py "$URL" limits 0B.11.01
python3 tools/sdn_cli.py "$URL" shell 0B.11.01      # interactive session on one motor
python3 tools/sdn_cli.py --simulate x shell 0B.11.01  # same, against simulated motors
python3 tools/sdn_cli.py --help                      # full command list
```

On **Windows** (PowerShell), the same commands use `python` (or `py`) and a PowerShell variable:

```powershell
$URL = 'esphome://somfy-sdn.local:6053/?port_name=Somfy+SDN&key=<your API encryption key>'

python tools\sdn_cli.py $URL discover
python tools\sdn_cli.py $URL shell 0B.11.01
python tools\sdn_cli.py --simulate x shell 0B.11.01
```

Keep the URL in single quotes so the shell doesn't expand anything in the key. If `somfy-sdn.local` doesn't resolve, use the device's IP address instead. With a USB-RS485 adapter instead of the proxy, pass its port name (`COM3`, `/dev/ttyUSB0`, …) in place of the URL.

The API key is base64 and may contain `+`, `/` or `=`. The CLI percent-encodes it for you; if you build an `esphome://` URL for another tool, write `+` as `%2B`, otherwise it is read as a space.

The **shell** keeps one connection open, waits for each move to finish and then prints the position. That makes it the quickest way to fine-tune a shade:

```
sdn> pulses 1500           absolute move
sdn> jog down 25           relative move (stops at the limits)
sdn> jog up 5              under 10 pulses: done as an absolute move
sdn> set-ip 2 --current    store here as IP2
sdn> set-ip 3 --pulses 1777
sdn> delete-ip 6
sdn> limit-jog down 40     move past the current down limit (10 pulses minimum)
sdn> set-limit down        set the down limit here (limits are always set at the current position)
sdn> limits
sdn> ips
sdn> q
```

`delete-limits ADDR --yes` clears both limits and every IP (CLI only).

### Motor settings and groups in the CLI

`info`, `wink`, `set-label`, `speed`, `direction` and the SDN group commands have been confirmed on Sonesse 30 motors. They use messages from the [`ccutrer/somfy_sdn`](https://github.com/ccutrer/somfy_sdn) library. On other motor models, a `NACK: unknown message` reply means the motor doesn't support that command.

```bash
python3 tools/sdn_cli.py "$URL" info 0B.11.01               # firmware versions and serial number
python3 tools/sdn_cli.py "$URL" wink 0B.11.01               # short jog to identify the motor
python3 tools/sdn_cli.py "$URL" set-label 0B.11.01 "Top"    # up to 16 ASCII characters
python3 tools/sdn_cli.py "$URL" speed 0B.11.01              # show rolling and slow speed
python3 tools/sdn_cli.py "$URL" speed 0B.11.01 --speed 20   # rolling speed, both directions
python3 tools/sdn_cli.py "$URL" speed 0B.11.01 --slow 10    # change only the speeds given
python3 tools/sdn_cli.py "$URL" direction 0B.11.01          # standard or reversed
python3 tools/sdn_cli.py "$URL" groups 0B.11.01             # SDN group addresses in slots 1-16
python3 tools/sdn_cli.py "$URL" set-group 0B.11.01 1 01.01.20   # or "none" to clear the slot
python3 tools/sdn_cli.py "$URL" clear-groups 0B.11.01 --yes # empty all 16 slots (keypad groups too)
python3 tools/sdn_cli.py "$URL" group-ip 01.01.20 2         # every motor in the SDN group to IP2
python3 tools/sdn_cli.py "$URL" group-stop 01.01.20
```

- SDN groups are stored in the motors and are separate from the integration's preset groups (though an *SDN group* preset group uses one). Their addresses have the form `01.01.xx`. A group command is sent with the group address as the frame's source and `00.00.00` as its destination, as SDN requires. It reaches only the motors in that group and gets no acknowledgement, so check positions with `status` afterwards.
- The Sonesse 30 has one rolling speed for both directions, plus a separate slow speed. The protocol has separate up and down speed fields, but the motor uses the up value for both directions and ignores the down value.
- `direction ... reversed --yes` changes which way the motor turns. It keeps the speeds, limits and IPs, but swaps the up and down limits and mirrors each IP across the travel. For example, with limits 0/1000, an IP at 750 pulses becomes 250. The CLI asks for `--yes` and prints the limits and IPs afterwards.
- `clear-groups` empties every slot, including ones set by Home Assistant's *SDN group* presets. Saving such a preset group again writes its address back; switch the group to *Unicast* to remove it for good.
- All of these except `group-ip` and `group-stop` also work in the `shell`.

## 4. Install the integration

Copy `custom_components/somfy_sdn_rs485` into `/config/custom_components/`, or add this repository to the Marketplace (HACS) as a custom repository. Then restart Home Assistant.

### Beta versions (HACS)

Beta builds are published from the `develop` branch as GitHub **pre-releases** (tags like `v0.4.0b1`). HACS offers them only after you opt in for this repository:

1. **Settings → Devices & services → Entities**. Search for "Somfy SDN RS485" and find its **Pre-release** switch. HACS creates it disabled, so enable the entity first.
2. Turn the switch on. HACS's update entity for this repository now offers the newest beta. Install it from **Settings → Updates**, then restart Home Assistant.

Turn the switch off to go back to stable releases only.

#### Getting a new release right away

HACS checks custom repositories for new releases every few hours. To pick one up immediately:

1. Make sure the release exists: the tag is pushed (`git push origin v0.6.0b3`, for example) and [the release workflow](.github/workflows/release.yml) has finished. HACS installs GitHub releases, not plain commits.
2. In **HACS**, open *Somfy SDN RS485*, then **⋮ → Update information**. Or run the action `homeassistant.update_entity` on the repository's HACS update entity (search "Somfy SDN RS485" under **Settings → Devices & services → Entities** for its exact ID).
3. Install the update from **Settings → Updates** (betas appear only with the **Pre-release** switch on), then **restart Home Assistant**: a custom integration's code loads only at startup.

If it still doesn't appear, check the repository's **Releases** page on GitHub (the release may still be building), wait a minute, and run **Update information** again.

To cut a release, set `version` in `manifest.json` (e.g. `0.4.0b1` for a beta, `0.4.0` for stable), commit, then tag and push (`git tag v0.4.0b1 && git push origin v0.4.0b1`). [The release workflow](.github/workflows/release.yml) checks that the tag matches the manifest and creates the GitHub release. Tags ending in `aN`, `bN` or `rcN` are marked pre-release.

### Set up

**Settings → Devices & services → Add integration → Somfy SDN RS485**

1. **Serial port**: pick *Somfy SDN* under *Serial proxies* (or your USB-RS485 adapter). Home Assistant broadcasts a discovery request on the bus.
2. **Choose motors**: every motor that answered is selected. Deselect any you don't want, or type an address from a motor label (`AA.BB.CC`) for one that didn't answer.
3. **Name the motors**: each name defaults to the label stored in the motor. The name becomes the device name and the basis of its entity IDs, so pick something you'd like to see in automations: `Masking Top`, `Living Room Left`, and so on. You can also [write labels to the motors](#motor-settings) first, from Home Assistant or the CLI.

Setup creates one preset group, **All motors**, with placeholder presets. Edit it or add more as described next.

### Preset groups

A preset group is a set of motors that move to the same intermediate position together. Each group has its own device and **Preset** select. On the integration's page (**Settings → Devices & services → Somfy SDN RS485**), use **Add preset group**, or the **gear icon** on a group's row to edit it (motors, name, presets and start mode) without recreating the group:

- **Name**: the group's device name. A new group's select is `select.<name>_preset`.
- **Motors**: the motors in the group. A motor can be in any number of groups.
- **Presets**: one per line, as `IP index: name`, for example `2: Scope 2.39:1`. The index is the IP (1–16) stored in each motor. Each motor needs that IP set, at whatever position suits that motor. Several IPs may share a position on a motor (a panel that doesn't move between two presets). The **Preset** select shows a preset when every motor in the group is within 2 pulses of that preset's stored position; if several presets match, it shows the one last selected. While the group moves to a preset selected here, the select shows that preset; if the move is stopped or a motor ends up elsewhere, it shows *unknown*. (A motor itself reports only the lowest IP at a shared position, which is what its cover's `intermediate_position` shows.)
- **Preset start mode**:
  - *Unicast* (default) commands each motor in turn and reports a refusal, for example an IP that isn't set.
  - *SDN group* starts only the group's motors at exactly the same moment. When you save the group, Home Assistant picks an unused SDN group address (`01.01.xx`) and writes it into a free group slot of each member (and removes it from motors you take out of the group). Selecting a preset then sends one frame to that address. Each motor has 16 group slots; saving fails if a member has none free.
  - *Broadcast* sends one frame so all motors start at exactly the same moment, but every SDN motor on the bus responds. So Broadcast is only available for a group that contains every motor.

  Motors don't acknowledge a group or broadcast frame, so half a second later Home Assistant checks each motor. A motor that is running, or was already at that IP, acted on the frame. Any other motor is sent the command directly, so it still moves (slightly late) and a refusal, such as an IP that isn't set, is reported as in Unicast. Each resend is logged as a warning. If one motor keeps needing it in an SDN group, re-save the group to rewrite that motor's group address. The **Stop all** button is checked the same way when it uses broadcast.

Deleting a group removes its device and select. The motors and their stored IPs aren't touched. An *SDN group*'s address stays in the motors' group slots (nothing sends to it, and new groups won't reuse it); to free the slot, switch the group to *Unicast* before deleting it, or clear it with the CLI's `set-group` command.

**Integration options** (**Configure**) only hold the idle polling interval.

### Rediscovering motors

To rescan the bus after adding or replacing a motor, or to rename one:
**Settings → Devices & services → Somfy SDN RS485 → ⋮ → Reconfigure**.

- It searches the bus again and lists every motor that answered. A motor that is configured but didn't answer is listed as *not answering* and stays selected unless you deselect it.
- Then name the motors again; the current names are pre-filled. Submit, and the integration reloads. Preset groups and options are kept.
- Renaming a motor renames its device. Its entity IDs stay the same, so automations keep working; rename them in the entity settings if you want them to match.
- A deselected motor's device and entities are removed. Preset groups ignore it, and it drops out of a group's stored list the next time that group is saved.
- The scan goes through the integration's own connection, so you don't need to disable it first.

### Building a preset from Home Assistant

1. Move each shade into place: select the nearest existing preset, then adjust each motor with its jog buttons (set the jog step first), the *Position (pulses)* box, or `somfy_sdn_rs485.jog` / `somfy_sdn_rs485.move_to_pulses`.
2. Store every motor's position in the group at once:

   ```yaml
   action: somfy_sdn_rs485.save_preset
   target:
     entity_id: select.screen_masking_preset
   data:
     preset: Scope 2.39:1
   ```

   For a new preset, first add a line for it to the group's presets (for example `5: Flat 1.85:1`), then save it with `ip: 5`.
3. Each cover's `stored_ips` attribute updates right away.

To change one motor's position for a preset only, move that shade and use `somfy_sdn_rs485.set_ip` with `mode: current_position`. You can also store a pulse count directly with `mode: pulses`, for example to copy the left shade's value to the right shade for a symmetric mask.

### Adjusting limits

The jog buttons, `jog` and `move_to_pulses` all stay inside the current limits. To extend a limit, use `limit_jog`:

```yaml
# Extend the bottom shade's down limit by 40 pulses
- action: cover.close_cover            # go to the current down limit
  target: { entity_id: cover.masking_bottom }
# ...wait for it to stop, then:
- action: somfy_sdn_rs485.limit_jog          # 40 pulses further down, past the limit
  target: { entity_id: cover.masking_bottom }
  data: { pulses: 40 }
- action: somfy_sdn_rs485.set_limit
  target: { entity_id: cover.masking_bottom }
  data: { limit: down }
```

To bring a limit in, move inside it (for example `move_to_pulses` with `pulses: 2950`), wait for it to stop, then call `set_limit`. Limits are always set at the motor's current position: the Sonesse 30 refuses a limit given as a pulse count (`NACK: busy`), so neither the service nor the CLI offers that.

Be careful with limits:

- **The up limit is the 0-pulse reference.** Moving it re-references every pulse position. Check `stored_ips` afterwards and re-save any presets that moved.
- `limit_jog` ignores the limits, so use small steps and watch the shade. Running a shade into its end stops or off the fabric can damage it.
- Somfy documents setting a limit at the current position and setting the down limit as a pulse count. It doesn't say whether the motor clips existing IPs that end up outside a new limit, so re-check IPs after shrinking a limit.

### Motor settings

Each motor's device page has these under **Configuration**:

- **Identify**: the motor gives a short jog so you can see which shade it is.
- **Rolling speed** and **Slow speed**: stored in the motor. On the Sonesse 30, one rolling speed covers both directions. The controls accept 1–255; the motor refuses values it doesn't support, and Home Assistant shows that as an error.
- **Motor label**: up to 16 ASCII characters, stored in the motor. Discovery shows it, and setup uses it as the default motor name.
- **Motor direction**: disabled by default. Enable the entity only if a motor was installed the wrong way round. Reversing keeps the speeds, limits and IPs, but swaps the up and down limits and mirrors each IP across the travel (with limits 0/1000, an IP at 750 pulses becomes 250). Presets stay at the same physical positions; only their pulse values change.

The device page also shows each motor's firmware version and serial number, read from the motor at startup.

## Example: projector screen masking

Four Sonesse 30 RS485 motors drive the masking panels around a projector screen. Each panel's position for every aspect ratio is stored in its motor as an IP. In Home Assistant:

1. Set up the integration and name the motors `Masking Top`, `Masking Bottom`, `Masking Left` and `Masking Right`. That gives `cover.masking_top` and so on.
2. Rename the **All motors** group to `Screen Masking` (or delete it and add a new one). Give it all four motors and the aspect ratios as presets:

   ```
   1: Full 16:9
   2: Scope 2.39:1
   3: Flat 1.85:1
   4: Academy 4:3
   ```

   Only the masking motors are on this bus, so *Broadcast* start mode is a good fit: all four panels start moving together.
3. Store each panel's position for each preset, as in [Building a preset](#building-a-preset-from-home-assistant).

Then switch masking from an automation:

```yaml
automation:
  - alias: Scope masking when a scope film starts
    triggers:
      - trigger: state
        entity_id: sensor.projector_aspect_ratio
        to: "2.39"
    actions:
      - action: select.select_option
        target:
          entity_id: select.screen_masking_preset
        data:
          option: Scope 2.39:1
```

## Troubleshooting

| Symptom | Check |
|---|---|
| Port not listed in HA | The ESPHome device must be online and added to HA. The port only shows while it's connected. |
| `cannot_connect` in setup | Another integration or `sdn_cli.py` holds the port (one subscriber at a time). |
| Discovery finds 0 motors | 1. Make sure the RS485 lead is on a **motor port**, not the bus-power/PoE-injector port. 2. Make sure the YAML has `flow_control_pin: GPIO21`. 3. Swap A/B and confirm the panel is powered. 4. Run `sdn_cli.py -v ... discover`: `RX raw` lines with no decoded frames mean bytes are arriving but are garbled (check baud/parity/polarity). No `RX raw` lines at all mean nothing is coming back. |
| Not sure whether frames reach the bus | Connect a USB-RS485 adapter (4800 8O1) and run `sdn_cli.py COM3 sniff` (`/dev/ttyUSB0` on Linux) while the ESP runs `discover`. Wire it straight to the Waveshare's A/B first: if bytes show there but not on a panel port, the panel wiring or port is at fault; if not even there, the board config is. `sniff` never transmits, so it can share the bus with the ESP. |
| One cover is *unavailable* | That motor isn't answering: check its address and its port on the panel. |
| Preset shows *unknown* | The group's motors aren't all parked on the same IP. The preset only shows once every motor in the group reports it is stopped on that IP. |
| Error "NACK: data out of range" | That IP isn't set in that motor, a pulse/percent value is outside the limits, or a raw jog/limit-jog was below the motor's 10-pulse minimum. The integration and CLI work around small jogs, but raw frames from other tools don't. |
| Rejected with an unknown NACK code | The motor may be network-locked (for example by a keypad or another controller with a lock); limits and moves are refused while it is locked. |

Enable debug logging to see every frame:

```yaml
logger:
  logs:
    custom_components.somfy_sdn_rs485: debug
```

## Protocol notes

The protocol code lives in [`custom_components/somfy_sdn_rs485/pysomfysdn/`](custom_components/somfy_sdn_rs485/pysomfysdn/) and has no Home Assistant imports:

- `protocol.py`: frame encoding and decoding, message IDs, payload helpers and parsers (no I/O).
- `bus.py`: `SdnBus`, an async bus master over any [`serialx`](https://pypi.org/project/serialx/) URL. It handles request/reply matching, ACK/NACK, retries, message spacing and resynchronising after garbage on the line.
- `testing.py`: an in-memory simulation of Sonesse 30 RS485 motors, for the tests and `--simulate`.
- `cli.py`: the bench tool behind `tools/sdn_cli.py`.

To use it from another Python script, load it the way [`tools/sdn_cli.py`](tools/sdn_cli.py) does, as a top-level `pysomfysdn` package. Importing it through the integration would pull in Home Assistant.

- 4800 baud, 8 data bits, odd parity, 1 stop bit, half duplex. The integration leaves at least 100 ms between messages, as the Sonesse 30 RS485 instructions require.
- Frame: `MSG LEN NODE_TYPE SRC[3] DEST[3] DATA… CHECKSUM[2]`. `LEN` is the total length, and bit 7 requests an ACK.
- Every byte except the checksum is inverted on the wire. Addresses and 16-bit values go LSB first. The checksum is the big-endian 16-bit sum of the inverted bytes.
- Messages used:

  | Message | ID | Payload |
  |---|---|---|
  | `CTRL_MOVETO` | 0x03 | function (00 down limit, 01 up limit, 02 IP, 03 pulses, 04 %), value u16, 00 |
  | `CTRL_MOVEOF` | 0x04 | function (00/01 next IP down/up, 02/03 jog down/up pulses), value u16, 00. Sonesse 30: jogs below 10 pulses are refused |
  | `CTRL_STOP` | 0x02 | 00 |
  | `CTRL_WINK` | 0x05 | – |
  | `SET_MOTOR_IP` | 0x15 | function (00 delete, 01 current, 02 pulses, 03 %), index (1–16; 0 = all for delete), value u16 |
  | `SET_MOTOR_LIMITS` | 0x11 | function (00 delete both, 01 current, 02 pulses, 05 jog pulses), target/direction (00 down, 01 up), value u16 |
  | `GET/POST_MOTOR_LIMITS` | 0x21/0x31 | up u16, down u16 |
  | `GET/POST_MOTOR_IP` | 0x25/0x35 | index, pulses u16, % (FF = not set) |
  | `GET/POST_MOTOR_POSITION` | 0x0C/0x0D | pulses u16, %, –, IP |
  | `GET/POST_MOTOR_STATUS` | 0x0E/0x0F | status, direction, source, cause |
  | `SET/GET/POST_MOTOR_ROLLING_SPEED` | 0x13/0x23/0x33 | up, down, slow (1 byte each; POST adds 3 unused bytes). Sonesse 30: up sets both directions, down is ignored |
  | `SET/GET/POST_MOTOR_DIRECTION` | 0x12/0x22/0x32 | 00 standard, 01 reversed. Sonesse 30: reversing swaps the limits and mirrors IPs (new = down − old) |
  | `GET_NODE_ADDR` → `POST_NODE_ADDR` | 0x40 → 0x60 | |
  | `GET/POST_NODE_LABEL`, `SET_NODE_LABEL` | 0x45/0x65, 0x55 | 16 chars, space-padded |
  | `GET/POST_NODE_APP_VERSION` | 0x74/0x75 | reference u24, index letter, index number, profile |
  | `GET/POST_NODE_STACK_VERSION` | 0x70/0x71 | same as app version |
  | `GET/POST_NODE_SERIAL_NUMBER` | 0x4C/0x6C | ASCII |
  | `SET/GET/POST_GROUP_ADDR` | 0x51/0x41/0x61 | slot (0–15 on the wire), group address `01.01.xx` LSB first (00.00.00 = empty). Used by the CLI and the *SDN group* preset mode |
  | Group control (any `CTRL_*`) | | header src = group address `01.01.xx`, dest = `00.00.00`, no ACK requested. Motors ignore a group address in dest |
  | `ACK` / `NACK` | 0x7F / 0x6F | NACK: error code |

Sources: Somfy *SDN Integration Guide* (DOC155888), the *Sonesse 30 RS485 Installation Instructions* (ref. 5057808: SET_MOTOR_LIMITS / SET_MOTOR_IP / CTRL_MOVEOF function tables, up limit = 0 pulses, 100 ms message spacing), and the open-source [`ccutrer/somfy_sdn`](https://github.com/ccutrer/somfy_sdn) library. Its `lib/sdn/message/*.rb` files are the only source for the speed, direction, label-write, version, serial and group messages. The Sonesse 30 notes come from testing on real motors.

## Development

The Home Assistant tests need Python 3.14, the version current Home Assistant requires, on Linux or macOS. Home Assistant's test harness doesn't run on Windows.

```bash
pip install pytest pytest-asyncio pytest-homeassistant-custom-component serialx aiousbwatcher
pytest   # protocol payloads, bus timing/retries, and full HA config-flow, entity and action tests against simulated motors
```

CI runs them on every push and pull request.

The brand icons are generated by `tools/make_icon.py` (needs Pillow).

## License

[MIT](LICENSE) © 2026 Devin Wyatt
