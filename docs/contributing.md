# Contributing

```bash
git switch -c test/<short-name>            # one branch per test or change
bash ./run.sh <ID or case>                 # then write docs/results/<date>-<topic>.md
git add tests/ evidence/<new-folder> docs/
git commit -m "<what and why>"
git push -u origin test/<short-name>       # then open a pull request
```

A new test gets the next free ID in `tests/catalog.tsv`, a row in `README.md` and `docs/tests.md`, and a card in
`tests/lab-tests/demo_report.py`. CI checks that they agree.

`scripts/setup.sh` needs a SensBee checkout: `SENSBEE_SRC=/path/to/sensbee scripts/setup.sh`.
