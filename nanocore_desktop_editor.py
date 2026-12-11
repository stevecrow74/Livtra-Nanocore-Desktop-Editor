#!/usr/bin/env python3
"""
NanoCore Desktop Editor — Python/Tkinter front end for the Livtra NanoCore SysEx protocol.

Install:
    sudo apt install python3-tk python3-venv
    python3 -m venv venv
    venv/bin/python -m pip install mido python-rtmidi

Run:
    venv/bin/python nanocore_desktop_editor.py

This desktop build provides MIDI port connection, preset-name retrieval/recall/save,
preset renaming, global device settings, heartbeat, and pedal-style rotary parameter
editing. Keep the bundled nanocore_parameters.json file beside this script; it contains
the parameter metadata mirrored from the online editor.
"""

import json
import math
import struct
import threading
import time
from pathlib import Path
import tkinter as tk
from tkinter import ttk, messagebox

try:
    import mido
except ImportError:
    mido = None


BLOCKS = {
    "FX1": 0, "FX2": 1, "AMP": 2, "CAB": 3,
    "DEL": 4, "MOD": 5, "REV": 6, "EQ": 7, "Synth": 10,
}
KNOB_ANGLE_OFFSET = -90
PRESET_SLOT_COUNT = 128
PRESET_NAME_READ_LENGTH = 59
PRESET_NAME_READ_TIMEOUT_MS = 3000
PRESET_PAGE_READ_LENGTH = 200
PRESET_PAGE_READ_TIMEOUT_MS = 3000
PRESET_READ_MAX_LENGTH = 2048
DEFAULT_NANOCORE_MIDI_PORT = "Nanocore:Nanocore MIDI 1 24:0"
GLOBAL_SETTING_FIELDS = (
    ("wireless_enabled", 0x01),
    ("loopback_enabled", 0x02),
    ("input_gain_db", 0x04),
    ("usb_volume", 0x08),
    ("bt_volume", 0x10),
    ("midi_channel", 0x20),
)


def load_parameter_schema():
    path = Path(__file__).with_name("nanocore_parameters.json")
    try:
        with path.open(encoding="utf-8") as schema_file:
            schema = json.load(schema_file)
    except FileNotFoundError as exc:
        raise RuntimeError(
            f"Missing {path.name}; keep it in the same folder as this script."
        ) from exc
    if not isinstance(schema.get("blocks"), list) or not isinstance(schema.get("synth"), dict):
        raise ValueError(f"{path.name} does not contain a valid parameter schema.")
    return schema


def normalize_parameter_value(parameter, value):
    low, high = parameter["min"], parameter["max"]
    if high == low:
        return 0.0
    value = min(high, max(low, value))
    fraction = min(1.0, max(0.0, (value - low) / (high - low)))
    curve = parameter.get("curve", "linear")
    if curve == "exp":
        if low <= 0 or high <= 0:
            return 0.0
        return math.log(value / low) / math.log(high / low)
    if curve == "quad":
        return math.sqrt(fraction)
    return fraction


def denormalize_parameter_value(parameter, normalized):
    low, high = parameter["min"], parameter["max"]
    normalized = min(1.0, max(0.0, normalized))
    curve = parameter.get("curve", "linear")
    if curve == "exp" and low > 0 and high > 0:
        return low * (high / low) ** normalized
    if curve == "quad":
        return low + normalized ** 2 * (high - low)
    return low + normalized * (high - low)


def parameter_wire_index(block, effect, parameter):
    for index, common_parameter in enumerate(block.get("commonParams", [])):
        if parameter is common_parameter:
            return index
    for index, effect_parameter in enumerate(effect["params"]):
        if parameter is effect_parameter:
            return parameter.get("sysexParamIndex", index)
    raise ValueError(f"Parameter {parameter.get('id')} is not part of this block/type.")


def parse_global_settings_response(data):
    data = bytes(data)
    if data.startswith(b"\xf0\x7d\x4e\x43"):
        frame = data
    elif data.startswith(bytes((0x7D, 0x4E, 0x43))):
        frame = b"\xf0" + data + b"\xf7"
    else:
        return None
    if len(frame) < 5 or frame[4] != 0x71:
        return None
    opcode_index = 9 if frame[0] == 0xF0 else 8
    opcode = frame[opcode_index]
    if opcode not in (0x65, 0x66):
        return None
    if (len(frame) < opcode_index + 15 or frame[-1] != 0xF7
            or frame[opcode_index + 3] != 0x07):
        raise ValueError("Malformed global settings response.")
    gain = frame[opcode_index + 9]
    return (
        frame[7] | (frame[8] << 8),
        opcode,
        {
            "wireless_enabled": frame[opcode_index + 7] != 0,
            "loopback_enabled": frame[opcode_index + 8] != 0,
            "input_gain_db": gain - 128 if gain >= 64 else gain,
            "usb_volume": min(frame[opcode_index + 10], 100),
            "bt_volume": min(frame[opcode_index + 11], 100),
            "midi_channel": min(frame[opcode_index + 13], 16),
        },
    )


def unpack7(data, offset=0):
    unpacked = []
    for group_start in range(offset, len(data), 8):
        high_bits = data[group_start]
        for index, value in enumerate(data[group_start + 1:group_start + 8]):
            unpacked.append(value | (((high_bits >> index) & 1) << 7))
    return unpacked


def parse_preset_page_response(data):
    data = bytes(data)
    if data.startswith(b"\xf0\x7d\x4e\x43\x71"):
        frame = data
    elif data.startswith(b"\x7d\x4e\x43\x71"):
        frame = b"\xf0" + data + b"\xf7"
    else:
        return None
    if frame[-1] != 0xf7:
        return None
    payload = unpack7(frame[5:-1])
    if (len(payload) < 13 or payload[0] != 0x02
            or payload[3] | (payload[4] << 8) != 0x41
            or payload[5] != 0):
        return None
    response_length = payload[6] | (payload[7] << 8)
    response_data = payload[8:8 + response_length]
    if len(response_data) < 5:
        return None
    return (
        payload[1] | (payload[2] << 8),
        response_data[0],
        response_data[1] | (response_data[2] << 8),
        (response_data[3], response_data[4]),
        bytes(response_data[5:]),
    )


def build_preset_page_frame(sequence, slot, offset, data):
    payload = [
        slot, offset & 0xff, (offset >> 8) & 0xff, 0, PRESET_PAGE_READ_LENGTH,
        *data,
    ]
    body = [
        0x02, sequence & 0xff, (sequence >> 8) & 0xff,
        0x41, 0x00, 0, len(payload) & 0xff, (len(payload) >> 8) & 0xff,
        *payload,
    ]
    return bytes(
        [0xf0, 0x7d, 0x4e, 0x43, 0x71, *NanoCoreProtocol.pack7(body), 0xf7])


def decode_stored_effect_blocks(first_page, second_page=None):
    block_ids = {
        7: "FX1", 8: "FX2", 1: "AMP", 2: "CAB",
        5: "DEL", 4: "MOD", 3: "REV", 6: "EQ",
    }

    def unpacked_float(values, offset):
        if offset < 0 or offset + 4 > len(values):
            return None
        value = struct.unpack("<f", bytes(values[offset:offset + 4]))[0]
        return value if math.isfinite(value) else None

    raw_first = first_page[1:-1]
    unpacked = unpack7(raw_first, 44)
    if second_page is not None:
        raw_second = second_page[1:-1]
        if len(raw_second) > 19:
            unpacked.extend([raw_second[19], *unpack7(raw_second, 20)])

    decoded = {}
    marker = unpacked.index(16) if 16 in unpacked else -1
    if marker >= 0:
        cursor = marker
        while cursor + 1 < len(unpacked) and unpacked[cursor] == 16:
            record_length = unpacked[cursor + 1]
            record = unpacked[cursor + 2:cursor + 2 + record_length]
            cursor += 2 + record_length
            if len(record) < 5:
                continue
            block_name = block_ids.get(record[1])
            if block_name is None:
                continue
            values = []
            for index in range(record[4]):
                value = unpacked_float(record, 6 + 5 * index)
                if value is None:
                    break
                values.append(min(1.0, max(0.0, value)))
            decoded[block_name] = {
                "variant": record[2],
                "on": record[3] != 0,
                "values": values,
            }

    legacy = decode_legacy_effect_blocks(first_page)
    if not decoded:
        return legacy
    if "Synth" in legacy:
        decoded.setdefault("Synth", legacy["Synth"])
    return decoded


def decode_stored_chain_order(first_page):
    if first_page is None:
        return None
    raw_first = bytes(first_page)
    if raw_first.startswith(b"\xf0"):
        raw_first = raw_first[1:]
    if raw_first.endswith(b"\xf7"):
        raw_first = raw_first[:-1]
    if len(raw_first) <= 44:
        return None
    unpacked = unpack7(raw_first, 44)
    marker = unpacked.index(16) if 16 in unpacked else -1
    if marker < 8:
        return None
    order_ids = unpacked[marker - 8:marker]
    if sorted(order_ids) != list(range(8)):
        return None
    block_names = {
        block_id: block_name for block_name, block_id in BLOCKS.items()
        if block_name != "Synth"
    }
    return [block_names[block_id] for block_id in order_ids]


def parse_chain_order_notification(data):
    data = bytes(data)
    if data.startswith(b"\xf0"):
        if not data.endswith(b"\xf7"):
            return None
        data = data[1:-1]
    if (len(data) != 20 or data[:7] != b"\x7d\x4e\x43\x72\x00\x02\x6a"
            or data[9:11] != b"\x00\x08"):
        return None
    order_ids = list(data[12:20])
    if sorted(order_ids) != list(range(8)):
        return None
    block_names = {
        block_id: block_name for block_name, block_id in BLOCKS.items()
        if block_name != "Synth"
    }
    return [block_names[block_id] for block_id in order_ids]


def decode_legacy_effect_blocks(frame):
    block_names = ("FX2", "AMP", "CAB", "DEL", "MOD", "REV", "EQ")
    raw = frame[1:-1]
    if len(raw) < 20:
        return {}
    unpacked = unpack7(raw, 20)
    cursor = 0
    decoded = {}

    def read_values(count):
        nonlocal cursor
        values = []
        for _ in range(count):
            value = None
            if cursor + 4 <= len(unpacked):
                value = struct.unpack(
                    "<f", bytes(unpacked[cursor:cursor + 4]))[0]
            cursor += 4
            if value is None or not math.isfinite(value):
                return None
            values.append(min(1.0, max(0.0, value)))
        return values

    fx1_count = raw[19]
    if 0 < fx1_count <= 8:
        values = read_values(fx1_count)
        if values is not None and len(raw) > 18:
            decoded["FX1"] = {
                "variant": raw[18], "on": raw[17] != 0, "values": values,
            }
    for block_name in block_names:
        if cursor + 3 > len(unpacked):
            break
        enabled, variant, count = unpacked[cursor:cursor + 3]
        cursor += 3
        if count > (9 if block_name == "EQ" else 8):
            break
        values = read_values(count)
        if values is None:
            break
        if not values:
            continue
        if block_name == "REV" and variant >= 5:
            variant -= 1
        elif block_name == "EQ":
            variant = {4: 0, 7: 1, 9: 2}.get(count, variant)
        decoded[block_name] = {
            "variant": variant, "on": enabled != 0, "values": values,
        }

    cursor += 15
    if cursor + 3 <= len(unpacked):
        enabled, variant, count = unpacked[cursor:cursor + 3]
        cursor += 3
        if count <= 8:
            values = read_values(count)
            if values:
                decoded["Synth"] = {
                    "variant": variant, "on": enabled != 0, "values": values,
                }
    return decoded


def extract_preset_name(frame):
    raw = frame[1:-1]
    markers = (bytes((2, 7, 0, 2, 16)), bytes((2, 8, 0, 2, 16)))
    marker_indexes = [
        index for marker in markers
        if (index := raw.find(marker)) >= 0
    ]
    if not marker_indexes:
        return None
    name = []
    name_start = min(marker_indexes) + len(markers[0])
    for offset in range(14):
        if offset in (2, 10):
            continue
        index = name_start + offset
        if index >= len(raw) or raw[index] == 0:
            break
        value = raw[index]
        if not 32 <= value <= 126:
            return None
        name.append(value)
        if len(name) >= 12:
            break
    return bytes(name).decode("ascii") if name else None


def parse_preset_name_response(data):
    data = bytes(data)
    if data.startswith(b"\xf0\x7d\x4e\x43\x71"):
        frame = data
    elif data.startswith(b"\x7d\x4e\x43\x71"):
        frame = b"\xf0" + data + b"\xf7"
    else:
        return None
    if frame[-1] != 0xf7:
        return None

    payload = unpack7(frame[5:-1])
    if (len(payload) < 13 or payload[0] != 0x02
            or payload[3] | (payload[4] << 8) != 0x41
            or payload[5] != 0):
        return None
    response_length = payload[6] | (payload[7] << 8)
    response_data = payload[8:8 + response_length]
    if len(response_data) < 5:
        return None
    return (
        payload[1] | (payload[2] << 8),
        response_data[0],
        response_data[1] | (response_data[2] << 8),
        extract_preset_name(frame),
    )


def parse_active_preset_response(data):
    data = bytes(data)
    if data.startswith(b"\xf0\x7d\x4e\x43\x71"):
        frame = data
    elif data.startswith(b"\x7d\x4e\x43\x71"):
        frame = b"\xf0" + data + b"\xf7"
    else:
        return None
    if (frame[-1] != 0xf7 or len(frame) <= 100
            or frame[9] != 0x63):
        return None
    raw = frame[1:-1]
    if len(raw) <= 15:
        return None
    sequence = frame[7] | (frame[8] << 8)
    slot = raw[15]
    if slot >= PRESET_SLOT_COUNT:
        return None
    return sequence, slot


DARK = {
    "bg": "#17191e", "panel": "#22252c", "panel2": "#2b3039",
    "fg": "#edf0f5", "muted": "#9ba4b2", "accent": "#e29b43",
    "entry": "#111318", "border": "#3a414d"
}
LIGHT = {
    "bg": "#edf0f4", "panel": "#ffffff", "panel2": "#e0e5ec",
    "fg": "#202630", "muted": "#667080", "accent": "#b86b16",
    "entry": "#ffffff", "border": "#c4ccd6"
}


class NanoCoreProtocol:
    """Small Python port of the upstream project's verified SysEx frame builders."""

    def __init__(self):
        self.seq = 0

    def next_seq(self):
        self.seq = (self.seq + 1) & 0x7f
        return self.seq, 0

    @staticmethod
    def pack7(data):
        # Each group of up to 7 bytes is preceded by a bitmap containing their high bits.
        out = []
        for start in range(0, len(data), 7):
            chunk = data[start:start + 7]
            high = 0
            low = []
            for i, value in enumerate(chunk):
                value &= 0xff
                if value & 0x80:
                    high |= (1 << i)
                low.append(value & 0x7f)
            out.append(high)
            out.extend(low)
        return out

    def command(self, opcode, payload=b""):
        seq_lo, seq_hi = self.next_seq()
        body = [0x02, seq_lo, seq_hi, opcode & 0xff, (opcode >> 8) & 0xff,
                len(payload) & 0xff, (len(payload) >> 8) & 0xff]
        body.extend(payload)
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70] + self.pack7(body) + [0xF7]

    def read_global_settings(self):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x65, 0x00, 0x00, 0x00, 0xF7]

    def write_global_setting(self, name, value):
        fields = dict(GLOBAL_SETTING_FIELDS)
        if name not in fields:
            raise ValueError(f"Unsupported global setting: {name}.")
        if name in ("wireless_enabled", "loopback_enabled"):
            if type(value) is not bool:
                raise ValueError(f"{name} must be true or false.")
            encoded = int(value)
        elif name == "input_gain_db":
            if type(value) is not int or not -20 <= value <= 20:
                raise ValueError("Input gain must be an integer from -20 to 20 dB.")
            encoded = value if value >= 0 else value + 128
        elif name == "midi_channel":
            if type(value) is not int or not 0 <= value <= 16:
                raise ValueError("MIDI channel must be an integer from 0 to 16.")
            encoded = value
        else:
            if type(value) is not int or not 0 <= value <= 100:
                raise ValueError(f"{name} must be an integer from 0 to 100.")
            encoded = value
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x66, 0x00, 0x02, 0x00, 0x00,
                fields[name], encoded, 0xF7]

    def set_parameter(self, block_id, parameter_index, normalized):
        seq_lo, seq_hi = self.next_seq()
        raw_float = list(struct.pack("<f", max(0.0, min(1.0, normalized))))
        packed = self.pack7([0x01, block_id & 0x7f,
                             parameter_index & 0x7f] + raw_float)
        return ([0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                 seq_lo, seq_hi, 0x6D, 0x00, 0x07, 0x00] +
                packed + [0xF7])

    def set_block_enabled_field(self, field_id, enabled):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x6D, 0x00, 0x02, 0x00, 0x00,
                field_id & 0x7f, int(bool(enabled)), 0xF7]

    def prime_chain_order(self):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x6D, 0x00, 0x01, 0x00, 0x00,
                0x00, 0xF7]

    def set_chain_order(self, order):
        if (not isinstance(order, (list, tuple)) or len(order) != 8
                or any(type(block_id) is not int for block_id in order)
                or sorted(order) != list(range(8))):
            raise ValueError("Chain order must contain each block ID from 0 to 7 once.")
        values = [0x08, *order[:5], 0x00, *order[5:]]
        seq_lo, seq_hi = self.next_seq()
        return ([0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                 seq_lo, seq_hi, 0x6D, 0x00, len(values),
                 0x00, 0x00, 0x05] + values + [0xF7])

    def rename_preset(self, name):
        chars = [ord(c) & 0x7f for c in name[:8]]
        logical = [len(chars)] + chars
        value = logical if len(logical) <= 6 else logical[:6] + [0] + logical[6:]
        seq_lo, seq_hi = self.next_seq()
        return ([0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                 seq_lo, seq_hi, 0x6D, 0x00, 1 + len(logical),
                 0x00, 0x00, 0x08] + value + [0xF7])

    def save_preset(self, slot):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x46, 0x00, 0x01, 0x00, 0x00,
                slot & 0x7f, 0xF7]

    def read_preset_name(self, slot):
        if type(slot) is not int or not 0 <= slot < PRESET_SLOT_COUNT:
            raise ValueError(
                f"Preset slot must be an integer from 0 to {PRESET_SLOT_COUNT - 1}.")
        seq_lo, seq_hi = self.next_seq()
        payload = [0x02, seq_lo, seq_hi, 0x41, 0x00,
                   0x04, 0x00, slot, 0x00, 0x00, PRESET_NAME_READ_LENGTH]
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70] + self.pack7(payload) + [0xF7]

    def read_preset_page(self, slot, offset):
        if type(slot) is not int or not 0 <= slot < PRESET_SLOT_COUNT:
            raise ValueError(
                f"Preset slot must be an integer from 0 to {PRESET_SLOT_COUNT - 1}.")
        if type(offset) is not int or offset < 0:
            raise ValueError("Preset page offset must be a non-negative integer.")
        seq_lo, seq_hi = self.next_seq()
        payload = [
            0x02, seq_lo, seq_hi, 0x41, 0x00, 0x04, 0x00,
            slot, offset & 0xff, (offset >> 8) & 0xff,
            PRESET_PAGE_READ_LENGTH,
        ]
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70] + self.pack7(payload) + [0xF7]

    def read_active_preset(self):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x63, 0x00, 0x00, 0x00, 0xF7]

    def ping(self):
        seq_lo, seq_hi = self.next_seq()
        return [0xF0, 0x7D, 0x4E, 0x43, 0x70, 0x00, 0x02,
                seq_lo, seq_hi, 0x68, 0x00, 0x00, 0x00, 0xF7]


class PedalControl(tk.Canvas):
    """Draw and operate a pedal-style bank of rotary parameter controls."""

    def __init__(self, parent, on_change, on_power_change=None, show_effect_switch=True):
        super().__init__(parent, height=430, highlightthickness=0, takefocus=True)
        self.on_change = on_change
        self.on_power_change = on_power_change
        self.show_effect_switch = show_effect_switch
        self.title = ""
        self.parameters = []
        self.knobs = []
        self.effect_state = None
        self.effect_switch_bounds = None
        self.active_knob = None
        self.selected_knob = None
        self.drag_origin = None
        self.drag_changed = False
        self.bind("<Configure>", self.redraw)
        self.bind("<Button-1>", self.start_drag)
        self.bind("<B1-Motion>", self.drag)
        self.bind("<ButtonRelease-1>", self.finish_drag)
        self.bind("<MouseWheel>", self.mouse_wheel)
        self.bind("<Button-4>", lambda event: self.mouse_wheel(event, 1))
        self.bind("<Button-5>", lambda event: self.mouse_wheel(event, -1))
        self.bind("<KeyPress>", self.key_adjust)

    def set_parameters(self, title, parameters, effect_state=None):
        self.title = title
        self.parameters = parameters
        self.effect_state = effect_state
        self.knobs = []
        self.active_knob = None
        self.selected_knob = None
        for parameter, index in parameters:
            if parameter["kind"] == "enum":
                option_count = len(parameter["options"])
                default = parameter.get("default", 0)
                normalized = default / max(1, option_count - 1)
            else:
                default = parameter.get(
                    "default", (parameter["min"] + parameter["max"]) / 2)
                normalized = normalize_parameter_value(parameter, default)
            self.knobs.append({
                "parameter": parameter,
                "index": index,
                "normalized": min(1.0, max(0.0, normalized)),
            })
        self.redraw()

    def set_effect_state(self, enabled):
        self.effect_state = enabled
        self.redraw()

    def redraw(self, event=None):
        width = max(event.width if event is not None else self.winfo_width(), 360)
        columns = max(1, min(4, (width - 48) // 190))
        rows = max(1, (len(self.knobs) + columns - 1) // columns)
        header_height = 72
        cell_height = 142
        content_height = header_height + rows * cell_height + (
            92 if self.show_effect_switch else 22)
        self.configure(scrollregion=(0, 0, width, content_height))
        self.delete("all")

        margin = 12
        self.rounded_panel(margin, 8, width - margin, content_height - 8, 18)
        for x, y in ((30, 26), (width - 30, 26),
                     (30, content_height - 28), (width - 30, content_height - 28)):
            self.create_oval(x - 4, y - 4, x + 4, y + 4, fill="#17191e",
                             outline="#68707b", width=1)
            self.create_line(x - 2, y + 2, x + 2, y - 2, fill="#68707b")
        self.create_text(42, 34, text="NANOCORE", anchor="w",
                         fill="#f3f5f8", font=("Arial", 15, "bold"))
        self.create_text(width - 42, 34, text=self.title.upper(), anchor="e",
                         fill="#e29b43", font=("Arial", 10, "bold"))
        self.create_oval(width / 2 - 4, 29, width / 2 + 4, 37,
                         fill="#36c879", outline="#36c879")

        cell_width = (width - 48) / columns
        for position, knob in enumerate(self.knobs):
            column, row = position % columns, position // columns
            center_x = 24 + cell_width * (column + 0.5)
            center_y = header_height + row * cell_height + 49
            knob.update(center_x=center_x, center_y=center_y, radius=31)
            self.draw_knob(knob)
        if not self.knobs:
            self.create_text(width / 2, header_height + 45,
                             text=("Read settings from the pedal to load controls."
                                   if self.title == "GLOBAL SETTINGS" else
                                   "No editable parameters for this effect."),
                             fill="#edf0f5", font=("Arial", 11))
        if self.show_effect_switch:
            self.draw_effect_switch(width, header_height + rows * cell_height + 8)
        else:
            self.effect_switch_bounds = None

    def draw_effect_switch(self, width, top):
        state_text = ("STATE UNKNOWN" if self.effect_state is None else
                      "EFFECT ON" if self.effect_state else "BYPASSED")
        status_color = ("#9ba4b2" if self.effect_state is None else
                        "#36c879" if self.effect_state else "#e0786e")
        self.create_oval(width / 2 - 75, top + 5, width / 2 - 67, top + 13,
                         fill=status_color, outline=status_color)
        self.create_text(width / 2 - 58, top + 9, text=state_text,
                         anchor="w", fill="#edf0f5", font=("Arial", 8, "bold"))

        left, right = width / 2 - 100, width / 2 + 100
        switch_top, switch_bottom = top + 20, top + 58
        self.effect_switch_bounds = (left, switch_top, right, switch_bottom)
        self.create_rectangle(left - 4, switch_top - 4, right + 4, switch_bottom + 4,
                              fill="#17191e", outline="#111318", width=2)
        off_color = "#934c47" if self.effect_state is False else "#343941"
        on_color = "#397a58" if self.effect_state is True else "#343941"
        self.create_rectangle(left, switch_top, width / 2, switch_bottom,
                              fill=off_color, outline="#111318")
        self.create_rectangle(width / 2, switch_top, right, switch_bottom,
                              fill=on_color, outline="#111318")
        self.create_text((left + width / 2) / 2, (switch_top + switch_bottom) / 2,
                         text="BYPASS", fill="#f3f5f8", font=("Arial", 9, "bold"))
        self.create_text((width / 2 + right) / 2, (switch_top + switch_bottom) / 2,
                         text="ON", fill="#f3f5f8", font=("Arial", 9, "bold"))

    def rounded_panel(self, left, top, right, bottom, radius):
        points = [
            left + radius, top, right - radius, top, right, top + radius,
            right, bottom - radius, right - radius, bottom, left + radius,
            bottom, left, bottom - radius, left, top + radius,
        ]
        self.create_polygon(points, smooth=True, splinesteps=12,
                            fill="#30343c", outline="#111318", width=2)

    def draw_knob(self, knob):
        parameter = knob["parameter"]
        center_x, center_y, radius = knob["center_x"], knob["center_y"], knob["radius"]
        normalized = knob["normalized"]
        tick_count = (len(parameter["options"]) if parameter["kind"] == "enum" else 11)
        for tick in range(tick_count):
            fraction = tick / max(1, tick_count - 1)
            angle = math.radians(-135 + fraction * 270 + KNOB_ANGLE_OFFSET)
            outer_radius, inner_radius = radius + 10, radius + 4
            x1 = center_x + math.cos(angle) * inner_radius
            y1 = center_y + math.sin(angle) * inner_radius
            x2 = center_x + math.cos(angle) * outer_radius
            y2 = center_y + math.sin(angle) * outer_radius
            color = "#e29b43" if fraction <= normalized else "#727985"
            self.create_line(x1, y1, x2, y2, fill=color, width=2)

        self.create_oval(center_x - radius - 4, center_y - radius - 4,
                         center_x + radius + 4, center_y + radius + 4,
                         fill="#17191e", outline="#111318", width=2)
        self.create_oval(center_x - radius, center_y - radius,
                         center_x + radius, center_y + radius,
                         fill="#474c55", outline="#777e89", width=2)
        self.create_oval(center_x - radius + 6, center_y - radius + 6,
                         center_x + radius - 6, center_y + radius - 6,
                         fill="#343941", outline="#252930")

        angle = math.radians(-135 + normalized * 270 + KNOB_ANGLE_OFFSET)
        needle_x = center_x + math.cos(angle) * (radius - 10)
        needle_y = center_y + math.sin(angle) * (radius - 10)
        self.create_line(center_x, center_y, needle_x, needle_y,
                         fill="#f1b45e", width=3, capstyle=tk.ROUND)
        self.create_oval(center_x - 4, center_y - 4, center_x + 4, center_y + 4,
                         fill="#d2d6dc", outline="#d2d6dc")

        value_text = self.parameter_value_text(knob)
        self.create_text(center_x, center_y + radius + 20,
                         text=parameter["label"], fill="#f3f5f8",
                         font=("Arial", 9, "bold"), width=170)
        self.create_text(center_x, center_y + radius + 36,
                         text=value_text, fill="#e5a44f",
                         font=("Arial", 9), width=170)
        if parameter["kind"] == "range":
            decimals = parameter.get("decimals", 0)
            unit = f" {parameter['unit']}" if parameter.get("unit") else ""
            self.create_text(center_x - 54, center_y + radius + 49,
                             text=f"{parameter['min']:.{decimals}f}{unit}",
                             fill="#9ba4b2", font=("Arial", 7))
            self.create_text(center_x + 54, center_y + radius + 49,
                             text=f"{parameter['max']:.{decimals}f}{unit}",
                             fill="#9ba4b2", font=("Arial", 7))

    @staticmethod
    def parameter_value_text(knob):
        parameter = knob["parameter"]
        normalized = knob["normalized"]
        if parameter["kind"] == "enum":
            option_index = round(normalized * (len(parameter["options"]) - 1))
            return parameter["options"][option_index]
        value = denormalize_parameter_value(parameter, normalized)
        decimals = parameter.get("decimals", 0)
        text = f"{value:.{decimals}f}"
        if parameter.get("unit"):
            text += f" {parameter['unit']}"
        return text

    def knob_at(self, x, y):
        for index, knob in enumerate(self.knobs):
            if math.hypot(x - knob["center_x"], y - knob["center_y"]) <= knob["radius"] + 12:
                return index
        return None

    def start_drag(self, event):
        self.focus_set()
        x, y = self.canvasx(event.x), self.canvasy(event.y)
        self.active_knob = self.knob_at(x, y)
        self.selected_knob = self.active_knob
        self.drag_changed = False
        if self.active_knob is not None:
            self.drag_origin = (event.y, self.knobs[self.active_knob]["normalized"])
        elif self.effect_switch_bounds:
            left, top, right, bottom = self.effect_switch_bounds
            if (self.on_power_change and left <= x <= right
                    and top <= y <= bottom):
                self.on_power_change(x >= (left + right) / 2)

    def drag(self, event):
        if self.active_knob is None or self.drag_origin is None:
            return
        start_y, start_value = self.drag_origin
        normalized = start_value + (start_y - event.y) / 110
        self.set_knob_value(self.active_knob, normalized, commit=False)

    def finish_drag(self, event):
        if self.active_knob is not None:
            self.drag(event)
        if self.active_knob is not None and self.drag_changed:
            knob = self.knobs[self.active_knob]
            self.on_change(knob["parameter"], knob["index"], knob["normalized"])
        self.active_knob = None
        self.drag_origin = None
        self.drag_changed = False

    def mouse_wheel(self, event, direction=None):
        index = self.knob_at(self.canvasx(event.x), self.canvasy(event.y))
        if index is None:
            if direction is None:
                direction = 1 if event.delta > 0 else -1
            self.yview_scroll(-direction * 2, "units")
            return "break"
        if direction is None:
            direction = 1 if event.delta > 0 else -1
        knob = self.knobs[index]
        parameter = knob["parameter"]
        increment = self.knob_increment(parameter)
        self.active_knob = index
        self.selected_knob = index
        self.focus_set()
        self.set_knob_value(index, knob["normalized"] + direction * increment, commit=True)
        return "break"

    def key_adjust(self, event):
        if self.selected_knob is None or event.keysym not in ("Up", "Right", "Down", "Left"):
            return
        knob = self.knobs[self.selected_knob]
        parameter = knob["parameter"]
        increment = self.knob_increment(parameter)
        direction = 1 if event.keysym in ("Up", "Right") else -1
        self.set_knob_value(self.selected_knob, knob["normalized"] + direction * increment,
                            commit=True)
        return "break"

    @staticmethod
    def knob_increment(parameter):
        if parameter["kind"] == "enum":
            return 1 / max(1, len(parameter["options"]) - 1)
        if parameter.get("step") and parameter["max"] > parameter["min"]:
            return parameter["step"] / (parameter["max"] - parameter["min"])
        return 0.01

    def set_knob_value(self, index, normalized, commit):
        knob = self.knobs[index]
        parameter = knob["parameter"]
        normalized = min(1.0, max(0.0, normalized))
        if parameter["kind"] == "enum":
            step = 1 / max(1, len(parameter["options"]) - 1)
            normalized = round(normalized / step) * step
        elif parameter.get("step"):
            value = denormalize_parameter_value(parameter, normalized)
            value = round(value / parameter["step"]) * parameter["step"]
            normalized = normalize_parameter_value(parameter, value)
        else:
            normalized = round(normalized, 3)
        if math.isclose(normalized, knob["normalized"], abs_tol=1e-9):
            return
        knob["normalized"] = normalized
        self.drag_changed = not commit
        self.redraw()
        if commit:
            self.on_change(parameter, knob["index"], normalized)


class NanoCoreEditor:
    def __init__(self, root):
        self.root = root
        self.root.title("NanoCore Desktop Editor")
        self.root.geometry("1100x720")
        self.root.minsize(820, 600)
        self.protocol = NanoCoreProtocol()
        self.parameter_schema = load_parameter_schema()
        self.parameter_blocks = self.parameter_schema["blocks"] + [self.parameter_schema["synth"]]
        self.parameter_blocks_by_name = {block["name"]: block for block in self.parameter_blocks}
        self.block_states = {block["name"]: None for block in self.parameter_blocks}
        self.chain_order = [
            block_name for block_name in BLOCKS if block_name != "Synth"
        ]
        self.chain_order_known = False
        self.chain_drag_source = None
        self.chain_drag_target = None
        self.chain_drag_widget = None
        self.chain_selected_index = 0
        self.device_settings = None
        self.pending_settings = {}
        self.settings_write_queue = []
        self.preset_names = [None] * PRESET_SLOT_COUNT
        self.preset_names_loaded = False
        self.preset_names_loading = False
        self.pending_preset_name = None
        self.preset_name_next_slot = 0
        self.preset_name_timeouts = set()
        self.pending_active_slot = None
        self.active_preset_read_failed = False
        self.pending_effect_read = None
        self.startup_preset_names_pending = False
        self.effect_parameter_state = {}
        self.outport = None
        self.inport = None
        self.dark = True
        self.connected = False
        self.current_slot = None
        self.ping_thread = None
        self.stop_ping = threading.Event()
        self.build_ui()
        self.refresh_ports()
        self.apply_theme()
        self.root.after(100, self.auto_connect_if_available)

    def build_ui(self):
        self.top = tk.Frame(self.root, height=62)
        self.top.pack(fill="x")
        self.brand = tk.Label(self.top, text="NanoCore Desktop Editor", font=("Arial", 19, "bold"))
        self.brand.pack(side="left", padx=18, pady=12)
        self.status = tk.Label(self.top, text="DISCONNECTED", font=("Arial", 10, "bold"))
        self.status.pack(side="left", padx=20)
        self.theme_btn = tk.Button(self.top, text="Light theme", command=self.toggle_theme)
        self.theme_btn.pack(side="right", padx=14, pady=12)

        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=14, pady=8)

        self.chain_tab = tk.Frame(self.notebook)
        self.preset_tab = tk.Frame(self.notebook)
        self.param_tab = tk.Frame(self.notebook)
        self.settings_tab = tk.Frame(self.notebook)
        self.activity_tab = tk.Frame(self.notebook)
        self.notebook.add(self.settings_tab, text="  SETTINGS  ")
        self.notebook.add(self.chain_tab, text="  CHAIN  ")
        self.notebook.add(self.preset_tab, text="  PRESETS  ")
        self.notebook.add(self.param_tab, text="  EFFECT PARAMETER  ")
        self.notebook.add(self.activity_tab, text="  MIDI  ")

        self.build_chain_editor()
        self.build_presets()
        self.build_parameter_editor()
        self.build_settings_editor()
        self.build_activity()

        self.footer = tk.Label(self.root, text="Unofficial community editor • SysEx communication",
                               anchor="w", padx=16, pady=6)
        self.footer.pack(fill="x")

    def build_chain_editor(self):
        frame = tk.Frame(self.chain_tab)
        frame.pack(fill="both", expand=True, padx=22, pady=18)
        tk.Label(frame, text="EFFECT CHAIN", font=("Arial", 18, "bold")).pack(
            anchor="w", pady=(0, 8))
        tk.Label(
            frame,
            text=("Drag effect buttons into position, or select one and use MOVE UP/DOWN. "
                  "Changes are sent to the connected pedal immediately. The saved "
                  "preset order is loaded on connection. Save the live patch here "
                  "or from PRESETS to keep your changes."),
            wraplength=850, justify="left",
        ).pack(anchor="w", pady=(0, 12))

        self.chain_order_row = tk.Frame(frame)
        self.chain_order_row.pack(fill="x", pady=(4, 12))

        actions = tk.Frame(frame)
        actions.pack(anchor="w")
        self.chain_read_button = tk.Button(
            actions, text="LOAD SAVED ORDER",
            command=self.read_current_effect_parameters)
        self.chain_read_button.pack(anchor="w", pady=(0, 8))
        self.chain_up_button = tk.Button(
            actions, text="MOVE UP",
            command=lambda: self.move_chain_block(-1))
        self.chain_up_button.pack(anchor="w", pady=4)
        self.chain_down_button = tk.Button(
            actions, text="MOVE DOWN",
            command=lambda: self.move_chain_block(1))
        self.chain_down_button.pack(anchor="w", pady=4)
        self.chain_save_button = tk.Button(
            actions, text="SAVE ORDER TO ACTIVE PRESET",
            command=lambda: self.save_to_current_slot(include_chain_order=True))
        self.chain_save_button.pack(anchor="w", pady=4)

        self.chain_order_status = tk.Label(
            frame,
            text="Connect to the pedal, then load the saved order before moving blocks.",
            anchor="w", justify="left", wraplength=850)
        self.chain_order_status.pack(fill="x", pady=(12, 0))
        self.refresh_chain_order_display()

    def refresh_chain_order_display(self, selected_index=0):
        if not hasattr(self, "chain_order_row"):
            return
        for widget in self.chain_order_row.winfo_children():
            widget.destroy()
        self.chain_order_buttons = []
        if self.chain_order:
            selected_index = min(selected_index, len(self.chain_order) - 1)
        self.chain_selected_index = selected_index
        for index, block_name in enumerate(self.chain_order):
            if index:
                tk.Label(
                    self.chain_order_row, text="›", font=("Arial", 18),
                ).pack(side="left", padx=2)
            button = tk.Button(
                self.chain_order_row, text=block_name, width=7, height=2,
                font=("Arial", 10, "bold"), cursor="hand2",
            )
            button.pack(side="left", fill="x", expand=True)
            button.bind(
                "<ButtonPress-1>",
                lambda event, item=index: self.begin_chain_drag(event, item))
            button.bind("<B1-Motion>", self.drag_chain_block)
            button.bind("<ButtonRelease-1>", self.drop_chain_block)
            self.chain_order_buttons.append(button)
        self.update_chain_order_controls()

    def chain_button_at_x(self, x_root):
        if not self.chain_order_buttons:
            return None
        return min(
            range(len(self.chain_order_buttons)),
            key=lambda index: abs(
                x_root - (self.chain_order_buttons[index].winfo_rootx()
                          + self.chain_order_buttons[index].winfo_width() / 2)),
        )

    def style_chain_order_buttons(self):
        if not hasattr(self, "chain_order_buttons"):
            return
        colors = DARK if self.dark else LIGHT
        can_move = self.connected and self.chain_order_known
        for index, button in enumerate(self.chain_order_buttons):
            highlighted = (
                can_move and index in
                (self.chain_selected_index, self.chain_drag_target)
            )
            button.configure(
                bg=colors["accent"] if highlighted else colors["panel2"],
                fg="#111111" if highlighted else colors["fg"],
                activebackground=colors["accent"],
                activeforeground="#111111",
                relief="sunken" if highlighted else "flat",
                state="normal" if can_move else "disabled",
            )

    def handle_chain_order_notification(self, order):
        if order == self.chain_order:
            return
        self.chain_order = order
        self.chain_order_known = True
        self.refresh_chain_order_display()
        self.log_line("Updated effect-chain order from the device.")

    def update_chain_order_controls(self):
        if not hasattr(self, "chain_read_button"):
            return
        can_read = (
            self.connected and self.inport is not None
            and self.current_slot is not None
            and self.pending_effect_read is None
        )
        self.chain_read_button.configure(
            state="normal" if can_read else "disabled")
        can_move = self.connected and self.chain_order_known
        self.chain_up_button.configure(
            state="normal" if can_move else "disabled")
        self.chain_down_button.configure(
            state="normal" if can_move else "disabled")
        can_save = (
            self.connected and self.outport is not None
            and self.current_slot is not None and self.chain_order_known
        )
        self.chain_save_button.configure(
            state="normal" if can_save else "disabled")
        self.style_chain_order_buttons()
        if self.pending_effect_read is not None:
            status = "Reading the saved preset order from the pedal…"
        elif self.chain_order_known:
            status = (
                "Chain order is known. Moves apply live; save the patch "
                "from PRESETS to retain them.")
        else:
            status = (
                "Order not loaded. Connect MIDI input and output, then load the saved "
                "order before moving blocks.")
        self.chain_order_status.config(text=status)

    def move_chain_block(self, direction):
        if not self.connected or self.outport is None:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return
        if not self.chain_order_known:
            messagebox.showwarning(
                "Chain order unknown",
                "Load the saved order from the active preset before moving blocks.")
            return
        if not self.chain_order:
            return
        index = self.chain_selected_index
        target_index = index + direction
        if not 0 <= target_index < len(self.chain_order):
            return

        new_order = list(self.chain_order)
        new_order[index], new_order[target_index] = (
            new_order[target_index], new_order[index])
        self.write_chain_order(new_order, target_index)

    def begin_chain_drag(self, event, index):
        if not self.connected or not self.chain_order_known:
            return
        if not 0 <= index < len(self.chain_order):
            return
        self.chain_drag_source = index
        self.chain_drag_target = index
        self.chain_drag_widget = event.widget
        event.widget.grab_set()
        self.chain_selected_index = index
        self.style_chain_order_buttons()
        self.chain_order_status.config(
            text=f"Dragging {self.chain_order[index]} — drop it at the desired position.")
        return "break"

    def drag_chain_block(self, event):
        if getattr(self, "chain_drag_source", None) is None:
            return
        target_index = self.chain_button_at_x(event.x_root)
        if target_index is not None:
            self.chain_drag_target = target_index
            self.style_chain_order_buttons()
            self.chain_order_status.config(
                text=(f"Move {self.chain_order[self.chain_drag_source]} near "
                      f"{self.chain_order[target_index]}; release to apply."))
        return "break"

    def drop_chain_block(self, event):
        source_index = getattr(self, "chain_drag_source", None)
        self.chain_drag_source = None
        drag_widget = self.chain_drag_widget
        self.chain_drag_widget = None
        if drag_widget is not None and drag_widget.winfo_exists():
            drag_widget.grab_release()
        if source_index is None:
            return
        target_index = self.chain_button_at_x(event.x_root)
        self.chain_drag_target = None
        if target_index is None:
            self.update_chain_order_controls()
            return "break"
        button = self.chain_order_buttons[target_index]
        insert_index = target_index + int(
            event.x_root >= button.winfo_rootx() + button.winfo_width() / 2)
        new_order = list(self.chain_order)
        dragged_block = new_order.pop(source_index)
        if source_index < insert_index:
            insert_index -= 1
        insert_index = max(0, min(len(new_order), insert_index))
        new_order.insert(insert_index, dragged_block)
        if new_order != self.chain_order:
            self.write_chain_order(new_order, insert_index)
        else:
            self.update_chain_order_controls()
        return "break"

    def write_chain_order(self, new_order, selected_index):
        if not self.connected or self.outport is None:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return
        if not self.chain_order_known:
            messagebox.showwarning(
                "Chain order unknown",
                "Load the saved order from the active preset before moving blocks.")
            return
        order_ids = [BLOCKS[block_name] for block_name in new_order]
        prime_message = self.protocol.prime_chain_order()
        order_message = self.protocol.set_chain_order(order_ids)
        if not self.send_sysex(prime_message, "Prime effect-chain order change"):
            return
        if not self.send_sysex(order_message, "Set effect-chain order"):
            self.chain_order_known = False
            self.update_chain_order_controls()
            return

        self.chain_order = new_order
        self.chain_order_known = True
        self.refresh_chain_order_display(selected_index)
        self.log_line("Effect-chain order sent. Save the patch to retain the change.")

    def build_presets(self):
        frame = tk.Frame(self.preset_tab)
        frame.pack(fill="both", expand=True, padx=18, pady=18)
        tk.Label(frame, text="DEVICE PRESETS", font=("Arial", 18, "bold")).pack(anchor="w", pady=(0, 12))
        active_row = tk.Frame(frame)
        active_row.pack(anchor="w", pady=(0, 8))
        self.active_preset_status = tk.Label(
            active_row, text="Active device preset: not read.", anchor="w")
        self.active_preset_status.pack(side="left", padx=5)
        self.read_active_preset_button = tk.Button(
            active_row, text="READ ACTIVE PRESET",
            command=self.request_active_preset)
        self.read_active_preset_button.pack(side="left", padx=8)
        self.update_active_preset_display()

        slotrow = tk.Frame(frame)
        slotrow.pack(anchor="w", pady=8)
        tk.Label(slotrow, text="Preset (1–128):").pack(side="left", padx=5)
        self.slot_var = tk.StringVar(value="41")
        self.preset_choice = tk.StringVar(value="41")
        self.preset_combo = ttk.Combobox(
            slotrow, textvariable=self.preset_choice,
            values=tuple(str(slot) for slot in range(1, PRESET_SLOT_COUNT + 1)),
            state="readonly", width=32, font=("Arial", 14))
        self.preset_combo.pack(side="left", padx=6)
        self.preset_combo.bind("<<ComboboxSelected>>", self.on_preset_selected)
        tk.Button(slotrow, text="RECALL", height=2, width=13,
                  command=self.recall_preset).pack(side="left", padx=6)
        tk.Button(slotrow, text="SAVE CURRENT TO SLOT", height=2,
                  command=self.save_preset).pack(side="left", padx=6)

        preset_status_row = tk.Frame(frame)
        preset_status_row.pack(anchor="w", pady=(2, 8))
        self.preset_names_status = tk.Label(
            preset_status_row, text="Connect with MIDI input to read preset names.",
            anchor="w")
        self.preset_names_status.pack(side="left", padx=5)
        self.preset_names_button = tk.Button(
            preset_status_row, text="READ PRESET NAMES",
            command=self.read_preset_names)
        self.preset_names_button.pack(side="left", padx=8)
        self.update_preset_names_button()

        namerow = tk.Frame(frame)
        namerow.pack(anchor="w", pady=14)
        tk.Label(namerow, text="Preset name (max 8 characters):").pack(side="left", padx=5)
        self.name_var = tk.StringVar()
        tk.Entry(namerow, textvariable=self.name_var, width=16, font=("Arial", 14)).pack(side="left", padx=6)
        tk.Button(namerow, text="RENAME ACTIVE PRESET", height=2,
                  command=self.rename_preset).pack(side="left", padx=6)

        note = ("Preset names are read from the pedal over MIDI when connected. Preset recall "
                "uses MIDI Program Change; the device's displayed preset number is one higher "
                "than the transmitted Program Change value. Saving writes the current live patch "
                "to the selected device slot.")
        tk.Label(frame, text=note, wraplength=800, justify="left").pack(anchor="w", pady=18)

    def preset_dropdown_label(self, slot):
        number = slot + 1
        name = self.preset_names[slot]
        if name:
            return f"{number} - {name}"
        if slot in self.preset_name_timeouts:
            return f"{number} - (no response)"
        if self.preset_names_loaded:
            return f"{number} - (unnamed)"
        return str(number)

    def refresh_preset_dropdown(self):
        values = tuple(
            self.preset_dropdown_label(slot) for slot in range(PRESET_SLOT_COUNT))
        self.preset_combo.configure(values=values)
        selected_slot = max(
            0, min(PRESET_SLOT_COUNT - 1, int(self.slot_var.get()) - 1))
        self.preset_choice.set(values[selected_slot])
        self.update_active_preset_display()

    def update_active_preset_display(self):
        if self.pending_active_slot is not None:
            status = "Reading active preset from the pedal…"
        elif self.active_preset_read_failed:
            status = "Could not read the active preset; use READ ACTIVE PRESET to retry."
        elif self.connected and self.inport is None and self.current_slot is None:
            status = "MIDI input is required to read the active preset."
        elif self.current_slot is None:
            status = "Active device preset: not read."
        else:
            status = f"Active device preset: {self.preset_dropdown_label(self.current_slot)}"
        if hasattr(self, "active_preset_status"):
            self.active_preset_status.config(text=status)
        if hasattr(self, "read_active_preset_button"):
            can_read = (self.connected and self.inport is not None
                        and self.pending_active_slot is None)
            self.read_active_preset_button.configure(
                state="normal" if can_read else "disabled")
        if hasattr(self, "parameter_current_slot_label"):
            self.parameter_current_slot_label.config(text=status)
        if hasattr(self, "save_current_slot_button"):
            can_save = (self.connected and self.outport is not None
                        and self.current_slot is not None)
            self.save_current_slot_button.configure(
                state="normal" if can_save else "disabled")
        self.update_effect_read_controls()

    def on_preset_selected(self, event):
        try:
            number = int(event.widget.get().split(" - ", 1)[0])
        except ValueError:
            return
        self.slot_var.set(str(max(1, min(PRESET_SLOT_COUNT, number))))

    def request_active_preset(self):
        if self.pending_active_slot is not None:
            return
        if not self.connected or self.inport is None:
            self.active_preset_status.config(
                text="MIDI input is required to read the active preset.")
            return
        message = self.protocol.read_active_preset()
        sequence = self.protocol.seq
        self.pending_active_slot = sequence
        self.active_preset_read_failed = False
        self.update_active_preset_display()
        if not self.send_sysex(message, "Read active preset slot"):
            self.pending_active_slot = None
            self.active_preset_read_failed = True
            self.update_active_preset_display()
            return
        self.root.after(
            PRESET_NAME_READ_TIMEOUT_MS,
            lambda key=sequence: self.active_preset_request_timeout(key))

    def active_preset_request_timeout(self, sequence):
        if self.pending_active_slot != sequence:
            return
        self.pending_active_slot = None
        self.active_preset_read_failed = True
        self.update_active_preset_display()
        self.log_line("MIDI ERROR: timed out waiting for the active preset response.")
        self.finish_startup_preset_names()

    def handle_active_preset_response(self, response):
        sequence, slot = response
        if self.pending_active_slot != sequence:
            return
        self.pending_active_slot = None
        self.active_preset_read_failed = False
        if self.current_slot != slot:
            self.effect_parameter_state.clear()
            self.pending_effect_read = None
            self.chain_order_known = False
            self.refresh_chain_order_display()
        self.current_slot = slot
        self.slot_var.set(str(slot + 1))
        self.refresh_preset_dropdown()
        self.on_parameter_block_selected()
        self.log_line(f"Active device preset is {slot + 1}.")
        self.read_current_effect_parameters()
        if self.pending_effect_read is None:
            self.finish_startup_preset_names()

    def update_preset_names_button(self):
        can_read = (self.connected and self.inport is not None
                    and not self.preset_names_loading
                    and not self.startup_preset_names_pending)
        self.preset_names_button.configure(
            state="normal" if can_read else "disabled")

    def read_preset_names(self):
        if self.preset_names_loading or self.startup_preset_names_pending:
            return
        if not self.connected or self.inport is None:
            self.preset_names_status.config(
                text="MIDI input is required to read preset names.")
            self.update_preset_names_button()
            return
        self.preset_names = [None] * PRESET_SLOT_COUNT
        self.preset_names_loaded = False
        self.preset_name_timeouts.clear()
        self.preset_name_next_slot = 0
        self.preset_names_loading = True
        self.pending_preset_name = None
        self.preset_names_status.config(text="Reading preset names from the pedal…")
        self.refresh_preset_dropdown()
        self.update_preset_names_button()
        self.send_next_preset_name_request()

    def send_next_preset_name_request(self):
        if not self.preset_names_loading or self.pending_preset_name is not None:
            return
        if self.preset_name_next_slot >= len(self.preset_names):
            self.preset_names_loading = False
            self.preset_names_loaded = True
            self.refresh_preset_dropdown()
            status = ("Preset names loaded; some slots did not respond."
                      if self.preset_name_timeouts else "Preset names loaded.")
            self.preset_names_status.config(text=status)
            self.update_preset_names_button()
            return

        slot = self.preset_name_next_slot
        message = self.protocol.read_preset_name(slot)
        sequence = self.protocol.seq
        self.pending_preset_name = (sequence, slot)
        self.preset_names_status.config(
            text=f"Reading preset names: {slot + 1} of {len(self.preset_names)}…")
        if not self.send_sysex(message, f"Read preset name for slot {slot + 1}"):
            self.pending_preset_name = None
            self.preset_names_loading = False
            self.preset_names_status.config(text="Could not send preset-name request.")
            self.update_preset_names_button()
            return
        self.root.after(
            PRESET_NAME_READ_TIMEOUT_MS,
            lambda key=(sequence, slot): self.preset_name_request_timeout(key))

    def finish_startup_preset_names(self):
        if not self.startup_preset_names_pending:
            return
        self.startup_preset_names_pending = False
        self.read_preset_names()

    def preset_name_request_timeout(self, key):
        if self.pending_preset_name != key:
            return
        self.pending_preset_name = None
        _, slot = key
        if slot == 0:
            self.preset_names_loading = False
            self.preset_names_status.config(
                text="No preset-name response; this device may not support name reading.")
            self.update_preset_names_button()
            return
        self.preset_name_timeouts.add(slot)
        self.preset_name_next_slot = slot + 1
        self.refresh_preset_dropdown()
        self.send_next_preset_name_request()

    def handle_preset_name_response(self, response):
        sequence, slot, offset, name = response
        if self.pending_preset_name != (sequence, slot) or offset != 0:
            return
        self.pending_preset_name = None
        self.preset_names[slot] = name
        self.preset_name_next_slot = slot + 1
        self.refresh_preset_dropdown()
        self.send_next_preset_name_request()

    def update_effect_read_controls(self):
        if not hasattr(self, "read_effect_parameters_button"):
            return
        can_read = (
            self.connected and self.inport is not None
            and self.current_slot is not None
            and self.pending_effect_read is None
        )
        self.read_effect_parameters_button.configure(
            state="normal" if can_read else "disabled")
        if self.pending_effect_read is not None:
            status = f"Reading effect parameters from preset {self.pending_effect_read['slot'] + 1}…"
        elif self.current_slot is None:
            status = "Connect and read the active preset before reading its parameters."
        elif self.current_slot in self.effect_parameter_state:
            status = f"Device parameter values loaded from preset {self.current_slot + 1}."
        elif not self.connected or self.inport is None:
            status = "Connect MIDI input to read current effect parameters."
        else:
            status = f"Ready to read effect parameters from preset {self.current_slot + 1}."
        self.effect_read_status.config(text=status)
        self.update_chain_order_controls()

    def read_current_effect_parameters(self):
        if self.pending_effect_read is not None:
            return
        if not self.connected or self.inport is None:
            self.effect_read_status.config(
                text="MIDI input is required to read current effect parameters.")
            return
        if self.current_slot is None:
            self.effect_read_status.config(
                text="Read the active device preset before reading its parameters.")
            return
        self.chain_order_known = False
        self.pending_effect_read = {
            "slot": self.current_slot,
            "sequence": self.protocol.seq,
            "request_sequence": None,
            "offset": 0,
            "data": bytearray(),
            "last_chunk_length": None,
            "first_page_raw": None,
        }
        self.effect_parameter_state.pop(self.current_slot, None)
        self.on_parameter_type_selected()
        self.request_effect_parameter_page()

    def request_effect_parameter_page(self):
        pending = self.pending_effect_read
        if pending is None:
            return
        if pending["offset"] >= PRESET_READ_MAX_LENGTH:
            self.finish_effect_parameter_read()
            return
        message = self.protocol.read_preset_page(
            pending["slot"], pending["offset"])
        pending["request_sequence"] = self.protocol.seq
        if pending["offset"] == 0:
            pending["sequence"] = self.protocol.seq
        self.update_effect_read_controls()
        if not self.send_sysex(
                message,
                f"Read effect parameters from preset {pending['slot'] + 1}, "
                f"offset {pending['offset']}"):
            self.pending_effect_read = None
            self.update_effect_read_controls()
            self.finish_startup_preset_names()
            return
        sequence = pending["request_sequence"]
        self.root.after(
            PRESET_PAGE_READ_TIMEOUT_MS,
            lambda key=sequence: self.effect_parameter_page_timeout(key))

    def effect_parameter_page_timeout(self, sequence):
        pending = self.pending_effect_read
        if pending is None or pending["request_sequence"] != sequence:
            return
        if pending["data"]:
            self.finish_effect_parameter_read()
            return
        self.pending_effect_read = None
        self.update_effect_read_controls()
        self.effect_read_status.config(
            text="No current parameter data was returned by the pedal.")
        self.log_line("MIDI ERROR: timed out reading current effect parameters.")
        self.finish_startup_preset_names()

    def handle_effect_parameter_page(self, response, raw_frame):
        sequence, slot, offset, _tag, data = response
        pending = self.pending_effect_read
        if (pending is None or pending["request_sequence"] != sequence
                or pending["slot"] != slot or pending["offset"] != offset):
            return

        pending["request_sequence"] = None
        if offset == 0:
            pending["first_page_raw"] = bytes(raw_frame)
        previous_length = pending["last_chunk_length"]
        pending["data"].extend(data)
        if (not data or (previous_length is not None
                         and len(data) < previous_length)
                or len(pending["data"]) >= PRESET_READ_MAX_LENGTH):
            self.finish_effect_parameter_read()
            return
        pending["last_chunk_length"] = len(data)
        pending["offset"] = len(pending["data"])
        self.request_effect_parameter_page()

    def finish_effect_parameter_read(self):
        pending = self.pending_effect_read
        if pending is None:
            return
        data = pending["data"]
        slot = pending["slot"]
        sequence = pending["sequence"]
        first_page = build_preset_page_frame(
            sequence, slot, 0, data[:PRESET_PAGE_READ_LENGTH])
        second_data = data[PRESET_PAGE_READ_LENGTH:]
        second_page = (
            build_preset_page_frame(
                sequence, slot, PRESET_PAGE_READ_LENGTH, second_data)
            if second_data else None
        )
        try:
            chain_order = decode_stored_chain_order(pending["first_page_raw"])
            states = decode_stored_effect_blocks(first_page, second_page)
        except (IndexError, struct.error, ValueError) as exc:
            self.pending_effect_read = None
            self.update_effect_read_controls()
            self.effect_read_status.config(
                text="Could not decode the current effect parameters.")
            self.log_line(f"MIDI ERROR: invalid current parameter data: {exc}")
            self.finish_startup_preset_names()
            return
        if chain_order is not None:
            self.chain_order = chain_order
            self.chain_order_known = True
        elif not self.chain_order_known:
            self.log_line(
                "MIDI WARNING: preset data returned without a valid saved chain order.")
        self.refresh_chain_order_display()
        states = {
            block_name: state
            for block_name, state in states.items()
            if block_name in self.parameter_blocks_by_name
            and any(effect["id"] == state["variant"]
                    for effect in self.parameter_blocks_by_name[block_name]["types"])
        }
        self.pending_effect_read = None
        if not states:
            self.update_effect_read_controls()
            self.effect_read_status.config(
                text="The pedal returned no recognizable effect parameters.")
            self.log_line("MIDI ERROR: no recognizable effect parameters in preset data.")
            self.finish_startup_preset_names()
            return
        self.effect_parameter_state[slot] = states
        for block_name, state in states.items():
            if block_name in self.block_states:
                self.block_states[block_name] = state["on"]
        self.apply_effect_parameter_state_to_selection()
        self.update_effect_read_controls()
        self.log_line(
            f"Read current effect parameters from device preset {slot + 1}.")
        self.finish_startup_preset_names()

    def apply_effect_parameter_state_to_selection(self):
        block_name = self.block_var.get()
        state = self.effect_parameter_state.get(self.current_slot, {}).get(block_name)
        if state is not None:
            self.block_states[block_name] = state["on"]
            matching_effect = next(
                (effect for effect in self.parameter_blocks_by_name[block_name]["types"]
                 if effect["id"] == state["variant"]),
                None,
            )
            if matching_effect is not None:
                type_name = (
                    f"{matching_effect['name']} [{matching_effect['id']}]")
                self.type_var.set(type_name)
                self.on_parameter_type_selected()
                return
        self.on_parameter_type_selected()

    def build_parameter_editor(self):
        outer = tk.Frame(self.param_tab)
        outer.pack(fill="both", expand=True, padx=18, pady=14)
        tk.Label(outer, text="LIVE PARAMETER CONTROL", font=("Arial", 18, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 8))
        controls = tk.Frame(outer)
        controls.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        controls.grid_columnconfigure(0, weight=1)
        controls.grid_columnconfigure(1, weight=2)

        self.block_var = tk.StringVar(value=self.parameter_blocks[0]["name"])
        tk.Label(controls, text="EFFECT BLOCK").grid(row=0, column=0, sticky="w", padx=5)
        tk.Label(controls, text="EFFECT TYPE").grid(row=0, column=1, sticky="w", padx=5)
        self.block_combo = ttk.Combobox(
            controls, textvariable=self.block_var,
            values=[block["name"] for block in self.parameter_blocks],
            state="readonly", width=24)
        self.block_combo.grid(row=1, column=0, padx=5, sticky="ew")
        self.block_combo.bind("<<ComboboxSelected>>", self.on_parameter_block_selected)

        self.type_var = tk.StringVar()
        self.type_combo = ttk.Combobox(controls, textvariable=self.type_var,
                                       state="readonly", width=42)
        self.type_combo.grid(row=1, column=1, padx=5, sticky="ew")
        self.type_combo.bind("<<ComboboxSelected>>", self.on_parameter_type_selected)

        pedal = tk.Frame(outer)
        pedal.grid(row=2, column=0, sticky="nsew")
        outer.grid_rowconfigure(2, weight=1)
        outer.grid_columnconfigure(0, weight=1)
        self.pedal_control = PedalControl(
            pedal, self.send_parameter_value, self.set_effect_enabled)
        self.pedal_control.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(pedal, orient="vertical", command=self.pedal_control.yview)
        scrollbar.pack(side="right", fill="y")
        self.pedal_control.configure(yscrollcommand=scrollbar.set)
        self.effect_read_status = tk.Label(
            outer, text="Read the active preset to load device parameter values.",
            anchor="w")
        self.effect_read_status.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        warning = (
            "Drag a knob (sent on release) or use the wheel/arrow keys (sent per step). "
            "Use BYPASS/ON on the pedal to toggle the selected block. The type menu selects "
            "parameter metadata only—it does not change the pedal's effect."
        )
        tk.Label(outer, text=warning, wraplength=900, justify="left",
                 font=("Arial", 10)).grid(row=4, column=0, sticky="w", pady=(8, 0))
        actions = tk.Frame(outer)
        actions.grid(row=5, column=0, sticky="ew", pady=(8, 0))
        self.read_effect_parameters_button = tk.Button(
            actions, text="READ CURRENT PARAMETERS",
            command=self.read_current_effect_parameters)
        self.read_effect_parameters_button.pack(side="left", padx=5)
        self.parameter_current_slot_label = tk.Label(
            actions, text="Active device preset: not read.", anchor="w")
        self.parameter_current_slot_label.pack(side="left", padx=5)
        self.save_current_slot_button = tk.Button(
            actions, text="SAVE TO CURRENT SLOT",
            command=self.save_to_current_slot)
        self.save_current_slot_button.pack(side="right", padx=5)
        self.update_effect_read_controls()
        self.update_active_preset_display()
        self.on_parameter_block_selected()

    def build_settings_editor(self):
        outer = tk.Frame(self.settings_tab)
        outer.pack(fill="both", expand=True, padx=22, pady=18)
        tk.Label(outer, text="GLOBAL PEDAL SETTINGS",
                 font=("Arial", 18, "bold")).pack(anchor="w", pady=(0, 6))
        tk.Label(
            outer,
            text=("These settings belong to the pedal, not an individual preset. "
                  "Rotate or drag a knob to apply its setting automatically."),
            wraplength=850, justify="left",
        ).pack(anchor="w", pady=(0, 10))
        self.settings_status = tk.Label(
            outer, text="Connect with MIDI input and output, then read settings.",
            anchor="w")
        self.settings_status.pack(fill="x", pady=(0, 8))

        pedal = tk.Frame(outer)
        pedal.pack(fill="both", expand=True)
        self.settings_control = PedalControl(
            pedal, self.on_global_setting_knob, show_effect_switch=False)
        self.settings_control.pack(side="left", fill="both", expand=True)
        scrollbar = ttk.Scrollbar(
            pedal, orient="vertical", command=self.settings_control.yview)
        scrollbar.pack(side="right", fill="y")
        self.settings_control.configure(yscrollcommand=scrollbar.set)
        self.settings_control.set_parameters("GLOBAL SETTINGS", [])

        buttons = tk.Frame(outer)
        buttons.pack(anchor="w", pady=(8, 0))
        self.read_settings_button = tk.Button(
            buttons, text="READ FROM PEDAL", command=self.request_global_settings)
        self.read_settings_button.pack(side="left")
        self.set_settings_controls_enabled(False)

    def set_settings_controls_enabled(self, enabled):
        self.settings_control.configure(state="normal" if enabled else "disabled")

    def update_settings_buttons(self):
        pending_read = any(command == 0x65 for _, command in self.pending_settings)
        busy = bool(self.pending_settings)
        can_read = self.connected and self.inport is not None and not busy
        self.read_settings_button.configure(
            state="normal" if can_read else "disabled")
        can_adjust = (self.device_settings is not None and self.connected
                      and not pending_read)
        self.set_settings_controls_enabled(can_adjust)

    def request_global_settings(self):
        if not self.connected or self.inport is None:
            messagebox.showwarning(
                "MIDI input required",
                "Connect both MIDI input and output to read and verify device settings.")
            return
        message = self.protocol.read_global_settings()
        key = (self.protocol.seq, 0x65)
        self.pending_settings[key] = {"changes": None}
        self.settings_status.config(text="Reading settings from the pedal…")
        self.update_settings_buttons()
        if not self.send_sysex(message, "Read global settings"):
            self.pending_settings.pop(key, None)
            self.settings_status.config(text="Could not send settings request.")
            self.update_settings_buttons()
            return
        self.root.after(5000, lambda pending_key=key: self.settings_request_timeout(pending_key))

    @staticmethod
    def global_settings_parameters(settings):
        parameters = []
        for name, label in (
                ("wireless_enabled", "Wireless"),
                ("loopback_enabled", "Loopback")):
            parameters.append(({
                "id": name, "kind": "enum", "label": label,
                "options": ["Off", "On"],
                "default": int(settings[name]),
            }, name))
        for name, label, low, high, unit in (
                ("input_gain_db", "Input Gain", -20, 20, "dB"),
                ("usb_volume", "USB Volume", 0, 100, "%"),
                ("bt_volume", "Bluetooth Volume", 0, 100, "%")):
            parameters.append(({
                "id": name, "kind": "range", "label": label,
                "min": low, "max": high, "default": settings[name],
                "decimals": 0, "unit": unit, "step": 1,
            }, name))
        channel = settings["midi_channel"]
        parameters.append(({
            "id": "midi_channel", "kind": "enum", "label": "MIDI Channel",
            "options": ["Omni"] + [str(value) for value in range(1, 17)],
            "default": channel,
        }, "midi_channel"))
        return parameters

    def refresh_settings_control(self):
        if self.device_settings is None:
            self.settings_control.set_parameters("GLOBAL SETTINGS", [])
            return
        values = dict(self.device_settings)
        values.update(dict(self.settings_write_queue))
        self.settings_control.set_parameters(
            "GLOBAL SETTINGS", self.global_settings_parameters(values))

    def on_global_setting_knob(self, parameter, name, normalized):
        if self.device_settings is None:
            return
        if parameter["kind"] == "enum":
            value = round(normalized * (len(parameter["options"]) - 1))
            if name in ("wireless_enabled", "loopback_enabled"):
                value = bool(value)
        else:
            value = round(denormalize_parameter_value(parameter, normalized))
        self.queue_global_setting(name, value)

    def queue_global_setting(self, name, value):
        if self.device_settings is None or not self.connected:
            return
        pending_changes = {}
        for request in self.pending_settings.values():
            pending_changes.update(request["changes"] or {})
        queued_changes = dict(self.settings_write_queue)
        current_target = queued_changes.get(
            name, pending_changes.get(name, self.device_settings[name]))
        if value == current_target:
            return

        self.settings_write_queue = [
            item for item in self.settings_write_queue if item[0] != name]
        pending_target = pending_changes.get(name, self.device_settings[name])
        if value != pending_target:
            self.settings_write_queue.append((name, value))
        self.send_next_global_setting()

    def send_next_global_setting(self):
        if self.pending_settings:
            return
        while self.settings_write_queue:
            name, value = self.settings_write_queue.pop(0)
            if value == self.device_settings[name]:
                continue
            break
        else:
            self.settings_status.config(text="Settings match the pedal.")
            self.update_settings_buttons()
            return
        try:
            message = self.protocol.write_global_setting(name, value)
        except ValueError as exc:
            self.settings_write_queue.clear()
            self.refresh_settings_control()
            self.settings_status.config(text="Invalid setting; no changes were sent.")
            self.update_settings_buttons()
            messagebox.showerror("Invalid setting", str(exc))
            return
        key = (self.protocol.seq, 0x66)
        self.pending_settings[key] = {"changes": {name: value}}
        self.settings_status.config(text=f"Applying {name.replace('_', ' ')}…")
        self.update_settings_buttons()
        if not self.send_sysex(message, f"Set {name.replace('_', ' ')}"):
            self.pending_settings.pop(key, None)
            self.settings_write_queue.clear()
            self.refresh_settings_control()
            self.settings_status.config(text="Could not send setting; remaining changes were stopped.")
            self.update_settings_buttons()
            return
        self.root.after(5000, lambda pending_key=key: self.settings_request_timeout(pending_key))

    def settings_request_timeout(self, key):
        pending = self.pending_settings.pop(key, None)
        if pending is None:
            return
        self.settings_write_queue.clear()
        self.device_settings = None
        self.refresh_settings_control()
        self.settings_status.config(text="No settings response received from the pedal.")
        self.update_settings_buttons()
        self.log_line("MIDI ERROR: timed out waiting for the global settings response.")
        messagebox.showerror(
            "Settings timeout",
            "The pedal did not confirm the settings request. Check the MIDI input connection.")

    def handle_device_response(self, response):
        sequence, command, settings = response
        key = (sequence, command)
        pending = self.pending_settings.pop(key, None)
        if pending is None:
            return
        changes = pending["changes"]
        mismatches = [
            name for name, expected in (changes or {}).items()
            if settings[name] != expected
        ]
        self.device_settings = settings
        self.refresh_settings_control()
        if mismatches:
            self.settings_write_queue.clear()
            self.refresh_settings_control()
            message = "The pedal did not apply: " + ", ".join(mismatches)
            self.settings_status.config(text=message)
            self.log_line(f"MIDI ERROR: {message}")
            messagebox.showerror("Settings verification failed", message)
            self.update_settings_buttons()
        elif self.settings_write_queue:
            self.send_next_global_setting()
        else:
            self.settings_status.config(text="Settings confirmed by the pedal.")
            self.log_line("Global settings confirmed by the pedal.")
            self.update_settings_buttons()

    def handle_invalid_device_response(self, error):
        if self.pending_settings:
            self.pending_settings.clear()
            self.settings_write_queue.clear()
            self.device_settings = None
            self.refresh_settings_control()
            self.settings_status.config(text="Could not decode the pedal settings response.")
            self.update_settings_buttons()
            messagebox.showerror("Invalid device response", str(error))
        self.log_line(f"MIDI ERROR: could not decode NanoCore response: {error}")

    def on_parameter_block_selected(self, event=None):
        block_name = event.widget.get() if event is not None else self.block_var.get()
        block = self.parameter_blocks_by_name[block_name]
        types = block["types"]
        self.type_options = {
            f"{effect['name']} [{effect['id']}]": effect for effect in types
        }
        type_names = list(self.type_options)
        self.type_combo["values"] = type_names
        if type_names:
            state = self.effect_parameter_state.get(
                self.current_slot, {}).get(block_name)
            actual_effect = next(
                (effect for effect in types
                 if state is not None and effect["id"] == state["variant"]),
                None,
            )
            effect = actual_effect or self.type_options[type_names[0]]
            self.type_var.set(f"{effect['name']} [{effect['id']}]")
            self.on_parameter_type_selected()

    def on_parameter_type_selected(self, event=None):
        type_name = event.widget.get() if event is not None else self.type_var.get()
        self.selected_effect = self.type_options[type_name]
        block = self.parameter_blocks_by_name[self.block_var.get()]
        state = self.effect_parameter_state.get(
            self.current_slot, {}).get(block["name"])
        self.parameter_options = [
            (parameter, parameter_wire_index(block, self.selected_effect, parameter))
            for parameter in block.get("commonParams", [])
        ]
        self.parameter_options.extend(
            (parameter, parameter_wire_index(block, self.selected_effect, parameter))
            for parameter in self.selected_effect["params"]
        )
        if state is not None and state["variant"] == self.selected_effect["id"]:
            parameters_with_values = []
            for parameter, index in self.parameter_options:
                if index < len(state["values"]):
                    parameter = dict(parameter)
                    normalized = state["values"][index]
                    if parameter["kind"] == "enum":
                        parameter["default"] = round(
                            normalized * (len(parameter["options"]) - 1))
                    else:
                        parameter["default"] = denormalize_parameter_value(
                            parameter, normalized)
                parameters_with_values.append((parameter, index))
            self.parameter_options = parameters_with_values
        self.pedal_control.set_parameters(
            f"{block['name']}  •  {self.selected_effect['name']}",
            self.parameter_options,
            state["on"] if state is not None else self.block_states[block["name"]],
        )

    def set_effect_enabled(self, enabled):
        block_name = self.block_var.get()
        block = self.parameter_blocks_by_name[block_name]
        on_off_cc = block.get("onOffCC")
        if on_off_cc is not None:
            sent = self.send_cc(
                on_off_cc, 127 if enabled else 0,
                f"{block_name} {'on' if enabled else 'bypass'}")
        else:
            field_id = block.get("sysexOnOffField")
            if field_id is None:
                messagebox.showerror(
                    "Unsupported effect block",
                    f"No on/off control is defined for {block_name}.")
                return
            sent = self.send_sysex(
                self.protocol.set_block_enabled_field(field_id, enabled),
                f"{block_name} {'on' if enabled else 'bypass'}")
        if sent:
            self.block_states[block_name] = enabled
            self.pedal_control.set_effect_state(enabled)
            state = self.effect_parameter_state.get(self.current_slot, {}).get(block_name)
            if state is not None:
                state["on"] = enabled

    def send_parameter_value(self, parameter, index, normalized):
        block_name = self.block_var.get()
        effect_name = self.selected_effect["name"]
        value = PedalControl.parameter_value_text({
            "parameter": parameter,
            "normalized": normalized,
        })
        message = self.protocol.set_parameter(BLOCKS[block_name], index, normalized)
        sent = self.send_sysex(
            message,
            f"{block_name} {effect_name}: {parameter['label']} = {value} "
            f"(SysEx index {index})",
        )
        state = self.effect_parameter_state.get(self.current_slot, {}).get(block_name)
        if (sent and state is not None
                and state["variant"] == self.selected_effect["id"]):
            while len(state["values"]) <= index:
                state["values"].append(0.0)
            state["values"][index] = normalized

    def build_activity(self):
        self.connection = tk.Frame(self.activity_tab)
        self.connection.pack(fill="x", padx=10, pady=10)
        tk.Label(self.connection, text="MIDI OUTPUT").grid(
            row=0, column=0, sticky="w", padx=6)
        tk.Label(self.connection, text="MIDI INPUT").grid(
            row=0, column=2, sticky="w", padx=6)
        self.out_var = tk.StringVar()
        self.in_var = tk.StringVar()
        self.out_combo = ttk.Combobox(
            self.connection, textvariable=self.out_var, state="readonly", width=34)
        self.in_combo = ttk.Combobox(
            self.connection, textvariable=self.in_var, state="readonly", width=34)
        self.out_combo.grid(row=1, column=0, padx=6, pady=5, sticky="ew")
        self.in_combo.grid(row=1, column=2, padx=6, pady=5, sticky="ew")
        self.connection.grid_columnconfigure(0, weight=1)
        self.connection.grid_columnconfigure(2, weight=1)
        self.refresh_btn = tk.Button(
            self.connection, text="Refresh", command=self.refresh_ports)
        self.refresh_btn.grid(row=1, column=1, padx=5)
        self.connect_btn = tk.Button(
            self.connection, text="CONNECT", command=self.toggle_connection,
            font=("Arial", 11, "bold"), padx=18)
        self.connect_btn.grid(row=1, column=3, padx=8)

        log_frame = tk.Frame(self.activity_tab)
        log_frame.pack(fill="both", expand=True, padx=10, pady=10)
        self.log = tk.Text(
            log_frame, height=15, wrap="word", state="disabled",
            font=("Courier", 10))
        self.log_scrollbar = ttk.Scrollbar(
            log_frame, orient="vertical", command=self.log.yview)
        self.log.configure(yscrollcommand=self.log_scrollbar.set)
        self.log.grid(row=0, column=0, sticky="nsew")
        self.log_scrollbar.grid(row=0, column=1, sticky="ns")
        log_frame.grid_rowconfigure(0, weight=1)
        log_frame.grid_columnconfigure(0, weight=1)

    def log_line(self, text):
        follow_tail = self.log.yview()[1] >= 0.999
        self.log.configure(state="normal")
        self.log.insert("end", time.strftime("%H:%M:%S ") + text + "\n")
        if follow_tail:
            self.log.see("end")
        self.log.configure(state="disabled")

    def refresh_ports(self):
        if mido is None:
            messagebox.showerror("Missing MIDI library",
                "Install dependencies with:\npython3 -m pip install mido python-rtmidi")
            return
        try:
            outs = mido.get_output_names()
            ins = mido.get_input_names()
            self.out_combo["values"] = outs
            self.in_combo["values"] = ins
            if self.out_var.get() not in outs:
                if DEFAULT_NANOCORE_MIDI_PORT in outs:
                    self.out_var.set(DEFAULT_NANOCORE_MIDI_PORT)
                elif outs:
                    self.out_var.set(outs[0])
                else:
                    self.out_var.set("")
            if self.in_var.get() not in ins:
                if DEFAULT_NANOCORE_MIDI_PORT in ins:
                    match = DEFAULT_NANOCORE_MIDI_PORT
                elif ins:
                    match = next(
                        (port for port in ins
                         if "nano" in port.lower() or "livtra" in port.lower()),
                        ins[0])
                else:
                    match = ""
                self.in_var.set(match)
            self.log_line(f"Found {len(outs)} MIDI output(s), {len(ins)} MIDI input(s).")
        except Exception as exc:
            messagebox.showerror("MIDI error", str(exc))

    def toggle_connection(self):
        if self.connected:
            self.disconnect()
        else:
            self.connect()

    def auto_connect_if_available(self):
        if (not self.connected
                and self.out_var.get() == DEFAULT_NANOCORE_MIDI_PORT
                and self.in_var.get() == DEFAULT_NANOCORE_MIDI_PORT):
            self.connect()

    def connect(self):
        if mido is None:
            return
        out_name, in_name = self.out_var.get(), self.in_var.get()
        if not out_name:
            messagebox.showwarning("Select MIDI output", "Choose the NanoCore MIDI output first.")
            return
        try:
            self.outport = mido.open_output(out_name)
            if in_name:
                try:
                    self.inport = mido.open_input(in_name, callback=self.midi_input)
                except Exception as exc:
                    self.log_line(f"Input unavailable (output-only connection): {exc}")
            self.connected = True
            self.status.config(text="CONNECTED", fg="#36c879")
            self.connect_btn.config(text="DISCONNECT")
            self.log_line(f"Connected: {out_name}")
            self.send_sysex(self.protocol.ping(), "NanoCore heartbeat")
            if self.inport is not None:
                self.request_global_settings()
                self.startup_preset_names_pending = True
                self.preset_names_status.config(
                    text="Loading the active preset before reading preset names…")
                self.update_preset_names_button()
                self.request_active_preset()
                if self.pending_active_slot is None:
                    self.finish_startup_preset_names()
            else:
                self.settings_status.config(
                    text="MIDI input is required to read and verify global settings.")
                self.update_settings_buttons()
                self.preset_names_status.config(
                    text="MIDI input is required to read preset names.")
                self.update_preset_names_button()
                self.update_active_preset_display()
            self.stop_ping.clear()
            self.ping_thread = threading.Thread(target=self.ping_loop, daemon=True)
            self.ping_thread.start()
        except Exception as exc:
            self.disconnect()
            messagebox.showerror("Connection failed", str(exc))

    def disconnect(self):
        self.stop_ping.set()
        for port_name in ("inport", "outport"):
            port = getattr(self, port_name)
            if port:
                try:
                    port.close()
                except Exception:
                    pass
                setattr(self, port_name, None)
        self.connected = False
        self.pending_settings.clear()
        self.settings_write_queue.clear()
        self.device_settings = None
        self.pending_preset_name = None
        self.preset_names_loading = False
        self.pending_active_slot = None
        self.current_slot = None
        self.active_preset_read_failed = False
        self.pending_effect_read = None
        self.startup_preset_names_pending = False
        self.effect_parameter_state.clear()
        self.chain_order_known = False
        self.chain_drag_source = None
        self.chain_drag_target = None
        self.update_chain_order_controls()
        self.status.config(text="DISCONNECTED", fg="#d65b5b")
        self.connect_btn.config(text="CONNECT")
        if hasattr(self, "settings_status"):
            self.refresh_settings_control()
            self.settings_status.config(
                text="Connect with MIDI input and output, then read settings.")
            self.update_settings_buttons()
        if hasattr(self, "preset_names_status"):
            self.preset_names_status.config(
                text="Disconnected; showing the last-read preset names.")
            self.update_preset_names_button()
        self.update_active_preset_display()
        self.log_line("Disconnected.")

    def ping_loop(self):
        while not self.stop_ping.wait(3.0):
            if self.connected:
                self.send_sysex(self.protocol.ping(), "Heartbeat")

    def midi_input(self, message):
        message_text = str(message)
        self.root.after(0, lambda text=message_text: self.log_line(f"IN  {text}"))
        if getattr(message, "type", None) != "sysex":
            return
        data = bytes(message.data)
        chain_order = parse_chain_order_notification(data)
        if chain_order is not None:
            self.root.after(
                0, lambda order=chain_order:
                self.handle_chain_order_notification(order))
            return
        stripped_prefix = bytes((0x7D, 0x4E, 0x43, 0x71))
        full_prefix = b"\xf0" + stripped_prefix
        if not data.startswith(stripped_prefix) and not data.startswith(full_prefix):
            return
        try:
            page_response = parse_preset_page_response(data)
            pending = self.pending_effect_read
            if (page_response is not None and pending is not None
                    and pending["request_sequence"] == page_response[0]
                    and pending["slot"] == page_response[1]
                    and pending["offset"] == page_response[2]):
                self.root.after(
                    0, lambda result=page_response, raw=bytes(data):
                    self.handle_effect_parameter_page(result, raw))
                return
            active_response = parse_active_preset_response(data)
            if active_response is not None:
                self.root.after(
                    0, lambda result=active_response:
                    self.handle_active_preset_response(result))
                return
            preset_response = parse_preset_name_response(data)
            if preset_response is not None:
                self.root.after(
                    0, lambda result=preset_response:
                    self.handle_preset_name_response(result))
                return
            response = parse_global_settings_response(data)
        except ValueError as exc:
            self.root.after(0, lambda error=str(exc): self.handle_invalid_device_response(error))
            return
        if response is not None:
            self.root.after(
                0, lambda result=response: self.handle_device_response(result))

    def send_sysex(self, data, description):
        if not self.connected or not self.outport:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return False
        try:
            self.outport.send(mido.Message("sysex", data=data[1:-1]))
            self.log_line(f"OUT SysEx — {description}")
            return True
        except Exception as exc:
            self.log_line(f"MIDI SEND ERROR: {exc}")
            messagebox.showerror("MIDI send error", str(exc))
            return False

    def send_cc(self, cc, value, description):
        if not self.connected or not self.outport:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return False
        try:
            self.outport.send(mido.Message("control_change", channel=0,
                                           control=cc, value=value))
            self.log_line(f"OUT CC{cc}={value} — {description}")
            return True
        except Exception as exc:
            self.log_line(f"MIDI SEND ERROR: {exc}")
            messagebox.showerror("MIDI send error", str(exc))
            return False

    def recall_preset(self):
        number = max(1, min(PRESET_SLOT_COUNT, int(self.slot_var.get())))
        pc = number - 1
        if not self.connected or not self.outport:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return
        self.outport.send(mido.Message("program_change", channel=0, program=pc))
        self.pending_active_slot = None
        self.active_preset_read_failed = False
        self.pending_effect_read = None
        self.effect_parameter_state.pop(pc, None)
        self.chain_order_known = False
        self.current_slot = pc
        self.refresh_preset_dropdown()
        self.on_parameter_block_selected()
        self.log_line(f"OUT Program Change {pc} — recall device preset {number}")

    def save_preset(self):
        number = max(1, min(PRESET_SLOT_COUNT, int(self.slot_var.get())))
        if messagebox.askyesno("Confirm save",
             f"Save the currently loaded live patch to device preset slot {number}?"):
            self.send_sysex(self.protocol.save_preset(number - 1), f"Save current patch to slot {number}")

    def save_to_current_slot(self, include_chain_order=False):
        if not self.connected or self.outport is None:
            messagebox.showwarning("Not connected", "Connect to the NanoCore first.")
            return
        if self.current_slot is None:
            messagebox.showwarning(
                "Active preset unknown",
                "Read the active preset from the device or recall a preset first.")
            return
        if include_chain_order and not self.chain_order_known:
            messagebox.showwarning(
                "Chain order unknown",
                "Load the active preset's chain order before saving it.")
            return
        number = self.current_slot + 1
        name = self.preset_names[self.current_slot]
        name_text = f" ({name})" if name else ""
        content = (
            "the current live patch, including its effect-chain order"
            if include_chain_order else "the current live patch"
        )
        if messagebox.askyesno(
                "Confirm save",
                f"Save {content} to active preset slot {number}{name_text}?"):
            self.send_sysex(
                self.protocol.save_preset(self.current_slot),
                f"Save current patch to active slot {number}")

    def rename_preset(self):
        name = self.name_var.get().strip()
        if not name:
            messagebox.showwarning("Preset name", "Enter a preset name.")
            return
        if self.send_sysex(self.protocol.rename_preset(name), f"Rename active preset to {name[:8]}"):
            if self.current_slot is not None:
                self.preset_names[self.current_slot] = name[:8]
                self.preset_name_timeouts.discard(self.current_slot)
                self.refresh_preset_dropdown()
            self.log_line("Preset rename sent. Save the patch to a device slot to retain the name.")

    def toggle_theme(self):
        self.dark = not self.dark
        self.theme_btn.config(text="Light theme" if self.dark else "Dark theme")
        self.apply_theme()

    def apply_theme(self):
        c = DARK if self.dark else LIGHT
        self.root.configure(bg=c["bg"])
        for widget in (self.top, self.connection, self.chain_tab, self.preset_tab,
                       self.param_tab, self.settings_tab, self.activity_tab, self.footer):
            widget.configure(bg=c["bg"])
        for widget in self.top.winfo_children():
            if isinstance(widget, tk.Label):
                widget.configure(bg=c["bg"], fg=c["fg"])
        self.status.configure(bg=c["bg"], fg="#36c879" if self.connected else "#d65b5b")
        for parent in (self.chain_tab, self.preset_tab, self.param_tab,
                       self.settings_tab, self.activity_tab):
            for widget in parent.winfo_children():
                self.theme_widget(widget, c)
        self.footer.configure(bg=c["panel"], fg=c["muted"])
        self.log.configure(bg=c["entry"], fg=c["fg"], insertbackground=c["fg"])
        for widget in (self.theme_btn, self.refresh_btn, self.connect_btn):
            widget.configure(bg=c["panel2"], fg=c["fg"], activebackground=c["accent"],
                             activeforeground="#111111", relief="flat", padx=10, pady=6)
        self.style_chain_order_buttons()

    def theme_widget(self, widget, c):
        try:
            if isinstance(widget, (tk.Frame, tk.LabelFrame)):
                widget.configure(bg=c["bg"])
            elif isinstance(widget, tk.Label):
                widget.configure(bg=c["bg"], fg=c["fg"])
            elif isinstance(widget, tk.Button):
                widget.configure(bg=c["panel2"], fg=c["fg"], activebackground=c["accent"],
                                 activeforeground="#111111", relief="flat", padx=10, pady=6)
            elif isinstance(widget, tk.Checkbutton):
                widget.configure(bg=c["bg"], fg=c["fg"], activebackground=c["bg"],
                                 activeforeground=c["fg"], selectcolor=c["panel2"])
            elif isinstance(widget, tk.Entry):
                widget.configure(bg=c["entry"], fg=c["fg"], insertbackground=c["fg"])
            elif isinstance(widget, tk.Listbox):
                widget.configure(
                    bg=c["entry"], fg=c["fg"], selectbackground=c["accent"],
                    selectforeground="#111111")
            elif isinstance(widget, tk.Spinbox):
                widget.configure(bg=c["entry"], fg=c["fg"], buttonbackground=c["panel2"],
                                 insertbackground=c["fg"])
            elif isinstance(widget, tk.Text):
                widget.configure(bg=c["entry"], fg=c["fg"])
            elif isinstance(widget, tk.Canvas):
                widget.configure(bg=c["bg"])
            elif isinstance(widget, tk.Scale):
                widget.configure(bg=c["bg"], fg=c["fg"], troughcolor=c["panel2"],
                                 highlightthickness=0)
            for child in widget.winfo_children():
                self.theme_widget(child, c)
        except tk.TclError:
            pass


def main():
    if mido is None:
        print("Missing MIDI dependencies. Install into the project virtual environment:")
        print("python3 -m venv venv")
        print("venv/bin/python -m pip install mido python-rtmidi")
        print("Then run: venv/bin/python nanocore_desktop_editor.py")
        return
    root = tk.Tk()
    app = NanoCoreEditor(root)
    root.protocol("WM_DELETE_WINDOW", lambda: (app.disconnect(), root.destroy()))
    root.mainloop()


if __name__ == "__main__":
    main()
