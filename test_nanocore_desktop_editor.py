import unittest
from unittest.mock import patch

from nanocore_desktop_editor import (
    NanoCoreEditor,
    NanoCoreProtocol,
    parse_chain_order_notification,
    parse_preset_page_response,
    parse_preset_name_response,
)


class FakeLog:
    def __init__(self, yview):
        self.view = yview
        self.lines = []
        self.scrolled_to_end = False

    def yview(self):
        return self.view

    def configure(self, **kwargs):
        pass

    def insert(self, position, text):
        self.lines.append(text)

    def see(self, position):
        self.scrolled_to_end = position == "end"


class LogFollowHarness:
    log_line = NanoCoreEditor.log_line

    def __init__(self, yview):
        self.log = FakeLog(yview)


class MidiLogScrollTests(unittest.TestCase):
    def test_new_messages_preserve_scrolled_back_position(self):
        harness = LogFollowHarness((0.2, 0.6))

        harness.log_line("new MIDI message")

        self.assertFalse(harness.log.scrolled_to_end)
        self.assertEqual(len(harness.log.lines), 1)

    def test_new_messages_follow_tail_when_already_at_bottom(self):
        harness = LogFollowHarness((0.6, 1.0))

        harness.log_line("new MIDI message")

        self.assertTrue(harness.log.scrolled_to_end)


class PageReadHarness:
    handle_effect_parameter_page = NanoCoreEditor.handle_effect_parameter_page

    def __init__(self):
        self.pending_effect_read = {
            "request_sequence": 4,
            "slot": 0,
            "offset": 0,
            "data": bytearray(),
            "last_chunk_length": None,
            "first_page_raw": None,
        }
        self.next_page_requested = False

    def request_effect_parameter_page(self):
        self.next_page_requested = True

    def finish_effect_parameter_read(self):
        raise AssertionError("A full first page should request the next page.")


class EffectPageResponseTests(unittest.TestCase):
    def test_accepts_pedal_page_with_nonstandard_metadata_bytes(self):
        response_data = [0, 0, 0, 56, 1, *([1] * 200)]
        body = [2, 4, 0, 0x41, 0, 0, len(response_data), 0, *response_data]
        message = bytes((
            0x7D, 0x4E, 0x43, 0x71,
            *NanoCoreProtocol.pack7(body),
        ))

        response = parse_preset_page_response(message)
        harness = PageReadHarness()
        harness.handle_effect_parameter_page(response, message)

        self.assertEqual(response[3], (56, 1))
        self.assertEqual(len(harness.pending_effect_read["data"]), 200)
        self.assertEqual(harness.pending_effect_read["offset"], 200)
        self.assertTrue(harness.next_page_requested)


class ChainOrderWriteTests(unittest.TestCase):
    def test_chain_order_length_matches_the_ten_value_payload(self):
        protocol = NanoCoreProtocol()

        message = protocol.set_chain_order(list(range(8)))

        self.assertEqual(message[11], 10)
        self.assertEqual(message[14], 5)
        self.assertEqual(message[15:-1], [8, 0, 1, 2, 3, 4, 0, 5, 6, 7])


class SaveChainOrderHarness:
    save_to_current_slot = NanoCoreEditor.save_to_current_slot

    def __init__(self):
        self.connected = True
        self.outport = object()
        self.current_slot = 4
        self.preset_names = [None] * 128
        self.chain_order_known = True
        self.protocol = NanoCoreProtocol()
        self.sent_message = None

    def send_sysex(self, message, description):
        self.sent_message = (message, description)
        return True


class SaveChainOrderTests(unittest.TestCase):
    def test_saves_current_live_patch_to_active_slot_with_chain_warning(self):
        harness = SaveChainOrderHarness()

        with patch(
                "nanocore_desktop_editor.messagebox.askyesno",
                return_value=True) as confirm:
            harness.save_to_current_slot(include_chain_order=True)

        self.assertIn("including its effect-chain order", confirm.call_args.args[1])
        self.assertEqual(
            harness.sent_message,
            (NanoCoreProtocol().save_preset(4), "Save current patch to active slot 5"),
        )


class RenamePresetHarness:
    rename_preset = NanoCoreEditor.rename_preset

    def __init__(self, send_result=True):
        self.name_var = type("NameVar", (), {"get": lambda _: "New name"})()
        self.current_slot = 2
        self.preset_names = ["Old name"] * 128
        self.preset_name_timeouts = {2}
        self.protocol = NanoCoreProtocol()
        self.send_result = send_result
        self.dropdown_refreshed = False

    def send_sysex(self, message, description):
        return self.send_result

    def refresh_preset_dropdown(self):
        self.dropdown_refreshed = True

    def log_line(self, text):
        self.last_log = text


class RenamePresetTests(unittest.TestCase):
    def test_successful_rename_updates_active_slot_name_in_dropdown_data(self):
        editor = RenamePresetHarness()

        editor.rename_preset()

        self.assertEqual(editor.preset_names[2], "New name")
        self.assertNotIn(2, editor.preset_name_timeouts)
        self.assertTrue(editor.dropdown_refreshed)

    def test_failed_rename_does_not_change_cached_preset_name(self):
        editor = RenamePresetHarness(send_result=False)

        editor.rename_preset()

        self.assertEqual(editor.preset_names[2], "Old name")
        self.assertFalse(editor.dropdown_refreshed)


class PresetNameResponseTests(unittest.TestCase):
    def test_reads_device_name_with_marker_variant_eight(self):
        response = bytes((
            125, 78, 67, 113, 0, 2, 7, 0, 65, 0, 0, 64, 0, 0, 1, 0, 0,
            60, 1, 1, 0, 2, 8, 0, 2, 16, 83, 121, 0, 110, 116, 104,
            66, 97, 115, 0, 24, 0, 0, 0, 78, 37, 3, 64, 0, 3, 8, 0, 1,
            4, 5, 6, 0, 7, 2, 3, 16, 30, 0, 7, 48, 7, 1, 5, 0, 3, 64,
            42, 0, 63, 1, 51, 51, 51, 62, 2, 32, 61, 10, 55, 63, 3, 60,
            116, 1, 83, 62,
        ))

        self.assertEqual(
            parse_preset_name_response(response),
            (7, 1, 0, "SynthBas"),
        )

    def test_reads_name_with_existing_marker_seven(self):
        response = bytes((
            125, 78, 67, 113, 0, 2, 6, 0, 65, 0, 0, 64, 0, 0, 0, 0, 0,
            56, 1, 1, 0, 2, 7, 0, 2, 16, 67, 108, 0, 101, 97, 110, 0,
            0, 0, 0, 24, 0, 0, 0, 78, 37, 3, 64, 0, 3, 8, 0, 1, 4, 5,
            6, 0, 7, 2, 3, 16, 30, 0, 7, 48, 7, 1, 5, 0, 3, 64, 42, 0,
            63, 1, 51, 51, 51, 62, 2, 32, 61, 10, 55, 63, 3, 60, 116,
            1, 83, 62,
        ))

        self.assertEqual(
            parse_preset_name_response(response),
            (6, 0, 0, "Clean"),
        )


class FakeChainButton:
    def __init__(self, x):
        self.x = x

    def winfo_rootx(self):
        return self.x

    def winfo_width(self):
        return 80


class ChainDragHarness:
    chain_button_at_x = NanoCoreEditor.chain_button_at_x
    drop_chain_block = NanoCoreEditor.drop_chain_block
    write_chain_order = NanoCoreEditor.write_chain_order

    def __init__(self):
        self.chain_order = ["FX1", "FX2", "AMP", "CAB", "DEL", "MOD", "REV", "EQ"]
        self.chain_order_buttons = [FakeChainButton(index * 100) for index in range(8)]
        self.chain_drag_source = 0
        self.chain_drag_target = 2
        self.chain_drag_widget = None
        self.chain_selected_index = 0
        self.connected = True
        self.chain_order_known = True
        self.outport = object()
        self.protocol = NanoCoreProtocol()
        self.sent_messages = []

    def send_sysex(self, message, description):
        self.sent_messages.append((message, description))
        return True

    def refresh_chain_order_display(self, selected_index):
        self.chain_selected_index = selected_index

    def log_line(self, text):
        self.last_log = text

    def update_chain_order_controls(self):
        pass


class FakeDragWidget:
    def winfo_exists(self):
        return True

    def grab_release(self):
        self.released = True


class ChainButtonDragTests(unittest.TestCase):
    def test_dragging_button_before_target_uses_visual_order(self):
        harness = ChainDragHarness()
        drag_widget = FakeDragWidget()
        drag_widget.released = False
        harness.chain_drag_widget = drag_widget

        class Event:
            x_root = 210

        harness.drop_chain_block(Event())

        self.assertEqual(
            harness.chain_order,
            ["FX2", "FX1", "AMP", "CAB", "DEL", "MOD", "REV", "EQ"],
        )
        self.assertEqual(
            [description for _, description in harness.sent_messages],
            ["Prime effect-chain order change", "Set effect-chain order"],
        )
        self.assertTrue(drag_widget.released)


class ChainOrderNotificationTests(unittest.TestCase):
    def test_parses_valid_device_chain_order(self):
        message = bytes((
            125, 78, 67, 114, 0, 2, 106, 0, 9, 0, 8, 0,
            0, 1, 4, 5, 6, 7, 2, 3,
        ))

        self.assertEqual(
            parse_chain_order_notification(message),
            ["FX1", "FX2", "DEL", "MOD", "REV", "EQ", "AMP", "CAB"],
        )

    def test_ignores_incomplete_intermediate_order(self):
        message = bytes((
            125, 78, 67, 114, 0, 2, 106, 0, 9, 0, 8, 1,
            0, 0, 4, 5, 6, 7, 2, 3,
        ))

        self.assertIsNone(parse_chain_order_notification(message))

    def test_ignores_other_sys_ex_notifications(self):
        message = bytes((
            125, 78, 67, 114, 0, 2, 98, 0, 6, 0, 0, 0,
            3, 75, 33, 37, 63,
        ))

        self.assertIsNone(parse_chain_order_notification(message))


if __name__ == "__main__":
    unittest.main()
