#!/usr/bin/env python3
"""Rent SHA-256 rigs on MiningRigRentals once a new chain's difficulty catches up."""
import argparse
import fcntl
import hashlib
import hmac
import json
import pathlib
import re
import sys
import time
import urllib.request
from datetime import datetime

HERE = pathlib.Path(__file__).resolve().parent
CONFIG = HERE / "config.json"
STATE = HERE / "state.json"
BASE = "https://www.miningrigrentals.com/api/v2"
UA = {"User-Agent": "mrr-autorent"}
UNIT = {"hash": 1, "kh": 1e3, "mh": 1e6, "gh": 1e9, "th": 1e12, "ph": 1e15, "eh": 1e18}

MRR_FEE = 1.03               # MRR adds 3% on top of the listed price
SETTLE = 45 * 60             # how long a rig gets to ramp up before it can be called slow
TRIGGER_BLOCKS = 10          # this many new blocks...
TRIGGER_WINDOW = (14 * 60, 30 * 60)      # ...since a sample this old means difficulty has caught up

CFG = {}
DRY = False                  # --dry-run prints Discord posts instead of sending them


def load_state():
    if STATE.exists():
        return json.loads(STATE.read_text())
    return {"samples": [], "rented": False, "rentals": [], "warned": [], "final_sent": False, "errors": 0}


def save(s):
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(s))
    tmp.replace(STATE)


def post(msg):
    if DRY:
        print("[discord]", msg)
        return
    req = urllib.request.Request(CFG["discord_webhook"], data=json.dumps({"content": msg[:1900]}).encode(),
                                 headers={**UA, "Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=20)


_last_nonce = 0


def mrr(method, endpoint, body=None):
    global _last_nonce
    _last_nonce = nonce = max(int(time.time() * 10000), _last_nonce + 1)
    sign = hmac.new(CFG["mrr_secret"].encode(), f"{CFG['mrr_key']}{nonce}{endpoint}".encode(), hashlib.sha1)
    req = urllib.request.Request(
        BASE + endpoint, method=method, data=None if body is None else json.dumps(body).encode(),
        headers={**UA, "Content-Type": "application/json", "x-api-key": CFG["mrr_key"],
                 "x-api-nonce": str(nonce), "x-api-sign": sign.hexdigest()})
    out = json.loads(urllib.request.urlopen(req, timeout=30).read())
    if not out.get("success"):
        raise RuntimeError(f"MRR {method} {endpoint} failed: {json.dumps(out)[:300]}")
    return out["data"]


def chain():
    """Current (height, difficulty) from the configured JSON status page."""
    raw = urllib.request.urlopen(urllib.request.Request(CFG["chain_api"], headers=UA), timeout=20).read()
    status = json.loads(raw)

    def dig(path):
        value = status
        for key in path.split("."):
            value = value[key]
        return value

    return int(dig(CFG["height_key"])), float(dig(CFG["difficulty_key"]))


def per_ph(price, unit):
    return float(price["price"]) * UNIT["ph"] / UNIT[unit.lower()]


def search_rigs(algo, hours):
    found = []
    for offset in range(0, 1500, 100):
        q = {"type": algo, "currency": CFG["currency"], "count": 100, "offset": offset, "orderby": "price",
             "orderdir": "asc", "minhours": {"max": hours}, "maxhours": {"min": hours}}
        try:
            page = mrr("GET", "/rig", q)
        except Exception:
            page = mrr("POST", "/rig", q)
        records = page.get("records", [])
        found += records
        if len(records) < 100:
            break
    return found


def usable(rig, hours):
    # Plenty of owners only put the model in the description, so match on both.
    text = f"{rig['name']} {rig.get('description') or ''}"
    return (re.search(CFG["good_names"], text, re.I) and not re.search(CFG["bad_names"], text, re.I)
            and float(rig.get("rpi") or 0) >= CFG["min_rpi"]
            and str(rig.get("online")).lower() in ("true", "1")
            and str(rig["status"].get("rented")).lower() in ("false", "0")
            and str(rig["price"][CFG["currency"]].get("enabled")).lower() in ("true", "1")
            and float(rig["minhours"]) <= hours <= float(rig["maxhours"]))


def units_per_btc(rigs):
    """What one BTC is worth in our currency, taken as the median across every listing."""
    ratios = []
    for r in rigs:
        try:
            ratios.append(float(r["price"][CFG["currency"]]["price"]) / float(r["price"]["BTC"]["price"]))
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            pass
    return sorted(ratios)[len(ratios) // 2] if ratios else 0


def pick_rigs(algo, budget, target_ph, hours, max_btc):
    """Cheapest usable rigs first, until the target or the budget runs out."""
    choices, rigs = [], search_rigs(algo, hours)
    rate = units_per_btc(rigs)
    for r in rigs:
        try:
            if not usable(r, hours):
                continue
            unit = r["price"]["type"]
            adv = r["hashrate"]["advertised"]
            ph = float(adv["hash"]) * UNIT[adv["type"].lower()] / UNIT["ph"]
            price = per_ph(r["price"][CFG["currency"]], unit)
            btc_ph = price / rate        # what we'd really pay, in BTC so caps are comparable
        except (KeyError, TypeError, ValueError, ZeroDivisionError):
            continue
        if btc_ph <= max_btc and 0.05 <= ph <= 1.5:
            choices.append({"id": r["id"], "name": r["name"], "ph": ph, "btc_ph": btc_ph,
                            "cost": price * ph * hours / 24 * MRR_FEE})
    basket, ph_sum, spent = [], 0.0, 0.0
    for c in sorted(choices, key=lambda c: c["btc_ph"]):
        if ph_sum >= target_ph:
            break
        if ph_sum + c["ph"] <= target_ph * 1.15 and spent + c["cost"] <= budget:
            basket.append(c)
            ph_sum += c["ph"]
            spent += c["cost"]
    return basket


def find_profile():
    """The saved MRR pool profile, refusing to go on if it points somewhere unexpected."""
    for p in mrr("GET", "/account/profile"):
        if p.get("name") == CFG["profile"]:
            first = (p.get("pools") or [{}])[0]
            if CFG["pool_host"] not in str(first.get("host", "")) \
                    or not str(first.get("user", "")).startswith(CFG["pool_user"]):
                raise RuntimeError(f"profile {CFG['profile']} doesn't point at {CFG['pool_host']} / {CFG['pool_user']}")
            return p["id"], p["algo"]["name"]
    raise RuntimeError(f"no MRR pool profile named {CFG['profile']}")


def balance():
    return float(mrr("GET", "/account/balance")[CFG["currency"]]["confirmed"])


def show(basket, bal, verb, hours):
    for c in basket:
        print(f"{verb} {c['id']} {c['name'][:36]} {c['ph'] * 1000:.0f} TH "
              f"{c['cost']:.5f} {CFG['currency']} ({c['btc_ph']:.6f} BTC/PH/day)")
    print(f"total {sum(c['ph'] for c in basket):.2f} PH for {hours}h, "
          f"{sum(c['cost'] for c in basket):.5f} of {bal:.5f} {CFG['currency']}")


def rent(s, basket, profile_id, hours, now):
    """Rent every rig in the basket. Returns (rented, refused, unclear)."""
    done, refused, unclear = [], [], []
    for c in basket:
        try:
            r = mrr("PUT", "/rental", {"rig": c["id"], "length": hours, "profile": profile_id,
                                         "currency": CFG["currency"]})
        except RuntimeError as e:                    # MRR said no
            refused.append(f"{c['name'][:30]}: {str(e)[:80]}")
            continue
        except Exception as e:                       # timeout or garbled reply, may have gone through
            unclear.append(f"{c['name'][:30]}: {str(e)[:80]}")
            continue
        done.append(c)
        if isinstance(r, dict) and r.get("id") is not None:
            s["rentals"].append({"id": r["id"], "start": now, "end": now + hours * 3600})
            s["final_sent"] = False
        else:
            unclear.append(f"{c['name'][:30]}: rented, but no rental id came back")
        save(s)
    return done, refused, unclear


def rental(rid):
    """(rig name, percent delivered, hashes per second) for one rental."""
    r = mrr("GET", f"/rental/{rid}")
    avg = r["hashrate"].get("average") or {}
    pct = float(avg.get("percent") or 0)
    if avg.get("hash") not in (None, "") and avg.get("type"):
        rate = float(avg["hash"]) * UNIT[avg["type"].lower()]
    else:
        adv = r["hashrate"]["advertised"]
        rate = float(adv["hash"]) * UNIT[adv["type"].lower()] * pct / 100
    return r["rig"]["name"][:40], pct, rate


def estimate(s, now):
    """Add the coins mined since the last run: our hashes / hashes per block * reward after the pool fee."""
    since = s.get("estimated_at", 0)
    hashes = 0
    try:
        difficulty = chain()[1]
        for r in s["rentals"]:
            seconds = min(now, r["end"]) - max(since, r["start"])
            if seconds > 0:
                hashes += rental(r["id"])[2] * seconds
    except Exception:
        return                       # estimated_at stays put, so the next run covers this gap
    blocks = hashes / (difficulty * 2 ** 32)
    s["coins"] = s.get("coins", 0) + blocks * CFG["block_reward"] * (1 - CFG["pool_fee"])
    s["estimated_at"] = now


def warn_slow(s, now):
    """One warning per rig that has settled in and still delivers under half its hashrate."""
    slow = []
    for r in s["rentals"]:
        rid = r["id"]
        if rid in s["warned"] or not r["start"] + SETTLE <= now <= r["end"]:
            continue
        try:
            name, pct, _ = rental(rid)
        except Exception:
            continue                 # MRR hiccup, look again next run
        if pct < 50:
            slow.append(f"{name} ({pct:.0f}%)")
            s["warned"].append(rid)
    if slow:
        post("⚠️ Delivering under half their hashrate: " + "; ".join(slow)
             + ". Worth an MRR ticket if it lasts.")


def report(s):
    lines = []
    for r in s["rentals"]:
        try:
            name, pct, _ = rental(r["id"])
            lines.append(f"• {name}: {pct:.0f}% delivered")
        except Exception as e:
            lines.append(f"• rental {r['id']}: couldn't read ({str(e)[:60]})")
    post("🏁 Rentals finished.\n" + "\n".join(lines)
         + f"\nAbout {s.get('coins', 0):.1f} {CFG['coin']} mined (estimate, the pool has the real number)")


def watch(s, now):
    if s["final_sent"] or not s["rentals"]:
        return
    estimate(s, now)
    warn_slow(s, now)
    if now >= max(r["end"] for r in s["rentals"]) + 600:
        report(s)
        s["final_sent"] = True
    save(s)


def should_rent(s, now):
    """Why it's time to rent, or None."""
    if s.get("triggered"):
        return s["triggered"]
    launch = datetime.fromisoformat(CFG["launch_time"]).timestamp()
    if now < launch:
        return None
    try:
        h = chain()[0]
    except Exception:
        h = None
    if h is not None and 0 < h < CFG["max_height"]:  # above this it's still the old testnet
        s["samples"] = [x for x in s["samples"] if now - x[0] <= 3 * 3600 and x[1] <= h] + [[now, h]]
        older = [x for x in s["samples"] if TRIGGER_WINDOW[0] <= now - x[0] <= TRIGGER_WINDOW[1]]
        if older and h - older[-1][1] >= TRIGGER_BLOCKS:
            pace = (now - older[-1][0]) / (h - older[-1][1])
            return f"blocks now about every {pace:.0f}s (height {h})"
    if s["samples"] and now >= launch + CFG["deadline_hours"] * 3600:
        return "deadline reached"
    if not s["samples"] and now >= launch + 5400 and not s.get("missing_sent"):
        post("⚠️ 90 minutes after launch and still no new blocks visible. Nothing has been rented.")
        s["missing_sent"] = True
    return None


def top_up(s, now, target_ph, hours, max_btc):
    hours = int(hours)
    profile_id, algo = find_profile()
    bal = balance()
    basket = pick_rigs(algo, bal * 0.97, target_ph, hours, max_btc)
    show(basket, bal, "WOULD RENT" if DRY else "RENT", hours)
    if DRY or not basket:
        return
    done, refused, unclear = rent(s, basket, profile_id, hours, now)
    save(s)
    msg = (f"⛏️ Top-up: rented {sum(c['ph'] for c in done):.2f} PH for {hours}h, "
           f"about {sum(c['cost'] for c in done):.5f} {CFG['currency']}.")
    if refused:
        msg += "\nRefused: " + "; ".join(refused)
    if unclear:
        msg += "\nCHECK MRR, outcome unclear: " + "; ".join(unclear)
    print(msg)
    post(msg)


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="show what would be rented, without renting")
    p.add_argument("--now", nargs=3, type=float, metavar=("PH", "HOURS", "MAX_PRICE"),
                   help="rent up to PH for HOURS now, at MAX_PRICE BTC per PH per day or less")
    p.add_argument("--currency", choices=["BTC", "ETH"], help="which MRR balance to spend, overrides the config")
    return p.parse_args(argv)


def main(argv=None, now=None):
    args = parse(argv)
    with open(HERE / "lock", "w") as lock:
        try:                                         # a top-up waits its turn, a cron run just skips
            fcntl.flock(lock, fcntl.LOCK_EX | (0 if args.now else fcntl.LOCK_NB))
        except OSError:
            print("another run is active")
            return
        run(args, time.time() if now is None else now)


def run(args, now):
    global CFG, DRY
    DRY = args.dry_run
    CFG = json.loads(CONFIG.read_text())
    CFG["currency"] = args.currency or CFG["currency"]
    s = load_state()

    if args.now:
        top_up(s, now, *args.now)
        return
    if not DRY:
        watch(s, now)
        if s["rented"]:
            return

    reason = "dry run" if DRY else should_rent(s, now)
    if not DRY:
        s["triggered"] = reason
        save(s)
    if not reason:
        return

    hours = CFG["rental_hours"]
    profile_id, algo = find_profile()
    bal = balance()
    basket = pick_rigs(algo, bal * CFG["spend_share"], CFG["target_ph"], hours, CFG["max_btc_per_ph_day"])
    if DRY:
        try:
            print("chain height now:", chain()[0])
        except Exception as e:
            print("couldn't read the chain page:", e)
        show(basket, bal, "WOULD RENT", hours)
        return
    if not basket:
        s["errors"] += 1
        if s["errors"] % 12 == 1:                    # hourly on a 5 minute cron
            post(f"⚠️ Time to rent ({reason}) but no rigs fit the price and budget. Retrying.")
        save(s)
        return

    s["rented"] = True
    save(s)                                          # mark first so a crash can't rent twice
    done, refused, unclear = rent(s, basket, profile_id, hours, now)
    if not done and not unclear:
        s["rented"] = False                          # MRR refused every one, safe to try again
        s["errors"] += 1
        save(s)
        if s["errors"] % 12 == 1:
            post("⚠️ Every rental was refused, will retry.\n" + "\n".join(refused))
        return
    if not done:
        post("⚠️ Rental results unclear, CHECK MRR BY HAND. Not retrying.\n" + "\n".join(unclear))
        return
    msg = (f"⛏️ Rented {sum(c['ph'] for c in done):.2f} PH for {hours}h ({reason}), "
           f"about {sum(c['cost'] for c in done):.5f} {CFG['currency']}.\n"
           + "\n".join(f"• {c['name'][:40]}: {c['ph'] * 1000:.0f} TH/s" for c in done))
    if refused:
        msg += "\nRefused: " + "; ".join(refused)
    if unclear:
        msg += "\nCHECK MRR, outcome unclear: " + "; ".join(unclear)
    post(msg)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("error:", e)
        mark = HERE / "last_error"
        if not DRY and (not mark.exists() or time.time() - float(mark.read_text()) >= 3600):
            try:                                     # at most one error post an hour
                post(f"⚠️ mrr-autorent error: {str(e)[:300]}")
                mark.write_text(str(time.time()))
            except Exception:
                pass
        sys.exit(1)
