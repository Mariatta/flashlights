---
title: Working on the code
description: Running the tests and the linters on your own copy of Flashlights
---

# Working on the code

Flashlights is published for use and study, and does not take code
contributions. Bug reports and ideas are welcome as
[issues](https://github.com/mariatta/flashlights/issues); report security
problems privately, as `SECURITY.md` in the repository describes.

You are free to run and change your own copy under the licence: the GNU
AGPL version 3, with an additional permission to run a modified copy for
your own organisation's events without publishing the changes. See
`LICENSE` in the repository.

## Setup

To start working with the code, refer to the [setup guide](/developer/setup/).

## Running Tests

Tests are run using [pytest](https://docs.pytest.org/en/latest/).

To run the tests:

```bash
make test
```

## Test coverage

Flashlights keeps 100% test coverage. The coverage report is generated after
running the tests, and can be viewed in the `htmlcov` directory.

## Signed links in tests

A signed link or token (an invitation link, a calendar feed, a program
preview) carries the second it was made in. In the test suite, each one is
stamped a second later than the last, starting a second ahead of the clock,
so a test that signs a value of its own
and expects it to equal the one the code made fails every time, not only when
the clock happens to tick between the two. Read the value from the page, the
email or the response context. Where a test needs the two to match, hold the
signer's clock still for that test by setting
`django.core.signing.TimestampSigner.timestamp` with `monkeypatch`.

A stamp ahead of the clock is never expired. To test an expired link, hold
the signer's clock at a past second the same way. A small negative maximum
age only expires the first signature of a test, so it stops working as soon
as anything signs before it.

## Code style and linting

Run `make reformat` and `make check` before committing. CI runs the same
checks.
