# Conformance fixtures

Textbook ATMS scenarios, each written fresh from its literature statement
as a JSON event log plus expected labels/nogoods. The expected outputs were
cross-checked against an independent implementation.

These files are the contract's conformance set (CONTRACT.md §8): the other
build keeps the same files, and a check that is not public
fails when the two copies differ. A scenario added or changed
here needs the same change there (CONTRIBUTING.md).

Format (one file per scenario), contract v2: nodes named by their
canonical datum, never numbered.

```json
{
  "name": "modus-tollens",
  "events": [
    {"kind": "assumption", "payload": {"datum": "p"}},
    {"kind": "node", "payload": {"datum": "q"}},
    {"kind": "justification", "payload": {"consequent": "q", "antecedents": ["p"], "informant": ""}}
  ],
  "expected": {
    "labels": {"q": [["p"]]},
    "nogoods": []
  }
}
```

Event kinds and payloads are CONTRACT.md §2's: `premise`, `assumption`,
`assumption_pair` (`datum` and its negation, `¬datum` unless
`negated_datum` names another), `node`, `justification`, `nogood`; each
payload is in the one form a store keeps (CONTRACT.md §2, "Keys").
`expected.labels` maps a node's datum to its label: a list of
environments, each a list of assumption datums sorted by the bytes of
their names, the list sorted by those lists; `expected.nogoods` is the
complete minimal nogood set, sorted the same way. A label not listed is
not checked. `description` states the scenario in one line.

`tests/test_fixtures.py` folds every `*.json` here into a record, and
through the REST batch route, and asserts the labels and nogoods;
`tests/test_mcp.py` replays them through the MCP tools. The same scenarios
as contract v1 numbered them are in `tests/v1_fixtures/`, kept as v1 logs
for the lift's tests.
