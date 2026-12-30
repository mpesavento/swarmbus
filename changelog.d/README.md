# Changelog fragments

Every PR used to edit the same `## [Unreleased]` lines at the top of
`CHANGELOG.md`, so any two open PRs conflicted and someone had to fix it by
hand after each merge. Instead, each PR adds its own small file here.
`scripts/fold_changelog.py` folds these files into one release section of
`CHANGELOG.md` when a release is cut.

## Naming

- `<issue>.md`, for example `127.md`.
- `<issue>-<slug>.md` when one issue has two PRs, for example `127-docs.md`.
  The slug uses letters, digits, `_` and `-`.
- A PR with no user-visible change adds no fragment.

Fragments are folded in issue order, then by file name.

## Format

A fragment holds only these `###` headings, each at most once:

- `### Added`, `### Changed`, `### Fixed`: the usual bullets, one `- ` line per
  entry. Use at least one of the three.
- `### Wire-compat` (required): the four numbered answers below, each written
  `<n>. <Label>: <text>`, with the labels spelled exactly and in this order:
  1. `Envelope shape`
  2. `Topic layout`
  3. `Retain/QoS defaults`
  4. `MCP tool contract`

Each answer is either plain `no change` (a trailing period and any case are
fine) or an explanation of what changed and what a running fleet needs to do.
A line that follows an item and does not start a new item continues it.

At release, an item that every fragment marks `no change` becomes
`**<Label> — no change.**`; otherwise the fragments' explanations are joined,
each prefixed with its issue number.

## What is refused

The script exits 1, names the file and the reason, and writes nothing, for:

- a heading other than the four above, or one that appears twice;
- text before the first heading;
- a missing `### Wire-compat` section, a missing or out-of-order item, or an
  empty item (write `no change` or explain the change);
- none of `### Added`, `### Changed` or `### Fixed` holding a `- ` entry;
- a file name that is not `<issue>.md` or `<issue>-<slug>.md`.

## Example

```markdown
### Added
- **`swarmbus frobnicate`** (#42). Frobnicates the inbox on demand.

### Fixed
- **`swarmbus send` no longer drops the topic root** (#42).

### Wire-compat
1. Envelope shape: no change
2. Topic layout: no change
3. Retain/QoS defaults: No change to the defaults.
4. MCP tool contract: No MCP tool changes; `frobnicate` is a CLI command and
   not an MCP tool.
```

## CI

CI runs `python scripts/fold_changelog.py --check` on every PR. It validates
every fragment and writes nothing. Run it yourself before pushing.

## At release

In the release PR, run `scripts/fold_changelog.py <version>` (optionally with
`--date YYYY-MM-DD`; the default is today). Review the new
`## [<version>] — <date>` section it writes into `CHANGELOG.md`, and commit it
together with the deleted fragments.
