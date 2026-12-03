# Migration versions

Each SQL migration has a unique numeric version. Two filename collisions were
resolved without changing the SQL:

| Migration | Previous version | Current version |
| --- | --- | --- |
| `order_submissions` | `20261022000001` | `20261022000002` |
| `polymarket_only_treasury` | `20261124000001` | `20261124000002` |

For a fresh database, apply the migrations in filename order. For an existing
database, inspect its migration history and actual schema before applying these
renamed files. If the SQL was already applied under its previous version, reconcile
the history with the new version instead of running it again. Preserve the
separate history entries for `cp_access_grant` and `guest_cp_budget`, which keep
their original versions. Do not assume a colliding version proves both migrations
ran. The treasury migration deletes data; its existing prerequisites still apply.

The execution-outcome concurrency fix uses a conditional JSONB update and needs
no additional schema migration. Deploy it only after the existing
`20261125000001_run_execution_outcome.sql` migration has been applied.
