# Production analysis service

The private extraction and scoring worker is a persistent production dependency of the hosted Job Radar dashboard. It is installed as the `jobradarcoach-analysis` Python distribution and scheduled by the per-user macOS LaunchAgent `com.jobradarcoach.local-analysis`. `launchd` is the service manager; the repository does not add a parallel daemon manager.

## Immutable installation

Build the wheel from the exact reviewed source commit. The thin installer creates or reuses the dedicated virtual environment, installs the wheel and its declared dependencies, and atomically replaces the plist and manifest as two separate files. It does not call `launchctl`.

Before an upgrade of a loaded service, record maintenance and deliberately boot out the existing LaunchAgent. Do that before invoking the installer so no running process observes a changing venv or plist. An initial installation has no loaded service to stop.

For the first installation only, compile the reviewed native helper to a staged non-symlink path and install it at the stable identity used by its Keychain access control:

```sh
install -d -m 700 "$HOME/.local/share/jobRadarCoach/bin"
/usr/bin/xcrun swiftc -O scripts/local_analysis_credentials.swift \
  -o /ABSOLUTE/STAGING/jobradarcoach-analysis-credentials
install -m 755 /ABSOLUTE/STAGING/jobradarcoach-analysis-credentials \
  "$HOME/.local/share/jobRadarCoach/bin/jobradarcoach-analysis-credentials"
```

If that stable binary already exists, do not recompile or replace it during a Python wheel upgrade. Compare its source and binary hashes with the existing manifest. A change requires an explicit helper reprovisioning procedure.

```sh
git rev-parse HEAD
python3 -m build --wheel
python3 -m scripts.install_analysis_service \
  --wheel /ABSOLUTE/dist/jobradarcoach_analysis-0.1.0-py3-none-any.whl \
  --venv /ABSOLUTE/VENV \
  --database-url-file /ABSOLUTE/PRIVATE/passwordless-database-url \
  --codex "$HOME/.codex/packages/standalone/releases/0.172.0-aarch64-apple-darwin/bin/codex" \
  --credential-helper-source "$PWD/scripts/local_analysis_credentials.swift" \
  --credential-helper "$HOME/.local/share/jobRadarCoach/bin/jobradarcoach-analysis-credentials" \
  --dashboard-origin https://REPLACE-WITH-PRODUCTION-HOST \
  --source-commit REPLACE_WITH_FULL_REVIEWED_GIT_SHA \
  --plist-template "$PWD/docs/com.jobradarcoach.local-analysis.plist.example" \
  --manifest-template "$PWD/docs/analysis-service-manifest.example.json" \
  --state-dir "$HOME/Library/Application Support/jobRadarCoach/local-analysis" \
  --launch-agents-dir "$HOME/Library/LaunchAgents"
/ABSOLUTE/VENV/bin/python -m pip check
/ABSOLUTE/VENV/bin/jrc-analysis-worker --help
```

The reviewed native credential helper must already exist at its stable path before this command runs. The installer records SHA-256 hashes for the wheel, helper Swift source, and helper binary. On later wheel upgrades it preserves the helper binary and fails closed if either helper hash changed, because replacing that executable can invalidate its Keychain access control and requires deliberate reprovisioning. The wheel hash distinguishes reviewed builds even while the distribution version remains `0.1.0`.

Initial credential provisioning is a separate root-owned ceremony. It passes the exact approved database password through standard input to `jobradarcoach-analysis-credentials provision`; it never places the password in arguments, the plist, or the manifest.

The database URL reference file contains exactly one passwordless PostgreSQL URI and has owner-only permissions. The installer places that non-secret URI directly in the generated plist so the helper can inherit it, but does not put the URI in the manifest or command line. The helper supplies only `PGPASSWORD`; recurring execution has no `op` fallback.

The install resolves the wheel's declared, pinned dependencies into the same virtual environment. Re-running the command updates that installation and replaces the prepared plist and manifest under the same production identity. Keep reference files outside the checkout with owner-only permissions. The manifest contains paths and identifiers only; never put credential values in it.

The installer creates the state and log directories and prepares `~/Library/LaunchAgents/com.jobradarcoach.local-analysis.plist`. Validate the resulting owner-only paths and plist before loading it:

```sh
chmod 700 "$HOME/Library/Application Support/jobRadarCoach/local-analysis" \
  "$HOME/Library/Application Support/jobRadarCoach/local-analysis/logs"
plutil -lint "$HOME/Library/LaunchAgents/com.jobradarcoach.local-analysis.plist"
```

Loading or restarting the LaunchAgent is a release action owned by the root operator. A source merge or wheel build does not activate or replace the running production service.

If `maintenance.json` exists in the state directory, installation and plist preparation must preserve it. Root clears that marker only after the replacement service completes a real verified cycle.

## Service-owned Codex and failure reporting

The reviewed pin is `codex-cli 0.172.0`. The installer verifies the source's version,
copies its complete release (including companion executables and resources) into
`<state-dir>/codex/0.172.0/`, verifies that copy, and points `CODEX` at its `bin/codex`.
In the plist example, `/ABSOLUTE/STATE` means the service's configured state directory.
This directory belongs to the analysis service. Codex's standalone updater may prune
its own releases without affecting it. Reinstalling the same pin verifies and reuses
the existing owned copy, even after the original release disappears. An invalid
owned copy fails closed; it is never silently replaced. The manifest records its
version, binary path and SHA-256. Pin upgrades require review and an operator install.

The read-only wrapper preflight checks the owned copy. Before the first install of
a new pin, it checks the pinned standalone release as the copy source instead; it
does not trust the old plist's updater-managed `CODEX` path. A missing source and
owned copy, or a version mismatch, blocks installation. No automatic version fallback
or download occurs. Golems app rendering retains the direct supervisor plist on
failure, as before.

Before acquiring credentials or claiming postings, the supervisor checks `CODEX`.
A missing or non-executable file records `codex_missing` or `codex_not_executable`
in `status.json` and exits 127. If all Codex provider requests from that cycle are
`launch_error`, it records `codex_all_launch_error`. The durable `codex_health`
record retains the episode through idle or inconclusive runs. Only a successful
provider request proves recovery; an executable file alone does not.

Each failing/healthy transition calls BrainLayer's existing locked
`brainlayer.job_alerts.report()` API with the fixed key `jobradarcoach-analysis`.
BrainLayer's health relay reads that alert through its
existing `job-alerts.json` source and deduplicates the outage episode. Failure stays
one episode across scheduled runs; recovery clears the key. The bridge uses a
separate interpreter, defaulting to `$HOME/Gits/brainlayer/.venv/bin/python`, and
`$HOME/.local/share/brainlayer/job-alerts.json`. Operators can set
`JRC_LOCAL_ANALYSIS_HEALTH_PYTHON` and `JRC_LOCAL_ANALYSIS_HEALTH_ALERT_PATH` in the
plist when their installed BrainLayer interpreter or relay source differs. These
are paths only. BrainLayer is not a worker-wheel dependency. Bridge output is
discarded, its call is bounded to ten seconds, and no database credentials are
passed to it. `codex_health.relay=pending` makes delivery failure visible and retries
on the next scheduled run. `delivered` means the alert API accepted the state;
the relay's next poll and inbox receipt prove relay delivery separately.

Root must verify that interpreter can import `brainlayer.job_alerts`, that the alert
path matches the host's relay source, and that a real failure/recovery reaches the relay
at release. Default relay escalation patterns do not include this key: it reaches
the primary BrainLayer health collab unless root explicitly adds it to escalation.
Source tests use disposable paths and never write the production alert file.

The private operator tool still rejects all other plist changes. A first upgrade
from an updater-owned path intentionally changes `CODEX`; root must perform that
explicit maintenance/install cycle with the installer above, then validate the
owned path and app-rendered plist. The tool's launcher-only allowance does not
authorize a pin/path change or restart the service.

## Choose how old a posting may be

Analysis considers the newest eligible postings within **14 days** by default.
Older postings stay in the database, unanalysed. The cutoff does not delete,
dismiss, archive, or add an age flag to a posting. SQL applies it before selection
limits or claims, so an older row is not leased or deferred again. The relevance
refresh for analysis uses the same window and leaves older rows untouched.

Both stages measure age from `posted_at`, falling back to `first_seen_at` when the
posting date is missing. Scraping records `posted_at` before analysis; extraction
does not discover or update it. A posting scraped today but posted 20 days ago is
therefore skipped by both stages, without spending an extraction call. Extraction
selects newest first within the window. Scoring preserves the existing priority for unscored
postings over stale-score refreshes, with newest first within each priority group.
The boundary is inclusive: a posting exactly 14 days old is still eligible.

To change the window, have the root operator set the **string** key
`ANALYSIS_MAX_POSTING_AGE_DAYS` under `EnvironmentVariables` in the analysis
LaunchAgent plist. For example, this value selects the last seven days:

```xml
<key>ANALYSIS_MAX_POSTING_AGE_DAYS</key><string>7</string>
```

The operator reloads the same production label using the maintenance/release
procedure above; editing the file alone does not change a loaded job. The installer
preserves this key from its supplied plist template, so use the current reviewed
plist as the upgrade template to retain an owner override. Removing the key restores
14 days. Setting it to `0` explicitly disables the age cutoff. Allowed values are
whole numbers from `0` through `3650`; blank, negative, fractional, and out-of-range
values fail before a posting is selected or claimed. Standalone jobs can use the
same environment variable. This setting is read alongside stage settings and is
not a database profile field; no database migration or data change is required.

## Native launchd operations

Use `launchctl` against the logged-in user's GUI domain. These commands expose native service state without a custom wrapper:

```sh
launchctl print "gui/$(id -u)/com.jobradarcoach.local-analysis"
cat "$HOME/Library/Application Support/jobRadarCoach/local-analysis/status.json"
tail -n 100 "$HOME/Library/Application Support/jobRadarCoach/local-analysis/logs/"*.jsonl
tail -n 100 "$HOME/Library/Application Support/jobRadarCoach/local-analysis/logs/"*.log
```

Initial loading uses the reviewed plist copied into `~/Library/LaunchAgents`:

```sh
launchctl bootstrap "gui/$(id -u)" \
  "$HOME/Library/LaunchAgents/com.jobradarcoach.local-analysis.plist"
```

Stopping production is always deliberate and explicit:

```sh
launchctl bootout "gui/$(id -u)" \
  "$HOME/Library/LaunchAgents/com.jobradarcoach.local-analysis.plist"
```

Do not delete the plist, manifest, maintenance marker, state directory, or dated logs as part of a stop. For repair or upgrade, preserve those records, enter maintenance, boot out the loaded service, install the reviewed artifact in place, validate the manifest and plist, then bootstrap the same label. Clear maintenance only after a real replacement cycle is verified. Do not create a second overlapping daemon or rename the existing production label during repair.

Packaging gives the worker a stable installed identity; it does not by itself prove unattended Keychain access or a successful production analysis cycle.

## Standards references

- [PyPA entry points specification](https://packaging.python.org/en/latest/specifications/entry-points/)
- [Apple guide to creating launchd jobs](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html)
