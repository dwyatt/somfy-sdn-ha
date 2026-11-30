# Somfy SDN Screen Masking for Home Assistant

Controls four Somfy Sonesse 30 RS485 masking motors from Home Assistant. A Waveshare ESP32-S3-RS485-CAN running ESPHome acts as a **serial proxy**: it passes RS485 bytes through and does no protocol work. The Home Assistant custom integration `somfy_sdn` speaks the Somfy Digital Network (SDN) protocol over that proxied port.

```
Home Assistant ──(ESPHome native API, encrypted)──> ESP32-S3-RS485-CAN ──RS485 4800 8O1──> Somfy power panel ──> 4 × Sonesse 30 RS485
  somfy_sdn integration                                serial_proxy (pass-through)
```

The aspect-ratio positions are stored in the motors as **intermediate positions (IP 1–16)**, set with Somfy's SDN configuration tool. The integration tells every motor "go to IP *n*". Each motor then moves to its own stored position for that preset.

## What you get in Home Assistant

Positions are measured in **encoder pulses from the up limit**. The up limit is always 0 and the count increases downward to the down limit. The motor's percentage is the same scale, with the down limit as 100 %.

| Entity | What it does |
|---|---|
| `select.screen_masking_masking_preset` | Pick a preset and all four motors move to that IP. Shows the active preset when every motor reports it is stopped on the same IP. |
| `cover.masking_top` / `_bottom` / `_left` / `_right` | Open (up limit), close (down limit), stop, and set position (%). Attributes: `position_pulses`, `up_limit_pulses`, `down_limit_pulses`, `stored_ips` (every IP set in the motor, in % and pulses), `intermediate_position`, `last_stop_cause`. |
| `number.masking_<edge>_position_pulses` | Current position in pulses. Typing a value moves the shade to exactly that count. |
| `number.masking_<edge>_jog_step` | Step size in pulses for the jog buttons (default 50; remembered across restarts). |
| `button.masking_<edge>_jog_up` / `_jog_down` | Move that shade by one jog step. |
| `button.screen_masking_stop_all` | Stops every motor. |

### Actions

Most actions target one or more masking **covers**. `save_preset` targets the preset **select**.

| Action | Fields | Notes |
|---|---|---|
| `somfy_sdn.move_to_pulses` | `pulses` | Absolute move to a pulse count (0 … down limit). |
| `somfy_sdn.jog` | `pulses` (signed) | Relative move: **positive = down**, negative = up. Stops at the limits. The motor refuses jogs below 10 pulses, so smaller ones are sent as an absolute move to the current position ± `pulses`. |
| `somfy_sdn.move_to_ip` | `ip` 1–16 | Move to one stored IP. |
| `somfy_sdn.set_ip` | `ip`, `mode`, `value` | `mode`: `current_position`, `percent` (value 0–100), `pulses` (value), or `delete` (`ip: 0` deletes all IPs). |
| `somfy_sdn.save_preset` | `preset` *or* `ip` | Stores **every** motor's current position as that preset's IP. |
| `somfy_sdn.set_limit` | `limit` (up/down), `mode`, `value` | `current_position` for either limit, or `pulses` for the down limit only. |
| `somfy_sdn.limit_jog` | `pulses` (signed) | Adjustment jog that **can move past the current limits**, for setting them. At least 10 pulses: the motor's minimum, and there is no absolute-move substitute past a limit. |
| `somfy_sdn.read_settings` | | Re-reads limits and stored IPs. This also happens automatically at startup and after every change. |

Changing IPs or limits is only available as actions, not as dashboard controls, so a stray tap can't change them.

Positions are polled every 30 s while idle, and every second while anything is moving and for 45 s after a command.

## Requirements

- Home Assistant **2026.5 or newer**. Serial proxy support and the serial port picker arrived in 2026.5. Tested against 2026.10.
- ESPHome **2026.5 or newer** with the `serial_proxy` component.

## 1. Wiring

- Connect the Waveshare's **RS485 A+ / B−** screw terminals to the SDN data pair of one of the power panel's **motor ports**. Check the panel's documentation for which RJ45 pins carry SDN+ and SDN−.
- **Don't use the bus-power input** (the port fed by a PoE injector). Its data pins don't reach the motor bus, so frames sent there never arrive and discovery finds nothing.
- Swapped A/B is another common reason motors don't answer. If discovery finds nothing on a motor port, swap them.
- Power the Waveshare from its 7–36 V terminal. The RS485 side is isolated on the board.
- Somfy power panels typically handle bus termination themselves. Don't add another terminator unless the panel's end-of-line indicator says the bus needs one.

## 2. Flash the ESP32

1. In ESPHome Device Builder, create a device and paste [`esphome/screen-masking.yaml`](esphome/screen-masking.yaml) into it.
2. Add `wifi_ssid`, `wifi_password`, `screen_masking_api_key` and `screen_masking_ota_password` to your ESPHome secrets. You can generate the API key on the ESPHome encryption-key page.
3. Install the firmware over USB-C, then adopt the device in Home Assistant through the ESPHome integration.
4. Go to **Settings → Connectivity → Serial**. A port named **Somfy SDN** should appear under *Serial proxies*.

The board's RS485 transceiver doesn't switch direction by itself. Its DE/RE pins are on the `RS485_EN` net, which goes to GPIO21, so the YAML sets `flow_control_pin: GPIO21` and the UART drives it in RS485 half-duplex mode. Without that line the ESP logs its writes, but nothing reaches the bus.

To see every byte the ESP sends and receives, uncomment the `debug:` block under `uart:` and reflash.

## 3. (Optional) Bench test first

`tools/sdn_cli.py` talks to the motors directly through the proxy. It needs exclusive use of the port, so disable the `somfy_sdn` integration while you run it.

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

`--simulate` runs against simulated motors in `tests/sim.py`, so you can try the commands below with no hardware attached.

To run the [tests](#development) from the same venv, install the development packages listed there into it as well.

### Run the CLI

With the venv active:

```bash
URL='esphome://screen-masking.local:6053/?port_name=Somfy+SDN&key=<your API encryption key>'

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
$URL = 'esphome://screen-masking.local:6053/?port_name=Somfy+SDN&key=<your API encryption key>'

python tools\sdn_cli.py $URL discover
python tools\sdn_cli.py $URL shell 0B.11.01
python tools\sdn_cli.py --simulate x shell 0B.11.01
```

Keep the URL in single quotes so PowerShell doesn't expand anything in the key. If `screen-masking.local` doesn't resolve, use the device's IP address instead. With a USB-RS485 adapter instead of the proxy, pass its port name (`COM3`, etc.; see Device Manager → Ports) in place of the URL.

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
sdn> set-limit down --current
sdn> set-limit down --pulses 3040
sdn> limits
sdn> ips
sdn> q
```

`delete-limits ADDR --yes` clears both limits and every IP (CLI only).

### Motor settings

`info`, `wink`, `set-label`, `speed` and `direction` have been confirmed on Sonesse 30 motors. The group commands are still **experimental**: they use SDN messages from the [`ccutrer/somfy_sdn`](https://github.com/ccutrer/somfy_sdn) library that haven't been tried on Sonesse 30 hardware yet. If a motor answers `NACK: unknown message`, it doesn't support that command.

```bash
python3 tools/sdn_cli.py "$URL" info 0B.11.01               # firmware versions and serial number
python3 tools/sdn_cli.py "$URL" wink 0B.11.01               # short jog to identify the motor
python3 tools/sdn_cli.py "$URL" set-label 0B.11.01 "Top"    # up to 16 ASCII characters
python3 tools/sdn_cli.py "$URL" speed 0B.11.01              # show rolling and slow speed
python3 tools/sdn_cli.py "$URL" speed 0B.11.01 --speed 20   # rolling speed, both directions
python3 tools/sdn_cli.py "$URL" speed 0B.11.01 --slow 10    # change only the speeds given
python3 tools/sdn_cli.py "$URL" direction 0B.11.01          # standard or reversed
python3 tools/sdn_cli.py "$URL" groups 0B.11.01             # group addresses in slots 1-16
python3 tools/sdn_cli.py "$URL" set-group 0B.11.01 1 01.01.20   # or "none" to clear the slot
python3 tools/sdn_cli.py "$URL" group-ip 01.01.20 2         # every motor in the group to IP2
python3 tools/sdn_cli.py "$URL" group-stop 01.01.20
```

- Groups (experimental): group addresses have the form `01.01.xx`. Once all four masking motors share a group, `group-ip` starts them together, like *Broadcast* mode, but only those motors respond. A group command gets no acknowledgement, so check positions with `status` afterwards.
- The Sonesse 30 has one rolling speed for both directions, plus a separate slow speed. The protocol has separate up and down speed fields, but the motor uses the up value for both directions and ignores the down value.
- `direction ... reversed --yes` changes which way the motor turns. It keeps the speeds, limits and IPs, but swaps the up and down limits and mirrors each IP across the travel. For example, with limits 0/1000, an IP at 750 pulses becomes 250. The CLI asks for `--yes` and prints the limits and IPs afterwards.
- All of these except `group-ip` and `group-stop` also work in the `shell`.

## 4. Install the integration

Copy `custom_components/somfy_sdn` into `/config/custom_components/`, or add this repository to the Marketplace (HACS) as a custom repository. Then restart Home Assistant.

### Beta versions (HACS)

Beta builds are published from the `develop` branch as GitHub **pre-releases** (tags like `v0.3.0b1`). HACS offers them only after you opt in for this repository:

1. **Settings → Devices & services → Entities**. Search for "Somfy SDN" and find its **Pre-release** switch. HACS creates it disabled, so enable the entity first.
2. Turn the switch on. HACS's update entity for this repository now offers the newest beta. Install it from **Settings → Updates**, then restart Home Assistant.

Turn the switch off to go back to stable releases only.

To cut a release, set `version` in `manifest.json` (e.g. `0.3.0b1` for a beta, `0.3.0` for stable), commit, then tag and push (`git tag v0.3.0b1 && git push origin v0.3.0b1`). [The release workflow](.github/workflows/release.yml) checks that the tag matches the manifest and creates the GitHub release. Tags ending in `aN`, `bN` or `rcN` are marked pre-release.

**Settings → Devices & services → Add integration → Somfy SDN Screen Masking**

1. **Serial port**: pick *Somfy SDN* under *Serial proxies*. Home Assistant broadcasts a discovery request on the bus.
2. **Assign motors**: choose which discovered address drives the Top, Bottom, Left and Right masking edge. Roles are pre-filled when the motor labels contain "top", "left" and so on. You can also type an address from a motor label (`AA.BB.CC`) or leave an edge empty.
3. **Configure** (options) to name your presets, one per line, as `IP index: name`:

   ```
   1: Full 16:9
   2: Scope 2.39:1
   3: Flat 1.85:1
   4: Academy 4:3
   ```

   Other options:
   - **Preset start mode** — *Unicast* (default) commands each motor in turn and reports a refusal, for example an IP that isn't set. *Broadcast* sends one frame so all motors start at exactly the same moment, but there's no acknowledgement. Broadcast also reaches every SDN motor on the bus, which is fine here because only the four masking motors are on it.
   - **Idle polling interval**.

### Rediscovering motors

To rescan the bus after replacing a motor, wiring up another edge, or fixing a wrong assignment:
**Settings → Devices & services → Somfy SDN Screen Masking → ⋮ → Reconfigure**.

- It searches the bus again and lists every motor that answered. A motor that is assigned but didn't answer is listed as *not answering* and stays assigned unless you change it.
- Reassign Top/Bottom/Left/Right, then submit. The integration reloads. Presets and other options are kept.
- A motor that keeps its edge keeps its entities and history. A motor that moves to another edge, or is unassigned, has its device and entities removed and recreated under the new edge's names. That keeps entity IDs tied to the edge: `cover.masking_left` always drives the left edge, so automations and dashboards keep working. Customizations of those entities (renames, icons, the jog step) and their history start fresh.
- The scan goes through the integration's own connection, so you don't need to disable it first.

### Building a preset from Home Assistant

1. Move each shade into place: select the nearest existing preset, then adjust each edge with its jog buttons (set the jog step first), the *Position (pulses)* box, or `somfy_sdn.jog` / `somfy_sdn.move_to_pulses`.
2. Store all four positions at once:

   ```yaml
   action: somfy_sdn.save_preset
   target:
     entity_id: select.screen_masking_masking_preset
   data:
     preset: Scope 2.39:1
   ```

   For a new preset, first add a line for it under **Configure** (for example `5: Flat 1.85:1`), then save it with `ip: 5`.
3. Each cover's `stored_ips` attribute updates right away.

To change one edge of a preset only, move that shade and use `somfy_sdn.set_ip` with `mode: current_position`. You can also store a pulse count directly with `mode: pulses`, for example to copy the left shade's value to the right shade for a symmetric mask.

### Adjusting limits

The jog buttons, `jog` and `move_to_pulses` all stay inside the current limits. To extend a limit, use `limit_jog`:

```yaml
# Extend the bottom shade's down limit by 40 pulses
- action: cover.close_cover            # go to the current down limit
  target: { entity_id: cover.masking_bottom }
# ...wait for it to stop, then:
- action: somfy_sdn.limit_jog          # 40 pulses further down, past the limit
  target: { entity_id: cover.masking_bottom }
  data: { pulses: 40 }
- action: somfy_sdn.set_limit
  target: { entity_id: cover.masking_bottom }
  data: { limit: down, mode: current_position }
```

To bring a limit in, either jog inside it and use `current_position`, or set the down limit directly: `{limit: down, mode: pulses, value: 2950}`.

Be careful with limits:

- **The up limit is the 0-pulse reference.** Moving it re-references every pulse position. Check `stored_ips` afterwards and re-save any presets that moved.
- `limit_jog` ignores the limits, so use small steps and watch the shade. Running a shade into its end stops or off the fabric can damage it.
- Somfy documents setting a limit at the current position and setting the down limit as a pulse count. It doesn't say whether the motor clips existing IPs that end up outside a new limit, so re-check IPs after shrinking a limit.

### Motor settings in Home Assistant

Each masking motor's device page has these under **Configuration**:

- **Identify**: the motor gives a short jog so you can see which shade it is.
- **Rolling speed** and **Slow speed**: stored in the motor. On the Sonesse 30, one rolling speed covers both directions. The controls accept 1–255; the motor refuses values it doesn't support, and Home Assistant shows that as an error.
- **Motor label**: up to 16 ASCII characters. Discovery shows it, and setup uses it to pre-fill the edges.
- **Motor direction**: disabled by default. Enable the entity only if a motor was installed the wrong way round. Reversing keeps the speeds, limits and IPs, but swaps the up and down limits and mirrors each IP across the travel (with limits 0/1000, an IP at 750 pulses becomes 250). Presets stay at the same physical positions; only their pulse values change.

The device page also shows each motor's firmware version and serial number, read from the motor at startup. The motor's SDN address is in the cover's `sdn_address` attribute.

## Example automation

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
          entity_id: select.screen_masking_masking_preset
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
| Preset shows *unknown* | The motors aren't all parked on the same IP. The preset only shows once every motor reports it is stopped on that IP. |
| Error "NACK: data out of range" | That IP isn't set in that motor, a pulse/percent value is outside the limits, or a raw jog/limit-jog was below the motor's 10-pulse minimum. The integration and CLI work around small jogs, but raw frames from other tools don't. |
| Rejected with an unknown NACK code | The motor may be network-locked (for example by a keypad or another controller with a lock); limits and moves are refused while it is locked. |

Enable debug logging to see every frame:

```yaml
logger:
  logs:
    custom_components.somfy_sdn: debug
```

## Protocol notes

Implemented in `custom_components/somfy_sdn/sdn.py` (no Home Assistant dependencies):

- 4800 baud, 8 data bits, odd parity, 1 stop bit, half duplex. The integration leaves ≥ 100 ms between messages, as the Sonesse 30 RS485 instructions require.
- Frame: `MSG LEN NODE_TYPE SRC[3] DEST[3] DATA… CHECKSUM[2]`. `LEN` is the total length, and bit 7 requests an ACK.
- Every byte except the checksum is inverted on the wire. Addresses and 16-bit values go LSB first. The checksum is the big-endian 16-bit sum of the inverted bytes.
- Messages used:

  | Message | ID | Payload |
  |---|---|---|
  | `CTRL_MOVETO` | 0x03 | function (00 down limit, 01 up limit, 02 IP, 03 pulses, 04 %), value u16, 00 |
  | `CTRL_MOVEOF` | 0x04 | function (00/01 next IP down/up, 02/03 jog down/up pulses), value u16, 00 |
  | `CTRL_STOP` | 0x02 | 00 |
  | `SET_MOTOR_IP` | 0x15 | function (00 delete, 01 current, 02 pulses, 03 %), index (1–16; 0 = all for delete), value u16 |
  | `SET_MOTOR_LIMITS` | 0x11 | function (00 delete both, 01 current, 02 pulses, 05 jog pulses), target/direction (00 down, 01 up), value u16 |
  | `GET/POST_MOTOR_LIMITS` | 0x21/0x31 | up u16, down u16 |
  | `GET/POST_MOTOR_IP` | 0x25/0x35 | index, pulses u16, % (FF = not set) |
  | `GET/POST_MOTOR_POSITION` | 0x0C/0x0D | pulses u16, %, –, IP |
  | `GET/POST_MOTOR_STATUS` | 0x0E/0x0F | status, direction, source, cause |
  | `GET_NODE_ADDR` → `POST_NODE_ADDR` | 0x40 → 0x60 | |
  | `GET/POST_NODE_LABEL` | 0x45/0x65 | 16 chars |
  | `ACK` / `NACK` | 0x7F / 0x6F | NACK: error code |

  Motor settings, taken from `ccutrer/somfy_sdn` and confirmed on Sonesse 30 motors except the group messages, which are still experimental and used only by the CLI:

  | Message | ID | Payload |
  |---|---|---|
  | `CTRL_WINK` | 0x05 | – |
  | `SET/GET/POST_MOTOR_ROLLING_SPEED` | 0x13/0x23/0x33 | up, down, slow (1 byte each; POST adds 3 unused bytes). Sonesse 30: up sets both directions, down is ignored |
  | `SET/GET/POST_MOTOR_DIRECTION` | 0x12/0x22/0x32 | 00 standard, 01 reversed. Sonesse 30: reversing swaps the limits and mirrors IPs (new = down − old) |
  | `SET_NODE_LABEL` | 0x55 | 16 chars, space-padded |
  | `SET/GET/POST_GROUP_ADDR` | 0x51/0x41/0x61 | slot (0–15 on the wire), group address `01.01.xx` LSB first (00.00.00 = empty) |
  | `GET/POST_NODE_APP_VERSION` | 0x74/0x75 | reference u24, index letter, index number, profile |
  | `GET/POST_NODE_STACK_VERSION` | 0x70/0x71 | same as app version |
  | `GET/POST_NODE_SERIAL_NUMBER` | 0x4C/0x6C | ASCII |

Sources: Somfy *SDN Integration Guide* (DOC155888), the *Sonesse 30 RS485 Installation Instructions* (ref. 5057808: SET_MOTOR_LIMITS / SET_MOTOR_IP / CTRL_MOVEOF function tables, up limit = 0 pulses, 100 ms message spacing), and the open-source [`ccutrer/somfy_sdn`](https://github.com/ccutrer/somfy_sdn) library (its `lib/sdn/message/*.rb` files are the only source for the motor-settings messages).

## Development

```bash
pip install pytest pytest-asyncio pytest-homeassistant-custom-component serialx aiousbwatcher
pytest            # protocol payloads, bus timing/retries, and full HA config-flow, entity and action tests against simulated motors
```

## License

[MIT](LICENSE) © 2026 Devin Wyatt
