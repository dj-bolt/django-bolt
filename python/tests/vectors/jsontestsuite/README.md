# JSONTestSuite parsing vectors

These files are test data for `python/tests/test_json_body_conformance.py`.
Do not edit them. Many files are malformed JSON on purpose.
Some files are not valid UTF-8.

- Upstream: https://github.com/nst/JSONTestSuite
- Commit: `1ef36fa01286573e846ac449e8683f8833c5b26a`
- Directory: `test_parsing/` (copied without changes)
- Files: 318 (95 `y_`, 188 `n_`, 35 `i_`)
- Licence: MIT, see `LICENSE` in this directory

The first letter of each file name gives the expected result:

- `y_`: a parser must accept the content.
- `n_`: a parser must reject the content.
- `i_`: a parser can accept or reject the content.

The pre-commit hooks in `.pre-commit-config.yaml` exclude this directory.
The hooks must not change the bytes of these files.
