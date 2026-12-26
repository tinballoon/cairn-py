# The conformance scenarios as contract v1 numbered them

The fifteen scenarios of `tests/fixtures/` as they stood under contract v1:
nodes numbered from 0 in order of creation, payloads and expected labels by
those numbers. Contract v2 translated `tests/fixtures/` to names;
these are kept unchanged as contract v1 logs, which the lift
(`test_lift`, `test_migration`) and the order-independence tests read as
input. They are not the conformance set.
