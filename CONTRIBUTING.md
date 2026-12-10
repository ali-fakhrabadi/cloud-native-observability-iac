# Contributing

Issues and pull requests are welcome. Please keep changes focused, include tests, and say in
the pull request what you changed and how you checked it.

Security problems: please do not open a public issue. Use **Security → Report a
vulnerability** on GitHub instead.

## Development setup

Start the stack as described in [Quick start](README.md#quick-start), then run the same
checks as CI:

```bash
make ci      # lint, config validation, alert rule tests, Terraform checks
make smoke   # end-to-end test against the running stack
```

`make help` lists every target, including the Ansible Molecule tests.

## Conventions

- Every alert needs a runbook and a rule unit test (`make test-rules`).
- Dashboards are generated: edit `tools/dashboards/build.py`, not the JSON, then run
  `make dashboards`. `make check-dashboards` runs every panel query against the live stack.
- Tool dependencies are locked with hashes: edit the `.in` files, then run `make lock`.
