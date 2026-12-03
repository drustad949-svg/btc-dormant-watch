# Dormant Bitcoin watch

**Status: first check pending.** This page becomes a live dashboard after the first run of the
**Dormant BTC watch** workflow (Actions tab, then **Run workflow**, or wait for the next half hour).

Logs every spend of coins held at least 5 years and worth at least 1 BTC, checking every 30 minutes.
Alerts go to an issue that mentions you when coins held 10+ years, coins whose public key was already
visible on-chain (P2PK, bare multisig, Taproot), or 100+ BTC move.
