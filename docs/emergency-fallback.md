# Emergency chapter detection

This fallback is dormant under the default [public policy](public-monitoring.md).
The behavior below applies only after deliberate reactivation of
`OperatingPolicy.AUTHORITATIVE`. Only fresh scheduled failures count toward activation.

Normal monitoring keeps WebNovel authoritative. Only failed scheduled checks in
`watch_webnovel` contribute to `webnovel_failures`; optional rechecks during
`watch_free_sites` and first setup do not contribute. An equal, trustworthy
WebNovel chapter is successful. Regression below WebNovel's own previous chapter
is a failure, even when emergency notification history is ahead.

The counter saturates at four. On the fourth failed cycle the monitor checks both Telegram and Rentry.
It repeats both checks on each later failed eligible cycle. There is no expiration or
total emergency chapter quota. The ordinary chapter-number bounds still apply.

The existing eight-minute window within each UTC 20-minute cycle remains intact.
Eligible runs may check WebNovel more than once in a cycle, allowing recovery
inside the window. `webnovel_failure_cycle` deduplicates failure counting and
emergency dispatch, not authority requests. `webnovel_success_cycle` records the
latest eligible cycle with a trustworthy success. Success resets the streak and
wins over every failure in that same cycle, in either order, including after a
process restart. A first observed fourth failure still activates immediately;
a later same-cycle success stops polling and resets the streak immediately.

Persisting a successful cycle costs one operational write per successful
20-minute cycle even when its chapter is unchanged. It is necessary because a
later independent process cannot otherwise distinguish an earlier success from
an entirely failed cycle. Duplicate successes in the same cycle do not write.
During outages, the existing failure marker likewise needs one write per failed
cycle even after the counter saturates. There are no routine five-minute timing
writes, and skipped/missing runs do not change either marker or the counter.
The markers survive recovery. The workflow's five-minute external trigger,
runners, permissions, concurrency groups, retries, and HTTP limits are unchanged.

A forced check can always attempt WebNovel. Its failure contributes only inside
an eligible, previously uncounted cycle with no recorded success. Forced
off-window failures never count
or poll either source; a successful forced check can recover immediately. Repeated
forced checks inside a claimed cycle cannot recount it or repeat emergency discovery.

Telegram parsing uses the configured channel's recognized message containers
and independently numbered canonical Telegra.ph links or linked numbered
document titles. It reuses the document/slug parsers and safe HTTP fetcher, without
fresh target/title inference, loose surrounding-text matches, document downloads,
or requests to external chapter links. Document and link numbers and normalized
titles must agree where both exist; contradictory or unsafe evidence fails
closed. One message may release multiple chapters: documents and links are
collected by chapter number, with independent evidence required for each chapter.
Duplicate matching evidence is harmless; conflicting titles, mislabeled chapter
links, unmatched unlinked documents, or a title moving between document/link
numbers reject the whole report. Properly paired chapters may share a title.
Title-only documents can corroborate only one uniquely numbered candidate;
title-only messages cannot authorize a chapter. Advances of more than
the existing 25-chapter suspicious-jump threshold require evidence for every
intervening chapter in that response. Repeated smaller verified advances are
unlimited throughout a long outage. If a large gap cannot be corroborated, the
monitor waits for sufficient evidence or recovery rather than guessing.

Rentry starts at one above the larger of the delivered and pending chapter
numbers. It checks at most four consecutive new numbers and may fetch the
baseline page once to establish identity. All destinations are constructed
locally. The HTTP client's existing retry limit applies separately to each
page. A missing, malformed or unverifiable candidate ends the scan. A verified
prefix remains usable if a later page fails, and the failure appears in the
log. At the maximum chapter number there is no legal candidate to check.
[Targeted source verification](targeted-public-source.md) describes the
publication and identity checks.

The monitor collects both results before choosing a notification. A clean
unpublished candidate or an unchanged channel report counts as a functioning
check. The highest verified advance wins. Telegram has priority on a tie. When
the two sources give different nonempty titles for the same chapter, the log
identifies the conflict by number. The monitor discards that Rentry chapter and
the remainder of its chain. One usable source produces degraded operation while
WebNovel is down. Two failed checks produce a failed run. Pending delivery
failures keep the run failed even if both sources work. Skipped runs retain the
outcome for the current cycle. The watchdog continues to recognize degraded
operation as functioning.

Only WebNovel updates `latest_webnovel`. Successful delivery updates
`latest_seen`. Emergency messages use the winning source's accepted evidence for the first
new chapter when the scan identified an exact destination. A tied endpoint
keeps Telegram attribution. A Telegram reading link requires a verified Telegra.ph URL numbered for
the first new chapter. Channel posts, including single-document and grouped
posts, support discovery and attribution. Post-only evidence gives readers
the configured general channel URL, including on retry. Link
selection runs after conflict rejection and adds no requests to either check.
The latest chapter's evidence URL stays in endpoint provenance.
A failed send stores the evidence inside `pending_notification.emergency_provenance`.
A later verified advance replaces the pending endpoint and its evidence while
preserving the range start, attempt count and next retry. Successful retry
promotes that evidence to top-level `emergency_provenance`. An ordinary
authoritative target can supersede a pending emergency endpoint after recovery.
The ordinary replacement has its own attribution. The optional pending
`first_chapter_link` stores the reading destination separately. A retry can reuse
it while the chapter and displayed source still match.

When the accepted Rentry chain reaches the selected chapter, its versioned
checkpoint accompanies that endpoint. On a tie, Telegram supplies the single
notification and its evidence URL. The checkpoint still identifies the
independently verified Rentry page, including when that page has no title.
A conflict at the baseline or within the chain prevents retention of evidence
that depends on the conflicting chapter.
A pending retry promotes it on delivery. A newer Telegram endpoint or an
ordinary pending replacement supersedes it. Historical delivered evidence can
only authorize its exact baseline. Stale-artifact comparisons include the
entire pending and delivered provenance records. Old records without a
checkpoint still load without a migration write. An unlabelled predecessor in
such a record requires independent title evidence to resume discovery.

Earlier states can contain one shared Telegram record. Validation places an
exact pending match in the pending notification. If the old writer overwrote
the proof for an earlier delivered chapter above authority, the retained record
keeps the actual later evidence URL and records the earlier delivery number in
`legacy_delivered_chapter`. The earlier chapter's exact evidence URL cannot be
reconstructed. States with distinct delivered and pending records retain each
source, number and canonical evidence URL separately. Loading is idempotent and
does not schedule an extra timing write.

A trustworthy WebNovel recovery stops discovery immediately. Catch-up through
the maximum delivered or pending number preserves history and suppresses
duplicate notifications. A greater official chapter resumes normal target-aware
public checks. The two cycle markers survive recovery.

Production WebNovel failures use the shared diagnostic renderer. It includes a
stable code, stage, allowlisted reason, and available response status, configured
hostname and attempt count. A parser failure can therefore show HTTP 200. A
missing response has no status field. A challenge classification requires
recognizable interstitial markup. HTTP 403 alone identifies only the response.

The state writer applies transitions through its existing base-hash lease.
It rejects stale artifacts with conflicting emergency history, cycle markers,
pending evidence or same-chapter retry data. Chapter maxima or
wall-clock timestamps cannot establish whether a counter reset supersedes a
failure, so these conflicts are not automatically merged. Cursor reconciliation
cannot bypass this rule. Unchanged operational state is not saved. Workflow
serialization and the existing checkout fence continue to protect side effects;
if persistence fails, the monitor cannot guarantee exactly-once delivery across
a later independent process, as with the existing notification mechanism.
