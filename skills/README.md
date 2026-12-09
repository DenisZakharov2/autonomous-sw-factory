# Skills

`skills/.quarantine/` receives untrusted skill directories. Nothing here is
installed until `factory quarantine scan` returns `AUTO_ALLOW` or a human
approves a `CAUTION` decision.

`skills/verified/` is the local install target for approved skills. The lock is
`skills-lock.json` at the repository root (or the run root when the example
sets `FACTORY_ROOT`).

Shipped reference skill: `skills/verified/reliability-autonomy/` — installed by
a real quarantine scan (`SAFE/LOW`, coverage 100, see the lock entry). Editing
its files changes the pinned sha256; re-run `factory quarantine scan` after any
change instead of editing the lock by hand.

Never commit quarantined content. `.gitignore` keeps the directories but keeps
their `.gitkeep` files.
