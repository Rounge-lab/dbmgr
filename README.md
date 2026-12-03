# dbmgr

`dbmgr` validates pipeline artifact definitions and lockfiles, calculates stable
IDs for exact artifact specifications, creates staging workspaces, verifies
staged outputs, publishes managed artifacts, and resolves managed and
catalog-backed external artifacts. It also explicitly fetches locked source
files into existing staging workspaces through its CLI and Python API.

## CLI

The current CLI supports twelve operations. Only `fetch` may access the
network; `fetch --offline` never does.

```bash
dbmgr validate-definition databases/example-source.yaml
dbmgr validate-lock databases.lock.yaml
dbmgr artifact-id resolved-source-specification.yaml
dbmgr stage --lock databases.lock.yaml --artifact "$ARTIFACT_ID" --root /work/dbmgr
dbmgr fetch --stage "$STAGE"
dbmgr verify-stage --stage "$STAGE"
dbmgr publish --stage "$STAGE"
dbmgr verify --root /work/dbmgr --artifact "$ARTIFACT_ID" --full
dbmgr verify-external --directory /legacy/references/example \
  --manifest /etc/dbmgr/manifests/example.json --artifact "$ARTIFACT_ID" --full
dbmgr register --lock databases.lock.yaml --artifact "$ARTIFACT_ID" \
  --directory /legacy/references/example \
  --manifest-out /etc/dbmgr/manifests/example.json
dbmgr resolve --lock databases.lock.yaml --requirement source \
  --root /shared/dbmgr --root /work/dbmgr --catalog /etc/dbmgr/catalog.yaml
dbmgr explain --lock databases.lock.yaml --requirement source \
  --root /shared/dbmgr --catalog /etc/dbmgr/catalog.yaml
```

Definitions and specifications may be YAML (`.yaml` or `.yml`) or JSON
(`.json`). An `artifact-id` input must be an exact specification: index inputs
must use resolved `artifact_id` values, as they do in a lockfile, rather than
unresolved definition names.

Add `--json` to emit compact, machine-readable output:

```bash
dbmgr validate-lock databases.lock.yaml --json
dbmgr artifact-id resolved-source-specification.yaml --json
dbmgr stage --lock databases.lock.yaml --artifact "$ARTIFACT_ID" \
  --root /work/dbmgr --json
dbmgr fetch --stage "$STAGE" --json
dbmgr verify-stage --stage "$STAGE" --json
dbmgr publish --stage "$STAGE" --json
dbmgr verify --root /work/dbmgr --artifact "$ARTIFACT_ID" --full --json
dbmgr verify-external --directory /legacy/references/example \
  --manifest /etc/dbmgr/manifests/example.json --artifact "$ARTIFACT_ID" --full --json
dbmgr register --lock databases.lock.yaml --artifact "$ARTIFACT_ID" \
  --directory /legacy/references/example \
  --manifest-out /etc/dbmgr/manifests/example.json --json
dbmgr resolve --lock databases.lock.yaml --requirement source \
  --root /shared/dbmgr --json --record run-resolution.json
dbmgr explain --lock databases.lock.yaml --requirement source \
  --catalog /etc/dbmgr/catalog.yaml --json
```

The `artifact-id` command prints the ID by itself by default, making it
convenient to capture in a shell variable:

```bash
ARTIFACT_ID=$(dbmgr artifact-id resolved-source-specification.yaml)
```

### Staging

`stage` creates a unique workspace beneath the installation root's `.staging`
directory and writes `stage.json` with the locked specification and installation
root. Workflows place the declared outputs beneath that workspace.

By default, `stage` prints only the absolute workspace path and a newline, so it
can be captured in a shell variable:

```bash
STAGE=$(dbmgr stage --lock databases.lock.yaml \
  --artifact "$ARTIFACT_ID" --root /work/dbmgr)
```

With `--json`, it prints an object containing only `artifact_id` and `path`.
Multiple staging attempts for the same artifact get separate workspaces, even
if a final artifact already exists.

Source fetching is available through the CLI and Python API described below.
Cleanup is not implemented yet. Failed or competing stages are retained for
inspection; remove them manually only after ensuring that no operation is using
them.

### Source acquisition

Fetch into an existing source stage explicitly:

```bash
dbmgr fetch --stage "$STAGE"
dbmgr fetch --stage "$STAGE" --json
dbmgr fetch --stage "$STAGE" --offline
```

By default, stdout contains only the absolute stage path and a newline.
With `--json`, stdout contains the `fetch_record()` object described below.
Errors go to stderr without a success record.

Fetching validates the stage and its metadata before acquisition. It is never
invoked automatically during resolution.

`dbmgr.fetching.fetch_stage()` verifies or downloads the source files declared
by an existing, validated source stage. It reads the locked specification,
expected SHA-256 checksums, and acquisition metadata from `stage.json`. Index
stages are not supported.

```python
from dbmgr.fetching import fetch_record, fetch_stage

result = fetch_stage(STAGE)
record = fetch_record(result)
```

Matching existing files are hashed and reused without downloading. Existing
files with incorrect checksums are rejected and never overwritten. Missing
files require acquisition URLs recorded in the stage metadata.

Mirrors are tried in their recorded order. Transfer failures, unsafe redirects,
and checksum mismatches allow the next mirror to be attempted. Local filesystem
failures stop fetching rather than trying another mirror. Each mirror is tried
once per call; transfer resumption is not supported.

Downloads are written to temporary files beside their destinations and renamed
to their declared paths only after their locked checksums have been verified.
Failed transfers are cleaned up; if cleanup itself fails, a temporary file may
remain and requires inspection. Unsafe paths, symlinks, special files, and
root-level publication metadata are rejected.

To verify existing source files without allowing network access:

```python
result = fetch_stage(STAGE, offline=True)
```

Offline mode never constructs a network opener or downloads files. A missing
source file raises `FileNotFoundError`, even if acquisition URLs are available.

Fetching is not atomic across all source files. Files successfully verified and
installed before a later failure remain in the stage. Retrying reuses those
matching files and attempts the remaining missing files.

`FetchResult` contains `artifact_id`, the absolute stage `path`, and a tuple of
file results. Each file result contains `path`, `size`, `sha256`, and `status`
(`"downloaded"` or `"existing"`). `fetch_record()` returns a JSON-compatible
object with `schema_version: 1` and the same information, without acquisition
URLs.

If all mirrors fail, fetching raises `VerificationError` when any attempt had
a checksum mismatch; otherwise it raises `FetchError`, an `OSError` subclass.
Mirror diagnostics omit URLs and response bodies.

Fetching does not create a stage, modify `stage.json` or artifact identity,
publish an artifact, extract archives, or execute builders. Run `verify-stage`
and `publish` separately after acquisition. Resolution never triggers fetching.

Fetching is not a race-free snapshot. Callers must prevent concurrent stage
modification throughout the operation, including between the final destination
check and rename. Checksums establish integrity relative to the locked values,
not publisher authenticity.

CLI failures use the documented exit codes: invalid input or missing
acquisition metadata returns `2`; missing stages, metadata, or offline source
files return `3`; checksum or unsafe-output failures return `4`; exhausted
transfer attempts and other I/O failures return `6`.

### Staged-output verification

`verify-stage` inventories and hashes every regular output file, including
undeclared extra files. The root `stage.json` is excluded; nested files with
that name are included. Root-level `stage.json`, `manifest.json`, and
`receipt.json` are reserved metadata names and cannot be declared as output
paths. Existing root-level `manifest.json` or `receipt.json` files are rejected.

Verification checks required file and directory types and the declared tool
path. A prefix tool path may be absent, provided its parent directories exist;
required backing files must still satisfy their own declarations. Source files
must be present and match their declared SHA-256 checksums.

Verification is read-only, but it is not a race-free snapshot. Workflows must
not modify staging data concurrently. JSON output contains `artifact_id`,
`path`, `content_digest`, `inventory`, and `verification_level`, which is
`"full"`. Each inventory entry contains `path`, `size`, and `sha256`.

### Publication

After the workflow has written the declared outputs, publish the stage:

```bash
dbmgr verify-stage --stage "$STAGE"
PUBLISHED=$(dbmgr publish --stage "$STAGE")
```

`publish` verifies the stage again, writes a manifest and receipt, and renames
the stage into the managed artifact layout. By default, it prints only the
absolute published artifact directory and a newline. This is the artifact
directory, not necessarily the tool-ready path declared in the specification.
Publication requires the stage and final destination to be on the same
filesystem.

Use JSON output to distinguish a new publication from an identical artifact
that was already published:

```bash
dbmgr publish --stage "$STAGE" --json
```

The JSON object contains `artifact_id`, `path`, `content_digest`, and `status`.
The status is `published` or `already_published`. An identical competing stage
is retained. If an existing artifact has different outputs, a malformed
manifest, or corrupted data, publication fails with a conflict and retains the
new stage. Failed publication also retains the stage; if metadata rollback
fails, inspect and repair the stage before retrying.

Publication uses permanent per-artifact advisory lock files. Administrators
must test locking semantics on their shared filesystem and configure appropriate
ownership, permissions, and quotas. Locks coordinate cooperating publishers
only. Administrators must prevent uncoordinated changes to the publication
namespace: portable `os.rename` is not universally a no-replace operation.
The package does not enforce filesystem-level immutability.

Verification and publication are not race-free snapshots. Workflows must not
modify a stage throughout publication, including while it waits for the lock.
Manifests record declared specifications and verified file checksums; they do not
prove how a builder was invoked. Checksums establish integrity relative to
recorded values, not publisher authenticity.

### Managed-artifact verification

`verify --full` validates the managed manifest, checks required outputs and the
declared tool path, and hashes all output files. It compares the resulting
inventory and content digest with the manifest. Missing or malformed manifests
and corrupted data are verification failures.

Root-level `manifest.json`, `stage.json`, and `receipt.json` are excluded from
the output inventory; nested files with those names are included. Optional
staging and receipt metadata contents are not authoritative.

The command reports the absolute artifact directory, which is not necessarily
the tool-ready path. JSON output contains `artifact_id`, `path`,
`content_digest`, `inventory`, and `verification_level` (`"full"`). Inventory
entries contain `path`, `size`, and `sha256`.

Verification is read-only and offline. It establishes integrity relative to the
recorded manifest, not publisher authenticity, runtime compatibility, or
builder execution. It is not a race-free snapshot: artifacts must not be
modified during verification.

### External-artifact verification

`verify-external --full` validates the external manifest and artifact ID, checks
required outputs and the declared tool path, and hashes the output files. It
compares the inventory and content digest against the manifest. Verification is
read-only and offline; the data must not change during verification.

JSON output contains `artifact_id`, `path`, `manifest_path`, `content_digest`,
`inventory`, `source_type` (`"external"`), and `verification_level` (`"full"`).
Inventory entries contain `path`, `size`, and `sha256`.

### Artifact resolution

`resolve` searches the lockfile's acceptable exact artifact IDs in their listed
order. For each ID, it searches managed roots in order, then matching entries in
site catalogs in catalog and entry order. Candidate preference takes precedence
over location order. Matching uses exact IDs, not names or versions. Supply at
least one `--root` or `--catalog`; either option may be repeated.

The returned path is tool-ready and may be a prefix that does not exist as a
standalone entry. An index's inputs need not be installed to resolve an existing
index, although their specifications must be present in the lockfile.

Resolution validates manifests, locked specifications, and declared path types
without hashing output bytes. Use `verify --full` for a full integrity check of
a managed artifact or `verify-external --full` for an external artifact.
External artifacts may change independently of their manifests. All nonempty
constraint mappings currently fail closed. If no candidate resolves, rejection
reasons are reported for the searched locations.

An optional `--record` writes a JSON resolution record. Record files are created
exclusively; existing files are never overwritten. The record identifies the
source as `managed` or `external` and includes the manifest content digest.
Resolution is offline and does not install or build artifacts. It is not a
race-free snapshot.

`explain` performs the same search and reports each rejection encountered before
the selected result. It stops at the first valid candidate, just like `resolve`.
If no candidate resolves, it reports all searched locations and exits with code
`3`. Human-readable failure reports go to stderr. With `--json`, the report
always goes to stdout and contains `schema_version`, `requirement`, `result`,
and `rejections`. The result is a resolution record or `null`; each rejection
contains `artifact_id`, `location`, and `reason`.

The Python API uses the same resolver:

```python
from dbmgr import Resolver

resolver = Resolver(
    lockfile="databases.lock.yaml",
    roots=["/shared/dbmgr", "/work/dbmgr"],
    catalogs=["/etc/dbmgr/catalog.yaml"],
)
result = resolver.resolve("source")
print(result.path)
print(result.artifact_id)
print(result.content_digest)
print(result.source_type)

explanation = resolver.explain("source")
print(explanation.result)
for rejection in explanation.rejections:
    print(rejection.artifact_id, rejection.location, rejection.reason)
```

`explain` returns a `ResolutionExplanation` with a `None` result when no
candidate resolves. Invalid configuration and unknown requirements still raise
validation errors.

### Site catalogs

`dbmgr.catalog.validate_catalog` validates catalog objects, and
`dbmgr.loading.load_catalog` loads YAML or JSON using the strict shared parser.
Each entry declares an exact artifact ID, an absolute data root, and an
absolute manifest path. Entry order is preserved, and multiple locations may be
listed for one ID. The manifest uses the same format as a managed manifest,
with output paths relative to the external root.

```python
from dbmgr.loading import load_catalog

catalog = load_catalog("site-catalog.yaml")
```

Catalogs are loaded and validated when a resolver is constructed. An invalid or
unreadable catalog fails configuration; an invalid individual artifact location
is reported as a candidate rejection and resolution continues. Catalogs provide
locations, not compatibility assertions. Loading a catalog alone does not
inspect its files or verify data.

### External registration

`register` fully hashes and verifies existing outputs against the locked
specification and creates an external manifest. It does not move or modify the
data. The manifest must be a new `.json` file outside the data root, and its
parent directory must already exist. Existing destinations are never
overwritten.

By default, stdout contains only the absolute manifest path and a newline.
JSON output is the `registration_record()` object, including a catalog-ready
entry. Catalogs are never created or updated automatically; administrators
must insert the returned entry manually.

Root-level `stage.json`, `manifest.json`, and `receipt.json` are excluded from
the output inventory; nested files with those names are included. Data must
remain unchanged throughout registration. Write failures trigger manifest
rollback; if rollback fails, a partial manifest may remain and requires
inspection.

Checksums establish integrity relative to recorded values, not publisher
authenticity or proof of builder execution.

### Remaining operations

Bundles, preflight, and cleanup are not yet implemented.

Only explicit source fetching may access the network. Use `--offline` for the
CLI or `offline=True` for the Python API to prohibit network access.

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Command succeeded. |
| `2` | Invalid input, parse error, or validation failure. |
| `3` | A requested file was not found, or no acceptable installed artifact was found. |
| `4` | Artifact output or manifest verification failure. |
| `5` | Publication conflict. |
| `6` | Other input/output error. |

## Development

Development environments are managed with `pixi`. Set up the pre-commit hooks to
ensure compliance with CI standards:

```bash
pixi run pre-commit-install
```

Use pixi to check file formatting requirements:

```bash
pixi run lint
pixi run lint-fix
```

Use pixi for automated type checking and testing:

```bash
pixi run test
```
