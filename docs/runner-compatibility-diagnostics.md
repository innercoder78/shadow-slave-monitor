# Runner compatibility diagnostics

The isolated core comparison still tests the official endpoint and emergency
parser explicitly. Neither check activates the dormant authority policy.
A validated public-only history provides a baseline even without paid confirmation.

This is a manual, read-only investigation. It does not migrate production or
establish the cause of the October 26–27, 2026 incident. The historical authority
failure was an HTTPError with an unknown status. The emergency source returned
HTTP 200 with invalid evidence; the later ordinary source check exercised a
different parser. PR #82 corrected an independently reproducible emergency URL
validation defect. These observations do not establish an operating-system cause.

After independent review and merge:

1. Open the repository's **Actions** tab.
2. Select **Runner compatibility diagnostics**.
3. Select **Run workflow**, choose `main`, leave **diagnostic_mode** at `core`,
   and deliberately dispatch once for the authority/emergency comparison.
4. Inspect both **Compare (ubuntu-24.04)** and **Compare (ubuntu-26.04)** jobs.
   Open each job's summary and its diagnostic step log.

Do not run the production monitor to obtain comparison results. This workflow
has no automatic triggers, notification secrets, state artifact uploads or write
permissions. It has no production concurrency group and cannot cancel a monitor.
It does not download documents or chapter contents. Each source gets one normal
invocation using the existing bounded retry policy; there are no extra probes.

Both jobs check out the immutable dispatch SHA, including the same state bytes,
and run the same Python 3.12 module with the same hash-locked dependencies. Compare
`checkout_sha`, `state_snapshot_sha256` and the emergency `baseline` first. Runner
image, OS, Python, requests, urllib3, OpenSSL and UTC execution metadata help
identify environmental differences. Jobs can start at different times, and a
source can publish a new chapter between checks.

The authority check calls production `check_webnovel(WEBNOVEL_SOURCE)` and
`require_valid_webnovel_report()`. The emergency check calls production
`check_telegram_emergency(site, baseline)`, then validates report identity and its
canonical evidence URL with the same shared validator used by the monitor. It
does not call the ordinary parser or use the authority report as a target.
The snapshot is read once and validated by `validate_state()`; the baseline is
`max(latest_seen, latest_pending_chapter)` when pending, otherwise `latest_seen`.
Missing, malformed, invalid or uninitialized snapshots fail setup for the
emergency check. They do not suppress the authority check or initialize state.

The standalone, sequential process temporarily wraps the parser's fetch helper
to observe successful transport metadata, forwarding all arguments and the
returned document unchanged. It restores the helper and suppresses source logs
(including titles) during each check. Production code is unchanged. Outputs
contain fixed fields, validated chapter numbers, bounded versions, snapshot
digests and shared allowlisted diagnostics. No titles, raw exceptions, response
bodies, arbitrary URLs/headers or redirect destinations are printed. An HTTP
status is `unavailable` when it was not observed; status 200 alone never validates
a chapter. `http_completed` means the normal bounded fetch returned a document,
including all response policy checks and body streaming.

| Category | Interpretation |
| --- | --- |
| `SUCCESS_VALID_CHAPTER` | Valid authority chapter, or valid emergency evidence newer than baseline. |
| `SUCCESS_NO_ADVANCE` | Valid emergency evidence equal to or older than baseline; parser check succeeded. |
| `HTTP_ERROR` | Exact observed status, with access-denied (401/403), rate-limit (429), server-error (5xx) or other HTTP classification. No inference about blocking. |
| `NETWORK_ERROR` | Timeout, connection failure or another requests failure. A received status can coexist with an incomplete body read. |
| `TLS_ERROR` | Certificate or TLS handshake failure, classified before the broader connection-error type. |
| `HTTP_POLICY_ERROR` | Shared HTTPS/host/redirect, content-type or response-size rejection. |
| `PARSE_ERROR` | Retrieved document failed production chapter validation. Missing evidence, invalid evidence, ambiguous evidence and other shared parser codes stay distinct. |
| `SETUP_ERROR` | A valid read-only emergency baseline could not be established. |
| `INTERNAL_ERROR` | Unexpected diagnostic/checker failure. No raw exception or traceback is printed. |

The existing emergency parser deliberately groups contradictory evidence and
suspicious jumps under `PARSE_AMBIGUOUS_CHAPTER`. Empty, malformed, incomplete or
changed markup can produce `PARSE_NO_CHAPTER_LINKS`; it cannot establish why
evidence is missing. This diagnostic preserves those distinctions and limits;
it does not duplicate parsing to guess a narrower cause. The grouped-release
fixture, including document-only exact `?single` evidence, is covered offline;
a live response will exercise that path only if the source still serves it.

Each summary explicitly identifies source failures. Expected source failures
complete the diagnostic step with an Actions warning; a green job means the
investigation completed, not that both sources passed. Setup and internal errors
exit nonzero. Installation, runner provisioning and other workflow failures
remain failures. Always inspect both source result objects in both matrix jobs.

Interpret a single comparison cautiously:

- Authority failure on both runners with emergency success suggests a
  source-specific access or parsing issue, but does not prove its cause.
- Both sources failing on only one runner warrants environment/network
  investigation, using the exact error classes and statuses as evidence.
- Authority failure confined to one runner warrants controlled follow-up;
  time, egress routing and source policy can confound an OS correlation.
- Emergency HTTP 200 with parser rejection is a separate outcome from authority
  HTTP failure. Compare the corrected emergency parser on both runners; ordinary
  parsing success does not establish emergency parsing success.
- Both sources passing on both runners provides current compatibility evidence,
  not proof about the historical failure or future availability.

A subsequent production migration requires a separately reviewed decision,
successful production-equivalent checks on 26.04, equivalent baseline/revision,
understood material environment differences, and no unexplained 26.04-only
regression. A single successful mocked test run or live snapshot is insufficient
to explain an intermittent incident. Source-access differences, missing metadata,
setup/internal failures, parser rejections or inconsistent timing require further
investigation before migration. Keep production on Ubuntu 24.04 in this PR.

## Optional inactive-source investigation

`diagnostic_mode` defaults to `core`; the existing authority/emergency comparison,
fields, baseline handling and safety behavior above apply to that mode. Core mode
does not contact disabled references. Select `inactive_sources` for a separate
investigation of exactly two disabled references in `PUBLIC_SITES`: Novel Phoenix
and NovelPing. This mode does not request the authority or emergency source,
read a state snapshot, send notifications or change source configuration.
It refuses all retrieval if any
required reference is missing, duplicated or enabled. Arbitrary names and URLs
are not accepted. Disabled sources remain disabled after the test.

After independent review and merge, run the optional mode manually:

1. Open **Actions → Runner compatibility diagnostics → Run workflow**.
2. Choose branch `main` and set **diagnostic_mode** to `inactive_sources`.
   Optionally enter **reference_chapter**, an independently confirmed integer
   chapter from 1 through 10000, to check observations against the existing
   25-chapter jump limit. Leave it empty when that context is unavailable.
3. Click **Run workflow** once.
4. Open **Compare (ubuntu-24.04)** and **Compare (ubuntu-26.04)**. In each job,
   inspect the summary and **Compare independent source checks without side effects**
   log. Compare the same source identities in the ordered `sources` array.
5. Confirm identical `runner.checkout_sha` values, then compare HTTP completion,
   status, transport classification, redirect rejection and parser outcomes.
   The shared `runner` object applies to every source in that job; requested label,
   actual OS version, image version, libraries and execution time distinguish the
   environments. Missing image metadata is explicitly `unavailable`.

Both jobs retain Python 3.12, the pinned actions, hash-locked dependencies,
immutable dispatch SHA, read-only permissions and `fail-fast: false`. Each source
gets one bounded fetch invocation at its configured listing URL, including only
the existing bounded retries and approved redirects. Existing HTTPS, allowed-host,
TLS, timeout, streaming-size and content-type policy is unchanged. No chapter
page is fetched, and no extra probes, bulk crawling or access workarounds occur.
One source's retrieval or parser failure does not stop the remaining checks.

HTTP and parser evidence are reported separately:

| Field / outcome | Meaning |
| --- | --- |
| `category: HTTP_ACCESSIBLE` | The bounded transport returned a document after policy checks. HTTP 200 is evidence of reachability only. |
| `HTTP_ERROR` | Observed failing status; access denial, rate limiting and server errors remain distinct classifications. |
| `NETWORK_ERROR` / `TLS_ERROR` | Timeout, connection/request failure, or certificate/handshake failure. |
| `HTTP_POLICY_ERROR` | HTTPS/host/redirect, content-type or size policy rejected retrieval. `redirect_rejected` explicitly identifies rejected redirects, including an observed 3xx status when available. |
| `http_completed` | Full bounded retrieval completed; observing HTTP 200 before a body/policy failure does not set this field. |
| `parser_available` / `parser_inspected` | A dedicated parser exists / was actually applied to the fetched HTML. Both retained references have dedicated parsers. |
| `parser_category: PARSER_CANDIDATE_FOUND` | A parser found a candidate that passed chapter range, source identity, canonical URL and source-specific evidence validation. Only its number is reported in `chapter_candidate`; no title, URL or chapter body is emitted. |
| `PARSER_NO_TRUSTWORTHY_CANDIDATE` | No candidate survived those checks, or the parser rejected evidence. Counts, dates, ratings, pagination and generic numeric text are not chapter evidence. |
| `PARSER_UNAVAILABLE` | No dedicated parser exists for this identity; retrieval can still succeed. |
| `INTERNAL_ERROR` | Unexpected transport/diagnostic failure, or a separately reported parser crash. No raw exception or traceback is emitted. |
| `setup_error` | Required disabled identities could not be resolved safely; no sources were contacted. |
| `evidence` | Structural counters capped at 9999: inspected visible links, series-path links, canonical individual chapter links, exact listing links, latest-release markers and challenge indicators. No selectors, HTML, URLs or page text are emitted. |
| `parser_classification` | Separates missing latest section, listing without individual chapter evidence, invalid/contradictory release links, release conflicts, suspicious jumps, identity mismatch, challenge indicators and unexpected parser errors. These observations do not diagnose a network cause or prove dynamic rendering. |
| `reference_chapter` / `newer_than_reference` | Explicit caller-supplied comparison context and whether the candidate exceeds it. Equal and older observations remain valid observations, with `newer_than_reference: false`. No state is advanced. |
| `jump_check` | `within_limit`, `rejected`, `not_inspected` (supplied reference not reached), or `not_checked_without_reference`. Without a reference, candidate acceptance has no temporal or jump-validation claim. |

Both references use dedicated, reusable source-specific parsers. A listing/count link alone cannot
become an individual chapter candidate. The ordinary enabled-source dispatcher is never
called. Parsers perform no I/O and do not read or write state. The optional
reference is passed as environment data, validated before retrieval, and ignored
by `core`; there is no authority request or snapshot read in inactive mode.

`additional_parser_work_required` is true for missing/unavailable/rejected parser
evidence, false when a trustworthy candidate was found, and null when an available
parser could not be inspected because retrieval failed. True calls for parser
investigation; it does not establish the reason evidence is absent. False only
means no additional work was identified by this single candidate examination.
`inconclusive` remains true unless a trustworthy candidate was found. False
describes this narrow observation, never production suitability. Parser failures
preserve successful HTTP status/completion fields. HTTP failures leave available
parsers uninspected. Expected failures or inconclusive results produce a warning;
setup/internal failures exit nonzero. A green job means the investigation finished.

HTTP access and parser compatibility are separate requirements. A single success
may reflect a temporary network condition. Different hosted jobs may have
different outbound IP addresses, but an Ubuntu runner label does not guarantee a
particular outbound IP. No public runner IP addresses are collected or logged.
None of these results activates a source or validates a complete production
integration. Production source activation requires a separate review.

The inactive-source mode has a fixed two-source inventory. Disabling another
integration in production does not add it to this mode. For the revision-specific
failure-counter rules, see [state schema retirement](state-schema-retirement.md).
Pending notification attribution and retry metadata remain intact. Unknown
notification sources display their recorded names without stored chapter URLs.
Configured general URLs and target-specific links retain their existing behavior.

## Retained parser evidence and limitations

| Source | Supported evidence and repairs | Still unverified |
| --- | --- | --- |
| Novel Phoenix | Retains the established `Latest Release` label, `/novel/shadow-slave/chapter-N` path, visible integer agreement and required title. Existing examples and the hosted acceptance support retaining these boundaries. Reproducible defects allowed encoded paths after decoding, raw URL normalization, first-marker early success despite later contradictions, and parent-wide catalog leakage. Raw syntax is now checked first; all release groups must agree in number/title; duplicate evidence is collapsed. Explicitly hidden/navigation evidence and contradictory page identity are rejected. | Current DOM nesting, the canonical href actually seen in the successful job, resilience to template changes, a future release, and sustained outage/recovery in hosted operation. Missing titles deliberately still reject, preserving the retained boundary. |
| NovelPing | The task's historical external observation supplies `Shadow Slave`, `Guiltythree`, a `Latest chapter` label, chapter 3227 and `/book/shadow-slave/chapter-3227-a-soul-and-a-shadow-walk-into-a-bar`. The dedicated parser requires visible exact series identity, a semantic latest-chapter association, a configured host, ASCII canonical integer/title-slug path, matching visible number and matching supplied title/URL slug. Missing optional titles remain null; conflicting titles fail closed. No generic numeric guessing is used. | No verified raw template exists. Exact H1 representation, label nesting, author presentation, slug conventions for punctuation/Unicode and future URL variants require live verification. The semantic adapter is a conservative acceptance contract, not a claim that current HTML matches it. Author is historical context, not an invented selector. |

`tests/fixtures/inactive_source_observations.json` records these provenance limits
for the two retained sources.
It contains historical facts and pre-existing examples, not captured HTML. The
test DOM wrappers and adversarial mutations are explicitly synthetic policy
tests. Passing them proves rejection/acceptance boundaries, not live template
compatibility. Tests include pure repeat observations, conflicts, optional
titles, unsafe raw URLs, hidden evidence, jump limits, failures followed by
recovery, independent transport/parser failures, and side-effect isolation.
Tests reject listing URLs, conflicting evidence, and unconfigured hosts.

After independent review and merge, dispatch `inactive_sources` once using the
steps above, preferably with a freshly confirmed chapter reference. For each
runner and identity, first check `http_completed`, status and transport category;
then inspect `evidence`, `parser_category`, `parser_classification` and jump
context. `listing_without_individual_chapter` means a chapter URL is absent;
do not accept its nearby number. Canonical links with a missing/latest-section
rejection indicate an association problem, not proof of a valid release. Zero
canonical links with series-path links can identify a path/template mismatch,
but cannot establish whether scripts would create links. A challenge indicator
is a clue, not proof of the reason an earlier request failed.

For successful candidates, privately compare the actual visible release label,
series, number, title and canonical href in the listing without downloading
chapters or publishing raw content. Confirm the unchanged observation and a
later genuinely new release, then examine a failure/recovery observation. A
single accepted chapter does not demonstrate future discovery or freshness;
stale-but-consistent HTML cannot be detected without independent context. The
optional reference enforces an upper jump bound, not publication freshness.
No result enables these sources: both retained references remain `enabled=False`.

A future source-specific split across runners needs its own PR and independent
design for target binding, freshness, ordering, runner failure, shared-state
coordination, pending delivery and idempotence. This change adds no cross-runner
state sharing, second writer or notification delivery. WebNovel remains the
authority for paid chapter state. Production routing, retry/recovery timing,
notification destinations and delivery, state schema and workflows are unchanged.

## Official endpoint comparison

After merge, open **Actions → Runner compatibility diagnostics → Run workflow**,
choose `main`, select `webnovel_access`, and dispatch once. Leave
`reference_chapter` empty. In each Compare job, read the `catalog` and
`main_book` results and the job's `comparison`. This mode reads only the two
fixed official listings. Each gets one independent bounded fetch, with redirects
disabled and at most three transport attempts. HTTP 403 ends that fetch
immediately. The diagnostic neither reads production state nor sends notifications.

| Observation | Interpretation |
| --- | --- |
| Both endpoints return 403 | Both requests were denied on that runner. The status does not identify the cause. |
| Only one fetch completes | That listing was retrievable during the run. The other result retains its own status, attempts and failure reason. |
| HTTP 200 and parser rejection | Retrieval completed. Inspect the parser reason and observable challenge indicator. Null means unavailable. |
| Parser accepts, chapter absent | The production parser found a candidate. Independent corroboration was insufficient. |
| Agreement | Both documents corroborated the same chapter and title after case folding and whitespace normalization. |
| Disagreement | Both documents supplied corroborated release evidence, but their chapter numbers or normalized titles differ. |
| Unavailable | At least one endpoint lacked a corroborated candidate. |

Corroboration checks the book ID in canonical or Open Graph URL declarations,
then checks a visible Latest Release label and its adjacent individual chapter
link. The link must identify the same book and explicitly label the parsed
chapter number and full title. Unrecognized layouts remain inconclusive.
Chapter links are examined in memory only. Titles and response bodies stay out
of summaries. HTTP error bodies are never read for challenge detection.

Compare checkout SHA, requested/actual OS, runner image, Python, requests,
urllib3, OpenSSL and UTC time before interpreting a difference between runners.
Both jobs use Python 3.12.14 for this mode. Timing and runner environment may
differ. A green job records a completed investigation, including expected source
failures. Setup and internal errors fail the job. This diagnostic does not
authorize a production endpoint change or runner migration.

## Public release evidence

In **Actions → Runner compatibility diagnostics → Run workflow**, select
`public_release_evidence`. Both jobs use the selected commit, Python 3.12.14,
and the same hash-locked dependencies on Ubuntu 24.04 and 26.04. Each job
retrieves the configured Novel Buddy listing once through the bounded transport.
The two parser results within a job use the same document. Across jobs the site
can serve different content. This mode has no source selector or URL input.

| Dispatch input | Meaning |
| --- | --- |
| `historical_chapter`, `historical_title` | An independently known earlier chapter number and its title. Supply both or leave both blank. A matching title-only historical release needs no detail request. |
| `target_chapter`, `target_title` | Optional next chapter and its distinct title. Requires the historical pair and exactly the next integer. |
| `reference_chapter` | Used only in the existing inactive-source mode. |

Leave all four context fields empty for structural investigation. Use decimal
chapter numbers from 1 through 10000 without leading zeroes. Use printable
single-line chapter titles within the production title limit. The diagnostic
rejects incomplete pairs, ambiguous titles and nonconsecutive targets before
retrieval. These inputs model a comparison and never establish paid state.
For local execution with the locked dependencies installed, run:

```sh
PYTHONPATH=src DIAGNOSTIC_MODE=public_release_evidence python -m shadow_slave_monitor.diagnose_runner
```

For the contextual local run, set `DIAGNOSTIC_HISTORICAL_CHAPTER`,
`DIAGNOSTIC_HISTORICAL_TITLE`, `DIAGNOSTIC_TARGET_CHAPTER` and
`DIAGNOSTIC_TARGET_TITLE` using the same pairing rules.

Read the listing transport fields first. Only HTTP 200 documents can supply
listing or detail evidence. If the transport returns a document with another
status, including an unresolved 3xx, the diagnostic reports `HTTP_POLICY_ERROR`
and `unexpected_http_status`. It preserves the observed status, leaves
`http_completed` false and skips HTML inspection. A detail failure preserves
the listing results. A challenge marker can explain an interstitial, though
its absence cannot rule out every access problem.

- For structured listings, the parser checks the visible series heading, active
  Chapters tab and Newest sort group. Comment sorting is separate. Each row
  needs a number column, a dedicated chapter name and an exact matching URL.
  The parser ignores age, views, comments and save controls. Only listing URL
  declarations may carry the observed `?utm_source=chatgpt.com` suffix.
- `valid_rows` and `malformed_rows` count visible rows across the selected list
  before ordering and context checks. The first row must validate, and valid
  chapters must descend. An older malformed row blocks selection if it
  contradicts the newest or target release. A rejected structured list cannot
  fall back to document links or embedded metadata.
- Legacy link counts use the production Newest-section anchor selection (up to 12
  distinct anchors). When the marker is absent the numbered parser searches
  the document. A duplicate or empty section can yield zero selected anchors.
- Numbered and title-only counts measure recognized URL syntax independently
  of label agreement. Visible release labels with unsupported URLs, conflicting
  labels, recognized timestamp suffixes, and page-wide unlinked release text
  are counted separately. These counts describe structure only.
- `context_free` and `context_aware` report listing-stage outcomes. A valid
  title-only first entry can yield `insufficient_context`. With a supplied
  target, a missing or contradictory predecessor prevents verification. A
  numbered release outside the supplied pair is reported separately.
- After legacy candidate selection, the diagnostic checks the entire Newest section
  or, if absent, the document. It compares visible labels and destinations
  independently, including links the parser discarded. A conflicting number,
  title or canonical URL for the candidate or its required predecessor blocks
  validation before any detail request. Equivalent links and distinct
  consecutive chapters can coexist.
- A title-only target accepted by the listing parser requires one exact
  canonical detail lookup with redirects disabled and the existing retry
  bounds. Its transport and heading confirmation are separate from listing
  success. Only the final `validated_chapter` represents completed evidence.
  A visible H1 must contain the complete series and chapter title. Hidden
  ancestors or text cannot supply confirmation. Conflicting headings or URL
  declarations prevent validation. These checks use the HTML and explicit
  hiding attributes and inline styles. They do not render external CSS or
  run scripts. An absent canonical declaration supplies no identity evidence.
- Expected source failures appear in the JSON and workflow summary. Invalid
  setup and unexpected internal errors exit nonzero. Results do not establish
  freshness, trigger delivery, or update monitor state.

On 2026-12-14 the Cloud context-free probe ended in a connection error before
an HTTP status was available. There was no listing to inspect or detail lookup.
A reduced fixture from a saved listing reproduces rejection with separate
chapter and comment sort buttons and extra row text. Synthetic mutations test
conflicts and malformed markup. These offline cases cannot establish what a
hosted runner received.
