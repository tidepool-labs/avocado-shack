"""AGE-8149: Hass's worker has no `cryptography` in his Python, the console's server does. So nothing he does for the console may load it.
Run: python3 -B -m unittest hass.tests.test_console_in_the_worker

This file runs itself again as a program in which that package can't be loaded. Believable bugs caught: "console" by text ends in an error, also while the
console is off; a link that is made and never sent; the server's texts stay in the folder.
"""
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

if __name__ == "__main__":
    sys.modules["cryptography"] = None   # as if it were not there
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from hass import console_store, console_words
from hass.owner_dashboard import signin
from hass.tests.test_conversation import ConversationTestCase

MIKE = "mike@shop.example"
CHAT = f"iMessage;-;{MIKE}"
ROOT = Path(__file__).resolve().parents[2]


class Worker(ConversationTestCase):
    def flow(self, on):
        """What Hass answers and sends: to both words, and to a text that the server left for Mike."""
        asked = []
        self.interp.interpret = lambda text, *a, **kw: asked.append(text) or {"unsupported": "Sorry, I can't do that yet."}
        block = {"on": on, "site": "https://shop.example", "port": 8471, "people": {"mike": CHAT}}
        self.set_settings({"ownerSenders": [MIKE], "ownerChats": [CHAT], "approvalTtlSeconds": 600, "console": block})
        self.conv = self.open()
        got = [self.say(words, sender=MIKE, chat=CHAT) for words in ("console", "sign out everywhere")]
        console_store.Store(self.repo.state).new_link(CHAT, self.now)   # the console was in use before
        console_words.drop(self.repo.state, CHAT, signin.PASSKEY_TEXT)
        console_words.collect(self.conv)
        sent = []
        with mock.patch.object(self.out, "send", side_effect=lambda chat, words, attachments: sent.append(words)):
            self.conv.flush(self.out)
        return got, asked, sent

    def test_on(self):
        got, asked, sent = self.flow(True)
        self.assertEqual((got, asked), (["console-link", "console-signed-out"], []))
        self.assertEqual(sum("https://shop.example/admin/link#" in words for words in sent), 1)
        self.assertIn(signin.PASSKEY_TEXT, sent)

    def test_off(self):
        got, asked, sent = self.flow(False)
        self.assertEqual(asked, ["console", "sign out everywhere"])   # words like any others
        self.assertFalse({"console-link", "console-signed-out"} & set(got))
        self.assertFalse([words for words in sent if "/admin" in words or words == signin.PASSKEY_TEXT])


class WithoutThePackage(unittest.TestCase):
    def test_the_same_where_it_is_missing(self):
        ran = subprocess.run([sys.executable, "-B", __file__], cwd=ROOT, capture_output=True, text=True, timeout=120)
        self.assertEqual(ran.returncode, 0, ran.stderr[-3000:])
        self.assertIn("Ran 2 tests", ran.stderr)


if __name__ == "__main__":
    unittest.main(argv=[__file__, "Worker"])
