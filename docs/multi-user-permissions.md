# Multi-user watch permissions

The datastore stores accounts beside `changedetection.json` and keeps three permission indexes in memory:

- `watch_owners`: watch UUID to owning user ID;
- `user_watch_index`: user ID to the set of owned watch UUIDs;
- `shared_watch_index`: recipient user ID to the set of read-only shared UUIDs.

`watch_share_events` is the durable audit trail. Each grant and revocation gets a monotonically increasing event ID under the datastore lock. The latest event for each `(watch, recipient)` pair is the effective permission, so concurrent share and revoke requests take effect in commit order even when their wall-clock timestamps are equal.

## Permission matrix

| Action | Owner | Shared recipient | Administrator |
| --- | --- | --- | --- |
| List/watch read | Yes | Yes | Yes |
| Edit, pause, recheck, delete, clear history | Yes | No | No |
| Share or revoke | Yes | No | No |
| Manage accounts and global settings | No | No | Yes |

Administrators can inspect every watch but cannot modify an individual watch through normal watch APIs. Account administration is separate from watch ownership.

## Bootstrap and accounts

Set `ADMIN_USERNAME` and `ADMIN_PASSWORD` before first startup to create the first administrator. More users are created under **Users** in the administrator menu. User IDs are normalized to lowercase and must contain 3-128 supported characters. Passwords are stored as salted PBKDF2 hashes; per-user API keys are stored only as SHA-256 hashes and the plaintext key is shown once when created or reset.

## Deletion rules

Deleting a watch immediately removes its snapshots, history, share index entries and share audit events. Deleting a user has one of two explicit outcomes:

- without a transfer recipient, all owned watches are hard deleted together with their data and shares;
- with a transfer recipient, ownership moves to that recipient, existing read-only shares remain active, and future share/revoke actions belong to the new owner.

The last administrator cannot be deleted.

## Scaling

A single permission check uses dictionary and set lookups. It does not iterate accounts or shares. List pages and APIs iterate the caller's indexed visible set instead of scanning all 1,000 users for every watch, keeping the added permission work constant relative to account count.
