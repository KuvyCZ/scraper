import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from flip.report import CSV_NAME, report_due, send_town_report
from flip.store import Store

from tests.helpers import config, make
from tests.test_pipeline import CapturingNotifier


class WeeklyTownReportTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.cfg = config(db_path=os.path.join(self.dir, "flip.db"))
        self.store = Store(self.cfg.db_path)
        self.notifier = CapturingNotifier()
        self.t0 = datetime(2026, 11, 2, tzinfo=timezone.utc)
        self.store.set_now(self.t0)

    def add(self, price, n=3, town="Šumperk", prefix="a"):
        for i in range(n):
            self.store.upsert(make(eid=f"{prefix}{i}", town=town, price=price, area=60))

    def test_sends_saves_and_compares_with_last_week(self):
        self.add(2_400_000, n=10)                             # 40k/m²
        self.assertTrue(report_due(self.store, self.cfg))
        self.assertTrue(send_town_report(self.store, self.cfg, self.notifier))
        self.assertIn("Šumperk", self.notifier.sent[0])
        self.assertIn("40k", self.notifier.sent[0])
        self.assertFalse(report_due(self.store, self.cfg))     # další až za týden

        self.store.set_now(self.t0 + timedelta(days=7))
        self.add(3_000_000, n=10, prefix="a")                 # ceny stejných inzerátů vzrostly na 50k/m²
        self.assertTrue(report_due(self.store, self.cfg))
        send_town_report(self.store, self.cfg, self.notifier)
        self.assertIn("▲25%", "\n".join(self.notifier.sent[-3:]))

        with open(os.path.join(self.dir, CSV_NAME), encoding="utf-8-sig") as fh:
            lines = fh.read().splitlines()
        self.assertEqual(lines[0].split(";")[:3], ["date", "town", "kind"])
        self.assertEqual(len(lines), 3)                        # hlavička + 2 týdny

    def test_no_arrow_for_towns_with_few_listings(self):
        # pár inzerátů = medián skáče týden od týdne o desítky % (šum, ne trend)
        self.add(2_400_000, n=3)
        send_town_report(self.store, self.cfg, self.notifier)
        self.store.set_now(self.t0 + timedelta(days=7))
        self.add(3_000_000, n=3)
        send_town_report(self.store, self.cfg, self.notifier)
        table = [m for m in self.notifier.sent if "typical asking price" in m][-1].split("</pre>")[0]
        self.assertIn("50k", table)
        self.assertNotIn("▲", table)

    def test_new_builds_left_out_and_older_weeks_not_compared(self):
        self.add(2_400_000, n=10)
        send_town_report(self.store, self.cfg, self.notifier)
        # nová verze: snímky z doby, kdy se počítaly i novostavby, se se šipkami nesrovnávají
        self.store.meta_set("report_basis_after", self.store.last_town_stats()[0])
        self.store.set_now(self.t0 + timedelta(days=7))
        self.add(2_400_000, n=10)
        self.add(9_000_000, n=5, prefix="nb")
        for i in range(5):
            self.store.conn.execute("UPDATE listings SET building_condition = 'Novostavba' WHERE external_id = ?",
                                    (f"nb{i}",))
        send_town_report(self.store, self.cfg, self.notifier)
        table = [m for m in self.notifier.sent if "typical asking price" in m][-1].split("</pre>")[0]
        self.assertIn("40k", table)                            # 150k/m² novostavby medián nezvedly
        self.assertIn("older weeks don't compare", table)
        self.assertNotIn("▲", table)

    def test_old_listings_left_out(self):
        self.add(2_400_000)
        self.store.set_now(self.t0 + timedelta(days=60))       # nikdo je 60 dní neviděl
        self.assertFalse(send_town_report(self.store, self.cfg, self.notifier))
        self.assertEqual(self.notifier.sent, [])

    def test_failed_send_is_retried(self):
        self.add(2_400_000)
        self.notifier.fail = True
        self.assertFalse(send_town_report(self.store, self.cfg, self.notifier))
        self.assertTrue(report_due(self.store, self.cfg))

    def test_can_be_switched_off(self):
        self.assertFalse(report_due(self.store, config(town_report_days=0)))


if __name__ == "__main__":
    unittest.main()
