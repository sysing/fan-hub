# fan-rgb-sync

Scale the RGB brightness of a **Sapphire Nitro+ Radeon RX 6700 XT** (Nitro Glow V3)
with the GPU fan RPM, via [OpenRGB](https://openrgb.org/) on Linux.

The LEDs sit at a dim minimum when the card is cool and idle, and brighten
linearly up to full intensity as the fan approaches its maximum RPM.

## Requirements

- Linux with the `amdgpu` driver exposing hwmon fan data
  (`/sys/class/hwmon/hwmonN/fan1_input`)
- [OpenRGB](https://openrgb.org/) with the Sapphire Nitro Glow V3 controller
  supported (i2c access to the card, typically at `0x28` on the AMDGPU OEM bus)
- `python3` (stdlib only)
- root for the service (OpenRGB needs raw i2c access)

On Arch / SteamOS:

```bash
sudo pacman -S openrgb i2c-tools python
```

## Install

```bash
git clone <this repo> && cd fan-rgb-sync
sudo ./install.sh
```

`install.sh` copies the script to `/usr/local/bin`, installs the systemd unit,
enables it, and temporarily unlocks the read-only rootfs on SteamOS if needed.

Check it:

```bash
journalctl -u fan-rgb-sync -f
```

Stop / remove:

```bash
sudo systemctl disable --now fan-rgb-sync
sudo rm /usr/local/bin/fan-rgb-sync.py /etc/systemd/system/fan-rgb-sync.service
sudo systemctl daemon-reload
```

## GUI

Run `fan-rgb-sync-gui` (or launch **Nitro RGB Fan Sync** from your app
launcher). It shows live fan RPM, brightness and colour, and lets you tune:

- master switch (fan-linked brightness on/off)
- override: fixed colour instead of the RPM curve
- base colour and override colour (colour pickers)
- idle / max brightness and idle / max RPM
- sample period and brightness step size

Changes are written atomically to `~/.config/fan-rgb-sync/config.json`; the
daemon notices the mtime change and reloads within one sample period — no
root or service restart needed. Requires only Python's built-in `tkinter`.

## Resource usage

Measured at 1700–1900 RPM with the fan actively changing (worst case for the
deadband): **~0.6% of one CPU core** and **~36 MB RAM** total —
~13 MB for the Python daemon and ~23 MB for the `openrgb --server` process.
At steady idle the colour quantisation means updates only happen when
brightness crosses a 4% step, so most 2-second samples send nothing at all.

## How it works

1. Reads the GPU fan speed from the `amdgpu` hwmon node once per second.
2. Maps RPM to a brightness percentage:
   `pct = MIN_PERCENT + (MAX_PERCENT - MIN_PERCENT) * rpm / fan1_max`.
3. Multiplies the base colour's RGB channels by that percentage (so hue stays the
   same, only brightness changes) and sends the result to OpenRGB.
4. A single `openrgb --server` is kept alive by the daemon, so updates cost one
   localhost client round-trip (~1 s) instead of a full i2c re-detection (~5 s).
5. Updates are only sent when brightness changes by at least `MIN_CHANGE`
   percentage points, to avoid hammering the i2c bus.

## Tuning

Edit the constants at the top of `fan-rgb-sync.py`, then
`sudo systemctl restart fan-rgb-sync`:

| Constant        | Default        | Meaning                                  |
|-----------------|----------------|------------------------------------------|
| `MIN_PERCENT`   | `10`           | Brightness at 0 RPM / idle               |
| `MAX_PERCENT`   | `100`          | Brightness at `fan1_max`                 |
| `BASE_COLOR`    | `(0xFF,0x66,0x00)` | Base RGB colour (orange)             |
| `DEVICE_MATCH`  | `"Nitro"`      | OpenRGB device-name substring            |
| `MODE`          | `"Static"`     | OpenRGB mode to use                      |
| `update_period` | `2.0`          | Seconds between fan samples              |
| `min_change`    | `4`            | Brightness step size (%) — quantises the curve, so fan jitter does not cause constant updates |

Example mapping at `fan1_max = 3300`:

| RPM  | Brightness | Color     |
|------|-----------|-----------|
| 0    | 10%       | `#1A0A00` |
| 750  | 30%       | `#4E1F00` |
| 1500 | 51%       | `#823400` |
| 2500 | 78%       | `#C75000` |
| 3300 | 100%      | `#FF6600` |

## Notes and caveats

- The script assumes the OpenRGB device list contains a device whose name
  contains `Nitro` (the GPU is index 1 in a typical single-GPU setup). Check with:
  `sudo openrgb --list-devices`.
- Brightness is done by scaling the RGB values, not OpenRGB's `--brightness`
  option, so it works even if the controller does not implement brightness.
- `fan1_max` is read at startup; RPM above that value is clamped to 100%.
- If the fan reports 0 RPM (zero-RPM mode), the LEDs go to `MIN_PERCENT`.
- A successful `openrgb -d <dev> -m Static -c RRGGBB` is the only feedback;
  the daemon cannot verify the LEDs actually changed.
- The 5 seconds of `update failed, retrying` right after startup are normal:
  the SDK server is still probing devices.
