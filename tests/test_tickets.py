import os
import tempfile
import unittest
from unittest import mock

import tickets_bot as bot

USER = {"id": 5, "first_name": "Сотрудник"}
STAFF = {"id": 9, "first_name": "Админ"}
GROUP = -100


class TicketTests(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {
            "ACCESS_CODE": "code", "SUPPORT_CHAT_ID": str(GROUP),
            "CLIENT_CHAT_ID": ""})
        env.start()
        self.addCleanup(env.stop)
        self.calls = []
        api = mock.patch.object(bot, "api", self.fake_api)
        api.start()
        self.addCleanup(api.stop)
        bot.drafts.clear()
        self.db = bot.connect(":memory:")
        self.addCleanup(self.db.close)

    def fake_api(self, method, **params):
        self.calls.append((method, params))
        return {"message_id": len(self.calls)}

    def message(self, text):
        bot.on_message(self.db, {
            "message_id": 1000, "from": USER, "text": text,
            "chat": {"id": USER["id"], "type": "private"}})

    def press(self, data, chat_id, user):
        bot.on_callback(self.db, {
            "id": "q", "from": user, "data": data,
            "message": {"message_id": 1, "chat": {"id": chat_id}}})

    def make_ticket(self):
        self.message("code")
        self.press("cat:laptop", USER["id"], USER)
        self.message("Не включается")

    def test_access_requires_code(self):
        self.message("wrong")
        self.press("cat:laptop", USER["id"], USER)
        self.assertNotIn(USER["id"], bot.drafts)

    def test_ticket_is_delivered_to_group(self):
        self.make_ticket()
        self.assertEqual(bot.get_ticket(self.db, 1)["chat_id"], GROUP)
        self.assertTrue(any(p.get("chat_id") == GROUP for _, p in self.calls))

    def test_only_group_changes_status(self):
        self.make_ticket()
        self.press("st:1:done", USER["id"], USER)
        self.assertEqual(bot.get_ticket(self.db, 1)["status"], "new")
        self.press("st:1:done", GROUP, STAFF)
        self.assertEqual(bot.get_ticket(self.db, 1)["status"], "done")

    def test_closed_ticket_stays_closed(self):
        self.make_ticket()
        self.press("st:1:done", GROUP, STAFF)
        self.press("st:1:work", GROUP, STAFF)
        self.assertEqual(bot.get_ticket(self.db, 1)["status"], "done")


class EnvTests(unittest.TestCase):
    def test_load_env_keeps_existing_values(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, ".env")
            with open(path, "w", encoding="utf-8") as file:
                file.write("# comment\nA=1\nB='2'\nC=\n")
            with mock.patch.dict(os.environ, {"A": "old"}, clear=True):
                bot.load_env(path)
                self.assertEqual(dict(os.environ), {"A": "old", "B": "2"})


if __name__ == "__main__":
    unittest.main()
