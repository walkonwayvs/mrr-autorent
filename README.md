# mrr-autorent

A small bot that rents SHA-256 mining rigs on
[MiningRigRentals](https://www.miningrigrentals.com) when a new coin launches,
so you don't have to sit at your computer waiting for the right moment.

One Python file, standard library only. It runs on a cron, posts to Discord
when it rents, and stays quiet after that unless something is wrong.

## Why it exists

I wanted to mine [Hegemon](https://github.com/Pauli-Group/Hegemon) (HGN) with
rented hashrate on mainnet launch day, December 18, 2026. Its starting
difficulty was set for 100 PH/s and drops when blocks come in late. If less
hashrate than that showed up, renting in the first few hours would have been
the worst possible time to buy.

So instead of renting at launch, the bot watches the chain. Slow blocks mean
the difficulty is still too high for the hashrate that's there. Once they
speed up, it has caught up, and that's when it rents.

It isn't tied to Hegemon. Any SHA-256 coin works if there's a JSON page
somewhere with the current height and difficulty.

## What it does

1. **Waits.** From launch onward it checks the block height every run. Ten
   new blocks in roughly 15 minutes is the signal. If that never comes, it
   rents at a deadline you set, but only if the new chain actually exists.
2. **Picks rigs.** Right model, online, reliable, under your price cap,
   cheapest first, until it hits your hashrate target or your budget.
3. **Checks the pool.** It refuses to rent if your saved MRR pool profile
   doesn't point at the pool and miner id in your config.
4. **Watches.** One warning per rig that's delivering under half of what you
   paid for, then a summary with a coin estimate when the last rental ends.

## What went wrong

The bot worked on launch day, but the launch didn't go the way I expected.
Here's what happened, plus the bugs that turned up along the way.

**The cheap window never came.** About 1.3 EH/s turned up, 13 times what the
starting difficulty was set for. Blocks were 11 seconds apart instead of slow,
the trigger fired within 20 minutes, and by then only four rigs were left under
my price cap. I'd assumed a quiet launch.

**Paying in ETH cost more than paying in BTC.** Owners set a price per
currency, and some charge double in ETH. The bot learned to avoid those before
launch, but I'd already funded the account with ETH. The BTC listings I found
later that day were cheaper across the board. It defaults to BTC now.

**Three of the 27 rigs never mined anything.** They looked fine and were priced
fine. MRR publishes a reliability score for every rig and I wasn't reading it.

**Rented rigs couldn't log in at first.** Hegemon's own mining bridge refused a
request that MRR rigs send before logging in, so they reconnected forever. I
found it on testnet and fixed it upstream in
[Pauli-Group/Hegemon#216](https://github.com/Pauli-Group/Hegemon/pull/216).

**WhatsMiners connected and never sent a share.** I rented one the night before
as a test. It took jobs from a public pool and then from my own node, and never
did any work on either. A Bitmain S21 worked straight away, so the default
filter is Bitmain only. Rent something small first and check it's mining before
you spend real money.

**Most rigs don't say what they are.** Matching the model on the rig name found
0.17 PH. Checking the description as well, and reading more pages of results,
found 1.23 PH a few minutes later.

**A timeout isn't a no.** The first version treated a timed out rental request
as a failure and would have tried again five minutes later, possibly paying
twice. That got caught in review the night before launch. Now anything other
than a clear refusal stops the bot and asks for a human.

**The coin estimate was off.** It said 23 and the pool said 20.35. It kept
counting 24 hour rentals after they'd ended, and it closed the books while
later ones were still running. Fixed since, but the pool's number is the real
one.

## Setup

Needs Python 3.8 or newer on Linux or macOS.

```bash
git clone https://github.com/walkonwayvs/mrr-autorent && cd mrr-autorent
cp config.example.json config.json
chmod 600 config.json
```

On MRR, save a pool profile and make an API key with these permissions and
nothing else:

| Permission | Setting |
|---|---|
| Balance / Withdraw | Read |
| Rentals | Write |
| Rigs | Read |

Then fill in `config.json`:

| Key | What it is |
|---|---|
| `mrr_key`, `mrr_secret` | The API key |
| `discord_webhook` | Where it posts |
| `profile` | Name of your MRR pool profile |
| `pool_host`, `pool_user` | What that profile has to point at |
| `launch_time` | When the chain starts, with a UTC offset |
| `deadline_hours` | Rent this long after launch even if blocks are still slow |
| `chain_api` | JSON page with the chain's height and difficulty |
| `height_key`, `difficulty_key` | Where those sit in the JSON, dots for nesting |
| `max_height` | Ignore heights above this, for when the page still shows an old testnet |
| `coin`, `block_reward`, `pool_fee` | Only used for the coin estimate |
| `currency` | `BTC` or `ETH`, whichever balance you're spending |
| `target_ph`, `rental_hours` | How much to rent and for how long |
| `spend_share` | Most of the balance it may spend, 0.85 is 85% |
| `max_btc_per_ph_day` | Price cap per PH per day, in BTC even when paying in ETH |
| `min_rpi` | Lowest MRR reliability score to accept, out of 100 |
| `good_names`, `bad_names` | Models to accept and reject |

See what it would rent right now. This spends nothing:

```bash
python3 autorent.py --dry-run
```

Then put it on a cron:

```
*/5 * * * * cd /path/to/mrr-autorent && /usr/bin/python3 autorent.py >> autorent.log 2>&1
```

**Rentals can't be cancelled.** If `launch_time` is in the past the deadline may
have passed too, and the first run will rent straight away.

## Topping up by hand

Up to 10 PH for 24 hours, at 0.0009 BTC per PH per day or less:

```bash
python3 autorent.py --now 10 24 0.0009 --dry-run    # look first
python3 autorent.py --now 10 24 0.0009              # then rent
```

This uses up to 97% of the balance. Add `--currency ETH` to spend the other one.

## Tests

```bash
python3 -m unittest
```

They run against a fake MRR, chain page and Discord, so they need no keys and
can't spend anything.

This is a cleaned up version of the script I ran on launch day, with the
settings moved into a config file. The commits follow the order things were
built and fixed.

## Licence

MIT
