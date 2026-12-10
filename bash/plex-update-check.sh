#!/bin/bash
# Report Plex Media Server updates for this Synology NAS.
#
# Exit status: 0 up to date, 1 update available, 2 could not check
# (details on stderr), so an outage is never mistaken for an update.

DSM_RELEASE='Synology (DSM 7.2.2+)'

# Read the installed version from the running Plex server.
if ! INSTALLED_XML=$(curl -fsS --connect-timeout 5 --max-time 15 \
  "http://localhost:32400/identity"); then
  echo "Could not retrieve local Plex identity." >&2
  exit 2
fi

if ! INSTALLED=$(grep -oP '<MediaContainer\b[^>]*[[:space:]]version="\K[^"]+(?=")' \
  <<< "${INSTALLED_XML}"); then
  echo "Could not read installed Plex version from local API." >&2
  exit 2
fi

# Fetch Plex's public release metadata.
if ! API_JSON=$(curl -fsS --connect-timeout 5 --max-time 15 \
  "https://plex.tv/api/downloads/5.json"); then
  echo "Could not retrieve Plex release information." >&2
  exit 2
fi

if ! LATEST=$(jq -er --arg release "${DSM_RELEASE}" \
  '.nas[$release].version | strings' <<< "${API_JSON}") ||
  [[ -z "${LATEST}" ]]; then
  echo "Could not read latest Plex version for ${DSM_RELEASE}." >&2
  exit 2
fi

if [[ "${INSTALLED}" != "${LATEST}" ]]; then
  echo "Update available"
  echo "Installed: ${INSTALLED}"
  echo "Latest:    ${LATEST}"
  exit 1
fi

exit 0
