# dbmgr

`dbmgr` validates pipeline artifact definitions and lockfiles, calculates stable
IDs for exact artifact specifications, creates staging workspaces, verifies
staged outputs, and publishes managed artifacts.

## CLI

The current CLI supports seven offline operations:

```bash
dbmgr validate-definition databases/example-source.yaml
dbmgr validate-lock databases.lock.yaml
dbmgr artifact-id resolved-source-specification.yaml
dbmgr stage --lock databases.lock.yaml --artifact "$ARTIFACT_ID" --root /work/dbmgr
dbmgr verify-stage --stage "$STAGE"
dbmgr publish --stage "$STAGE"
dbmgr verify --root /work/dbmgr --artifact "$ARTIFACT_ID" --full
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
dbmgr verify-stage --stage "$STAGE" --json
dbmgr publish --stage "$STAGE" --json
dbmgr verify --root /work/dbmgr --artifact "$ARTIFACT_ID" --full --json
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

Fetching and cleanup are not implemented yet. Failed or competing stages are
retained for inspection; remove them manually only after ensuring that no
operation is using them.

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

Managed-artifact resolution is not implemented yet.

These commands do not access the network.

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Command succeeded. |
| `2` | Invalid input, parse error, or validation failure. |
| `3` | A requested file was not found. |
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
