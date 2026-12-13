# mailsort

Pre-sorts incoming mail from several IMAP mailboxes into folders of one target mailbox. Deterministic rules
first, AI only for what no rule decides, nothing ever deleted. Standard library only, Python 3.11+.

**Status:** in use for clearing backlogs by hand (since 2026-12-13). Inventory, rule bootstrap, a dry-run preview
and `apply`, which carries the sorting out. No scheduled run yet.

## Configuration (never in this repo)

`~/.config/mailsort/accounts.toml`:

```toml
target = "me@example.com"            # the account that holds the target folders
secrets_dir = "~/.secrets/mailsort"  # one file per account, named by address, containing only the password (mode 400)

[[account]]
address = "me@example.com"
host = "imap.example.com"
```

`~/.config/mailsort/rules.toml` is the rulebook: per target folder its kind, sender domains, subject keywords and a
hint for the AI. `mailsort.bootstrap` drafts it from an inventory.

## Commands

Output goes to a private directory, never a repository. All but `apply` are read-only.

```
python -m mailsort.inventory --out <dir>                    # folders, counts, headers of every mailbox
python -m mailsort.bootstrap --inventory <dir> --root <p>   # draft rules.toml from the existing folders under <p>
python -m mailsort.preview --inventory <dir>                # where the inbox backlog would go
python -m mailsort.apply --account <addr> --kind <kind>     # dry run; add --execute to move
python -m mailsort.apply --account <addr> --map <file.json> # {sender domain: target}, e.g. from a reviewed list
```

`apply` appends each message to its target folder in the target account and, only once that append is confirmed,
moves the original to `Sortiert` in its own account. `Junk` stays in the source account and is moved directly.
Nothing is deleted. A message whose Message-ID is already in the target folder is not appended again, so an
interrupted run is simply started again. `--keep <word>` leaves messages whose subject holds the word in the inbox
(dunning, failed payments). Every action is a line in the log (`tmp/mailsort/apply-log/`).

Mailboxes are opened read-only and headers fetched with `BODY.PEEK`, so no flag changes.

The decision itself lives in the casefile core (`apps/casefile/casefile/domain/sorting.py`, ADR-023): the same rules
sort a casefile inbox before its helper reads anything. `mailsort.rules` maps the folders of `rules.toml` onto it.
