"""Stale-receipt tests: op ids must never be reused across reset or restart.

Regression scenario (the reported bug):
  reset the drill, select ch-news again, then deliver the *previous* round's
  ch-sports install receipt.  With a per-engine counter restarting at 1 that
  receipt resolved to the new ch-news install and confirmed the wrong channel.
"""
import shutil
import tempfile
import unittest
from unittest import mock

import _support  # noqa: F401  (must precede app.main: isolates the ledger dir)

from fastapi.testclient import TestClient

from app import main
from app.runtime import Runtime
from app.store import OpIdLedger, PersistenceError


class RuntimeTestCase(unittest.TestCase):
    def setUp(self):
        self.state_dir = tempfile.mkdtemp(prefix="drill-stale-")
        self.addCleanup(shutil.rmtree, self.state_dir, True)
        self.runtime = Runtime(main.PROVISIONED, state_dir=self.state_dir)
        patcher = mock.patch.object(main, "runtime", self.runtime)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(main.app)

    def ops_by_channel(self):
        return {
            o["channel"]: o["op_id"]
            for o in self.client.get("/operations?pending_only=true").json()
        }


class StaleInstallReceiptTests(RuntimeTestCase):
    def test_previous_round_install_receipt_cannot_confirm_new_channel(self):
        c = self.client
        # round 1: both slots taken by ch-sports + ch-news, no receipts yet
        c.put("/selection", json={"channels": ["ch-sports", "ch-news"]})
        stale_sports = self.ops_by_channel()["ch-sports"]
        packets_before_reset = c.post(
            "/channels/ch-sports/packets", json={"seq": 1, "payload": "old-round"}
        )
        self.assertEqual(packets_before_reset.status_code, 200)

        r = c.post("/admin/reset")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["reset"], True)
        self.assertEqual(c.get("/state").json()["packet_count"], 0)
        self.assertTrue(
            all(ch["table_state"] == "absent" for ch in c.get("/channels").json())
        )

        # round 2: only ch-news, one pending install
        c.put("/selection", json={"channels": ["ch-news"]})
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "installing")
        new_op = news["op_id"]
        self.assertNotEqual(new_op, stale_sports)
        # an old-round packet is gone (empty drill), the new one forwards software
        self.assertEqual(c.get("/channels/ch-sports/packets/1").status_code, 404)
        packet = c.post(
            "/channels/ch-news/packets", json={"seq": 1, "payload": "new-round"}
        ).json()
        self.assertEqual(packet["forwarding"], "software")
        self.assertIsNone(packet["slot"])

        events_before = len(c.get("/events").json())
        state_before = c.get("/state").json()
        slots_before = c.get("/slots").json()
        channels_before = c.get("/channels").json()
        packets_before = c.get("/packets").json()

        # the delayed ch-sports receipt from round 1 arrives now
        r = c.post(
            f"/operations/{stale_sports}/ack",
            json={"success": True, "note": "late receipt from previous drill"},
        )
        self.assertEqual(r.status_code, 404)

        # nothing may change: slots, backfill queue, forwarding, packets
        self.assertEqual(c.get("/state").json(), state_before)
        self.assertEqual(c.get("/slots").json(), slots_before)
        self.assertEqual(c.get("/channels").json(), channels_before)
        self.assertEqual(c.get("/packets").json(), packets_before)
        self.assertEqual(len(c.get("/events").json()), events_before)
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "installing")  # still pending
        self.assertEqual(news["forwarding"], "software")
        self.assertIsNotNone(news["slot"])
        self.assertEqual(len(c.get("/operations?pending_only=true").json()), 1)

        # the current round's receipt is processed normally
        r = c.post(f"/operations/{new_op}/ack", json={"success": True})
        self.assertEqual(r.status_code, 200)
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "installed")
        self.assertEqual(news["forwarding"], "hardware")

    def test_previous_round_withdraw_receipt_cannot_release_new_operation(self):
        c = self.client
        # round 1: install ch-sports, then request a withdraw; leave it pending
        c.put("/selection", json={"channels": ["ch-sports"]})
        inst = c.get("/channels/ch-sports").json()["op_id"]
        self.assertEqual(
            c.post(f"/operations/{inst}/ack", json={"success": True}).status_code,
            200,
        )
        stale_wd = c.post("/channels/ch-sports/withdraw").json()["op_id"]

        self.assertEqual(c.post("/admin/reset").status_code, 200)

        # round 2: install ch-news, then withdraw it
        c.put("/selection", json={"channels": ["ch-news"]})
        inst2 = c.get("/channels/ch-news").json()["op_id"]
        c.post(f"/operations/{inst2}/ack", json={"success": True})
        wd2 = c.post("/channels/ch-news/withdraw").json()["op_id"]
        self.assertNotEqual(stale_wd, wd2)

        state_before = c.get("/state").json()
        r = c.post(f"/operations/{stale_wd}/ack", json={"success": True})
        self.assertEqual(r.status_code, 404)
        self.assertEqual(c.get("/state").json(), state_before)
        # the current withdraw is still pending in the new round
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "withdrawing")
        self.assertEqual(news["op_id"], wd2)
        self.assertIsNotNone(news["slot"])

        # and it acknowledges normally
        r = c.post(f"/operations/{wd2}/ack", json={"success": True})
        self.assertEqual(r.status_code, 200)
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "absent")
        self.assertIsNone(news["slot"])


class RestartTests(RuntimeTestCase):
    def test_restart_resumes_above_old_ids_and_rejects_old_receipts(self):
        c = self.client
        c.put("/selection", json={"channels": ["ch-sports", "ch-news"]})
        old_ids = [o["op_id"] for o in c.get("/operations").json()]
        self.assertTrue(old_ids)
        old_max = max(old_ids)

        # simulate a process restart: same data volume, brand-new runtime
        restarted = Runtime(main.PROVISIONED, state_dir=self.state_dir)
        self.assertNotEqual(restarted.engine, self.runtime.engine)
        self.assertEqual(restarted.ledger.max_op_id, old_max)
        with mock.patch.object(main, "runtime", restarted):
            c2 = TestClient(main.app)
            state = c2.get("/state").json()
            self.assertEqual(state["packet_count"], 0)
            for ch in state["channels"]:
                self.assertEqual(ch["table_state"], "absent")
                self.assertIsNone(ch["slot"])
            self.assertEqual(state["pending_operations"], [])

            c2.put("/selection", json={"channels": ["ch-news"]})
            new_op = c2.get("/channels/ch-news").json()["op_id"]
            self.assertGreater(new_op, old_max)

            for stale in old_ids:
                r = c2.post(f"/operations/{stale}/ack", json={"success": True})
                self.assertEqual(r.status_code, 404)
            news = c2.get("/channels/ch-news").json()
            self.assertEqual(news["table_state"], "installing")
            self.assertEqual(news["forwarding"], "software")

            r = c2.post(f"/operations/{new_op}/ack", json={"success": True})
            self.assertEqual(r.status_code, 200)
            self.assertEqual(
                c2.get("/channels/ch-news").json()["forwarding"], "hardware"
            )

    def test_ids_keep_increasing_across_repeated_resets(self):
        c = self.client
        seen = []
        for _ in range(4):
            c.put("/selection", json={"channels": ["ch-news"]})
            seen.append(c.get("/channels/ch-news").json()["op_id"])
            self.assertEqual(c.post("/admin/reset").status_code, 200)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(seen, sorted(seen))


class FailedResetTests(RuntimeTestCase):
    def test_failed_reset_keeps_current_drill_queryable_and_ackable(self):
        c = self.client
        c.put("/selection", json={"channels": ["ch-news"]})
        pending = c.get("/channels/ch-news").json()["op_id"]
        packet_before = c.post(
            "/channels/ch-news/packets", json={"seq": 7, "payload": "keep-me"}
        ).json()
        engine_before = self.runtime.engine
        session_before = c.get("/state").json()["session"]
        next_op_before = c.get("/admin/status").json()["next_op_id"]

        with mock.patch.object(
            self.runtime.ledger,
            "_write_strict",
            side_effect=PersistenceError("simulated disk full"),
        ):
            r = c.post("/admin/reset")
        self.assertEqual(r.status_code, 500)

        # same round, same engine: nothing was cleared
        self.assertIs(self.runtime.engine, engine_before)
        state = c.get("/state").json()
        self.assertEqual(state["session"], session_before)
        self.assertEqual(c.get("/admin/status").json()["next_op_id"], next_op_before)
        self.assertEqual(
            c.get("/channels/ch-news/packets/7").json(), packet_before
        )
        news = c.get("/channels/ch-news").json()
        self.assertEqual(news["table_state"], "installing")
        self.assertEqual(news["op_id"], pending)

        # the in-flight operation is still acknowledgeable
        r = c.post(f"/operations/{pending}/ack", json={"success": True})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(
            c.get("/channels/ch-news").json()["table_state"], "installed"
        )

        # and a later reset (with the disk healthy again) succeeds
        self.assertEqual(c.post("/admin/reset").status_code, 200)
        self.assertEqual(c.get("/state").json()["packet_count"], 0)

    def test_reset_is_blocked_when_ledger_cannot_be_read(self):
        ledger_path = self.runtime.ledger._path
        ledger_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(PersistenceError):
            OpIdLedger(self.state_dir)


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.state_dir = tempfile.mkdtemp(prefix="drill-ledger-")
        self.addCleanup(shutil.rmtree, self.state_dir, True)

    def test_fresh_volume_starts_at_one_and_keeps_counting(self):
        ledger = OpIdLedger(self.state_dir)
        self.assertEqual((ledger.max_op_id, ledger.generation), (0, 0))
        self.assertEqual(ledger.reserve_op_id(), 1)
        self.assertEqual(ledger.reserve_op_id(), 2)
        reopened = OpIdLedger(self.state_dir)
        self.assertEqual(reopened.max_op_id, 2)
        self.assertEqual(reopened.reserve_op_id(), 3)
        self.assertEqual(reopened.begin_session(), 1)
        self.assertEqual(reopened.reserve_op_id(), 4)  # reset does not reset ids

    def test_unsupported_or_corrupt_ledger_fails_closed(self):
        ledger = OpIdLedger(self.state_dir)
        ledger.reserve_op_id()
        ledger._path.write_text('{"version": 99, "max_op_id": 5, "generation": 1}')
        with self.assertRaises(PersistenceError):
            OpIdLedger(self.state_dir)
        ledger._path.write_text("garbage")
        with self.assertRaises(PersistenceError):
            OpIdLedger(self.state_dir)

    def test_write_failure_does_not_advance_memory(self):
        ledger = OpIdLedger(self.state_dir)
        with mock.patch.object(
            ledger, "_write_strict", side_effect=PersistenceError("disk full")
        ):
            with self.assertRaises(PersistenceError):
                ledger.reserve_op_id()
        self.assertEqual(ledger.max_op_id, 0)
        self.assertEqual(ledger.reserve_op_id(), 1)

    def test_no_temp_files_left_behind(self):
        ledger = OpIdLedger(self.state_dir)
        for _ in range(3):
            ledger.reserve_op_id()
        from pathlib import Path

        leftovers = [
            p.name
            for p in Path(self.state_dir).iterdir()
            if p.name.startswith(".ledger.json")
        ]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
