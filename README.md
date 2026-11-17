# dbmgr

## Development

Development environments are managed with `pixi`. Set up the pre-commit hooks to
ensure compliance with CI standards:

```bash
pixi run pre-commit-install
```

Use pixi to check file formatting requirements

```bash
pixi run lint
pixi run lint-fix
```

Use pixi for automated type checking and testing

```bash
pixi run test
```
