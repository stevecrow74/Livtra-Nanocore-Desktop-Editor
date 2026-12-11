# NanoCore Desktop Editor

NanoCore Desktop Editor is an unofficial desktop interface for the Livtra NanoCore pedal. It uses MIDI SysEx and MIDI control messages to inspect and change presets, effect-chain order, effect parameters, and global pedal settings.

![NanoCore pedal icon](NanoCore.png)

## Requirements

- Debian, Raspberry Pi OS, or Ubuntu
- A NanoCore pedal connected by USB MIDI
- Internet access for package installation
- `sudo` access, unless the installer is run as root

The installer supports Debian-family distributions only. It installs the system Python, Tkinter, build tools, and ALSA development packages, then creates a local Python virtual environment and installs `mido` and `python-rtmidi`.

## Installation

`install_nanocore.sh` is self-contained. It includes the desktop editor, parameter JSON, and NanoCore icon, so it does not need the other application files beside it.

From the directory containing the installer:

```bash
chmod +x install_nanocore.sh
./install_nanocore.sh
```

The installer will:

1. Check the Linux distribution.
2. Update APT and install the required system packages.
3. Extract the embedded application files to `~/Documents/Nanocore`.
4. Create `~/Documents/Nanocore/.venv`.
5. Install the Python MIDI dependencies.
6. Create an application-menu launcher and desktop shortcut.
7. Add a launcher to wf-panel-pi when supported.

## Launching the editor

Open **NanoCore Control Centre** from the application menu or use the desktop shortcut.

It can also be started from a terminal:

```bash
~/Documents/Nanocore/nanocore.sh
```

The application is not portable without the installed virtual environment and embedded files. It is installed under:

```text
~/Documents/Nanocore
```

## Connecting to the pedal

1. Connect the NanoCore by USB.
2. Power on the pedal.
3. Open the NanoCore Desktop Editor.
4. Select **MIDI** from the tabs.
5. Click **Refresh** if the MIDI ports do not appear.
6. Select the NanoCore output and input ports.
7. Click **CONNECT**.

Both an output port and an input port are recommended. The output sends changes to the pedal, while the input reads the active preset, preset names, effect parameters, and global settings. Output-only connections can send changes but cannot retrieve device responses.

The editor displays `CONNECTED` after opening the ports. It sends a periodic heartbeat and reports MIDI traffic in the MIDI tab.

## Presets

Open the **PRESETS** tab.

![Presets tab](presets.png)

### Read the active preset

On connection, the editor reads the active preset slot, then loads that
preset's effect states and saved chain order before reading preset names from
the device. Click **READ ACTIVE PRESET** to refresh the active slot and its
effect data manually.

### Recall a preset

1. Select a preset from **Preset (1–128)**.
2. Click **RECALL**.

Preset recall uses MIDI Program Change. The pedal's displayed preset number is one higher than the transmitted Program Change value.

### Save a preset

To save to a selected slot:

1. Select the destination preset slot.
2. Click **SAVE CURRENT TO SLOT**.
3. Confirm the save.

To save to the active slot:

1. Read or recall the active preset.
2. Open **EFFECT PARAMETER** or **PRESETS**.
3. Click **SAVE TO CURRENT SLOT**.
4. Confirm the save.

Saving writes the current live patch to the selected device slot. It is therefore destructive if the destination slot contains a patch you want to keep.

### Rename the active preset

1. Enter a name of up to eight characters.
2. Click **RENAME ACTIVE PRESET**.

Rename is sent to the active patch and updates its name in the preset list.
Save the patch to a device slot to retain the name.

## Effect chain

Open the **CHAIN** tab to see the active preset's saved order, which is loaded
automatically on connection. **LOAD SAVED ORDER** rereads it manually. Drag
the effect buttons into position, or select a button and use **MOVE UP** or
**MOVE DOWN**.
Dropping a button sends the new order to the connected pedal immediately; a
preset save is only needed to retain the order after switching patches.
Click **SAVE ORDER TO ACTIVE PRESET** to save without leaving this tab. The
device saves the entire current live patch, including the chain order, and
confirms before overwriting the active slot.

The displayed order also updates when a valid chain-order change is received
from the pedal, including changes made directly on the device.

The order controls cover FX1, FX2, AMP, CAB, DEL, MOD, REV, and EQ. They require
MIDI input and output so the editor can read the saved order and send changes.

![Effect chain controls](chain.png)

## Effect parameters

Open the **EFFECT PARAMETER** tab.

![Effect parameter controls](effects.png)

1. Click **READ CURRENT PARAMETERS** to request the active preset's effect values.
2. Select an effect block.
3. Select an effect type.
4. Adjust the displayed rotary controls.

The effect type menu selects the parameter metadata shown by the editor. It does not change the effect loaded on the pedal.

### Adjusting controls

- Drag a knob vertically. Changes are sent when the drag is released.
- Use the mouse wheel over a knob for stepped changes.
- Click a knob, then use the arrow keys for stepped changes.
- Use **BYPASS/ON** to change the selected effect block state.

When finished, use **SAVE TO CURRENT SLOT** or **SAVE CURRENT TO SLOT** to store the live patch on the pedal.

## Global pedal settings

Open **SETTINGS**.

Global settings belong to the pedal, rather than to an individual preset. The editor can display and adjust:

- Wireless enable
- Loopback enable
- Input gain
- USB volume
- Bluetooth volume
- MIDI channel

Click **READ FROM PEDAL** to read and verify the settings. Rotate or drag a setting control to apply it automatically.

Reading or changing global settings requires both MIDI input and MIDI output.

![Global pedal settings](settings.png)

## MIDI activity

The **MIDI** tab contains the input/output port selectors, connection button, and timestamped activity log.

Use the vertical scrollbar to inspect previous traffic. New messages keep the
current scroll position unless the view is already at the bottom. The log does
not change the pedal configuration.

![MIDI activity and scrollback](midi.png)

## Theme

Use **Light theme** in the upper-right corner to switch themes. Use the same button to return to the dark theme.

## Troubleshooting

### NanoCore ports do not appear

- Disconnect and reconnect the USB cable.
- Confirm the pedal is powered on.
- Open **MIDI** and click **Refresh**.
- Close another editor or MIDI application that may already own the port.

### The editor cannot read the pedal

- Confirm the NanoCore MIDI input port is selected.
- Reconnect using **CONNECT**.
- Check the MIDI activity log for port, timeout, or response errors.
- Some preset-name or parameter features require MIDI input support from the pedal firmware.

### The application shows “Not connected”

Connect from the **MIDI** tab before recalling or saving presets, changing parameters, or reading settings.

### MIDI libraries are missing

The normal installer creates the virtual environment and installs the libraries automatically. If dependencies were changed manually, reinstall them in the editor environment:

```bash
~/Documents/Nanocore/.venv/bin/python -m pip install --upgrade pip
~/Documents/Nanocore/.venv/bin/python -m pip install mido python-rtmidi
```
