# dbmgr

`dbmgr` manages immutable, named database builds for workflows.

It can:

- Fetch declared files and verify their expected SHA-256 checksums.
- Prepare private workspaces for caller-managed acquisition.
- Publish selected files and directories into a managed installation.
- Resolve acceptable installed versions with full integrity verification.

Workflows remain responsible for running installers, extracting archives,
building indexes, and checking tool usability. Resolution never downloads or
builds anything.

## Workflow

A build is identified by a `name` and `version`. Treat this pair as immutable:
different declarations or published contents must use a different build ID.

The usual lifecycle is:

1. Declare a build.
2. Fetch inputs or prepare a workspace.
3. Write tool-ready outputs into the workspace's `outputs` directory.
4. Publish selected outputs.
5. Resolve an installed version before analysis.

The CLI provides four commands:

```text
fetch
prepare
publish
resolve
```

All four support `--json` and `--record`. Only `fetch` performs network
acquisition.

## Declarations

Declarations may be YAML (`.yaml` or `.yml`) or JSON (`.json`).

Names and versions must pass dbmgr's path-safe identifier validation. Quote
version strings in YAML so the parser preserves their string type.

Declarations use one of two mutually exclusive acquisition forms.

### Download acquisition

```yaml
name: example-database
version: "2026-12-14"
downloads:
  - path: source/database.tar.gz
    url: https://example.org/releases/database.tar.gz
    sha256: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
```

Replace the example checksum with the expected SHA-256 of the actual file.

`downloads` must be a nonempty list. Each entry has exactly:

- `path`: a safe relative file path beneath the stage's `inputs` directory.
- `url`: an HTTP or HTTPS URL.
- `sha256`: the expected SHA-256 checksum.

Paths must be unique, and a declared file cannot be an ancestor of another
declared file. Each download declares one URL; mirror lists are not supported.

### Caller-managed acquisition

Use external acquisition when a workflow invokes a native installer or otherwise
obtains the data itself:

```yaml
name: example-database
version: "workflow-build-2026-12-14"
acquisition:
  schema_version: 1
  mode: external
```

The version is a caller-chosen immutable build ID. It is not automatically
inferred from an upstream release.

External acquisition does not support commands, URLs, credentials, or free-form
metadata in the declaration. `downloads` and `acquisition` cannot both appear.

Here, “external” describes who acquires the data. Publication still creates a
normal managed dbmgr installation; it does not register an arbitrary existing
directory.

Unknown fields are rejected. The document loader also rejects duplicate mapping
keys, non-string mapping keys, and YAML merge keys.

## Fetch inputs

```sh
dbmgr fetch \
  --definition download-database.yaml \
  --root /shared/databases \
  --json \
  --record /run/work/setup/fetch.json
```

`fetch` first checks for an installed build with the same name and version:

- A fully verified installation with the same declaration returns
  `already_exists`.
- An incompatible declaration or corrupt installation fails.
- An absent installation creates a fresh private stage and downloads inputs.

Downloaded files are placed beneath `stage/inputs`. They are transferred through
temporary files and installed at their declared paths only after checksum
verification.

Fetching does not extract archives, execute builders, or publish outputs.
Transfer resumption and reuse of an earlier failed stage are not supported.
Failed stages and successfully downloaded earlier inputs are retained.

External declarations are rejected by `fetch`; use `prepare` instead.

### Fetch result

JSON output and `fetch_record()` contain:

```json
{
  "schema_version": 1,
  "status": "staged",
  "name": "example-database",
  "version": "2026-12-14",
  "stage": "/shared/databases/.staging/generated-stage",
  "location": null
}
```

For `already_exists`, `stage` is `null` and `location` identifies the installed
build.

Without `--json`, a staged result prints the stage path. An `already_exists`
result prints no path to stdout and reports `already exists` on stderr.

## Prepare caller-managed acquisition

```sh
dbmgr prepare \
  --definition external-database.yaml \
  --root /shared/databases \
  --json \
  --record /run/work/setup/prepare.json
```

`prepare` accepts external-acquisition declarations only. Its managed root must
be absolute.

It either:

- Creates a fresh private stage with a writable `outputs` directory; or
- Reuses a fully verified installed build with the same canonical declaration.

Preparation performs no downloads and executes no commands. It does not inspect
the acquired source, determine tool usability, or resume an earlier attempt.
Repeated requests for an absent build create independent stages.

### Preparation result

```json
{
  "schema_version": 1,
  "status": "staged",
  "name": "example-database",
  "version": "workflow-build-2026-12-14",
  "declaration_id": "<lowercase SHA-256 of canonical declaration bytes>",
  "stage": "/shared/databases/.staging/generated-stage",
  "outputs": "/shared/databases/.staging/generated-stage/outputs",
  "location": null,
  "verification_level": null
}
```

`declaration_id` identifies the declaration, not the resulting output bytes.

For `already_exists`:

- `stage` and `outputs` are `null`.
- `location` identifies the installed build.
- `verification_level` is `"full"`.

A staged result has no verification level because preparation has not verified
acquired data or published outputs.

Without `--json`, preparation prints the outputs directory for `staged`, or the
installed location for `already_exists`. The latter also reports
`already exists` on stderr.

**Automated workflows should use JSON and branch on `status`. Never write into
an existing installation.**

## Build outputs

For a `staged` result, the workflow writes tool-ready files beneath `outputs`.

A generated stage contains:

```text
stage.json
inputs/
outputs/
scratch/
```

For download acquisition, the workflow can read downloaded files from `inputs`.
For external acquisition, it invokes its own installer or acquisition process.

For example, after reading `stage` and `outputs` from the preparation record:

```sh
native-tool install-database "$outputs/database"
index-builder "$outputs/database"
```

These are illustrative workflow commands, not dbmgr commands. dbmgr does not
execute them or record how they were invoked.

Keep partial builds in their stage for inspection when a caller command fails.
There is no automatic resume, adoption, or cleanup of failed attempts.

## Publish selected outputs

Select at least one file or directory beneath `outputs`:

```sh
dbmgr publish \
  --stage "$stage" \
  --directory database \
  --file build-summary.txt \
  --json \
  --record /run/work/setup/publication.json
```

Both `--file` and `--directory` may be repeated.

Selectors must be safe relative paths. Duplicate and overlapping selections are
rejected. Root-level metadata names are reserved: `stage.json`, `manifest.json`,
and `receipt.json` cannot be selected as publication output roots. Nested files
with these names may be ordinary data.

Publication:

1. Validates selected output types.
2. Copies selected outputs into a separate publication workspace.
3. Inventories regular files and directories and hashes file contents.
4. Takes the per-build advisory publication lock.
5. Installs the workspace or verifies an existing installation for reuse.

Only selected outputs are published. Inputs, scratch data, and unselected output
branches are not included.

Selected symlinks and special files are rejected, including unsafe descendants
inside selected directories. Empty selected directories are preserved.

The stage, publication workspace, and destination must share a filesystem.

### Publication result

```json
{
  "schema_version": 1,
  "status": "published",
  "name": "example-database",
  "version": "workflow-build-2026-12-14",
  "location": "/shared/databases/example-database/workflow-build-2026-12-14"
}
```

The status is:

- `published`: a new installation was created.
- `already_exists`: the existing installation was fully verified and its
  manifest matched the proposed publication.

An incompatible publication fails with a conflict. Corruption in an existing
installation is a verification failure, even if the proposed publication would
also conflict.

Successful publication removes the source stage and any unused publication
workspace. Failed publication retains validated stages and allocated workspaces
for inspection.

Cleanup can fail after publication succeeds. Diagnostics identify this condition
and retained paths; the installed build remains available.

Without `--json`, publication prints the installed location.

## Resolve before analysis

```sh
dbmgr resolve \
  --root /shared/databases \
  --name example-database \
  --version workflow-build-2026-12-14 \
  --path database \
  --json \
  --record /run/work/setup/resolution.json
```

Repeat `--version` to express acceptable versions in preference order:

```sh
dbmgr resolve \
  --root /shared/databases \
  --name example-database \
  --version preferred-build \
  --version fallback-build \
  --path database
```

Resolution searches one managed root. Versions are exact identifiers, not
semantic-version ranges, and are considered in the supplied order.

Missing versions can be bypassed. A corrupt preferred installation causes
verification failure rather than silently falling back to another version.

Resolution fully verifies the installed manifest and inventory. It is read-only
and offline, and never acquires, builds, repairs, or publishes data.

`--path` selects a relative path within the verified installation. Omit it to
return the installation directory. The workflow is responsible for knowing
which path its analysis tool needs.

### Resolution result

```json
{
  "schema_version": 1,
  "name": "example-database",
  "version": "workflow-build-2026-12-14",
  "location": "/shared/databases/example-database/workflow-build-2026-12-14",
  "path": "/shared/databases/example-database/workflow-build-2026-12-14/database",
  "verification_level": "full"
}
```

Without `--json`, resolution prints `path`.

Supply the resolved path to analysis tools as read-only. Do not pass an
unpublished stage to analysis or modify a published installation.

## Result records

All commands accept an optional `--record` destination. The record contains the
same payload emitted with `--json`.

Record writing is atomic and no-clobber:

- The parent directory must already exist.
- The destination must be fresh.
- Records must be outside the managed database root.
- Fetch and preparation records cannot overwrite their definition file.

Use job-local paths such as `/run/work/setup/prepare.json`; create their parent
directories before running dbmgr.

Record-writing failure is an error even when the underlying operation has
already succeeded. In particular:

- Fetch or preparation can leave a valid retained stage.
- Publication can leave a successfully installed build.

Inspect stderr before retrying. Do not assume an error exit means that no
filesystem changes occurred.

## Python API

The Python API exposes the same lifecycle:

```python
from pathlib import Path

from dbmgr import Resolver, prepare, publish_stage
from dbmgr.loading import load_definition

root = Path("/shared/databases")
definition = load_definition("external-database.yaml")
prepared = prepare(definition, root)

if prepared.status == "staged":
    assert prepared.stage is not None
    assert prepared.outputs is not None

    # The caller runs its installer and builder here, writing into:
    # prepared.outputs / "database"

    published = publish_stage(
        prepared.stage,
        directories=("database",),
    )
    print(published.status)

resolved = Resolver(root).resolve(
    "example-database",
    ["workflow-build-2026-12-14"],
    "database",
)
print(resolved.path)
```

For download acquisition:

```python
from dbmgr import fetch
from dbmgr.fetching import fetch_record
from dbmgr.loading import load_definition

result = fetch(
    load_definition("download-database.yaml"),
    "/shared/databases",
)
print(fetch_record(result))
```

Record helpers return JSON-compatible dictionaries:

- `dbmgr.fetching.fetch_record`
- `dbmgr.preparation.preparation_record`
- `dbmgr.publication.publication_record`
- `dbmgr.resolution.resolution_record`

## Managed layout and compatibility

Published builds use:

```text
<root>/
  .locks/
  .staging/
  <name>/
    <version>/
      manifest.json
      <selected outputs>
```

Stage metadata and published manifests use schema version `2`. Command result
records use schema version `1`; these are separate formats.

External acquisition expands the declarations accepted inside schema-2
metadata and manifests without changing their field layouts. Older dbmgr
versions that lack this extension reject external declarations.

Existing download declaration canonical bytes are unchanged.

## Integrity and trust boundaries

Full verification establishes integrity against the published inventory. It
does **not** establish:

- Publisher authenticity.
- How an installer or builder was invoked.
- Tool usability or runtime compatibility.
- Scientific suitability.
- Independent checksum authentication of caller-managed acquisition.

Download checksums establish integrity relative to the expected declaration
values, not the authenticity of those values.

A caller-managed build ID does not make a mutable upstream source reproducible.
Workflows must define appropriate acquisition, validation, and provenance
policies outside dbmgr.

Verification and publication are not race-free snapshots. Callers must prevent
concurrent changes to stages and installed data throughout these operations.
Published builds must remain unchanged afterward.

Publication uses permanent per-build advisory lock files. Locks coordinate
cooperating publishers only. Administrators must verify locking semantics on
their shared filesystem and configure ownership, permissions, and quotas.

Administrators must also prevent uncoordinated namespace changes: portable
`os.rename` is not universally a no-replace operation. dbmgr does not enforce
filesystem-level immutability.

## Exit codes

| Code | Meaning |
|---:|---|
| `0` | Command succeeded. |
| `2` | Invalid input, parsing failure, or declaration/configuration validation failure. |
| `3` | Requested publication or resolution data was not found, or no acceptable installation was found. |
| `4` | Output or installed-manifest integrity verification failed. |
| `5` | Publication or preparation compatibility conflict. |
| `6` | Other I/O failure, including acquisition, record writing, or cleanup failure. |

Missing definition files for `fetch` and `prepare` are reported as input I/O
failures (`6`).

Diagnostics go to stderr. With `--json`, successful results go to stdout;
command failures do not emit a success payload.

## Scope

The current CLI does not provide lockfiles, site catalogs, arbitrary-directory
registration, offline fetch mode, mirror lists, archive extraction, command
execution, build resumption, or automatic garbage collection.

The former stage-based fetch API and commands such as `stage`, `verify-stage`,
`verify`, `register`, and `explain` are not part of the current CLI.

## Development

Development environments are managed with Pixi.

Install pre-commit hooks:

```sh
pixi run pre-commit-install
```

Check or fix lint and formatting:

```sh
pixi run lint
pixi run lint-fix
```

Run type checking and tests:

```sh
pixi run typecheck
pixi run pytest
```

Run the project's aggregate checks:

```sh
pixi run test
```
