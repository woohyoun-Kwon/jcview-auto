"""No external network or real Threads writes: every API operation is mocked."""
import copy
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

from scripts import publish_new_post as p

RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>test</title>
<item><title>New title</title><link>https://jcview.com/entry/new</link>
<guid>https://jcview.com/64</guid><pubDate>Thu, 24 Dec 2026 20:00:00 +0900</pubDate></item>
<item><title>Old title</title><link>https://jcview.com/entry/old</link>
<guid>https://jcview.com/63</guid><pubDate>Wed, 23 Dec 2026 20:00:00 +0900</pubDate></item>
</channel></rss>"""
OLD = "https://jcview.com/entry/old"
POSTS = p.parse_rss(RSS)


class MemoryStore:
    """Only successful saves become visible to subsequent simulated runners."""
    def __init__(self, journal=None, fail_status=None, fail_once=True):
        self.journal = copy.deepcopy(journal)
        self.fail_status = fail_status
        self.fail_once = fail_once
        self.writes = 0
        self.last = OLD

    def load(self):
        return copy.deepcopy(self.journal)

    def legacy(self):
        return self.last

    def save(self, journal, last=None):
        p.validate_journal(journal)
        if self.fail_status and any(x["status"] == self.fail_status for x in journal["records"].values()):
            if self.fail_once:
                self.fail_status = None
            raise p.PublishError("[STATE_SAVE_FAILED] mocked")
        self.journal = copy.deepcopy(journal)
        self.writes += 1
        if last:
            self.last = last


class FakeAPI:
    def __init__(self):
        self.identify = Mock()
        self.create = Mock(side_effect=["1001", "1002", "1003", "1004"])
        self.publish = Mock(side_effect=["2001", "2002", "2003", "2004"])


def run(store, api, posts=POSTS, dry=False):
    return p.run(posts, store, lambda: api, dry_run=dry, sleep=lambda _: None)


class RSSTests(unittest.TestCase):
    def test_normal_guid_and_order(self):
        self.assertEqual([x.key for x in POSTS], ["https://jcview.com/63", "https://jcview.com/64"])
        self.assertEqual(POSTS[1].title, "New title")
        self.assertEqual(p.canonical_url("https://jcview.com/entry/%ED%95%9C%EA%B8%80/?utm_source=x"),
                         "https://jcview.com/entry/%ED%95%9C%EA%B8%80")

    def test_timeout_then_success(self):
        opener = Mock(side_effect=[urllib.error.URLError(TimeoutError()), io.BytesIO(RSS)])
        sleep = Mock()
        self.assertEqual(p.fetch_rss(p.RSS_URL, opener, sleep), POSTS)
        self.assertEqual(opener.call_count, 2)
        sleep.assert_called_once_with(2)

    def test_verified_fallback_preserves_guid_and_public_link(self):
        fallback = RSS.replace(b"jcview.com", p.TISTORY_HOST.encode())
        opener = Mock(side_effect=[urllib.error.URLError(TimeoutError()),
                                   urllib.error.URLError(TimeoutError()), io.BytesIO(fallback)])
        self.assertEqual(p.fetch_rss(p.RSS_URL, opener, Mock()), POSTS)
        self.assertEqual([c.args[0].full_url for c in opener.call_args_list],
                         [p.RSS_URL, p.RSS_URL, p.FALLBACK_RSS_URL])

    def test_timeout_exhaustion(self):
        opener = Mock(side_effect=urllib.error.URLError(TimeoutError()))
        sleep = Mock()
        with self.assertRaisesRegex(p.PublishError, "RSS_FETCH_FAILED.*TIMEOUT"):
            p.fetch_rss(p.RSS_URL, opener, sleep)
        self.assertEqual(opener.call_count, 4)
        self.assertEqual([c.args[0].full_url for c in opener.call_args_list],
                         [p.RSS_URL, p.RSS_URL, p.FALLBACK_RSS_URL, p.FALLBACK_RSS_URL])
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [2, 4, 8])

    def http(self, status, wait=None):
        headers = Message()
        if wait is not None:
            headers["Retry-After"] = str(wait)
        return urllib.error.HTTPError(p.RSS_URL, status, "error", headers, io.BytesIO())

    def test_429_retry_after(self):
        opener = Mock(side_effect=[self.http(429, 12), io.BytesIO(RSS)])
        sleep = Mock()
        p.fetch_rss(p.RSS_URL, opener, sleep)
        sleep.assert_called_once_with(12)

    def test_rate_limit_does_not_switch_hosts(self):
        opener = Mock(side_effect=[self.http(429, 12), self.http(429, 12), io.BytesIO(RSS)])
        p.fetch_rss(p.RSS_URL, opener, Mock())
        self.assertEqual([c.args[0].full_url for c in opener.call_args_list], [p.RSS_URL] * 3)

    def test_429_long_retry_after_fails_without_early_retry(self):
        opener = Mock(side_effect=self.http(429, 120))
        with self.assertRaisesRegex(p.PublishError, "HTTP_429"):
            p.fetch_rss(p.RSS_URL, opener, Mock())
        self.assertEqual(opener.call_count, 1)

    def test_403_no_retry(self):
        opener = Mock(side_effect=self.http(403))
        with self.assertRaisesRegex(p.PublishError, "HTTP_403"):
            p.fetch_rss(p.RSS_URL, opener, Mock())
        self.assertEqual(opener.call_count, 1)

    def test_xml_invalid_and_empty(self):
        with self.assertRaisesRegex(p.PublishError, "RSS_PARSE_ERROR"):
            p.parse_rss(b"<html>bad")
        self.assertEqual(p.parse_rss(b"<rss><channel/></rss>"), [])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.store = MemoryStore()
        self.api = FakeAPI()

    def test_empty_feed_is_noop(self):
        run(self.store, self.api, [])
        self.assertEqual(self.store.writes, 0)
        self.api.create.assert_not_called()

    def test_legacy_migration_dry_run_no_api_or_write(self):
        run(self.store, self.api, dry=True)
        self.assertEqual(self.store.writes, 0)
        self.api.identify.assert_not_called()
        self.api.publish.assert_not_called()

    def test_already_published_legacy_no_repost(self):
        run(self.store, self.api, [POSTS[0]])
        self.api.create.assert_not_called()
        self.assertEqual(self.store.journal["records"][POSTS[0].key]["status"], "legacy_skipped")

    def test_new_post_success_and_repeat_reorder_or_slug_change(self):
        run(self.store, self.api)
        self.api.create.assert_any_call("New title")
        self.api.create.assert_any_call(POSTS[1].link, reply_to="2001")
        self.assertEqual(self.api.publish.call_count, 2)
        self.assertEqual(self.store.journal["records"][POSTS[1].key]["status"], "published")
        self.assertEqual(self.store.last, POSTS[1].link)
        run(self.store, self.api, list(reversed(POSTS)))
        edited = p.Post(POSTS[1].key, "Edited", "https://jcview.com/entry/edited", POSTS[1].timestamp + 1, 64)
        run(self.store, self.api, [edited, POSTS[0]])
        self.assertEqual(self.api.publish.call_count, 2)

    def test_missing_legacy_marker_blocks_backfill(self):
        with self.assertRaisesRegex(p.PublishError, "STATE_ERROR"):
            run(self.store, self.api, [POSTS[1]])
        self.api.publish.assert_not_called()

    def test_save_before_publish_failure_prevents_api_publish(self):
        self.store.fail_status = "main_publishing"
        with self.assertRaisesRegex(p.PublishError, "STATE_SAVE_FAILED"):
            run(self.store, self.api)
        self.api.publish.assert_not_called()
        self.assertEqual(self.store.journal["records"][POSTS[1].key]["status"], "main_ready")

    def test_main_publish_succeeded_state_save_failed_no_duplicate(self):
        self.store.fail_status = "main_published"
        with self.assertRaisesRegex(p.PublishError, "STATE_SAVE_FAILED"):
            run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 1)
        with self.assertRaisesRegex(p.PublishError, "RECONCILE_REQUIRED"):
            run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 1)

    def test_reply_publish_succeeded_state_save_failed_no_duplicate(self):
        self.store.fail_status = "published"
        with self.assertRaisesRegex(p.PublishError, "STATE_SAVE_FAILED"):
            run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 2)
        with self.assertRaisesRegex(p.PublishError, "RECONCILE_REQUIRED"):
            run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 2)

    def test_threads_ambiguous_error_blocks_second_call(self):
        self.api.publish.side_effect = p.PublishError("[THREADS_API_ERROR] publish TIMEOUT")
        with self.assertRaisesRegex(p.PublishError, "THREADS_API_ERROR"):
            run(self.store, self.api)
        with self.assertRaisesRegex(p.PublishError, "RECONCILE_REQUIRED"):
            run(self.store, self.api)
        self.api.publish.assert_called_once()

    def test_reply_create_failure_resumes_without_republishing_main(self):
        self.api.create.side_effect = ["1001", p.PublishError("[THREADS_API_ERROR] create_reply HTTP 503"), "1002"]
        with self.assertRaisesRegex(p.PublishError, "THREADS_API_ERROR"):
            run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 1)
        run(self.store, self.api)
        self.assertEqual(self.api.publish.call_count, 2)
        self.assertEqual(self.store.journal["records"][POSTS[1].key]["status"], "published")

    def test_multiple_new_posts_one_per_run(self):
        third = p.Post("https://jcview.com/65", "next", "https://jcview.com/entry/next", POSTS[1].timestamp + 10, 65)
        run(self.store, self.api, POSTS + [third])
        self.assertEqual(self.api.publish.call_count, 2)
        run(self.store, self.api, POSTS + [third])
        self.assertEqual(self.api.publish.call_count, 4)

    def test_corrupt_journal_fails_closed(self):
        with self.assertRaisesRegex(p.PublishError, "STATE_ERROR"):
            p.validate_journal({"version": 1, "cutoff": 1, "records": {"bad": {"status": "main_publishing"}}})


class APIAndGitTests(unittest.TestCase):
    def test_http_error_logs_sanitized(self):
        token = "secret-test-token"
        error = urllib.error.HTTPError("https://graph.threads.net/v1.0/me", 401, "error", Message(),
                                        io.BytesIO(json.dumps({"error": {"message": token, "code": 190}}).encode()))
        api = p.ThreadsAPI(token, Mock(side_effect=error))
        with self.assertRaises(p.PublishError) as cm:
            api.identify()
        self.assertIn("HTTP 401", str(cm.exception))
        self.assertIn("code=190", str(cm.exception))
        self.assertNotIn(token, str(cm.exception))

    def test_wrong_account_blocks(self):
        api = p.ThreadsAPI("secret", Mock(return_value=io.BytesIO(b'{"id":"123","username":"other"}')))
        with self.assertRaisesRegex(p.PublishError, "THREADS_ACCOUNT_ERROR"):
            api.identify()

    def test_manual_publish_rejected(self):
        with patch.dict("os.environ", {"GITHUB_EVENT_NAME": "workflow_dispatch"}, clear=True):
            self.assertEqual(p.main(["--publish"]), 1)

    def test_git_stale_writer_cannot_persist_claim(self):
        def git(cwd, *args):
            return subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "remote.git"
            git(root, "init", "--bare", "--initial-branch=main", str(bare))
            a, b = root / "a", root / "b"
            git(root, "clone", str(bare), str(a))
            git(a, "config", "user.name", "test")
            git(a, "config", "user.email", "test@example.invalid")
            (a / "state").mkdir()
            (a / p.STATE_FILE).write_text(OLD)
            git(a, "add", ".")
            git(a, "commit", "-m", "base")
            git(a, "push", "origin", "main")
            git(root, "clone", str(bare), str(b))
            git(b, "config", "user.name", "test")
            git(b, "config", "user.email", "test@example.invalid")
            sa, sb = p.GitStore(a), p.GitStore(b)
            sa.verify_current()
            sb.verify_current()
            journal = p.load_initial(POSTS, OLD)
            sa.save(journal)
            journal["records"][POSTS[1].key] = p.record_for(POSTS[1], "reserved")
            with self.assertRaisesRegex(p.PublishError, "STATE_SAVE_FAILED"):
                sb.save(journal)
            self.assertEqual(sa.load()["records"].get(POSTS[1].key), None)


if __name__ == "__main__":
    unittest.main()
