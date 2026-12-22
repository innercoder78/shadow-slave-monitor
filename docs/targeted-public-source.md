# Targeted public source verification

In [public mode](public-monitoring.md), the consecutive discovery algorithm
described below runs every cycle alongside the other sources. It uses the last
trusted public baseline and any matching checkpoint. The following target-only
behavior applies to the retained authoritative policy.

Rentry is **enabled** and remains last in source priority order. Its configured general
notification URL is `https://rentry.co/`, with allowed host `rentry.co`.
Ordinary discovery requests `https://rentry.co/{N}ss` for a WebNovel-confirmed
integer target in the existing chapter range. Missing target
context, including first setup, makes no request. Navigation links are inspected
as structural evidence. All requests use locally constructed chapter URLs.

## Read-only live observations

On October 25, 2026, bounded HTTPS GETs without redirects reached all three
user-supplied pages. Each returned HTTP 200, an exact canonical link, and one
`.entry-text article` containing one direct `div`. The site warning was outside
the article. No chapter prose was logged, saved, or copied into fixtures.

| Candidate | Visible article heading | Document title | Article paragraphs | Article paragraph characters / words |
| --- | --- | --- | ---: | ---: |
| `/3224ss` | `h2`: `3224 First Thunder` | `3224 First Thunder` | 81 | 9,532 / 1,708 |
| `/3225ss` | `h2`: `3225 The Fourth Warrior` | `3225 The Fourth Warrior` | 135 | 11,645 / 2,114 |
| `/3500ss` | `h1`: `3500` | `3500` | 2 | 12 / 2 |

These observation counts include two navigation paragraphs per page. The
published examples contained substantial readable prose, and neither contained
an explicit `Shadow Slave` label. The placeholder contained only links labelled
`3499ss` and `3501ss`, with an empty heading permalink. After navigation removal
it had **zero meaningful prose, words, or paragraphs**. It had no publication
message; short-message and padded-message variants are synthetic tests.

The completed parser was also exercised directly against those live responses:
3224 and 3225 returned verified reports with the expected titles, while 3500
returned clean unavailability. This was a parser-only check, without the monitor,
state writes, or notifications. Expected titles came from the checked-in state
(`latest_title` for 3224 and `latest_webnovel_title` for 3225). A separate fresh
request to the authoritative WebNovel catalog returned **HTTP 403**, so fresh
authoritative title retrieval was not verified live in this session. The 3224
state title is a previously observed public title, not a new independent
authoritative confirmation. Automated title-corroboration tests use mocked
WebNovel target context; production supplies the title of its WebNovel-confirmed
target. Access observations describe this environment and time only.

## Published and verified

A report requires an exact canonical URL, exactly one visible numbered chapter
heading matching the confirmed target, and substantial meaningful article prose.
A visible title must agree with the authoritative expected title whenever one
is supplied. A conflicting document title, series label, chapter number,
canonical URL, extra heading, unsafe article link, or authentication/challenge
structure fails closed.

An exact rendered `Shadow Slave` or `Novel: Shadow Slave` label remains an
explicit identity route. In its absence, the page must have the observed
`article > div > h2` chapter-heading structure, a nonempty chapter title, and an
independent authoritative expected title matching after whitespace and case
normalization only. A bare number, URL suffix, HTTP 200, story character names,
or body length cannot establish novel identity. For an unlabelled, title-less page, ordinary verification requires the observed
template, both adjacent links and a separately fetched, published predecessor
with the matching stored title and a reciprocal forward link.

Body validation retains at least 800 characters, 150 words, three distinct
paragraphs, 40 distinct words, and 65% alphabetic content. It considers visible
paragraph prose after the chapter heading, removes navigation and placeholder
messages, and counts repeated paragraphs once. Scripts, styles, hidden elements,
navigation/footer/aside containers, series labels, and text outside the article
cannot supply evidence. The published examples pass these checks after filtering.

## Not yet published versus invalid

Only a genuine HTTP 404 at the exact candidate is HTTP-level clean unavailability.
HTTP 200 is also unavailable when it matches the observed empty template:

- One canonical article with one `div` and a bare target `h1` or `h2`.
- Both exact adjacent chapter links, used only to recognize navigation.
- No contradictory heading, title, series label, or canonical URL.
- No unexpected markup or unwrapped text.
- Insufficient meaningful prose, with at most 200 characters and 40 words of
  ordinary short message text. Recognized publication messages such as
  `Coming soon` are excluded even when repeated or padded.

The short-message bounds are a conservative extension tested with synthetic
HTML; the live empty example contained no ordinary message. Short responses
without the observed structure, long unrelated prose, and malformed pages remain
errors. A page already carrying a chapter title but too little prose also remains
an error until a corresponding unpublished template is established by evidence.

Clean unavailability returns `None`, creates no report or notification,
and accumulates no failures. Checks repeat on the next scheduled run.
It clears a prior failure entry when checked (including a recovery probe), and
otherwise causes no state changes or commits. Genuine errors retain existing
failure isolation, suppression, retry, and recovery handling. The read-only
diagnostic uses `TARGET_NOT_AVAILABLE` for either unavailable outcome and
`TARGET_CONTEXT_MISSING` when no confirmed target exists.

## Emergency discovery

After four failed scheduled authority cycles the separate emergency checker
starts at the greater of the delivered and pending numbers plus one. A scan
requests up to four consecutive candidate pages and at most one baseline page.
Each page uses the existing no-redirect client and retry policy, for at most
five page fetches and fifteen HTTP attempts. There is no additional polling
schedule. An exact candidate 404 or recognized placeholder ends the scan cleanly.
A missing predecessor, access error, conflicting evidence or unfamiliar page
ends it with a diagnostic. Both outcomes preserve already verified chapters.

The checker first applies the same publication, canonical URL, heading, title,
body-quality and authentication checks used for ordinary targets. Supplied
chapter title and URL metadata must be consistent. A published page with an
explicit series label establishes its own identity. An unlabelled candidate
requires a canonical backward link and a verified predecessor with a canonical
forward link. For the first such candidate the monitor can fetch the baseline
and independently verify its series label or compare its visible title to
trusted stored context for that exact chapter. A stored authoritative title
takes precedence when it covers the baseline. A candidate's own title cannot
provide that context.

Later pages in the same scan can reuse the preceding verified page and its
validated links. A title-less published page can participate in that anchored
chain. Across restarts the first unlabelled candidate still requires a freshly
validated predecessor. Its checkpoint retains the chapter and value of the
original series label or independently matched title. The monitor accepts a
stored title from the authority or matching channel provenance for the exact
baseline chapter. A verified current channel report for that chapter can also
check the predecessor heading when resuming a checkpoint. A current title that
contradicts known baseline evidence prevents the chain from supplying a
checkpoint. A prior emergency page's own title cannot corroborate it.

Version 1 hashes two compact JSON arrays using SHA-256, UTF-8, ASCII escapes
and no whitespace between fields. The inner array contains the parsed title (or null), the explicit
identity flag, the visible article text (text nodes separated by spaces, whitespace collapsed, hidden and excluded
elements removed) and the sorted distinct validated navigation URLs. This
includes the visible heading, labels and body. The outer array contains the
version, chapter, canonical URL, anchor chapter, anchor type, anchor value and
hexadecimal inner digest, in that order. Only the outer digest and its binding
fields are persisted. Formatting that preserves those inputs is tolerated.
A matching digest can resume a previously verified chain only after fresh
publication, contradiction and reciprocal-link checks.

There is one compatibility check for a version 1 mismatch. A visible forward
link can change from `Nss` to `N Title` at the same canonical destination.
The number must identify the immediate successor and the title must match its
freshly verified heading. The parser reconstructs only that link's former
`Nss` label and requires the complete historical fingerprint to match exactly.
It checks numbered navigation titles against available adjacent headings and
trusted titles in both directions. Changed prose, a different destination or
anchor, a hidden link or a contradictory title cannot pass this check. New
checkpoints still hash the actual visible text. No extra requests are needed.

An explicitly labelled new page may start a fresh chain. There is no historical
backscan.

## Fresh continuity in public monitoring

When neither historical fingerprint check succeeds, public monitoring can
establish a new anchor for the immediate successor. This requires a valid v1
checkpoint bound to the delivered or pending baseline chapter and its exact URL.
The checker uses the two pages already fetched for this scan. Each must pass
the usual publication, visible heading, body, canonical URL and metadata checks.

The baseline heading must agree with the trusted title for that chapter. If the
stored title is absent, only an independently visible series label can establish
a fresh baseline. Both pages must visibly link to each other at the canonical
adjacent URLs. A titled reciprocal link needs a matching destination heading.
A number-only heading remains eligible when the reciprocal link asserts no
title. A titled backward link from the baseline must also agree with a stored
matched-title anchor for that adjacent chapter, when available. Conflicting
identity, conflicting titles, hidden or ambiguous navigation, unsafe links,
unpublished pages and failed requests cannot establish fresh continuity.

The successor receives a v1 checkpoint over its own observed content, with the
baseline chapter and its matched title or explicit series label as the anchor.
The logs distinguish a historical fingerprint mismatch from fresh verification.
The historical checkpoint describes its original observation. Fresh verification
does not prove the earlier chapter body was unchanged. Pending disputes and
cross-source comparisons still apply before delivery.

## Ordinary monitoring integration

A single-chapter notification uses the verified target number for the direct
link, even when the aggregate report URL belongs to another source. For several
chapters, the reading destination is one above the last successful notification.
After accepting the new endpoint, the monitor can reuse exact first-chapter
evidence or make one optional fetch of that page. It uses the existing
publication and identity checks, with an authoritative expected title only
when it belongs to that exact number. The verifier checks other available
titles for contradictions and does not follow navigation. The limit is one
page and three HTTP attempts under the existing transport retry policy.

Before carrying a pending reading link forward, the monitor compares titles
available for the first chapter. Conflicting titles remove the link, including
on reload and retry. With one fresh title, the same bounded page check can
resolve agreement. An explicit wrong series label, chapter number, conflicting
canonical destination, or unsafe article link also invalidates the retained
link. An absent canonical tag or an unlabelled page without corroboration
provides insufficient evidence. Missing evidence or a temporary verification failure keeps a
previously verified destination eligible for its displayed source.

Without a verified link, delivery uses the general URL. A
pending retry reuses its stored evidence without fetching pages. When a later
release extends the range, the original start and retry time stay in place.
Older pending records still load. An ambiguous range or a change to a source
without matching evidence gives the reader the general URL. State-writer
conflict checks include the optional first-chapter evidence.

Verified reports use ordinary source aggregation and notification deduplication.
Notification titles, body structure, general source URLs, source ordering,
pending retries, and quiet unchanged-state persistence retain existing behavior.
The checked-in production state validates with the enabled configuration and is
not modified by tests.

Automated tests mock all HTTP requests and notification delivery. Minimal
synthetic fixtures model the observed structure, with invented body prose.
They cover both published chapter numbers, missing/contradictory identity and
title evidence, empty/short/padded placeholders, later population, hidden and
repeated content, body thresholds, unsafe URLs/redirects, HTTP/network errors and
retries, repeated clean checks without suppression or writes, first setup,
aggregation, notification URLs/deduplication, and pending delivery retries.
Future layout changes or a missing authoritative title can produce a safe parser
failure; these are not silently classified as publication lag.
