import unittest

from tyrell.ui import Dashboard
from tyrell.presentation import timeline
from tyrell.ui import crop, wrap


class DeliveryTests(unittest.TestCase):
    def ui(self):
        ui = Dashboard("/tmp")
        ui.data = {"connected": True, "threads": {"t": {"id": "t", "name": "Agent", "items": [], "status": {"type": "idle"}}}}
        ui.selected = "thread:t"
        ui.update()
        return ui

    def test_immediate_sending_delivery_and_server_echo_are_one_message(self):
        ui = self.ui()
        ui.buffer = "Hello agent"
        ui.entered()
        action, params = ui.commands.get_nowait()
        items = ui.display_items(ui.current())
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "Hello agent")
        self.assertEqual(items[0]["delivery"], "received")
        self.assertIn(params["clientId"][:8], timeline(items, 80, "chat", wrap, crop)[0]["text"])
        self.assertEqual(ui.buffer, "")
        ui.updates.put(("done", (action, {}, params)))
        ui.update()
        self.assertEqual(ui.display_items(ui.current())[0]["delivery"], "queued")
        self.assertNotIn("Message sent", ui.notice)
        ui.current()["items"] = [{"id": "server-id", "clientId": params["clientId"], "type": "userMessage", "text": "Hello agent"}]
        items = ui.display_items(ui.current())
        self.assertEqual(len(items), 1)
        self.assertFalse(ui.pending_messages)
        self.assertIn("YOU · Accepted", timeline(items, 80, "chat", wrap, crop)[0]["text"])
        self.assertNotIn("delivery", ui.current()["items"][0])

    def test_active_send_receives_steering_acknowledgement(self):
        ui = self.ui()
        ui.current()["status"] = {"type": "active"}
        ui.submit("send", threadId="t", text="one more thing")
        action, params = ui.commands.get_nowait()
        ui.updates.put(("done", (action, {}, params)))
        ui.update()
        self.assertEqual(ui.display_items(ui.current())[0]["delivery"], "steered")

    def test_duplicate_receipt_keeps_chat_open_without_files_or_cwd(self):
        for field in ("delivery", "deliveryState"):
            with self.subTest(field=field):
                ui = self.ui()
                ui.submit("send", threadId="t", text="Already sent")
                action, params = ui.commands.get_nowait()
                ui.updates.put(("done", (action, {"duplicate": True, field: "received"}, params)))
                ui.update()
                self.assertEqual(ui.view, "chat")
                self.assertNotIn("thread:t", ui.files.locations)
                self.assertEqual(ui.display_items(ui.current())[0]["delivery"], "received")

    def test_repeated_identical_messages_are_matched_by_id_and_failure_is_visible(self):
        ui = self.ui()
        ui.submit("send", threadId="t", text="same text")
        ui.submit("send", threadId="t", text="same text")
        first, second = ui.commands.get_nowait(), ui.commands.get_nowait()
        self.assertNotEqual(first[1]["clientId"], second[1]["clientId"])
        self.assertEqual(len(ui.display_items(ui.current())), 2)
        ui.current()["items"] = [{"id": "server", "clientId": first[1]["clientId"], "type": "userMessage", "text": "same text"}]
        self.assertEqual(len(ui.display_items(ui.current())), 2)
        ui.updates.put(("error", ("Connection lost", second[0], second[1])))
        ui.update()
        self.assertEqual(ui.display_items(ui.current())[-1]["delivery"], "retryable")
        self.assertEqual(ui.buffer, "same text")
