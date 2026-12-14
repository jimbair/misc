[![ShellCheck](https://github.com/jimbair/misc/actions/workflows/shellcheck.yml/badge.svg)](https://github.com/jimbair/misc/actions/workflows/shellcheck.yml) [![Tests](https://github.com/jimbair/misc/actions/workflows/tests.yml/badge.svg)](https://github.com/jimbair/misc/actions/workflows/tests.yml) [![Dependabot Updates](https://github.com/jimbair/misc/actions/workflows/dependabot/dependabot-updates/badge.svg)](https://github.com/jimbair/misc/actions/workflows/dependabot/dependabot-updates)

This is a collection of various scripts or functions I've written that don't have any specific project tied to them. Either way, they're still helpful/useful in some capacity. If anything, maybe some example code for someone to check out. Everything in here is distributed with the GPL v2 license (read the COPYING file).

Enjoy!

## Tests

GitHub Actions runs ShellCheck on `bash/` and the bats tests, unit tests for the Python scripts in `python/`, and [bats](https://github.com/bats-core/bats-core) tests for `bash/plex-update-check.sh`, with a fake `curl` standing in for Plex and plex.tv. To run the tests yourself, from the top of the repo:

```sh
python3 -m unittest discover --start-directory tests
bats tests/
```

The bats tests need GNU grep, as the script does, so they skip on macOS. CI runs them on Ubuntu, and on AlmaLinux 8, whose bash 4.4 matches our Synology's.
