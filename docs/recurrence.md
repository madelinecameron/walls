# Did a fix stop the wall?

`walls recurrence` compares how often each wall was reported before and after its latest
recorded resolution. It only reads: one statement in a read-only transaction, no migration, no
model calls, no digest. Logic is in `src/walls/recurrence.py`.

```sh
walls recurrence --as-of 2026-12-01T00:00:00Z --days 7
```

`--as-of` is the cutoff (with a timezone, not after the database clock). `--days` is the length
of each window in whole days.

## The comparison

For each wall that was not merged into another, with latest resolution `R`:

- **before**: reports with `occurrences.created_at` in `[R - days, R)`.
- **after**: reports in `[R, R + days)`. A report made exactly at `R` counts as after.

Report time is when the agent sent it, even if the sweep matched it to the wall later. Each
occurrence counts once. Reports that are still unplaced are counted in `unplaced_reports` and
belong to no wall.

A wall is scored (`eligible`) only when it has a resolution at or before the cutoff, existed for
the whole baseline window, its post window ended by the cutoff, and it had at least one report
in the baseline window. Otherwise it is counted under one reason in `excluded`:

| Reason | Why it is not scored |
| --- | --- |
| `unresolved` | No resolution recorded |
| `merged_history` | Other walls were merged into it; when their reports moved is not recorded |
| `invalid_timestamp` | Resolved before the wall was created, or after the database time |
| `unobservable` | Its latest resolution is after the cutoff, which overwrote the earlier one |
| `incomplete` | Wall younger than the baseline window, or the post window has not ended |
| `no_baseline` | No reports in the baseline window |

## The output

Version 1 JSON. `totals` and each `by_blocker_type` bucket (`unknown` holds types outside
`metrics.BLOCKER_TYPES`) carry:

- `eligible`, `excluded` by reason, and the `before` and `after` report counts.
- `walls_with_later_report` and `later_report_fraction`: how many eligible walls had at least
  one report after resolution. A wall with five later reports counts once.
- `change_per_wall_day`: `(after - before) / (eligible * days)`. Negative means fewer reports.
- `currently_open`: eligible walls open now, so reopened at some point after `R`. The reopen
  time is not recorded, and a reopen can happen without a new report (a repeat from the same
  session within six hours).

The fraction and the change are `null` when nothing is eligible. `walls` lists each eligible
wall by ID with its counts and `first_later_report_seconds` (`null` if none). No wall text,
reasons, fixes, repos or sessions are included.

## What it cannot tell you

- Wall state (status, latest resolution, merges) is read now, not as it was at the cutoff.
- Only the latest resolution per wall is stored. `reopened_count` is a lifetime total with no
  times, so it is never used as a count in a window.
- No later report is "no recorded repeat", not a verified fix: agents may have stopped hitting
  the system, or stopped reporting. An excluded `incomplete` wall is missing follow-up, not a
  success.
- Fewer reports do not measure time saved without knowing how much work ran through the system
  in each window.
