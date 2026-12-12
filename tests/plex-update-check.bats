#!/usr/bin/env bats
# Tests for bash/plex-update-check.sh, with tests/mocks/curl standing in for
# curl. Each test says what Plex and plex.tv answer, runs the script and
# checks its exit status: 0 up to date, 1 update available, 2 could not
# check (details on stderr).
#
# The script runs only on Linux, and reads Plex's version with GNU grep's
# -P. Where grep can't do that, as on macOS, these tests skip, except in CI.

bats_require_minimum_version 1.5.0

SCRIPT="${BATS_TEST_DIRNAME}/../bash/plex-update-check.sh"
CURRENT=1.41.3.9314-a0bfb8370
OLDER=1.41.2.9200-c6bbc1b53
DSM_ERROR='Could not read latest Plex version for Synology (DSM 7.2.2+).'

setup() {
  # The grep features the script uses: -o, -P, \K and a lookahead
  if [[ $(grep -oP 'version="\K[^"]+(?=")' <<< 'version="1"' 2>/dev/null) != 1 ]]; then
    [[ -z "${CI:-}" ]] || flunk "this grep can't run plex-update-check.sh, and CI must run these tests"
    skip "plex-update-check.sh needs GNU grep's -P; run these tests on Linux"
  fi
  export MOCK_DIR="${BATS_TEST_TMPDIR}/mock"
  mkdir -p "${MOCK_DIR}"
  export PATH="${BATS_TEST_DIRNAME}/mocks:${PATH}"
}

# What Plex answers at http://localhost:32400/identity when it runs version
# $1. Neither the XML declaration's version nor apiVersion is Plex's.
identity() {
  printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
    "<MediaContainer size=\"0\" apiVersion=\"1.1.1\" claimed=\"1\" machineIdentifier=\"0123456789abcdef\" version=\"$1\">" \
    '</MediaContainer>'
}

# plex.tv's release list, trimmed, with $1 as the latest DSM 7.2.2+ build.
# The other builds have other versions, so reading theirs fails the tests.
downloads() {
  printf '{"computer": {"Linux": {"version": "9.9.9.9999-ffffffff"}}, "nas": {"Synology (DSM 7)": {"version": "0.0.0.0000-00000000"}, "Synology (DSM 7.2.2+)": {"version": "%s"}}}\n' "$1"
}

# serve NAME BODY: curl gets BODY from NAME's URL, identity or downloads.
# A URL with nothing to serve fails like a refused connection.
serve() {
  printf '%s\n' "$2" > "${MOCK_DIR}/$1.body"
}

# serve_error NAME CODE: curl exits with CODE for NAME's URL, as curl -f
# does with 22 when the server answers with an HTTP error
serve_error() {
  printf '%s\n' "$2" > "${MOCK_DIR}/$1.exit"
}

# Runs the script, leaving its exit status in $status, its stdout in
# $output and its stderr in $stderr
run_check() {
  run --separate-stderr bash "${SCRIPT}"
}

# Fails the test, showing the script's output (if it ran) for context
flunk() {
  echo "$*"
  if [[ -n "${status:-}" ]]; then
    echo "--- plex-update-check.sh exited with ${status}; its stdout was:"
    echo "${output}"
    echo "--- and its stderr:"
    echo "${stderr}"
  fi
  return 1
}

assert_status() {
  [[ "${status}" -eq "$1" ]] || flunk "expected exit status $1, got ${status}"
}

assert_stdout() {
  [[ "${output}" == "$1" ]] || flunk "expected stdout to be:"$'\n'"$1"
}

assert_no_stdout() {
  [[ -z "${output}" ]] || flunk "expected nothing on stdout"
}

assert_stderr_contains() {
  [[ "${stderr}" == *"$1"* ]] || flunk "expected stderr to contain: $1"
}

assert_no_stderr() {
  [[ -z "${stderr}" ]] || flunk "expected nothing on stderr"
}

@test "up to date: exit 0 and no output" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads "$(downloads "${CURRENT}")"
  run_check
  assert_status 0
  assert_no_stdout
  assert_no_stderr
}

@test "update available: exit 1 and both versions" {
  serve identity "$(identity "${OLDER}")"
  serve downloads "$(downloads "${CURRENT}")"
  run_check
  assert_status 1
  assert_stdout "Update available
Installed: ${OLDER}
Latest:    ${CURRENT}"
  assert_no_stderr
}

@test "Plex isn't answering: exit 2" {
  serve downloads "$(downloads "${CURRENT}")"
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains 'Could not retrieve local Plex identity.'
}

@test "Plex's answer has no version: exit 2" {
  serve identity '<?xml version="1.0" encoding="UTF-8"?>
<MediaContainer size="0" apiVersion="1.1.1" claimed="1">
</MediaContainer>'
  serve downloads "$(downloads "${CURRENT}")"
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains 'Could not read installed Plex version from local API.'
}

@test "plex.tv answers with an HTTP error: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve_error downloads 22
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains 'Could not retrieve Plex release information.'
}

@test "plex.tv lists no DSM 7.2.2+ build: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads "{\"nas\": {\"Synology (DSM 7)\": {\"version\": \"${CURRENT}\"}}}"
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains "${DSM_ERROR}"
}

@test "the DSM 7.2.2+ build's version is null: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads '{"nas": {"Synology (DSM 7.2.2+)": {"version": null}}}'
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains "${DSM_ERROR}"
}

@test "the DSM 7.2.2+ build's version is empty: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads '{"nas": {"Synology (DSM 7.2.2+)": {"version": ""}}}'
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains "${DSM_ERROR}"
}

@test "the DSM 7.2.2+ build's version isn't a string: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads '{"nas": {"Synology (DSM 7.2.2+)": {"version": 1.41}}}'
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains "${DSM_ERROR}"
}

@test "plex.tv's answer isn't JSON: exit 2" {
  serve identity "$(identity "${CURRENT}")"
  serve downloads '<html><body>502 Bad Gateway</body></html>'
  run_check
  assert_status 2
  assert_no_stdout
  assert_stderr_contains "${DSM_ERROR}"
}
