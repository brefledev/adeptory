# Validate a release

Run the checks from the repository root on native Linux and Windows. The test suite uses `unittest` and temporary data directories. Use a Python environment with Adeptory's declared PyYAML dependency available.

## Run the tests

Run the unit and integration tests.

```text
python -m unittest discover -s tests -v
```

The synthetic fixtures exercise package records, source attribution, library retrieval, construction readiness, native controls, request preservation, and profile delivery. Their assertions establish the cases they execute. A real model run establishes its own observed behavior.

## Measure mounted specialist overhead

Run `python -m tests.benchmark_runtime` from the repository root. The benchmark creates temporary profiles with 25 reviewed claims and libraries of 10, 100, and 250 documents, each with four entries. It times both hooks around a simulated file read and measures context preparation separately. Each measurement reports its first call and the median of 25 repeats. The timings exclude profile setup, host tool execution, downloads, and model requests.

## Run the catalog check

Run the same validator used for catalog submissions.

```text
hermes plugins validate . --install-deps
```

Resolve every failure and read every warning. Validate the exact checkout and commit that the catalog entry will pin. Keep local recordings, diagnostic traces, generated profiles, and build artifacts outside the plugin directory. The install scanner inspects files in that directory.

Inspect registration with Plugin Doctor.

```text
hermes plugins doctor . --ci
```

The manifest declares seven tools, four hooks, and two middleware registrations. Doctor and the catalog validator compare declarations with actual registration.

## Verify the native workflow

1. Install the candidate through Hermes's plugin installer in a separate test profile.
2. Open a new chat and submit a made-up specialist request once.
3. Exercise the first-use reply permission and confirm that the saved request starts the response.
4. Observe the native Tasks panel and the saved construction evidence.
5. Confirm that the generated profile installs through the public Hermes profile installer.
6. Give that profile an ordinary task and compare its result with independent expected evidence.
7. Stop a separate unfinished test build, reopen its conversation, and confirm that an explicit request resumes its saved progress.

For CLI delivery, run the returned verification command through the builder's `terminal` tool. It opens a fresh session in the target profile. Use a quoted `--query-file` path with spaces and retain the `stream-json` output. If refresh succeeds and reports `reload-pending`, check that the fresh session can discover Adeptory's tools and read its library before completing delivery.

Record the candidate commit, host version, model, input, tool results, expected result, comparison, and remaining limits. Use isolated synthetic inputs. Preserve other people's profiles, requests, and sessions.

## Prepare the catalog entry

Publish the Adeptory source release first. Then follow the [official catalog submission guide](https://hermes-agent.nousresearch.com/docs/developer-guide/plugins/catalog-submission) and pin the entry to the full 40-character release commit that passed validation. Update the listed platforms using the observed release checks. Disclose model usage, host tool access, profile storage, generated-profile installation, and the CLI actions listed in [Hermes integration](api-evidence.md).
