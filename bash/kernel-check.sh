#!/bin/bash
# Check if CentOS/Debian/Oracle/Ubuntu Linux needs a reboot to apply the latest kernel update
liveKernel=$(uname -r)
# vmlinuz-* (not vmlinuz*): Ubuntu also keeps vmlinuz and vmlinuz.old symlinks,
# which are newer than the images and carry no version. ls -t is what sorts
# them by time, and kernel file names hold no spaces.
# shellcheck disable=SC2010
bootKernel=$(ls -t /boot/vmlinuz-* | grep -v rescue | head -n 1 | cut -d '-' -f 2-)
if [[ "${liveKernel}" != "${bootKernel}" ]]; then
    echo "New Kernel Installed - Please reboot" >&2
    exit 1
fi
exit 0
