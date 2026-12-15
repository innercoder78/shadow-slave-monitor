# SHADOW SLAVE NEW CHAPTER MONITOR

A small automated monitor that checks for new chapters of the web novel *Shadow Slave* (but could easily be mofified to work with any other web novel) and sends a notification to your phone when they become available.

I find it much better than repeatedly refreshing several websites whenever new chapters are expected.

## HOW DOES IT WORK?

Production monitors public chapter availability. The five-minute trigger is
unchanged. The first run in each 15-minute UTC cycle starts one independent
process for every enabled entry in `PUBLIC_SITES`. All checks finish, fail or
time out before any new or due notification is sent.

A single trustworthy numbered release can advance the monitor. It sends one
ntfy alert for the highest accepted chapter, listing sources in configuration
order. If the chapter number advances by several places, each source shows the
chapters it verified. A direct reading link must point to the first new chapter.
Otherwise the alert uses the general source URL. Later catch-up creates no alert.

Failed deliveries keep their original range start and retry schedule. New evidence
can extend that range. A pending retry never prevents a scheduled scan.
The monitor tracks delivery, not which chapters a subscriber has read.

The default `OperatingPolicy.PUBLIC` disables production WebNovel requests and
emergency polling. Public availability says nothing about paid release status.
See [public monitoring and reactivation](docs/public-monitoring.md) for validation,
state migration, failure handling and how to restore the authoritative policy.

The watchdog runs approximately every 90 minutes and alerts after five hours
without a successful monitor result. Skips do not refresh that clock.

An independent [scheduled public diagnostic](docs/scheduled-public-diagnostics.md)
runs twice daily on Ubuntu 26.04 and supports manual execution. It observes only
two disabled references through the existing diagnostic CLI. Results stay in
Actions logs and summaries; they do not affect production state or notifications.

## PHONE APP

The ntfy app is available for both Android and iOS:

* [Android](https://play.google.com/store/apps/details?id=io.heckel.ntfy)
* [iOS](https://apps.apple.com/us/app/ntfy/id1625396347)

The app is free and open source. Subscribe to the ntfy topic used by the repository to receive notifications.
If you're a Shadow Slave fan and you want the ntfy topic I'm using to get notified when a new chapter comes out, tag me on X (formerly Twitter) or in here. Otherwise, Fork this repo and set up your own ntfy topic.

## REPOSITORY WITH AN EXPIRATION DATE

This is a temporary repository. Once *Shadow Slave* comes to an end, there will no longer be any new chapters to monitor, so the repository will be retired.

The GitHub token used by my cron-job.org task expires on May 9, 2027. I will extend it if the novel is still ongoing at that time.

## IF YOU DECIDE TO FORK

Keep the following in mind if you fork this repository:

1. Go to **Settings → Secrets and variables → Actions** and create a repository secret named `NTFY_NEWCHAPTER`.

   Set its value to a long, random ntfy topic name. Subscribe to the same topic in the ntfy app. Do not share this topic publicly.

2. Create another repository secret named `NTFY_ERROR_TOPIC`.

   Use a different long, random ntfy topic. This topic receives watchdog alerts when the monitor has not completed successfully for at least five hours.

3. Open the repository’s **Actions** tab, select **Shadow Slave chapter monitor**, and run it manually once on the `main` branch.

   A missing state file triggers silent initialization. A fork that includes an
   existing state file inherits its delivery and pending history.

4. Create one cron-job.org task that triggers the **Shadow Slave chapter monitor** workflow every five minutes.

   GitHub’s native scheduler has not been reliable enough for frequent chapter checks, so an external trigger is used for the main monitor.

5. Do not create a second cron-job.org task for the watchdog.

   The **Shadow Slave monitor watchdog** workflow is scheduled through GitHub Actions.

## PUBLIC SOURCE DIAGNOSTICS

In **Actions**, select **Public source diagnostics**, click **Run workflow**, choose the
repository branch to check, and enter the exact enabled public source name from
`src/shadow_slave_monitor/config.py` (including spaces and capitalization). The workflow
uses that selected checkout and makes a real, read-only source check. It reads the
public baseline in public mode or the active target in authoritative mode without
saving state, updating failure counters, or sending ntfy notifications. No notification
secrets or write permissions are required.

Read the `Diagnostic outcome` line in the check step's logs:

- `SOURCE_OK` means the existing parser produced a valid result.
- `HTTP_403` confirms that the server returned HTTP access denial; it does not establish
  why access was denied. `HTTP_429` means rate limiting. Other `HTTP_<status>` codes
  identify the actual returned status, including server failures such as `HTTP_503`.
- `NETWORK_TIMEOUT` and `NETWORK_CONNECTION_ERROR` identify transport failures.
  A status is omitted when no HTTP response status is available.
- `HTTP_UNSAFE_REDIRECT` and `HTTP_UNSUPPORTED_CONTENT_TYPE` identify HTTP policy failures.
- `PAGE_CHALLENGE_SUSPECTED` means an unusable page contained specific challenge
  indicators. This is evidence of a suspected challenge, not proof of bot blocking.
- `PARSE_NO_CHAPTER_LINKS`, `PARSE_CHAPTER_MISMATCH`, and `PARSE_CHAPTER_INVALID`
  describe missing trustworthy links or chapter validation failures.
  `PARSE_OTHER` covers unknown reasons from an expected parser failure;
  `CHECK_INTERNAL_ERROR` identifies an unexpected internal exception. A parser error
  alone does not establish a site redesign or blocking.

Failure summaries include the stage, actual HTTP status, configured hostname, attempt
count, and bounded parser counters where available. Counter values saturate at 9999.
Failure summaries omit response bodies, untrusted URLs, page titles, and arbitrary
exception text. Successful source checks include a bounded chapter title and a safe
canonical chapter URL when one can be independently validated for logging.
Expected source failures are diagnostic outcomes and leave the workflow successful;
invalid source names, invalid state, dependency/setup failures, or internal errors fail
it. This workflow is independent of the scheduled monitor and watchdog.

The enabled inventory currently contains eight public sources.
The four disabled integrations retain their definitions and parsers. Production
polling, recovery probes, failure reporting and enabled-source diagnostics use
only enabled entries. The isolated runner continues to check its original two
references.

For listings with canonical `/novel/shadow-slave/chapter-N` URLs, numbered and
title-only labels must agree with the trusted target or previous title whenever
the chapter number matches. Comparison uses the existing title normalization and preserves
punctuation within titles. Conflicting labels for the same chapter disqualify it,
even when one label matches. A rejected latest entry cannot use a catalog link
as confirmation. Other enabled sources can still report the chapter.

Under the retained authoritative policy, parser revision 10 validates historical failure counts before dropping counters
for the two newly disabled integrations. It also clears old suppression for the
two repaired listing parsers, so they can be checked at the next eligible poll.
Other revision 9 source counters retain their values. Loading a current state
preserves new failure counts for both repaired parsers. Pending notifications
retain their recorded sources, URLs, and retry schedule. Unknown historical
sources display their recorded names without exposing stored chapter URLs. See the
[state migration rules](docs/state-schema-retirement.md).

The obsolete chapter-navigation schema is retired through a validated one-time
migration, with unrelated fields preserved. The previous inventory is read as data
from an immutable Git revision; malformed or unknown historical identities fail
closed. Valid historical artifacts are normalized before writes and cannot restore
retired data. See [state schema retirement](docs/state-schema-retirement.md) for
persistence, history availability, and concurrent production state updates.
