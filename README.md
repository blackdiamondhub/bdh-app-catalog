# bdh-app-catalog

The app catalog for Black Diamond Hub: every released version of every hub app
(`blackdiamondhub/bdh-app-*`, and the appliance connectors in
`blackdiamondhub/bdh-connector-*`), with what a hub needs to show the app in its
store and install it: for hub API 2 apps a digest-pinned container image built
by this repo's [builder](#how-versions-get-added), for hub API 1 apps a wheel.

`catalog.json` is the only data file. Its format is defined by
[`schema/catalog.schema.json`](schema/catalog.schema.json) (JSON Schema 2020-12)
plus the semantic rules enforced by [`scripts/validate.py`](scripts/validate.py).

The GitHub org was renamed from `blackdiamondlodge` to `blackdiamondhub`.
Validation accepts either org wherever an org appears (repo, icon, wheel URL,
image, base, attestation URL and signer workflow), and a repo is the same app
under either org. Published entries keep the attestation and signer they were
signed under, and `gh attestation verify` runs against that org. A PR whose
only change moves old-org names and URLs to the new org (the one-off catalog
rewrite) may touch every app. The scripts generate new entries under
`blackdiamondhub` unless `BDH_ORG` is set (for example `BDH_ORG=blackdiamondlodge`).

## Format

```jsonc
{
  "schema": 1,                       // bumped only for incompatible changes
  "apps": {
    "weather": {                     // PluginSpec.id; keys sorted
      "name": "Weather",             // first tile title of the newest version
      "description": "Weather for any location …",
      "icon": "https://raw.githubusercontent.com/blackdiamondhub/bdh-app-weather/v1.6.1/weather/static/weather/hub/icon.svg",  // optional
      "repo": "blackdiamondhub/bdh-app-weather",
      "versions": [                  // newest first, versions unique
        {
          "version": "1.6.1",
          "wheel_url": "https://github.com/blackdiamondhub/bdh-app-weather/releases/download/v1.6.1/bdh_app_weather-1.6.1-py3-none-any.whl",
          "sha256": "074a34ba…",     // 64 lowercase hex chars of the wheel
          "hub_api": 1,              // PluginSpec.api_version the app targets
          "requires_sdk": "<1,>=0.16",
          "requires": ["requests"],  // other runtime requirements
          "permissions": [],         // PluginSpec.permissions, sorted
          "network": "outbound",     // none | outbound | lan
          "lifecycle": "on_demand",  // always | on_demand
          "memory_mb": 96,           // 48..256
          "companions": [],          // e.g. ["go2rtc"]
          "provides": ["stats"],     // stats | backgrounds | saver | season
          "manifest_declared": false,
          "changelog": "Point to Settings > General for the hub location (1.6.1) (#7)",
          "released_at": "2026-11-14T04:10:46Z",
          "attestation": {           // optional, see Trust model
            "url": "https://github.com/blackdiamondhub/bdh-app-weather/attestations/123",
            "signer_workflow": "blackdiamondhub/bdh-sdk/.github/workflows/app-release.yml"
          },
          "yanked": "reason"         // optional; hubs must not offer it
        }
      ]
    }
  }
}
```

Hub API 2+ versions are images (`"kind": "image"`, required for hub API 2;
a hub API 2 wheel entry may only remain yanked):

```jsonc
{
  "version": "2.1.0",
  "kind": "image",
  "channel": "stable",               // or "beta" (see Beta releases); absent = stable
  "hub_api": 2,
  "min_hub": 1,                      // optional: the hub level it needs (see Field notes)
  "image": "ghcr.io/blackdiamondhub/bdh-app-cameras@sha256:…",   // always ghcr.io/blackdiamondhub/bdh-app-<id>, by digest
  "base": "ghcr.io/blackdiamondhub/bdh-app-runtime@sha256:…",    // the runtime it was built FROM
  "build": "gh-123456789.1",         // builder run; changes on every rebuild
  "wheel_url": "https://github.com/blackdiamondhub/bdh-app-cameras/releases/download/v2.1.0/bdh_app_cameras-2.1.0-py3-none-any.whl",
  "sha256": "…",                     // of that source wheel
  "permissions": [], "network": "lan", "lifecycle": "always", "memory_mb": 96,
  "companions": ["go2rtc"], "provides": [],
  "custom_base": false,              // true: the app adds its own Dockerfile steps
  "changelog": "…", "released_at": "…", "built_at": "…",
  "attestation": {                   // provenance of the image, signed by the builder
    "url": "https://github.com/blackdiamondhub/bdh-app-catalog/attestations/…",
    "signer_workflow": "blackdiamondhub/bdh-app-catalog/.github/workflows/build.yml"
  },
  "lock_sha256": "…"                 // optional: sha256 of /opt/bdh/bdh-lock.txt in this image
}
```

An image version may be **rebuilt** (a new runtime base, or a builder fix):
`image`, `base`, `build`, `built_at`, `attestation` and `lock_sha256` change
together and everything else stays. The supervisor treats a changed digest as an upgrade.

Field notes:

- **Manifest fields** (`hub_api`, `permissions`, `network`, `lifecycle`,
  `memory_mb`, `companions`, `provides`) are read from the wheel's `PluginSpec`
  by parsing its source (the wheel is never imported). Fields the app doesn't
  set get the SDK defaults: `network=outbound`, `lifecycle=on_demand`,
  `memory_mb=96`, no permissions or companions. `manifest_declared` is `true`
  only when the app sets at least one manifest field itself; `false` means the
  values are defaults and the hub should treat them as unreviewed.
- **`hub_api`** is the literal `api_version=` if the spec sets one, otherwise 2
  when the wheel requires `bdh-sdk>=0.20` (the SDK that introduced API 2), else 1.
- **`min_hub`** (image versions) is the hub level the version needs beyond
  `hub_api`: `PluginSpec.min_hub`, copied by the builder from the image's
  manifest (`bdh-app.json` `manifest.min_hub`) only when the app sets it. A hub
  below it (`/_broker/level` `hub_level`) hides the version and the supervisor
  refuses it. Absent means no requirement; never write `0` or `null` (the hub
  reads those as "needs a newer hub"). Level 1 brought scoped Home Assistant
  grants (`ha.call:<domain>.<service>@<target>`), so validation requires
  `min_hub >= 1` on a version that asks for one.
- **`name`, `description`, `icon`** follow the newest version. The icon is the
  first tile's icon, pinned to the release tag.
- **One app per repo, one repo per app.** An app id can't move to another repo.
- **`channel`** is `beta` for a PEP 440 pre-release (`2.3.0a1`, `2.3.0b1`,
  `2.3.0rc1`) when it is added and `stable` otherwise; absent means `stable`.
  A final version is never beta, and a pre-release always says its channel.
- **Published versions are immutable.** Only `changelog`, `yanked`, a newly
  added `attestation` and a promotion (`channel` from `beta` to `stable`) may
  change; versions and apps are never removed. Retire a
  version (or a whole app, like `scenes`) by setting `yanked`.
- The file is in canonical form (`json.dumps(indent=2)`, apps sorted, versions
  newest first, LF). Always edit it with the scripts.

## How versions get added

### Hub API 2+: images, built here

App repos release through the reusable
[`bdh-sdk` `app-release.yml`](https://github.com/blackdiamondhub/bdh-sdk/blob/main/.github/workflows/app-release.yml).
It publishes and attests only build inputs: the wheel, `bdh-lock.txt`
(hash-locked dependencies), `bdh-app.json` (build config + manifest, including
an optional declarative `apt` list) and, for `custom_base` apps only,
`bdh-extra.Dockerfile`. App repos never push images and need no catalog token.

[`.github/workflows/build.yml`](.github/workflows/build.yml) is the one image
builder. Every 6 hours, or on demand
(`gh workflow run build.yml -f apps=cameras`, `-f rebuild_all=true`), it:

1. plans (`scripts/builder.py plan`): the newest release of each app repo that
   publishes `bdh-app.json` and isn't in the catalog (GitHub pre-releases
   included: those become beta versions; when a new stable and a new beta are
   both waiting, the stable goes first and the beta follows on the next run),
   plus a rebuild of every app whose newest image of each channel isn't on
   that channel's current base (so a base bump rebuilds that channel's apps).
   There are two bases: stable versions (including promoted pre-releases)
   build on `bdh-app-runtime:hub-api-2`, which `bdh-supervisor` only moves to
   a final `bdh-sdk`; beta versions build on `hub-api-2-beta`, which follows
   the supervisor's `main` and may carry a pre-release SDK (`hub-api-2` is
   used while `hub-api-2-beta` doesn't exist). So a pre-release SDK reaches
   beta hubs only, and stable hubs move when the SDK goes final;
2. per app: downloads the release artifacts and verifies their attestations
   (signer: the SDK's `app-release.yml`), builds the image from the SDK's
   template (`builder/build_app.sh`, FROM the base by digest), smoke-tests it
   (`builder/smoke.sh`: starts it hardened like the supervisor does, checks
   `/_bdh/health` and that its views import, measures RSS/PSS), pushes
   `ghcr.io/blackdiamondhub/bdh-app-<id>:<version>` and attests it with
   `actions/attest-build-provenance` (pushed to the registry);
3. publishes the catalog changes (`scripts/publish.py`), one PR at a time:
   one per new app version and one per base for the rebuilds, each from a
   branch only this run attempt uses
   (`builder/<id>-<version>-r<run_id>-a<attempt>`,
   `builder/base-<digest>-r<run_id>-a<attempt>`). The run arms squash
   auto-merge and waits for the merge (30 min in all). When `main` moves
   under a waiting PR, the run regenerates its change on the new `main` and
   pushes it with a lease; it never adopts or overwrites another run's
   branch. It fails loudly instead of guessing: if `main` no longer holds
   what was planned for an item (say the version was promoted or rebuilt
   meanwhile), if a check fails, if someone else closes or pushes to the PR,
   or if the wait runs out. The 30 minutes cover the whole run: once they
   are spent no further PR is started, and those groups are reported as
   unfinished (re-run build.yml). Items already on `main` exactly as built are
   skipped. A final step (`if: always()`) closes this attempt's leftover PRs
   and branches; the next run's plan job first closes those of any finished
   run (`publish.py reconcile`). The final step has its own 5 min budget,
   apart from publish's, and leaves what it can't finish to that reconcile.
   A branch is only removed when its name and
   its head's `Builder-Run` trailer agree on the owner, GitHub reports its
   PR closed, and a lease shows it hasn't moved since it was checked.

   Each builder commit carries `Builder-Run: <run_id>-a<attempt>` and one
   `Builder-Item:` trailer per item, and `validate` fails a `builder/*` PR
   that changes anything else (a legacy branch name, another run's branch,
   an entry outside its items, a rebuild touching more than image, base,
   build, built_at and attestation). That is a consistency check against
   runs overwriting each other, not authentication.

   Runs are serialised (`concurrency: build-app-images`). GitHub keeps one
   pending run per group, so a third dispatch replaces the queued second;
   every run plans from the latest `main`, so the replacing run (or the next
   cron) picks the work up. Dispatchers that need to find their run pass
   `-f request_id=<id>`, which shows in the run name.

With an optional `CATALOG_PR_TOKEN` repo secret (a fine-grained PAT or App
token with contents and pull-requests write on this repo), the builder pushes
the branch and opens the PR with it, so `validate` runs and the PR
auto-merges hands-off. Without the secret the builder pushes each branch as a
manual handoff (`Builder-Handoff: manual`, never closed automatically) and the
run summary links it for you to open the PR by hand; a branch pushed with
`GITHUB_TOKEN` doesn't trigger `validate` until a human opens or updates the
PR.

### Beta releases and promotion

Each hub subscribes to one channel (`channel` in its `site.toml`, default
`stable`; Mercer Island runs `beta`). A stable hub sees only `stable`
versions; a beta hub sees both and runs the newest (PEP 440 order). To ship
an app change:

1. Release it as a pre-release first: set the app's version to `X.Y.ZbN` (or
   `aN`/`rcN`) and push to `main`. `app-release.yml` publishes it as a GitHub
   pre-release, the builder builds it and adds it with `"channel": "beta"`,
   and beta hubs auto-update to it. Iterate with `bN+1` as needed.
2. Promote it once it has proven itself:

   ```sh
   gh workflow run promote.yml -R blackdiamondhub/bdh-app-catalog -f app=weather -f version=2.3.0b1
   ```

   [`promote.yml`](.github/workflows/promote.yml) runs
   `scripts/promote.py <app> <version>` and opens a PR that flips the entry
   to `stable` (auto-merged once `validate` passes). Before that it audits
   the candidate's dependencies: it copies `/opt/bdh/bdh-lock.txt` out of
   the entry's image (by digest), checks it against the entry's
   `lock_sha256` ([`scripts/lock_check.py`](scripts/lock_check.py); a
   mismatch always fails) and runs bdh-sdk's `builder/audit.sh` on it with
   today's advisories and [`audit-exceptions.json`](audit-exceptions.json). It is the same image,
   digest and all; nothing is rebuilt, so stable hubs get exactly what beta
   hubs ran. The version keeps its `bN` suffix; release a clean `X.Y.Z` later
   only if you want one (it is added as a new stable version).

A stable fix can still ship while a beta is out: release `X.Y.(Z+1)`, which
is added as stable and is newer than every stable version.

### Hub API 1: wheels

`scripts/add_version.py --wheel …` adds a hub API 1 wheel (it refuses hub API
2+). `scripts/sync_releases.py [bdh-app-x …]` catches the catalog up with the
newest stable release and newest pre-release of each repo: wheel-only releases
go through `add_version.py`, releases with `bdh-app.json` dispatch the builder.

### Dependency audit

Every build audits the lock it builds from (`bdh-lock.txt`, so a rebuild onto
a new base is audited again) and every promotion audits the lock inside the
candidate image, with bdh-sdk's
[`builder/audit.sh`](https://github.com/blackdiamondhub/bdh-sdk/blob/main/builder/audit.sh)
(pip-audit against OSV). `AUDIT_MODE` at the top of `build.yml` and
`promote.yml` is `warn` (findings are annotations) until every app's locks
have been clean for 7 days in a row, as the daily
[`audit-report.yml`](.github/workflows/audit-report.yml) summary shows; then
both flip to `fail`. Images built before the SDK template kept its lock have
no `lock_sha256`: in `fail` mode they can't be promoted until rebuilt.

`audit-exceptions.json` accepts an advisory for a package at exact locked
versions, for one app or `*`. Each names who approved it and when, and lasts
at most 90 days; `validate.py` rejects longer ones and warns about expired
ones, which the audit no longer honours:

```json
{"id": "GHSA-…", "app": "weather", "package": "urllib3", "version": "1.26.4",
 "reason": "Not reachable: the app never follows redirects.",
 "approved_by": "sslivins", "approved": "2026-12-01", "expires": "2027-02-01"}
```

### Egress baseline

[`egress-baseline.json`](egress-baseline.json) lists, per app, the
registrable domains it is expected to connect to. Hubs fetch it with the
catalog and mark those domains "catalog" in the app's *Talks to* list, so they
raise no notice. Domains are in the canonical form
([`scripts/egress_names.py`](scripts/egress_names.py), the same file the
gateway and the hub use: lower case, IDNA A-labels, or an IP literal),
sorted, and the app must be in the catalog:

```json
{"v": 1, "apps": {"weather": {"domains": ["open-meteo.com"], "note": "forecast API"}}}
```

### Holds

[`holds.json`](holds.json) keeps an app's releases out of the catalog until a
tested build is admitted. The hold is on the **app**; admission is per
**version and exact image digest**:

```json
{"smarthq": {"reason": "Gated beta: only the tested digest reaches beta", "admit": {"0.1.0b1": "sha256:…"}}}
```

- **Every** build run (scheduled or dispatched) reads `holds.json` from `main` and plans nothing
  for a held app, new versions and rebuilds alike, unless `admit` names that version.
- The only way to build a held version is `gh workflow run build.yml -f apps=<id> -f hold=true`
  (exactly one held app). That run pushes its branch as a manual handoff
  (`Builder-Handoff: manual`): no PR is opened, nothing auto-merges, and the janitor keeps the branch.
- `validate` reads `holds.json` from the **PR's base SHA** (on pushes, the commit before), never the
  PR's own copy. A held app's new or changed entry passes only if that base's `admit` maps its
  version to its image digest, so a PR can't lift or admit its own hold. A PR that changes
  `holds.json` and `catalog.json` together fails: hold changes are always their own PR.
- To admit: after the gates pass on digest `D`, merge a PR that only adds `"<version>": "D"`; then
  update the handoff PR with main and merge it. A version with no `admit` row stays held for good
  (ship the fix as a new version and build it with `hold=true`).
- To lift: a PR that only removes the app, once the admitted version is in the catalog and is the
  app's latest release.

## Validation

```sh
pip install "jsonschema>=4.18"
python -m unittest discover -s tests
python scripts/validate.py                                       # schema + rules (+ both policy files)
python scripts/validate.py --base old.json --network             # what CI runs
```

CI (`.github/workflows/validate.yml`, job `validate`, required on `main`) runs
on every PR and push against the previous catalog, so published versions stay
immutable and only new or changed versions are downloaded. A weekly scheduled
run re-downloads every wheel. `--network`:

- downloads the wheel and checks its sha256,
- checks that the wheel's `PluginSpec` id and version match the entry, and
- if there is an `attestation`, runs
  `gh attestation verify <wheel> --repo <repo> --signer-workflow <signer_workflow>`,
- for image entries: `gh attestation verify oci://<image> --repo
  blackdiamondhub/bdh-app-catalog --signer-workflow <build.yml>`, checks the
  image's `org.blackdiamondlodge.bdh.app`/`.version` labels, and that the
  image's rootfs `diff_ids` start with its `base`'s (a compatibility check:
  the app was built on that runtime).

On pull requests (`--pr`):

- **one app per PR.** Only the builder's base bump may touch several apps,
  and only if every change is a rebuild of an existing version onto one
  common new `base`; the org-rename rewrite (only org changes) is the other
  exception.
- no label is needed for new or widened permissions, network or companions:
  the hub admin approves those when installing or updating the app.
- **stable stays on a final SDK** (with `--network`): a version that becomes
  stable (a new final version or a promotion) and a rebuilt stable version must
  be on the current stable base `bdh-app-runtime:hub-api-2`. A beta built on
  `hub-api-2-beta` while that carries a pre-release `bdh-sdk` can't be promoted
  until the SDK release is final and the builder has rebuilt it.
- the image repo must be `ghcr.io/blackdiamondhub/bdh-app-<same id>` (or the old org's)
  (enforced on every run).

## Trust model

- **The catalog is the allowlist.** Hubs install only what is listed here, and
  this repo only accepts changes through PRs that pass `validate`.
- **sha256 pins the bytes.** A wheel is accepted only if its hash matches the
  catalog, so a release asset replaced later is rejected by the hub (and flagged
  by the weekly CI run).
- **Wheels come only from the app's own GitHub releases.** `wheel_url` must be
  `https://github.com/<repo>/releases/download/v<version>/…` for that app's repo.
- **Build provenance.** Wheels released by `app-release.yml` carry a GitHub
  OIDC/Sigstore build attestation from `actions/attest-build-provenance`. It
  proves the wheel was built by the shared SDK release workflow running in that
  app repo, from a specific commit. Hubs and CI verify it with
  `--signer-workflow`, so a wheel built anywhere else fails even with a matching
  hash. Versions released before attestation was added have no `attestation`.
- **Images are built only by this repo.** The image attestation's signer is
  pinned to `blackdiamondhub/bdh-app-catalog/.github/workflows/build.yml`;
  the hub supervisor verifies it (with `cosign verify-attestation` against
  that workflow identity on `refs/heads/main`) before it runs an image, and
  pulls only by the catalog digest. App repos have no push rights to GHCR.
- **Permissions are declared, not trusted.** `permissions`, `network` and
  `companions` are what the hub shows the admin for approval and what the
  supervisor enforces on the app's container. `manifest_declared: false` means
  the app hasn't declared them.

## Consuming the catalog (hubs)

- Fetch `https://raw.githubusercontent.com/blackdiamondhub/bdh-app-catalog/main/catalog.json`
  with `If-None-Match` and cache it on disk. Refresh about hourly and when the
  store is opened. If the fetch fails, keep using the last good copy. A GitHub
  outage must never break installed apps.
- Reject a catalog whose `schema` is not one you know.
- Honour the hub's channel: a `stable` hub ignores versions whose `channel`
  is `beta` (they are neither installable nor offered as updates); a `beta`
  hub considers both. Pick "latest" by PEP 440 order, and never downgrade an
  installed beta when a hub moves back to `stable`.
- Don't offer versions that are `yanked`, whose `hub_api` is newer than the
  hub's, or whose `requires_sdk` the hub's SDK doesn't meet.
- Hub API 2 hubs install only `kind: image` entries for hub API 2+ apps:
  the supervisor pulls `image` by digest, verifies its attestation and base,
  and runs it. The images are public; installs and upgrades need ghcr.io,
  running apps don't.
- For hub API 1 wheels: download `wheel_url`, check `sha256` before
  installing (or use pip `--require-hashes`), and verify the attestation
  when present.
- Show `permissions`, `network` and `companions` for approval, and re-ask when
  an update widens them.
