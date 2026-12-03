"""Conduence's treasury: the user's account, the ledger, holds and fund movements.

A user has one account, their Polymarket Deposit Wallet on Polygon, and the
ledger records what it holds. What is here:

- ``ledger``: the pure posting rules, holds and the in-memory reference ledger.
- ``store``: the same semantics against Supabase (``treasury_*`` Postgres
  functions, so a hold and its entries commit together or not at all).
- ``movements``: write-ahead fund movements, so a crash or retry never sends twice.
- ``reconcile``: what an on-chain balance that disagrees with the ledger means.
- ``deposits``: crediting the pUSD that arrives in the Deposit Wallet.
- ``service``: the portfolio, withdrawals and the per-user sync the API and the
  background watcher call.
"""
