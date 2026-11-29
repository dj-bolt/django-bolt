# Wycheproof JWS test vectors

This directory holds test data from Project Wycheproof. The data is not code.

- File: `json_web_signature_test.json` (401 tests, schema `json_web_signature_schema_v1.json`)
- Upstream: https://github.com/C2SP/wycheproof/blob/main/testvectors_v1/json_web_signature_test.json
- Upstream commit: `65ca494727a52944c204441c860b039e6786b99b` (`main` on the download date).
  The file at this commit has the same SHA-256 as the vendored copy.
- Download date: 2026-11-28
- SHA-256: `8e687a06fe8359f4ec51480f1a9f73c8faebd6f4c01b818b843b44eee54fd5d9`
- License: Apache License 2.0. `LICENSE` in this directory is the upstream license file.

The Rust test `middleware::auth::wycheproof` in `bolt-core` reads the file.
Do not edit the file. To update it, download it again and change the
commit, the date and the SHA-256 here. Then run the test and update its
list of expected deviations.
