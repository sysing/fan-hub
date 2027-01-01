# Fan Hub

All-in-one fan controller for Linux: **CPU cooler, case fans and GPU fan** in
one daemon + GUI, plus **fan-linked RGB brightness** for Sapphire Nitro+ AMD
cards via [OpenRGB](https://openrgb.org/).

- Per-channel mode: **Auto** (BIOS/firmware), **Curve** (temperature → PWM),
  or **Manual** (%)
- Live monitoring: RPM, PWM %, temperatures (CPU Tctl, GPU edge/junction,
  NVMe, motherboard sensors)
- RGB brightness scales with any chosen fan's RPM (default: GPU fan), or a
  fixed brightness level when sync is off
- Config is plain JSON, hot-reloaded; the GUI edits it live without root

## Requirements

- Linux with hwmon `pwmN` / `fanN_input` / `tempN_input` nodes
  (motherboard Super-I/O like `nct6792`, `amdgpu`, `k10temp`, `nvme`)
- `python3` (stdlib + tkinter for the GUI)
- [OpenRGB](https://openrgb.org/) for the RGB part (Sapphire Nitro Glow V3
  controller, i2c at `0x28` on the AMDGPU OEM bus)
- root for the service (hwmon PWM files and raw i2c need root)

On Arch / SteamOS:

```bash
sudo pacman -S openrgb i2c-tools python
```

## Install

```bash
git clone <this repo> && cd fan-rgb-sync
sudo ./install.sh
```

The installer:

- removes an older `fan-rgb-sync` install if present (including its config)
- installs `/usr/local/bin/fan-hub.py` (daemon) and
  `/usr/local/bin/fan-hub-gui.py` (GUI) plus the `fan-hub-gui` command
- installs `fan-hub.service`, the **Fan Hub** desktop entry and the icon
- creates `~/.config/fan-hub/config.json` (migrating settings from
  `~/.config/fan-rgb-sync/config.json` if it exists)
- unlocks SteamOS's read-only rootfs during installation and re-locks it after

Check it:

```bash
journalctl -u fan-hub -f
fan-hub-gui
```

Stop / remove:

```bash
sudo systemctl disable --now fan-hub
sudo rm -f /usr/local/bin/fan-hub.py /usr/local/bin/fan-hub-gui.py \
  /usr/local/bin/fan-hub-gui /etc/systemd/system/fan-hub.service \
  /usr/share/applications/fan-hub-gui.desktop \
  /usr/share/icons/hicolor/scalable/apps/fan-hub.svg \
  /usr/share/icons/hicolor/256x256/apps/fan-hub.png
sudo systemctl daemon-reload
```

## GUI

`fan-hub-gui` (or **Fan Hub** in the app launcher) has two tabs:

**Fans** — one card per discovered controllable channel (e.g. CPU fan,
Case fan, GPU fan) showing live RPM / PWM % / temperature and:

- `Auto (BIOS)` — leave the channel alone (restores the original PWM mode)
- `Curve` — pick a temperature source and set *Start temp*, *Full temp*,
  *Min speed*, *Max speed*; speed is linear between the two temps
- `Manual` — fixed speed % (with a safety floor)

**RGB** — the fan-linked RGB brightness:

- master switch: **Sync RGB brightness to fan RPM**
  - ON: brightness follows the RPM curve (*Idle/Max brightness*, *Idle/Max RPM*, RPM source)
  - OFF: brightness uses the **Fixed brightness** slider instead
- fixed-colour override toggle (takes priority over all brightness settings
  and shows the override colour at 100%)
- 0% brightness switches the controller to its **Off** mode
- base and override colour pickers
- brightness step, sample period

Changes are written atomically to `~/.config/fan-hub/config.json`; the daemon
reloads on mtime change within one sample period. `Reload from disk` refreshes
the window from the file, `Defaults` resets to built-in defaults.

## Widget

`fan-hub-widget` (or **Fan Hub Widget** in the app launcher) is a compact
always-on-top, display-only widget showing every fan's live RPM with a PWM
duty bar:

- drag anywhere to move it (position saved to `~/.config/fan-hub/widget.json`)
- **✎ Edit** button (or right-click → *Edit…*) opens the main Fan Hub GUI;
  it does not control fans itself, it only reads sysfs
- right-click → *Quit widget*

## Tests

Stdlib `unittest` suite (no extra packages; fake `/sys/class/hwmon` fixtures,
plus Tk GUI tests that skip when no `$DISPLAY`):

```bash
python3 -m unittest discover -s tests -v
```

Covers: hardware discovery, config validation/clamping, RGB curve/fixed/
override math, 0% → Off mode, fan control (manual/curve/auto, 20% safety
floor, original `pwmN_enable` persistence and restore across restarts),
OpenRGB server reuse, and GUI preview parity with the daemon.

## Config

```json
{
  "poll_interval": 2.0,
  "rgb": {
    "enabled": true,
    "base_color": "#FF6600",
    "min_percent": 10,
    "max_percent": 100,
    "fixed_percent": 100,
    "min_rpm": 0,
    "max_rpm": 3300,
    "override": false,
    "override_color": "#FFFFFF",
    "mode": "Static",
    "min_change": 4,
    "rpm_source": "amdgpu:pwm1"
  },
  "channels": {
    "nct6792:pwm1": {
      "label": "CPU fan", "mode": "auto",
      "manual_percent": 50.0, "min_percent": 25.0,
      "curve": {
        "temp": "k10temp:temp1",
        "min_temp": 45.0, "max_temp": 80.0,
        "min_percent": 30.0, "max_percent": 100.0
      }
    }
  }
}
```

Channel ids are `<hwmon-name>:pwm<N>` (e.g. `nct6792:pwm1`,
`nct6792:pwm2`, `amdgpu:pwm1`); temperature ids are
`<hwmon-name>:temp<N>` (e.g. `k10temp:temp1` = CPU Tctl,
`amdgpu:temp1` = GPU edge, `nvme:temp1` = NVMe composite).

## How it works

1. `discover()` scans `/sys/class/hwmon/hwmon*` for every `fanN_input` that
   has a matching `pwmN`/`pwmN_enable` (skipping unused motherboard headers
   that report 0 RPM; GPU fan always included) and every valid `tempN_input`.
2. Every `poll_interval` seconds the daemon reads the sensors, computes each
   channel's target speed and writes `pwmN_enable=1` + `pwmN=<0-255>` only
   when the value actually changes.
3. RGB: the selected fan's RPM is mapped to a brightness percentage
   (`min_percent + (max_percent-min_percent) × rpm/max_rpm`), quantised to
   `min_change` steps, and the base colour's RGB channels are scaled by that
   percentage. The resulting colour is sent to OpenRGB via a persistent
   `openrgb --server` + `openrgb --client localhost:6742` (~1 s per update)
   instead of a ~5 s full re-detection.
4. Brightness updates are only sent when the quantised colour changes.

## Safety

- Manual/curve speeds are clamped to `max(20%, channel.min_percent)`.
- Before taking over a channel, the daemon saves its original `pwmN_enable`
  to `/run/fan-hub/originals.json`. It is written back when the channel is
  switched to **Auto**, when the daemon stops cleanly, and — via that state
  file — after unclean restarts.
- On boot the BIOS/firmware configures the fans; Fan Hub only changes the
  channels whose config mode is `curve`/`manual`.
- If a curve's temperature source disappears, the channel is left untouched
  and a warning is logged (rate-limited).

## Resource usage

- Daemon: ~13 MB RAM, few % CPU-bursts only when applying a change
- OpenRGB server (only spawned when RGB is enabled): ~23 MB RAM, ~0.4% CPU
- At steady idle the quantised RGB curve means almost no RGB updates;
  fan PWM writes only happen when a channel target actually changes
