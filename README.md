# Internship Watcher

A coverage-first internship discovery pipeline that polls official applicant-tracking systems and public career pages, normalizes postings, applies explainable relevance scoring, and emails newly discovered matches.

The project is intentionally built without paid APIs or language-model dependencies. It runs on GitHub Actions and supports Greenhouse, Lever, Workday, Ashby, SmartRecruiters, Workable, USAJOBS, public tracker feeds, and several company-specific sources.

## Highlights

- Polls hundreds of official company boards in parallel.
- Prioritizes source reliability and coverage before ranking.
- Supports software, AI/ML, embedded systems, hardware, robotics, security, technical consulting, and forward-deployed engineering roles.
- Uses explainable fit, season, company, location, and compensation signals.
- Treats compensation and location as ranking signals rather than hard filters.
- Canonicalizes ATS URLs and deduplicates roles across sources.
- Tracks filter-drop reasons so overly aggressive rules remain visible.
- Marks must-cover sources healthy or degraded in the Actions summary.
- Preserves prior reports when a critical source fails.
- Includes offline regression tests for parsers, filtering, ranking, eligibility annotations, and state migration.

## Architecture

```text
Official ATS boards + public trackers
                |
                v
       source-specific fetchers
                |
                v
 normalize -> filter -> deduplicate -> score
                |                    |
                v                    v
       private cached state     email new matches
                |
                v
       generated private reports
```

`watcher.py` contains the fetchers and pipeline. `config.json` contains public source definitions and neutral ranking defaults. Personal preferences are supplied at runtime through an ignored private overlay and are never committed.

## Local setup

```powershell
python -m pip install -r requirements.txt
Copy-Item config.private.example.json config.private.json
python -m unittest -v
python watcher.py
```

Edit `config.private.json` with your preferences. The file and all generated state are ignored by Git.

Email delivery uses these environment variables:

- `SMTP_USERNAME`
- `SMTP_PASSWORD`
- `EMAIL_TO`
- Optional: `SMTP_HOST` and `SMTP_PORT`

USAJOBS support additionally uses `USAJOBS_API_KEY` and `USAJOBS_EMAIL`.

## GitHub Actions privacy

The workflow reads a base64-encoded `PRIVATE_CONFIG_B64` repository secret and restores notification state through GitHub Actions cache storage. Personal profiles, previously seen jobs, generated reports, and recipient addresses are therefore not committed to the public repository.

To create the value for `PRIVATE_CONFIG_B64` locally:

```powershell
[Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes((Get-Content config.private.json -Raw)))
```

Add the resulting value as a GitHub Actions repository secret. SMTP and optional USAJOBS values should also be stored as Actions secrets.

## Testing

```powershell
python -m unittest -v
```

The scheduled workflow runs the same suite before every production sweep.

## GitHub internship repositories

The SimplifyJobs/Pitt CSC Summer2027 `dev/README.md` is a required source.
Its HTML tables and older Markdown tables are supported, including continuation
company rows, multiple locations, and application buttons. All categories enter
the existing technical relevance and US-location filters: SWE, AI/ML, hardware,
embedded, robotics, architecture, aerospace, and technical consulting retain the
same preferences. Summer 2027 ranks above Spring 2027; private overlays still apply.
The existing speedyapply and vanshb03 feeds remain complementary sources.
Existing ATS board autodiscovery and direct company monitoring remain enabled.
Simplify has its own source baseline; its rows are not added to the already-warm
autodiscovery feed, avoiding historical alerts through that alternate path.

Only application-column link targets are used, preferring employer/ATS links over
Simplify links. Image URLs and company homepages are excluded. Direct ATS records
are processed before repository records. Stable Greenhouse, Lever, Workday, and
Ashby identifiers and tracking-parameter normalization deduplicate application
URLs. Company/title/location signatures suppress duplicate discoveries across
different URLs, both within a sweep and across subsequent sweeps. Those signatures
can merge separate requisitions with identical titles and locations; old state
without signatures gains them as jobs are observed again.

Closed/inactive JSON entries and README application cells marked closed or 🔒 are
excluded. Disappearing listings leave open-role reports after a healthy sweep,
but their notification history remains. Reopening the same role does not alert
again. A repository's closed marker does not override an open official ATS record.
Repository status may lag the employer, and links are not individually checked
for availability. If only a Simplify link exists, it remains a fallback.

Each newly enabled source silently records its first successful sync, even when
other sources already have history. Subsequent unseen matches can alert. Preserve
the Actions state cache to preserve this behavior; clearing state starts a fresh
silent baseline. Baseline email for a completely fresh installation remains opt-in.

Logs show parsed, closed, and actionable row counts. Missing tables, broken
application structures, HTTP errors, and invalid JSON schemas fail visibly and do
not warm the source. Simplify is included in must-cover diagnostics; failure or
an unexpectedly empty result preserves the previous reports while healthy sources
continue tracking and alerting. Inspect the Actions summary and source logs for
failures. Offline tests cover both table formats, link selection, closed entries,
state baselining, duplicate history, and degraded sweeps.

## Design choices

- A dead source should be visible but should not prevent healthy sources from producing results.
- Critical-source failure makes the sweep degraded and prevents authoritative snapshots from being overwritten.
- Missing salary or ambiguous location remains neutral.
- State keys use stable ATS identifiers when possible, avoiding duplicate alerts from locale or URL changes.
- HTML-only sources fail loudly when their expected job-card structure disappears.

## License

MIT

## When coverage or cadence degrades

A green Actions job means the command completed, not that every source worked.
Check the run summary for the source checks. A priority-source failure or a sweep
budget overrun produces an Actions warning. The watcher still remembers roles and
sends new matches from healthy sources; it does not replace the last complete
reports with partial results. Required GitHub trackers are fetched before slower
boards but processed after direct ATS results, preserving authoritative links
and descriptions when both sources list the same role.

Workday read requests permit at most one retry per board for HTTP 429 or 503.
The retry honors short `Retry-After` values, including HTTP dates, and skips waits
over 10 seconds instead of retrying early. Forbidden or permanent errors are not
retried. In particular, repeated 429s remain failures, not a reason to make
more requests or bypass the site's controls. Independently verify priority
employers against their public [NVIDIA jobs](https://jobs.nvidia.com/careers)
and [Boeing internships](https://jobs.boeing.com/internships) listings when their
Workday feeds are unhealthy. A public landing page or search index is not proof
that a particular requisition is currently open.

Run #549 attempted 94 sources; 27 failed:

| Failure | Count | Next action |
| --- | ---: | --- |
| Workday HTTP 429 | 8 | Bounded retry; independently verify priority employers if throttling persists. |
| HTTP 404 | 8 | Refresh JPL, MIT Lincoln, BlackRock, and RBC URLs; migrate Old Mission, Kraken, and Plaid to their current Ashby feeds. The Bessemer Fellows board remains unresolved. |
| HTTP 403 | 4 | Do not retry automatically; check approved public sources separately. |
| Other HTTP 400/405/406 | 3 | Confirm the provider's supported public route before a connector change. |
| Unsupported tracker schema | 2 | Require a representative fixture and parser support before treating them as healthy. |
| Stale NREIP DNS | 1 | Refresh the NREIP URL to the program's verified current page. |
| Missing USAJOBS credentials | 1 | Owner must configure `USAJOBS_API_KEY` and `USAJOBS_EMAIL` securely in Actions. |

The schedule is deliberately at minute 17 every three hours UTC. [GitHub
documents](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#schedule)
that scheduled jobs can be delayed or dropped. In the November 27–December 3
sample, the 11 intervals between scheduled runs ranged from approximately 6.1
to 23.7 hours; the jobs themselves were short. No evidence points to the watcher
code as the reason these triggers arrived late. Keep the existing offset and
independently alert if the last scheduled run is more than six hours old; compare
the actual run timestamps, not the workflow's green badge. Manual dispatch remains
a recovery option for the owner, not a scheduling guarantee. Don't automatically
trigger the same failing task repeatedly.

## Recovering notifications after SMTP failures

The watcher stores the intended email batches and the corresponding discovery
history together in one atomic JSON checkpoint. Old history files are read as-is
and start with an empty queue. On GitHub Actions, the watcher verifies an exact
prepared cache entry before attempting SMTP, then saves and verifies an updated
checkpoint even if delivery fails partway through. Each SMTP-accepted batch is
acknowledged locally before the next one is attempted; unacknowledged batches
survive into later runs, even when their roles disappear from the source. The
existing lower-priority filtering and per-sweep cap still determine which
matches are intended for notification.

A transient connection or login failure retries once before any message data
is sent. An explicit refusal leaves the batch pending. A disconnect during
sending can leave acceptance unknown. The same batch uses the same Message-ID
on replay, but SMTP has no exactly-once guarantee and an inbox may still show
duplicates. After two recorded uncertain outcomes, a batch is retained for
manual review rather than automatically replayed indefinitely. Once you have
checked the dedicated inbox, the workflow's optional `retry_uncertain` input
allows deliberate replay, which can produce a duplicate if the first send
was accepted. No recipient addresses or SMTP credentials are kept in the cache.

A forcibly terminated runner after SMTP acceptance, or an unavailable final
checkpoint, can replay already accepted messages from the prepared checkpoint.
Actions cache is subject to retention and eviction, not a permanent mail store.
Keep using the current cache when migrating, and do not clear it to retry a
message. The failed pre-outbox run disconnected at SMTP login before state was
saved, so its new roles may be rediscovered from the legacy checkpoint if
the sources still list them. The outbox is not a historical backfill.

## Fall 2027 manual-application digest

Fall discovery shares the existing three-hour sweep and official employer feeds. It uses posting-level term evidence and rounds of bounded Workday detail lookups. Tracker labels, generic 2027 titles, and recruiting dates cannot verify a Fall opportunity. Explicitly offered multi-term roles can appear in both streams. Fall-only roles are routed out of the legacy digest when Fall is enabled.

Fall alerts use the subject `[Internship Watcher] Fall 2027 Internships`. The digest prioritizes published $50+/hour and $40+/hour roles (range midpoint), while retaining roles with strong technical work or employer upside at lower or undisclosed pay. Each alert is for a manual application. Fall availability must be confirmed separately.

For GitHub Actions, set `FALL_PRIVATE_CONFIG_B64` to the base64-encoded private JSON containing `fall_2027.enabled`, `fall_2027.candidate`, and `fall_2027.fit_notes`. The workflow uses only that Fall section from the secret. The existing `PRIVATE_CONFIG_B64` continues to load independently. For local use, the same Fall section can go in `config.private.json`. The first enabled sweep can alert on currently open verified opportunities. Fall has separate canonical posting history within the existing atomic state file, and its batches use the existing checkpoint, SMTP retry and quarantine flow. A failed Fall delivery remains in the durable outbox. Existing legacy history and queued messages carry forward. The configured digest cap limits each sweep and leaves still-open matches beyond the cap eligible on a later sweep.

Before enabling, confirm the downstream Summer automation uses an allowlist for its existing legacy subject pattern and rejects the Fall subject before extracting links. The broad `[Internship Watcher]` prefix is shared. Preview using `python watcher.py --mode stage` against a temporary copy of state with no SMTP access. Keep the production state cache and private configuration intact.
