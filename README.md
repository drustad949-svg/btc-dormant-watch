# Dormant Bitcoin watch

**Status: retrying.** The last 2 checks failed (`HTTP 430 from Blockchair Your IP address is temporary blacklisted due to exceeding usage of API resources. Please apply for an API key by contacting us at info@blockchair.com`). Last success: none yet. Missed blocks are caught up automatically when a check succeeds.

Logs every spend of coins held at least **5 years** and worth at least **1 BTC**, checking every 30 minutes. Alerts go to an issue that mentions you when coins held **10+ years**, coins whose **public key was already visible on-chain** (P2PK, bare multisig, Taproot), or **100+ BTC** move.

| Window | Outputs | BTC moved | Oldest | Alerts | BTC with key visible |
|---|--:|--:|--:|--:|--:|
| Last 24 hours | 0 | 0 | – | 0 | 0 |
| Last 7 days | 0 | 0 | – | 0 | 0 |
| Last 30 days | 0 | 0 | – | 0 | 0 |
| Everything logged | 0 | 0 | – | 0 | 0 |

## Latest moves

Nothing logged yet.

## How it works

- `.github/workflows/watch.yml` runs `watch.py` at :07 and :37 past each hour (GitHub can start runs a few minutes late). Run it now from the **Actions** tab with **Run workflow**.
- Data comes from Blockchair's outputs table (`lifespan`, `value` and `spending_block_id` filters). The free tier allows 1,440 request points a day; each check costs about 18.
- Full log: [`data/moves.csv`](data/moves.csv). Cursor and alert state: [`data/state.json`](data/state.json).
- Change the thresholds in the `env:` block of the workflow file. To use a Blockchair API key, add it as a repository secret named `BLOCKCHAIR_KEY`.
- A move is not a theft: owners often move old coins to new addresses. Follow the transaction link to see where the coins went.
