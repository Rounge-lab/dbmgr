# dbmgr

`dbmgr` validates pipeline artifact definitions and lockfiles, calculates stable
IDs for exact artifact specifications, creates staging workspaces, and verifies
staged outputs.

## CLI

The current CLI supports five offline operations:

```bash
dbmgr validate-definition databases/example-source.yaml
dbmgr validate-lock databases.lock.yaml
dbmgr artifact-id resolved-source-specification.yaml
dbmgr stage --lock databases.lock.yaml --artifact "$ARTIFACT_ID" --root /work/dbmgr
dbmgr verify-stage --stage "$STAGE"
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

Staging beneath `.staging` establishes the intended layout, but same-filesystem
publication must still be checked when publication is implemented. Fetching,
publication, and cleanup are not implemented yet.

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

The Python implementation can construct and validate manifests containing the
exact specification and artifact ID, a sorted file inventory and content digest,
and the declared tool path. Manifests record declared specifications and
verified file checksums; they do not prove how a builder was invoked. Manifest
creation and validation do not write files.

These commands do not access the network.

### Exit codes

| Code | Meaning |
|---:|---|
| `0` | Command succeeded. |
| `2` | Invalid input, parse error, or validation failure. |
| `3` | A requested file was not found. |
| `4` | Staged-output verification failure. |
| `5` | Publication conflict. Reserved for publication operations. |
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
