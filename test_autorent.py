"""Offline tests: a fake MiningRigRentals, chain page and Discord. Nothing here touches the network."""
import contextlib
import fcntl
import io
import json
import pathlib
import tempfile
import unittest
import urllib.request
from datetime import datetime

import autorent

CONFIG = json.loads((pathlib.Path(__file__).parent / "config.example.json").read_text())
LAUNCH = datetime.fromisoformat(CONFIG["launch_time"]).timestamp()
HOUR = 3600


def rig(rid, name, ph=0.1, btc=0.0005, eth=None, **extra):
    """A rig as MRR lists it. Prices are per PH per day; 1 BTC is worth 32 ETH here."""
    eth = btc * 32 if eth is None else eth
    return {"id": rid, "name": name, "description": "", "online": True, "status": {"rented": False},
            "minhours": 3, "maxhours": 96, "rpi": "100.00",
            "price": {"type": "th", "BTC": {"price": btc / 1000, "enabled": True},
                      "ETH": {"price": eth / 1000, "enabled": True}},
            "hashrate": {"advertised": {"hash": ph * 1000, "type": "th"}}, **extra}


class Reply:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body


class AutorentTest(unittest.TestCase):
    def setUp(self):
        self.height, self.difficulty = 0, 1e10
        self.rigs = [rig(1, "Antminer S19j Pro"), rig(2, "Bitmain S21 XP", 0.27, 0.00052)]
        self.balance = {"ETH": {"confirmed": "0.14"}, "BTC": {"confirmed": "0.004"}}
        self.delivered = {}          # rental id -> percent, 100 unless set
        self.posts, self.puts = [], []
        self.put_error = None

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = pathlib.Path(tmp.name)
        (folder / "config.json").write_text(json.dumps(CONFIG))
        for name, value in {"HERE": folder, "CONFIG": folder / "config.json", "STATE": folder / "state.json"}.items():
            self.addCleanup(setattr, autorent, name, getattr(autorent, name))
            setattr(autorent, name, value)
        self.addCleanup(setattr, urllib.request, "urlopen", urllib.request.urlopen)
        urllib.request.urlopen = self.urlopen

    def urlopen(self, req, timeout=0):
        if req.full_url == CONFIG["discord_webhook"]:
            self.posts.append(json.loads(req.data)["content"])
            return Reply({})
        if req.full_url == CONFIG["chain_api"]:
            if self.height is None:
                raise OSError("chain page down")
            return Reply({"rete": {"altezza": self.height, "difficolta": self.difficulty}})
        self.assertTrue(req.full_url.startswith(autorent.BASE))
        return Reply({"success": True, "data": self.mrr(req.get_method(), req.full_url[len(autorent.BASE):], req.data)})

    def mrr(self, method, endpoint, data):
        body = json.loads(data) if data else {}
        if endpoint == "/account/profile":
            return [{"id": 77, "name": CONFIG["profile"], "algo": {"name": "sha256ab"},
                     "pools": [{"host": CONFIG["pool_host"], "user": CONFIG["pool_user"] + ".rig1"}]}]
        if endpoint == "/account/balance":
            return self.balance
        if endpoint == "/rig":
            return {"records": self.rigs}
        if endpoint == "/rental" and method == "PUT":
            self.puts.append(body)
            if self.put_error:
                raise self.put_error
            return {"id": 1000 + body["rig"]}
        if endpoint.startswith("/rental/"):
            rid = int(endpoint.split("/")[-1])
            pct = self.delivered.get(rid, 100)
            return {"rig": {"name": f"rig{rid}"},
                    "hashrate": {"advertised": {"hash": "100", "type": "th"},
                                 "average": {"hash": str(pct), "type": "th", "percent": str(pct)}}}
        raise AssertionError(f"unexpected call {method} {endpoint}")

    def run_at(self, seconds, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            autorent.main(list(args), now=LAUNCH + seconds)
        return out.getvalue()

    def launch(self, runs=5, blocks=5):
        """A few 5 minute cron runs with the chain moving fast enough to trigger."""
        for i in range(runs):
            self.height += blocks
            self.run_at(i * 300)

    def state(self):
        return json.loads(autorent.STATE.read_text())

    # --- tests ---

    def test_waits_for_blocks_to_speed_up(self):
        self.height = 1
        for i in range(12):
            self.height += i % 3 == 0        # a block every 15 minutes
            self.run_at(i * 300)
        self.assertEqual(self.puts, [])

    def test_rents_once_when_blocks_speed_up(self):
        self.launch(runs=10)
        self.assertEqual([p["rig"] for p in self.puts], [1, 2])
        self.assertIn("Rented 0.37 PH for 48h", self.posts[0])

    def test_does_nothing_before_launch(self):
        self.height = 500
        self.run_at(-HOUR)
        self.assertEqual(self.puts, [])

    def test_ignores_old_testnet_height(self):
        self.height = CONFIG["max_height"] + 5000
        self.launch(blocks=20)
        self.assertEqual(self.puts, [])

    def test_skips_wrong_expensive_and_rented_rigs(self):
        self.rigs = [rig(1, "Whatsminer M50"), rig(2, "Antminer S19", btc=0.01), rig(3, "farm 12"),
                     rig(4, "S21", status={"rented": True}), rig(5, "unit 7", description="Antminer S19k Pro")]
        out = self.run_at(0, "--dry-run")
        self.assertIn("WOULD RENT 5 ", out)
        self.assertEqual(out.count("WOULD RENT"), 1)

    def test_does_not_overshoot_the_target(self):
        self.rigs = [rig(1, "S21", 1.2), rig(2, "S21 farm", 1.4, 0.00051), rig(3, "S19", 0.8, 0.00052)]
        out = self.run_at(0, "--dry-run")
        self.assertIn("total 2.00 PH", out)          # 1.2 + 0.8, the 1.4 would have made 2.6

    def test_dry_run_rents_nothing(self):
        self.run_at(0, "--dry-run")
        self.assertEqual((self.puts, self.posts), ([], []))
        self.assertFalse(autorent.STATE.exists())

    def test_refuses_profile_pointing_elsewhere(self):
        autorent.CONFIG.write_text(json.dumps({**CONFIG, "pool_host": "other-pool.com"}))
        with self.assertRaises(RuntimeError):
            self.run_at(0, "--dry-run")

    def test_estimates_coins_from_hashrate_and_difficulty(self):
        self.launch(runs=4)
        self.run_at(900 + HOUR)
        # two rentals at 100 TH/s each for an hour
        expected = 2 * 100e12 * HOUR / (self.difficulty * 2 ** 32) * 4 * 0.97
        self.assertAlmostEqual(self.state()["coins"], expected, places=6)

    def test_estimate_catches_up_after_chain_page_outage(self):
        self.launch(runs=4)
        self.height = None
        self.run_at(900 + HOUR)
        self.height = 100
        self.run_at(900 + 2 * HOUR)
        expected = 2 * 100e12 * 2 * HOUR / (self.difficulty * 2 ** 32) * 4 * 0.97
        self.assertAlmostEqual(self.state()["coins"], expected, places=6)

    def test_warns_once_per_dead_rig(self):
        self.delivered = {1001: 0}
        self.launch(runs=4)
        self.posts.clear()
        self.run_at(900 + 40 * 60)
        self.assertEqual(self.posts, [])             # still ramping up
        for h in range(1, 20):
            self.run_at(900 + h * HOUR)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("rig1001 (0%)", self.posts[0])
        self.assertNotIn("rig1002", self.posts[0])
        self.delivered[1002] = 10
        self.run_at(900 + 21 * HOUR)
        self.assertIn("rig1002 (10%)", self.posts[1])

    def test_silent_when_everything_works(self):
        self.launch(runs=4)
        self.posts.clear()
        for h in range(1, 48):
            self.run_at(900 + h * HOUR)
        self.assertEqual(self.posts, [])

    def test_skips_rigs_that_charge_extra_in_eth(self):
        self.rigs = [rig(1, "S19"), rig(2, "S19"), rig(3, "S21", btc=0.0004, eth=0.0008 * 32)]
        out = self.run_at(0, "--dry-run", "--currency", "ETH")
        self.assertIn("WOULD RENT 1 ", out)
        self.assertNotIn("WOULD RENT 3 ", out)
        self.assertIn("WOULD RENT 3 ", self.run_at(0, "--dry-run"))     # fine when paying in BTC

    def test_deadline_rents_on_a_slow_chain(self):
        self.height = 3
        self.run_at(CONFIG["deadline_hours"] * HOUR)
        self.assertEqual(len(self.puts), 2)

    def test_late_launch_warns_and_rents_nothing(self):
        self.height = CONFIG["max_height"] + 5000
        for h in range(12):
            self.run_at(h * HOUR)
        self.assertEqual(self.puts, [])
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Nothing has been rented", self.posts[0])

    def test_timeout_is_never_retried(self):
        self.put_error = TimeoutError("timed out")
        self.launch(runs=10)
        self.assertEqual(len(self.puts), 2)          # one attempt per rig, ever
        self.assertIn("CHECK MRR BY HAND", self.posts[0])

    def test_refusal_is_retried(self):
        self.put_error = RuntimeError("rig already rented")
        self.launch(runs=5)
        self.put_error = None
        self.launch(runs=6)
        self.assertEqual(len(self.state()["rentals"]), 2)

    def test_outage_does_not_look_like_a_burst_of_blocks(self):
        self.height = 1
        self.run_at(300)
        self.height = 12                             # 11 blocks, but over two hours
        self.run_at(300 + 2 * HOUR)
        self.assertEqual(self.puts, [])

    def test_trigger_survives_an_empty_market(self):
        rigs, self.rigs = self.rigs, []
        self.launch(runs=5)
        self.assertIn("no rigs fit", self.posts[0])
        self.rigs = rigs
        self.run_at(2 * HOUR)                        # no new blocks since, still rents
        self.assertEqual(len(self.puts), 2)

    def test_overlapping_run_does_nothing(self):
        self.height = 3
        with open(autorent.HERE / "lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            out = self.run_at(CONFIG["deadline_hours"] * HOUR)
        self.assertIn("another run is active", out)
        self.assertEqual(self.puts, [])

    def test_top_up(self):
        self.launch()
        self.puts.clear()
        self.rigs = [rig(8, "Antminer T21", 0.2, 0.0008), rig(9, "S21 Hydro", 0.5, 0.0012)]
        out = self.run_at(HOUR, "--now", "10", "24", "0.0009", "--dry-run")
        self.assertIn("WOULD RENT 8 ", out)
        self.assertEqual(self.puts, [])
        self.run_at(HOUR, "--now", "10", "24", "0.0009")
        self.assertEqual([(p["rig"], p["length"]) for p in self.puts], [(8, 24)])
        self.assertEqual([r["id"] for r in self.state()["rentals"]], [1001, 1002, 1008])

    def test_spends_the_chosen_balance(self):
        self.launch()
        self.assertEqual({p["currency"] for p in self.puts}, {"BTC"})
        self.run_at(HOUR, "--now", "1", "24", "0.0009", "--currency", "ETH")
        self.assertEqual(self.puts[-1]["currency"], "ETH")

    def test_never_spends_more_than_its_share(self):
        self.rigs = [rig(i, "S19", 0.1) for i in range(1, 40)]
        self.balance["BTC"]["confirmed"] = "0.0005"
        out = self.run_at(0, "--dry-run")
        spent = float(out.split("PH for 48h, ")[1].split(" of")[0])
        self.assertLessEqual(spent, 0.0005 * CONFIG["spend_share"])
        self.assertGreater(spent, 0)

    def test_skips_unreliable_rigs(self):
        self.rigs = [rig(1, "S19", rpi="72.10"), rig(2, "S19", rpi=None), rig(3, "S19", rpi="98.40")]
        out = self.run_at(0, "--dry-run")
        self.assertIn("WOULD RENT 3 ", out)
        self.assertEqual(out.count("WOULD RENT"), 1)

    def test_shorter_top_up_stops_counting_when_it_ends(self):
        self.launch(runs=4)                          # two rentals for 48h, starting at 900s
        self.rigs = [rig(8, "S19")]
        self.run_at(900 + HOUR, "--now", "1", "24", "0.0009")
        for h in range(1, 51):
            self.run_at(900 + h * HOUR)
        per_rental_hour = 100e12 * HOUR / (self.difficulty * 2 ** 32) * 4 * 0.97
        self.assertAlmostEqual(self.state()["coins"], (2 * 48 + 24) * per_rental_hour, places=6)

    def test_summary_waits_for_the_last_rental(self):
        self.launch(runs=4)
        self.rigs = [rig(8, "S19")]
        self.run_at(900 + 10 * HOUR, "--now", "1", "48", "0.0009")
        self.posts.clear()
        self.run_at(900 + 49 * HOUR)
        self.assertEqual(self.posts, [])
        self.run_at(900 + 59 * HOUR)
        self.assertEqual(len(self.posts), 1)
        self.assertIn("Rentals finished", self.posts[0])
        self.run_at(900 + 60 * HOUR)
        self.assertEqual(len(self.posts), 1)

    def test_top_up_alone_is_watched_too(self):
        self.run_at(-HOUR, "--now", "1", "24", "0.0009")
        self.posts.clear()
        self.run_at(24 * HOUR)
        self.assertIn("Rentals finished", self.posts[0])



if __name__ == "__main__":
    unittest.main()
