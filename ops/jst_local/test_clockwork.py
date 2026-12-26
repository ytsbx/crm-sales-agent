"""Simulate missed shifts, retries and cutoffs without starting any jobs."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import unittest

from clockwork import BEIJING, MINUTES, choose


def at(day, time="09:00"):
    return datetime.fromisoformat(f"{day}T{time}").replace(tzinfo=BEIJING)


def done(now):
    day = now.date().isoformat()
    state = {name: {"done": day} for name in
             ("paid-export", "supply-prices", "profit", "profit-source")}
    state["pricing"] = {"done": now.strftime("%Y-%m-%dT%H")}
    state["paid-hourly"] = {"done": now.strftime("%Y-%m-%dT%H:") + ("30" if now.minute >= 30 else "00")}
    state["profit-backfill"] = {"done": "complete"}
    return state


class ClockworkTest(unittest.TestCase):
    def test_long_absence_replays_contiguous_shipment_days_and_retries_same_slot(self):
        now = at("2027-01-04")
        state = done(now)
        state.update(lookback=3, installed="2026-12-26")
        state["paid-export"]={"done":"2026-12-26","pending":"2026-12-27"}
        for expected in ("2026-12-27","2026-12-30","2027-01-02","2027-01-04"):
            self.assertEqual(choose(now,state), ("paid-export",expected))
            state["paid-export"]={"done":expected}
        self.assertEqual(choose(now,state),("freight","2027-01-04"))

    def test_shift_is_beijing_time_including_saturday(self):
        for when in (at("2026-12-26", "08:59:59"), at("2026-12-26", "18:30"),
                     at("2026-12-27", "12:00"), at("2026-12-28", "19:00")):
            self.assertIsNone(choose(when, {}))
        saturday = at("2026-12-26").astimezone(timezone.utc)
        self.assertEqual(choose(saturday, {}), ("paid-export", "2026-12-26"))
        with self.assertRaises(ValueError):
            choose(saturday.replace(tzinfo=None), {})

    def test_routine_jobs_do_not_replay_prior_days_or_duplicate_success(self):
        now = at("2026-12-28")
        state = done(at("2026-12-26"))
        seen = set()
        while result := choose(now, state):
            name, slot = result
            self.assertNotIn(name, seen)
            self.assertTrue(slot.startswith("2026-12-28"))
            seen.add(name)
            state[name]["done"] = slot
        self.assertEqual(seen, {"paid-export", "supply-prices", "profit", "profit-source",
                                "paid-hourly", "pricing"})
        self.assertEqual(choose(now + timedelta(minutes=30), state),
                         ("paid-hourly", "2026-12-28T09:30"))
        self.assertEqual(choose(now + timedelta(hours=1), state),
                         ("pricing", "2026-12-28T10"))

    def test_late_pricing_waits_for_next_half_hour(self):
        for time in ("10:18:01", "10:29:59", "10:49", "10:59:59"):
            now = at("2026-12-26", time)
            state = done(now)
            del state["pricing"]
            self.assertIsNone(choose(now, state))
        for time in ("10:00", "10:18", "10:30", "10:48"):
            now = at("2026-12-26", time)
            state = done(now)
            del state["pricing"]
            self.assertEqual(choose(now, state), ("pricing", "2026-12-26T10"))

    def test_cold_start_and_first_failed_bill_keep_the_original_day(self):
        saturday = at("2027-01-23")
        self.assertIsNone(choose(saturday, done(saturday)))
        monday = at("2027-01-25")
        self.assertEqual(choose(monday, done(monday)), ("freight", "2027-01-25"))
        tuesday = at("2027-01-26")
        state = done(tuesday)
        state["freight"] = {"attempt": int(saturday.timestamp())}
        self.assertEqual(choose(tuesday, state), ("freight", "2027-01-25"))
        stamp = int(tuesday.timestamp())
        state["freight"] = {"pending": "2027-01-25", "attempt": stamp, "failed": stamp}
        self.assertIsNone(choose(tuesday + timedelta(minutes=14), state))
        self.assertEqual(choose(tuesday + timedelta(minutes=15), state), ("freight", "2027-01-25"))
        state["freight"]["done"] = "2027-01-25"
        self.assertIsNone(choose(tuesday + timedelta(minutes=16), state))

    def test_freight_recovers_sunday_and_year_boundary_in_order(self):
        now = at("2027-01-04")
        state = done(now)
        state["freight"] = {"done": "2026-12-15"}
        for day in ("2026-12-25", "2027-01-01", "2027-01-02", "2027-01-03", "2027-01-04"):
            self.assertEqual(choose(now, state), ("freight", day))
            state["freight"]["done"] = day
        self.assertIsNone(choose(now, state))

    def test_every_job_reserves_its_full_budget_at_close(self):
        end = at("2026-12-25", "18:30")
        for name, minutes in MINUTES.items():
            with self.subTest(job=name):
                now = end - timedelta(minutes=minutes)
                state = done(now)
                state["freight"] = {"done": "2026-12-25"}
                del state[name]
                self.assertEqual(choose(now, state)[0], name)
                self.assertIsNone(choose(now + timedelta(seconds=1), state))

    def test_history_is_bounded_and_does_not_delay_next_poll(self):
        now = at("2026-12-28")
        state = done(now)
        del state["profit-backfill"]
        initial = deepcopy(state)
        self.assertEqual(choose(now, state), ("profit-backfill", "complete"))
        self.assertEqual(state, initial)
        state["profit-backfill"] = {"attempt": int(now.timestamp())}
        self.assertIsNone(choose(now + timedelta(minutes=9), state))
        self.assertEqual(choose(now + timedelta(minutes=10), state)[0], "profit-backfill")
        self.assertIsNone(choose(now + timedelta(minutes=21), state))
        self.assertEqual(choose(now + timedelta(minutes=30), state)[0], "paid-hourly")
        state["profit-backfill"]["done"] = "complete"
        self.assertIsNone(choose(now + timedelta(minutes=12), state))

    def test_history_yields_to_routine_retry(self):
        now = at("2026-12-28", "09:10")
        state = done(now)
        del state["profit-backfill"]
        state["profit"] = {"failed": int(now.timestamp()) - 600}
        self.assertIsNone(choose(now, state))
        self.assertEqual(choose(now + timedelta(minutes=5), state), ("profit", "2026-12-28"))

    def test_long_repeated_failures_do_not_starve_routine_checks_or_freight(self):
        now = at("2026-12-25")
        state = {"installed": "2026-12-23", "lookback": 3,
                 "freight": {"attempt": int(now.timestamp())}}
        duration = {"profit": 70, "profit-source": 45, "paid-hourly": 10,
                    "pricing": 3, "freight": 90}
        attempts = []
        # Both profit jobs fail on every run. The first billing query fails too.
        # Advance the simulated clock by actual elapsed minutes, as dispatch does.
        while now < at("2026-12-25", "18:30"):
            chosen = choose(now, state)
            if not chosen:
                now += timedelta(minutes=1)
                continue
            name, slot = chosen
            record = state.setdefault(name, {})
            if record.get("failed"):
                self.assertGreaterEqual(now.timestamp()-record["failed"], 15*60)
            attempts.append(name)
            record.update(attempt=int(now.timestamp()), pending=slot)
            now += timedelta(minutes=duration.get(name, 1))
            if name in ("profit", "profit-source") or (name == "freight" and attempts.count(name) == 1):
                record["failed"] = int(now.timestamp())
            else:
                record.update(done=record.pop("pending"), failed=0)
        self.assertEqual(set(attempts[:7]), set(MINUTES)-{"profit-backfill"})
        for name in ("profit", "profit-source", "pricing", "paid-hourly", "freight"):
            self.assertGreaterEqual(attempts.count(name), 2)
        self.assertEqual(state["freight"]["done"], "2026-12-25")

    def test_older_failed_window_survives_other_jobs_and_retries_before_history(self):
        now = at("2027-01-04", "10:05")
        state = done(now)
        state["paid-export"] = {"done": "2026-12-23", "pending": "2026-12-26",
                                "failed": int(now.timestamp())-1800}
        state["profit"] = {"pending": "2027-01-04", "failed": int(now.timestamp())-1200}
        del state["profit-backfill"]
        before = deepcopy(state)
        self.assertEqual(choose(now, state), ("freight", "2027-01-04"))
        self.assertEqual(state, before)
        state["freight"] = {"done": "2027-01-04"}
        self.assertEqual(choose(now, state), ("paid-export", "2026-12-26"))

    def test_new_workday_resets_priority_but_keeps_failed_paid_window(self):
        now = at("2026-12-28")
        state = {"paid-export": {"failed": int(at("2026-12-26", "16:00").timestamp()),
                                  "pending": "2026-12-26"}}
        self.assertEqual(choose(now, state), ("paid-export", "2026-12-26"))

    def test_freight_reserves_two_full_reports(self):
        self.assertEqual(MINUTES["freight"], 90)
        now = at("2027-01-04", "17:00")
        self.assertEqual(choose(now, done(now)), ("freight", "2027-01-04"))
        self.assertIsNone(choose(now+timedelta(seconds=1), done(now)))


if __name__ == "__main__":
    unittest.main()
