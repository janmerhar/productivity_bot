import threading
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from bson import ObjectId
from todo_fixtures import create_test_db

from services import slack_discord_links as links
from services.todo_service import TodoValidationError


TEAM = "T1"
USER = "U1"
DISCORD = 101


def seed_list(db, discord_id=DISCORD, name="Personal"):
    return db.todo_lists.insert_one({
        "_id": ObjectId(),
        "name": name,
        "name_key": name.lower(),
        "scope": "personal",
        "list_type": "default" if name == "Personal" else "custom",
        "user_id": discord_id,
        "guild_id": None,
        "channel_id": None,
    }).inserted_id


class FixedClock:
    def __init__(self):
        self.now = datetime(2026, 12, 31, 10, 0, tzinfo=UTC)

    def __call__(self):
        return self.now


class SlackDiscordLinkTests(unittest.TestCase):
    def setUp(self):
        self.db = create_test_db(self)
        links.ensure_link_indexes(self.db)
        self.clock = FixedClock()
        patcher = patch.object(links, "current_utc", side_effect=self.clock)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.personal_id = seed_list(self.db)

    def test_reissue_and_replay(self):
        old, first = links.issue(self.db, TEAM, USER)
        key, code = links.issue(self.db, TEAM, USER)
        self.assertNotEqual(old, key)
        self.assertIsNone(links.claim(self.db, first, DISCORD))
        self.assertEqual(links.claim(self.db, code, DISCORD)["_id"], key)
        self.assertIsNone(links.claim(self.db, code, 202))
        self.assertTrue(links.select_list(self.db, key, DISCORD, self.personal_id))
        self.assertFalse(links.approve(self.db, key, "T2", USER))
        self.assertTrue(links.approve(self.db, key, TEAM, USER))
        self.assertFalse(links.approve(self.db, key, TEAM, USER))
        self.assertNotIn(code, str(self.db.slack_discord_links.find_one({"_id": key})))

    def test_expiry_and_rate_limits(self):
        key, code = links.issue(self.db, TEAM, USER)
        self.clock.now += timedelta(minutes=10)
        self.assertIsNone(links.claim(self.db, code, DISCORD))
        self.assertIsNone(links.link_for(self.db, TEAM, USER))

        for _ in range(5):
            new_key, _new_code = links.issue(self.db, TEAM, USER)
            self.assertEqual(self.db.slack_discord_links.find_one({"_id": new_key})["_id"], new_key)
        with self.assertRaises(TodoValidationError):
            links.issue(self.db, TEAM, USER)

        other = 202
        for _ in range(5):
            self.assertIsNone(links.claim(self.db, "bad-code", other))
        with self.assertRaises(TodoValidationError):
            links.claim(self.db, "another-bad-code", other)

    def test_pending_reservation_and_concurrent_claims(self):
        _key, code = links.issue(self.db, TEAM, USER)
        barrier = threading.Barrier(3)
        results = []

        def claim(worker):
            barrier.wait()
            results.append(links.claim(self.db, code, DISCORD))

        threads = [threading.Thread(target=claim, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(sum(result is not None for result in results), 1)

        other_key, other_code = links.issue(self.db, "T2", "U2")
        self.assertIsNotNone(other_key)
        self.assertIsNone(links.claim(self.db, other_code, DISCORD))

        self.clock.now += timedelta(minutes=10)
        expired_key, expired_code = links.issue(self.db, "T2", "U2")
        self.assertIsNotNone(expired_key)
        self.assertIsNotNone(links.claim(self.db, expired_code, DISCORD))
        self.clock.now += timedelta(minutes=10)
        fresh_key, fresh_code = links.issue(self.db, "T3", "U3")
        claimed = links.claim(self.db, fresh_code, DISCORD)
        self.assertEqual(claimed["_id"], fresh_key)

    def test_list_validation_approval_and_concurrent_approve(self):
        key, code = links.issue(self.db, TEAM, USER)
        self.assertIsNotNone(links.claim(self.db, code, DISCORD))
        foreign = seed_list(self.db, 202)
        channel = self.db.todo_lists.insert_one({
            "name": "general", "scope": "channel", "list_type": "custom",
            "user_id": DISCORD, "guild_id": 1, "channel_id": 2,
        }).inserted_id
        self.assertFalse(links.select_list(self.db, key, DISCORD, foreign))
        self.assertFalse(links.select_list(self.db, key, DISCORD, channel))
        self.assertTrue(links.select_list(self.db, key, DISCORD, self.personal_id))

        barrier = threading.Barrier(3)
        outcomes = []

        def approve():
            barrier.wait()
            outcomes.append(links.approve(self.db, key, TEAM, USER))

        threads = [threading.Thread(target=approve) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join()
        self.assertEqual(outcomes.count(True), 1)

    def test_disconnect_rules_and_stale_key(self):
        key, code = links.issue(self.db, TEAM, USER)
        self.assertIsNotNone(links.claim(self.db, code, DISCORD))
        self.assertTrue(links.select_list(self.db, key, DISCORD, self.personal_id))
        self.assertTrue(links.approve(self.db, key, TEAM, USER))
        self.assertFalse(links.disconnect(self.db, key))
        self.assertFalse(links.disconnect(self.db, key, slack=("T2", USER)))
        self.assertTrue(links.disconnect(self.db, key, discord_id=DISCORD))

        new_key, _ = links.issue(self.db, TEAM, USER)
        self.assertFalse(links.disconnect(self.db, key, slack=(TEAM, USER)))
        self.assertEqual(links.link_for(self.db, TEAM, USER)["_id"], new_key)

        self.assertTrue(links.disconnect(self.db, new_key, slack=(TEAM, USER)))
        missing_key, missing_code = links.issue(self.db, TEAM, USER)
        self.assertIsNotNone(links.claim(self.db, missing_code, DISCORD))
        self.assertTrue(links.select_list(self.db, missing_key, DISCORD, self.personal_id))
        self.db.todo_lists.delete_one({"_id": self.personal_id})
        self.assertFalse(links.approve(self.db, missing_key, TEAM, USER))
        self.assertTrue(links.disconnect(self.db, missing_key, slack=(TEAM, USER)))

    def test_active_disconnect_waits_for_list_guard(self):
        from services.todo_service import guarded_lists

        key, code = links.issue(self.db, TEAM, USER)
        links.claim(self.db, code, DISCORD)
        links.select_list(self.db, key, DISCORD, self.personal_id)
        links.approve(self.db, key, TEAM, USER)
        with guarded_lists(self.db, self.personal_id):
            with self.assertRaisesRegex(TodoValidationError, "busy"):
                links.disconnect(self.db, key, discord_id=DISCORD)
            self.assertEqual(links.discord_link(self.db, DISCORD)["_id"], key)
        self.assertTrue(links.disconnect(self.db, key, discord_id=DISCORD))
        self.assertIsNone(links.discord_link(self.db, DISCORD))


if __name__ == "__main__":
    unittest.main()
