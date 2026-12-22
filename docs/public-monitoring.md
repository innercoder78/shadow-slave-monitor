# Permanent public monitoring

`OPERATING_POLICY = OperatingPolicy.PUBLIC` in `src/shadow_slave_monitor/config.py`
selects `watch_public_sites`. This single setting controls production routing.
The official endpoint remains available to isolated diagnostics. Even a manual
force input, failed scan, suspicious release or pending retry cannot trigger a
production request to it.

## Scheduling and health

The existing five-minute external trigger and Ubuntu 24.04 checker remain in use.
Public scans run once per 15-minute UTC interval. The intervals begin at
minutes 00, 15, 30 and 45. A delayed run can start anywhere in the interval.
A scan crossing a boundary records only its starting cycle. The next invocation
can check the next cycle. Missing intervals are never recorded as completed.

Every enabled entry in `PUBLIC_SITES` gets its own spawned process. The coordinator
starts them all before waiting, with a common 240-second deadline inside the
ten-minute job. Each gets the same frozen snapshot of the validated delivery or
pending endpoint, title and matching continuity evidence. Processes use separate
HTTP sessions, bounded retries, timeouts and size limits. They return evidence
through private temporary files. The coordinator kills overdue processes and
discards incomplete output. No suppression counter prevents a scheduled check.
An empty inventory fails configuration.

The workflow serializes the checker and writer together. Only completed
collection can record a new cycle and its health. An interrupted scan
or rejected write leaves the persisted cycle available for retry. One state
update per completed cycle records the outcome even if nothing changed.
Same-cycle runs can retry a due notification without scanning or making
routine timing writes. They return `skipped` or preserve failure visibility.
The watchdog counts healthy and degraded completed checks. It excludes skips,
failed deliveries and unsuccessful writer runs. Its five-hour threshold,
verification, grace and repeat intervals are unchanged.

New scans store the epoch interval number in `public_cycle`, its duration in
`public_cycle_seconds` (900) and the outcome in `public_scan_health`. An absent
duration on a recorded cycle means 1,200 seconds. The monitor and writer compare
the products of the cycle numbers and their respective durations. They retain
the original boundary and health through skips, retries and policy switches.
For example, a legacy scan at minute 20 covers a run at minute 25. The first
eligible new boundary is minute 30. A scan at minute 40 allows the next one at
45. Only a clock reading before the saved boundary indicates regression.
The first completed new scan writes the duration. The writer rejects attempts
to move history backward, change health at the same boundary or remove the
duration. No separate migration write or scheduler change is needed.

A verified unchanged listing or recognized unpublished page is usable.
Partial failures degrade a scan. No usable check fails it. The next interval
tries every enabled source again. Pending delivery failures remain separately
visible even when the scan succeeds.

## Release evidence

A single trustworthy source suffices for one chapter or an ordinary numeric
advance. The maximum advance is 25 from the higher of delivered and pending
history, even with agreement. Each source must establish series identity,
a valid number and a canonical destination. Structured listings retain their
ordering, visibility and contradiction checks. A known title-only listing
can confirm unchanged status after the applicable detail check. An unknown
title alone cannot establish a number. No routine detail sequence or second
source is required for numbered listings.

The public parser checks raw links before resolving them, requires a visible
release label and respects each site's latest section. An invalid section
cannot authorize a fallback to unrelated catalog links. A valid listing can
return multiple independently verified rows. A suspicious jump or a title
conflict at the highest chapter leaves valid lower rows eligible. Consecutive
pages still depend on their verified anchor and intervening pages.

Numbered channel evidence must pass canonical post or chapter-link validation.
The [consecutive page check](targeted-public-source.md) runs independently
with at most four candidates and one predecessor. It stops at a gap and can
retain a verified prefix. An unlabeled page needs reciprocal navigation and
a verified predecessor. A saved fingerprint can authenticate only its exact
chapter. A forward placeholder can become a numbered title when the destination
heading agrees and reconstructing the placeholder reproduces the exact saved
fingerprint.

If both historical checks miss, public monitoring can verify continuity afresh.
It validates the checkpoint binding, the current baseline page and its immediate
successor. Both pages must contain published content and visible canonical links
to each other. The baseline heading must match its trusted stored title, or a
visible series label must establish identity when the title is absent. Each
titled reciprocal link needs a matching destination heading. A successful scan
stores a checkpoint for the successor anchored to the freshly verified baseline.
This establishes present continuity. The earlier chapter body may have changed.

If peers advance first, the older checkpoint remains stored. A new
anchor needs a verified series label or a freshly verified predecessor matching
the trusted baseline title. Without that evidence discovery fails closed.
The monitor never moves a fingerprint to a different chapter.

When two independently validated claims from one site disagree, the worker
returns both claims separately from publishable chapters. The coordinator
rechecks their source, URLs, numbers and titles. A dispute by itself cannot
count as a healthy listing or appear in notification coverage. A fully
verified, explicitly labeled predecessor can also flag a conflict with a
pending title. It cannot authorize a successor through that conflict.
A malformed post, ambiguous page, failed request or timeout cannot establish
a dispute or clear a previous one.

After collection, the coordinator compares full title words with case,
spacing and punctuation normalized. Conflicting nonempty titles disqualify
that chapter and dependent pages. Older releases are normal lag. The highest
remaining advance wins. One alert lists verified coverage in configuration
order, with no implied availability for gaps. Only a verified reading destination
for the start of the range can replace a configured general URL.

## Persistence and recovery

The monitor validates legacy state before switching modes. It retires active
targets, failure streaks, suppression and emergency outcomes while retaining
delivery history, pending retry metadata, historical official confirmation,
emergency evidence and continuity checkpoints. A missing state file starts
a full scan. The highest trusted result becomes the silent initial baseline.
Checks requiring a predecessor cannot initialize it. No usable initial result
leaves setup incomplete for the next cycle.

`public_provenance` records the starting baseline and ordered source, chapter,
title, canonical URL and applicable checkpoint evidence. Pending evidence is
stored inside `pending_notification` until delivery succeeds. The last verified
continuity checkpoint is retained separately in `public_checkpoint`. Public
evidence never updates `latest_webnovel` or its title. The writer validates
these fields without external parser dependencies, checks the original state
hash and refuses conflicting stale transitions. The missing-file lease uses
the hash of empty bytes. An existing empty file still fails validation.

A failed send preserves the range start and retry backoff. New verified coverage
can extend a pending range before a due retry. Delivery and repository persistence
are separate operations. If the service accepts a message but persistence fails,
a later run can repeat it. Check the writer failure and the last persisted
delivery before intervening. Do not advance a cycle or edit paid history by hand.

When a legacy retry grows, `public_provenance.history` retains its original
endpoint, title, source names and any stored first-chapter destination.
These names describe historical attribution. Only the new rows count as fresh
publication evidence. The writer compares the retained history to the original
pending record. Without a verified reading destination the alert uses the
configured general source URL.

A scan compares titles against the whole verified pending range. A genuine
disagreement records the affected numbers in `conflicted_chapters`. The
monitor keeps the pending range, can extend it with independent releases,
and reports a failed delivery obligation without making a send attempt.
Between-cycle retries respect this hold. A later scan must supply compatible,
uncontested title evidence for each disputed chapter before the usual retry
schedule can resume. Lag or an outage alone cannot create or clear a dispute.
Resolve outstanding disputes before switching operating policies.

## Adding a source

Adding an enabled configuration entry allocates a worker automatically.
The 9 and 20 worker barrier tests exercise scheduling with synthetic entries.
Each real site also needs its own parser integration and offline fixtures.
Define the allowed hosts, series identity, visible publication section,
chapter labels, canonical raw link forms and any continuity requirements.
Register the parser in the public check path and implement the matching
dependency-free URL, title and checkpoint validation in `public_evidence.py`.
Test real markup with mocked transport, ambiguous and hidden entries, bounded
requests, and a round trip through the state writer before enabling the site.
Do not infer a chapter from a title alone or treat a successful GET as publication.

## Deliberate reactivation

Change the single configuration setting to
`OPERATING_POLICY = OperatingPolicy.AUTHORITATIVE` through a reviewed change.
The next run leaves public mode and resumes `watch_webnovel`. A fresh official
check must exceed delivered and pending history to establish a new target.
An official result below public history can catch up without repeating an
alert. The previous official high-water mark still prevents official regression.
Public evidence remains valid even if no official confirmation ever existed.

Only this policy uses the legacy eight-minute eligibility window, forced
official checks, exact-target polling, suppression and
[emergency fallback](emergency-fallback.md) after four distinct failed cycles.
Returning to `OperatingPolicy.PUBLIC` again requires an explicit configuration
change. There is no automatic switch between policies.
