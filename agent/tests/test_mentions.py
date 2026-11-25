"""Tests for mention detection (R8)."""

from __future__ import annotations

import unittest

from real_agent.mentions import mentioned_users, mentions, strip_noise


class MentionTests(unittest.TestCase):
    def test_plain_mention(self):
        self.assertTrue(mentions("@real-agent please look", "real-agent"))

    def test_case_insensitive(self):
        self.assertTrue(mentions("@Real-Agent 看一下", "real-agent"))

    def test_no_mention(self):
        self.assertFalse(mentions("just a normal comment", "real-agent"))

    def test_other_user_only(self):
        self.assertFalse(mentions("@zhangjunxiao please look", "real-agent"))

    def test_longer_username_does_not_match(self):
        self.assertFalse(mentions("@real-agent2 hello", "real-agent"))
        self.assertFalse(mentions("@real-agent.bak hello", "real-agent"))

    def test_trailing_punctuation_still_matches(self):
        for body in ("@real-agent.", "@real-agent,", "@real-agent!", "@real-agent)"):
            with self.subTest(body=body):
                self.assertTrue(mentions(body, "real-agent"))

    def test_mention_inside_fenced_code_is_ignored(self):
        body = "example:\n```yaml\n# @real-agent this is documentation\ntarget: x\n```\n"
        self.assertFalse(mentions(body, "real-agent"))

    def test_mention_inside_tilde_fence_is_ignored(self):
        body = "~~~\n@real-agent\n~~~\n"
        self.assertFalse(mentions(body, "real-agent"))

    def test_mention_inside_inline_code_is_ignored(self):
        self.assertFalse(mentions("use `@real-agent` as the handle", "real-agent"))

    def test_mention_inside_blockquote_is_ignored(self):
        body = "> @real-agent said this earlier\n\nso it is not a request"
        self.assertFalse(mentions(body, "real-agent"))

    def test_mention_inside_url_is_ignored(self):
        self.assertFalse(mentions("see https://example.invalid/@real-agent/profile",
                                  "real-agent"))

    def test_mention_outside_code_still_found(self):
        body = "```\n@real-agent in code\n```\nbut @real-agent please run it"
        self.assertTrue(mentions(body, "real-agent"))

    def test_multiple_mentions_reported_once(self):
        names = mentioned_users("@real-agent and @real-agent again, cc @alice")
        self.assertEqual(names, ["real-agent", "alice"])

    def test_strip_noise_keeps_ordinary_text(self):
        self.assertIn("@real-agent", strip_noise("@real-agent go"))

    def test_empty_username_never_matches(self):
        self.assertFalse(mentions("@real-agent", ""))


if __name__ == "__main__":
    unittest.main()
