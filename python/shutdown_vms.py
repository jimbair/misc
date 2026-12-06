#!/usr/bin/env python3
"""Graceful KVM Virtual Machine Shutdown Script

Helps with patching the hypervisor when the automatic reboot handling acts
a bit funny. Asks all running VMs to shut down, then displays a live
per-VM status table (state + elapsed time) until everything is off or the
timeout is reached. Only VMs that were running when the script started are
waited on; VMs started on the host during the wait do not keep it waiting,
though the final check below still refuses success while they are up.

Every virsh call names its connection: $LIBVIRT_DEFAULT_URI when set, else
qemu:///system. Plain `virsh` run without root connects to the per-user
qemu:///session instead, which would make a host full of running VMs look
empty.

If any VM is paused, suspended or otherwise alive but not running at
startup, the script lists it and exits 1 before sending any shutdown
signal: such a guest cannot act on one, and patching the hypervisor would
kill it uncleanly.

Before reporting success, the script re-checks the host's full domain
inventory: if any tracked VM is running again, or cannot be confirmed shut
off (e.g. it is paused or suspended), or a VM that was not running at
startup is up now, it reports the VM and exits 1 so the hypervisor is not
patched over a live guest. A transient VM counts as shut off once it no
longer exists, since that is what a clean shutdown does to it.

Transient `virsh list` failures while waiting are tolerated (the script
gives up at MAX_CONSECUTIVE_POLL_FAILURES in a row) so one libvirt hiccup
does not abort an otherwise healthy shutdown.

On terminals too narrow or short for the in-place status block, the
display degrades to append-style output (one block per state change)
instead of corrupting the screen.

Requires Python 3.7+.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass
from enum import Enum

# Maximum time (in seconds) to wait for all VMs to power off, counted from
# when the last shutdown signal has been sent.
TIMEOUT_SECONDS = 300.0
CHECK_INTERVAL_SECONDS = 1.0

# How often the on-screen display refreshes, independent of how often we
# actually poll `virsh` for state. This is what makes elapsed-time counters
# feel real-time instead of jumping only when a VM's state changes.
DISPLAY_REFRESH_SECONDS = 1.0

# How long to wait for a single `virsh list` before giving up, so a wedged
# libvirt daemon cannot hang this script forever.
VIRSH_TIMEOUT_SECONDS = 10.0

# How long to wait for a single `virsh shutdown`. When a VM's guest agent is
# running, libvirt sends the request through it; the agent never confirms
# success, so libvirt waits until the guest powers off or the agent goes
# away, for up to 65s (5s to reach the agent, 60s for the shutdown) before
# falling back to ACPI. A call still running past this limit almost
# certainly means libvirt itself is stuck.
SHUTDOWN_TIMEOUT_SECONDS = 90.0

# The script gives up when this many `virsh list` polls in a row fail
# inside the wait loop. One blip (e.g. "Failed to connect to the hypervisor")
# should not kill a five-minute operation; a persistent outage should.
MAX_CONSECUTIVE_POLL_FAILURES = 3

# libvirt connection used when $LIBVIRT_DEFAULT_URI is not set. Named
# explicitly because plain `virsh` run without root talks to the per-user
# qemu:///session, where the host's VMs are invisible.
DEFAULT_LIBVIRT_URI = "qemu:///system"

# Status-table geometry. The name column shrinks to fit the terminal; if
# even the minimum does not fit (or the block would exceed the terminal
# height), the display falls back to append-style output.
NAME_WIDTH_MAX = 30
MIN_NAME_WIDTH = 12
STATE_WIDTH = 20
ELAPSED_WIDTH = 7  # headroom past 999.9s without wrapping the line
ELAPSED_SUFFIX = "s elapsed"
# Leading indent + separator + state column + separator + elapsed field
# + suffix, i.e. everything on a status line except the name itself.
FIXED_LINE_OVERHEAD = 1 + 1 + STATE_WIDTH + 1 + ELAPSED_WIDTH + len(ELAPSED_SUFFIX)

# ANSI color codes for the live status display
COLOR_RESET = "\033[0m"
COLOR_YELLOW = "\033[33m"   # in progress / waiting
COLOR_GREEN = "\033[32m"    # success / off
COLOR_RED = "\033[31m"      # timed out / failure / needs attention
COLOR_GRAY = "\033[90m"     # idle / not yet started
COLOR_MAGENTA = "\033[35m"  # paused/suspended (distinct from TIMED_OUT's red)


def tty_enabled() -> bool:
    """True when stdout is an interactive terminal (colors/cursor moves OK)."""
    return sys.stdout.isatty()


def colorize(text: str, color: str) -> str:
    """Wrap text in an ANSI color code, resetting after. Returns plain text
    when stdout is not a TTY so piped/log output stays clean."""
    if not tty_enabled():
        return text
    return f"{color}{text}{COLOR_RESET}"


def eprint(*args: object) -> None:
    """print() to stderr, where ERROR/WARNING messages go. The one exception
    is a poll warning while the status table is drawn in place: it is shown
    inside the table instead."""
    print(*args, file=sys.stderr)


class VMState(Enum):
    """Tracked lifecycle states for a VM during shutdown."""

    RUNNING = "running"
    SHUTDOWN_SENT = "shutdown signal sent"
    OFF = "off"
    SUSPENDED = "paused/suspended"  # left `running` without powering off
    TIMED_OUT = "timed out"


class SignalResult(Enum):
    """Outcome of a shutdown request for a single VM."""

    SENT = "sent"
    ALREADY_OFF = "already off"
    FAILED = "failed"
    NO_ANSWER = "no answer"  # virsh outlasted SHUTDOWN_TIMEOUT_SECONDS


@dataclass(frozen=True)
class Inventory:
    """One look at the host's domains (see poll_domain_states())."""

    running: frozenset[str]
    shutoff: frozenset[str]
    present: frozenset[str]  # every domain on the host, in any state

    def alive(self) -> set[str]:
        """Domains that exist and are not shut off: running, paused,
        suspended, crashed..."""
        return set(self.running) | (self.present - self.shutoff)


@dataclass
class VM:
    """Tracks shutdown progress for a single virtual machine."""

    name: str
    state: VMState = VMState.RUNNING
    shutdown_sent_at: float | None = None
    stopped_at: float | None = None
    # A transient domain is never listed as shut off: powering off makes it
    # cease to exist, so for it, vanishing is the confirmation.
    transient: bool = False

    def confirmed_off(self, inventory: Inventory) -> bool:
        """True when `inventory` shows this VM powered off."""
        if self.name in inventory.shutoff:
            return True
        return self.transient and self.name not in inventory.present

    def elapsed(self, now: float) -> float:
        """Seconds from the shutdown signal until the VM stopped (or until
        `now`, while it has not), or 0 if no signal was sent."""
        if self.shutdown_sent_at is None:
            return 0.0
        end = self.stopped_at if self.stopped_at is not None else now
        return end - self.shutdown_sent_at

    def state_color(self) -> str:
        """ANSI color appropriate for this VM's current state."""
        return {
            VMState.RUNNING: COLOR_GRAY,
            VMState.SHUTDOWN_SENT: COLOR_YELLOW,
            VMState.OFF: COLOR_GREEN,
            VMState.SUSPENDED: COLOR_MAGENTA,
            VMState.TIMED_OUT: COLOR_RED,
        }[self.state]

    def status_line(self, now: float, name_width: int = NAME_WIDTH_MAX) -> str:
        """Single-line status for the live display. Callers that don't know
        the terminal geometry get the maximum name column."""
        elapsed = self.elapsed(now)
        state_text = colorize(f"{self.state.value:<{STATE_WIDTH}}", self.state_color())
        name = self.name
        if len(name) > name_width:
            name = name[: name_width - 1] + "…"  # keep the status columns aligned
        return (
            f" {name:<{name_width}} {state_text} {elapsed:{ELAPSED_WIDTH}.1f}{ELAPSED_SUFFIX}"
        )


def libvirt_uri() -> str:
    """The libvirt connection to manage: $LIBVIRT_DEFAULT_URI when set (the
    same override virsh itself honors), else DEFAULT_LIBVIRT_URI."""
    return os.environ.get("LIBVIRT_DEFAULT_URI") or DEFAULT_LIBVIRT_URI


def virsh_cmd(*args: str) -> list[str]:
    """argv for a virsh call against libvirt_uri()."""
    return ["virsh", "--connect", libvirt_uri(), *args]


def _virsh_list_names(flag: str) -> list[str]:
    """Run `virsh list <flag> --name` and return the non-empty lines.

    Raises whatever subprocess.run raises (FileNotFoundError,
    subprocess.TimeoutExpired, subprocess.CalledProcessError, OSError);
    callers decide how to report failures.
    """
    result = subprocess.run(
        virsh_cmd("list", flag, "--name"),
        capture_output=True,
        text=True,
        check=True,
        timeout=VIRSH_TIMEOUT_SECONDS,
    )
    return [line for line in result.stdout.splitlines() if line.strip()]


def get_running_vms() -> list[str]:
    """Return the names of all currently running VMs."""
    return _virsh_list_names("--state-running")


def get_stuck_vms() -> list[str]:
    """Return VMs that are alive but not running: paused, pmsuspended,
    crashed, mid-transition. `virsh shutdown` cannot act on them.

    Queried as two lists rather than one combined filter so the result
    does not depend on how virsh combines state flags.
    """
    names = _virsh_list_names("--state-paused") + _virsh_list_names("--state-other")
    return list(dict.fromkeys(names))  # drop duplicates, keep virsh's order


def get_transient_vms() -> set[str]:
    """Return the names of transient domains (running, with no persistent
    definition)."""
    return set(_virsh_list_names("--transient"))


def poll_domain_states() -> Inventory:
    """Return the host's current domain inventory.

    Polling the full domain inventory (rather than treating "absent from
    the running list" as off) is what lets the script distinguish a guest
    that powered off from one that is merely paused or suspended. The
    running list is read first, so a guest that powers off between the
    calls shows as off in the later lists, and one that starts between
    them shows as neither running nor off, which fails safe.
    """
    running = frozenset(_virsh_list_names("--state-running"))
    shutoff = frozenset(_virsh_list_names("--state-shutoff"))
    present = frozenset(_virsh_list_names("--all"))
    return Inventory(running=running, shutoff=shutoff, present=present)


def describe_virsh_failure(exc: BaseException) -> tuple[str, bool]:
    """Map a failed `virsh list` call to (detail, is_fatal). The detail
    carries no ERROR/WARNING prefix; callers add the one that fits their
    context.

    Fatal means retrying cannot help (the binary is missing or not
    executable); everything else is worth tolerating briefly.
    """
    if isinstance(exc, FileNotFoundError):
        return ("'virsh' was not found on this system.", True)
    if isinstance(exc, PermissionError):
        return (f"'virsh' is not executable: {exc}", True)
    if isinstance(exc, subprocess.TimeoutExpired):
        return (
            f"'virsh list' timed out after {VIRSH_TIMEOUT_SECONDS:g}s "
            "(is the libvirt daemon hung?)",
            False,
        )
    if isinstance(exc, subprocess.CalledProcessError):
        detail = (exc.stderr or "").strip() or str(exc)
        return (f"Failed to query VM states: {detail}", False)
    if isinstance(exc, OSError):
        return (f"Failed to run 'virsh': {exc}", False)
    return (f"'virsh list' failed: {exc}", False)


def send_shutdown(vm: VM) -> SignalResult:
    """Ask a single VM to shut down and report the outcome. libvirt picks
    the method: the guest agent when one is running, else ACPI.

    Diagnostics are printed directly; the return value tells the caller how
    to track this VM.
    """
    try:
        result = subprocess.run(
            # "--" ends option parsing: virsh reads any argument starting
            # with "--" as an option, and libvirt allows VM names like that.
            virsh_cmd("shutdown", "--", vm.name),
            capture_output=True,
            text=True,
            timeout=SHUTDOWN_TIMEOUT_SECONDS,
        )
    except OSError as exc:  # missing or unrunnable virsh binary
        eprint(f"WARNING: Could not run 'virsh' ({exc}); cannot shut down {vm.name}.")
        return SignalResult.FAILED
    except subprocess.TimeoutExpired:
        eprint(
            f"WARNING: 'virsh shutdown {vm.name}' timed out after "
            f"{SHUTDOWN_TIMEOUT_SECONDS:g}s."
        )
        return SignalResult.NO_ANSWER

    if result.returncode == 0:
        return SignalResult.SENT

    stderr = (result.stderr or "").strip()

    # The guest may have powered off between the initial list and now.
    # Match on actual state rather than libvirt's (possibly localized)
    # error text: re-query and trust the answer, not the phrasing.
    try:
        if vm.confirmed_off(poll_domain_states()):
            print(f"NOTE: {vm.name} is already off; no shutdown signal needed.")
            return SignalResult.ALREADY_OFF
    except (OSError, subprocess.SubprocessError):
        pass  # fall through and report the original failure

    eprint(
        f"WARNING: 'virsh shutdown {vm.name}' failed: "
        f"{stderr or f'exit status {result.returncode}'}"
    )
    return SignalResult.FAILED


def render_lines(
    vms: list[VM],
    now: float,
    elapsed_total: float,
    name_width: int,
    notice: str | None,
) -> list[str]:
    """Build the status block as a list of logical lines."""
    total_width = name_width + FIXED_LINE_OVERHEAD
    lines = [
        f"Waiting for VMs to power off (timeout: {TIMEOUT_SECONDS:g}s)...",
        f"Total elapsed: {elapsed_total:{ELAPSED_WIDTH}.1f}s",
        "",
    ]
    if notice:
        lines.append(notice[:total_width])
    lines.extend(vm.status_line(now, name_width) for vm in vms)
    return lines


def visible_length(text: str) -> int:
    """Length of `text` excluding ANSI escape sequences."""
    result = 0
    in_escape = False
    for char in text:
        if char == "\033":
            in_escape = True
            continue
        if in_escape:
            if char == "m":
                in_escape = False
            continue
        result += 1
    return result


def pad_visible(text: str, width: int) -> str:
    """Right-pad `text` to `width` visible characters, ignoring ANSI codes
    when measuring length so colored text aligns the same as plain text."""
    padding = max(0, width - visible_length(text))
    return text + (" " * padding)


def move_cursor_up(num_lines: int) -> None:
    """Move the terminal cursor up to redraw the status block in place.
    No-op when stdout is not a TTY (piped output)."""
    if num_lines > 0 and tty_enabled():
        sys.stdout.write(f"\033[{num_lines}A")


def paint_in_place(
    lines: list[str], previous_lines: int, width: int
) -> int:
    """Redraw the status block over the previously drawn one and return the
    number of terminal rows it now occupies (including blank rows kept
    cleared so a shrinking block does not leave stale lines behind)."""
    move_cursor_up(previous_lines)
    out = [pad_visible(line, width) for line in lines]
    clear_extra = max(0, previous_lines - len(out))
    # Re-pad any rows the old block occupied but the new one does not, so
    # nothing stale survives a smaller render.
    out.extend(" " * width for _ in range(clear_extra))
    sys.stdout.write("\n".join(out) + "\n")
    sys.stdout.flush()
    return len(out)


def fitting_name_width(columns: int) -> int | None:
    """Largest status-table name column that fits in `columns`, or None if
    even the minimum does not (caller should degrade to append output)."""
    available = columns - FIXED_LINE_OVERHEAD
    if available < MIN_NAME_WIDTH:
        return None
    return min(NAME_WIDTH_MAX, available)


def update_states(vms: list[VM], inventory: Inventory, now: float) -> None:
    """Advance tracked VMs' states from one full domain inventory.

    Only guests confirmed off (listed as shut off, or transient and gone)
    count as OFF. A tracked guest that is neither running nor confirmed off
    (paused, pmsuspended, crashed...) is surfaced as SUSPENDED instead of
    being silently celebrated as off.
    """
    for vm in vms:
        if vm.state is VMState.OFF:
            continue
        if vm.confirmed_off(inventory):
            vm.state = VMState.OFF
            vm.stopped_at = now
        elif vm.name in inventory.running:
            # e.g. resumed after being suspended; back to ordinary waiting.
            if vm.state is VMState.SUSPENDED:
                vm.state = VMState.SHUTDOWN_SENT
        elif vm.state is VMState.SHUTDOWN_SENT:
            vm.state = VMState.SUSPENDED


def build_parser() -> argparse.ArgumentParser:
    """Command-line parser: -h/--help is the only option. Parsing also
    rejects any other argument instead of ignoring it, so
    `shutdown_vms.py web01` fails rather than shutting down every VM."""
    description = textwrap.dedent(f"""\
        Gracefully shut down every running KVM virtual machine, e.g. before
        patching the hypervisor.

        Sends a shutdown signal to each running VM (through its guest agent
        if one is running, else ACPI), then shows a live status table until
        all of them have powered off or {TIMEOUT_SECONDS:g}s have passed.
        It exits 0 only when every VM on the host is confirmed shut off, so
        the exit status can gate the patch. If any VM is paused or suspended,
        nothing is shut down: such a guest cannot act on the signal, so
        resume it or force it off first.""")
    epilog = textwrap.dedent(f"""\
        environment:
          LIBVIRT_DEFAULT_URI  libvirt connection to manage (default: {DEFAULT_LIBVIRT_URI})

        exit status:
          0    every VM is shut off
          1    some VM is not confirmed shut off, or virsh failed (details on stderr)
          2    invalid command-line arguments
          130  interrupted (Ctrl-C); VMs already signalled keep shutting down""")
    return argparse.ArgumentParser(
        description=description,
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )


def main(argv: list[str] | None = None) -> int:
    # Exits here for -h/--help (0) or a stray argument (2), before any virsh call.
    build_parser().parse_args(argv)

    # When piped, stdout (and, before Python 3.9, stderr) would otherwise be
    # block-buffered and the two would interleave out of order in
    # redirected logs.
    for stream in (sys.stdout, sys.stderr):
        if not stream.isatty() and hasattr(stream, "reconfigure"):
            stream.reconfigure(line_buffering=True)

    print(f"Checking for running Virtual Machines on {libvirt_uri()}...")

    signals_sent = 0

    try:
        try:
            running_names = get_running_vms()
            stuck_names = get_stuck_vms()
            transient_names = get_transient_vms()
        except Exception as exc:  # noqa: BLE001 - mapped below
            detail, _fatal = describe_virsh_failure(exc)
            eprint(f"ERROR: {detail}")
            return 1

        if stuck_names:
            # A guest that is alive but not running cannot act on a shutdown
            # signal, and patching the hypervisor would kill it uncleanly.
            # Stop before touching anything so it can be dealt with first.
            eprint(
                "ERROR: The following VMs are paused, suspended or otherwise "
                "not running, so they cannot act on a shutdown signal:"
            )
            for name in stuck_names:
                eprint(f"    {name}")
            eprint()
            eprint(
                "No shutdown signals were sent. Check each with 'virsh domstate "
                "<vm_name> --reason', then resume it ('virsh resume <vm_name>', "
                "or 'virsh dompmwakeup <vm_name>' if pmsuspended) or force it "
                "off ('virsh destroy <vm_name>'), and re-run this script."
            )
            return 1

        if not running_names:
            print("No running VMs found.")
            return 0

        vms = [
            VM(name=name, transient=name in transient_names)
            for name in running_names
        ]

        print("Initiating graceful shutdown for the following VMs:")
        for vm in vms:
            print(f"    {vm.name}")
        print("----------------------------------------------------")

        failed: list[str] = []
        not_signalled: list[str] = []
        for index, vm in enumerate(vms):
            print(f"Sending shutdown signal to: {vm.name}")
            # Stamped before the call: a guest agent gets the request near the
            # start of a call that can then block for a minute.
            sent_at = time.monotonic()
            outcome = send_shutdown(vm)
            if outcome is SignalResult.SENT:
                vm.state = VMState.SHUTDOWN_SENT
                vm.shutdown_sent_at = sent_at
                signals_sent += 1
            elif outcome is SignalResult.ALREADY_OFF:
                # It powered off between the initial list and now.
                vm.state = VMState.OFF
                vm.stopped_at = time.monotonic()
            else:
                failed.append(vm.name)
                if outcome is SignalResult.NO_ANSWER:
                    # libvirt outlasted its own limits, so it is most likely
                    # stuck: stop here rather than wait that long again for
                    # every remaining VM.
                    not_signalled = [other.name for other in vms[index + 1:]]
                    break

        if failed:
            # These VMs were never asked to shut down (or, after a timeout, may
            # not have been), so waiting them out would only produce a
            # misleading "timed out" result; the VMs that did get the signal
            # keep shutting down in the background.
            print("----------------------------------------------------")
            eprint("ERROR: The following VMs could not be shut down gracefully:")
            for name in failed:
                eprint(f"    {name}")
            if not_signalled:
                eprint(
                    "ERROR: Gave up after 'virsh shutdown' timed out; these VMs "
                    "were not sent a shutdown signal:"
                )
                for name in not_signalled:
                    eprint(f"    {name}")
            eprint("Check them with 'virsh list' / 'virsh console <vm_name>'.")
            return 1
        print("----------------------------------------------------")

        # Start the clock only once every request is out: with guest agents,
        # sending them can take a while, and that time must not come out of
        # the last VMs' share of the timeout.
        shutdown_time = time.monotonic()

        # Render the initial status block, then redraw it in place every
        # DISPLAY_REFRESH_SECONDS so the elapsed-time counters keep ticking
        # between state changes. `virsh` is re-polled whenever at least
        # CHECK_INTERVAL_SECONDS have passed since the last successful poll.
        #
        # Only the VMs we are tracking decide when the wait ends: unrelated VMs
        # that start on the host during the wait do not keep it waiting, though
        # the final check below still refuses success while they are up.
        #
        # If the terminal is too narrow or short for the in-place block (or
        # stdout is not a TTY), fall back to append-style output: a fresh block
        # is printed only when a VM's state changes, keeping logs clean and
        # narrow screens uncorrupted.
        rendered_lines = 0
        repaint_ok = tty_enabled()
        in_place_used = False
        previous_signature: tuple | None = None
        notice: str | None = None
        consecutive_poll_failures = 0
        suspended_before: list[str] = []
        last_poll = float("-inf")  # poll on the first pass

        while True:
            now = time.monotonic()
            elapsed_total = now - shutdown_time

            if now - last_poll >= CHECK_INTERVAL_SECONDS:
                try:
                    inventory = poll_domain_states()
                except Exception as exc:  # noqa: BLE001 - mapped below
                    detail, fatal = describe_virsh_failure(exc)
                    if fatal:
                        eprint(f"ERROR: {detail}")
                        return 1
                    consecutive_poll_failures += 1
                    notice = (
                        f"WARNING (poll {consecutive_poll_failures}/"
                        f"{MAX_CONSECUTIVE_POLL_FAILURES}): {detail}"
                    )
                    if not (repaint_ok and in_place_used):
                        eprint(f"WARNING: {detail}")
                    if consecutive_poll_failures >= MAX_CONSECUTIVE_POLL_FAILURES:
                        eprint(
                            f"ERROR: 'virsh list' failed "
                            f"{consecutive_poll_failures} times in a row; giving up."
                        )
                        return 1
                else:
                    consecutive_poll_failures = 0
                    notice = None
                    last_poll = now
                    update_states(vms, inventory, now)

            term = shutil.get_terminal_size()
            name_width = fitting_name_width(term.columns)
            lines = render_lines(
                vms,
                now,
                elapsed_total,
                name_width if name_width is not None else MIN_NAME_WIDTH,
                notice,
            )
            signature = tuple(vm.state for vm in vms)

            # +1: leave room so the trailing newline cannot scroll the screen.
            can_paint_in_place = (
                repaint_ok
                and name_width is not None
                and len(lines) + 1 <= term.lines
            )

            if can_paint_in_place:
                in_place_used = True
                rendered_lines = paint_in_place(
                    lines,
                    rendered_lines,
                    name_width + FIXED_LINE_OVERHEAD,
                )
            else:
                # Degraded mode. Once in-place painting has been used, stay here
                # for the rest of the run: after a resize, repainting over the
                # old block could corrupt the scrollback. (Until then, a window
                # that grows large enough switches to painting a fresh block.)
                repaint_ok = repaint_ok and not in_place_used
                if signature != previous_signature:
                    for line in lines:
                        print(line.rstrip())
                    previous_signature = signature
                rendered_lines = 0

            if all(vm.state is VMState.OFF for vm in vms):
                break

            if elapsed_total >= TIMEOUT_SECONDS:
                # One final confirmation poll so a VM that stopped in the gap
                # between the last poll and the deadline is not reported as
                # having failed.
                final_poll_warning = None
                try:
                    update_states(vms, poll_domain_states(), now)
                except Exception as exc:  # noqa: BLE001 - mapped below
                    detail, _fatal = describe_virsh_failure(exc)
                    final_poll_warning = (
                        f"WARNING: final confirmation poll failed ({detail})"
                    )

                suspended_before = [
                    vm.name for vm in vms if vm.state is VMState.SUSPENDED
                ]
                for vm in vms:
                    if vm.state in (VMState.SHUTDOWN_SENT, VMState.SUSPENDED):
                        vm.state = VMState.TIMED_OUT
                # Re-render so the final "timed out" state is actually shown.
                if can_paint_in_place:
                    paint_in_place(
                        render_lines(vms, now, elapsed_total, name_width, None),
                        rendered_lines,
                        name_width + FIXED_LINE_OVERHEAD,
                    )
                # Printed only after the repaint: a line written below the
                # in-place block before it would be painted over.
                if final_poll_warning:
                    eprint(final_poll_warning)
                break

            time.sleep(DISPLAY_REFRESH_SECONDS)

        print()

        remaining = [vm for vm in vms if vm.state is VMState.TIMED_OUT]
        if remaining:
            eprint(
                "WARNING: Time-out reached. The following VMs failed to shut down "
                "gracefully:"
            )
            for vm in remaining:
                eprint(f"    {vm.name}")
            eprint()
            eprint(
                "Action required: Log into the guests to check for hung processes, "
                "or use 'virsh destroy <vm_name>' to force a hard power-off."
            )
            if any(vm.name in suspended_before for vm in remaining):
                eprint(
                    "Note: some of these were paused, suspended or crashed rather "
                    "than off; 'virsh domstate <vm_name> --reason' shows which. A "
                    "paused guest needs 'virsh resume <vm_name>' (a pmsuspended "
                    "one 'virsh dompmwakeup <vm_name>') before it can act on the "
                    "shutdown signal."
                )
            return 1

        # Success is not declared until re-confirmed against the host: a
        # tracked VM that powered off and then restarted must not green-light
        # a hypervisor patch -- and neither may one that is alive but not
        # running (paused, pmsuspended, crashed), which a running-only check
        # would silently wave through, or any VM that came up during the run.
        try:
            final = poll_domain_states()
        except Exception as exc:  # noqa: BLE001 - mapped below
            detail, _fatal = describe_virsh_failure(exc)
            eprint(f"ERROR: Could not verify final VM states: {detail}")
            eprint("Refusing to report success without verification.")
            return 1

        restarted = sorted(vm.name for vm in vms if vm.name in final.running)
        unconfirmed = sorted(
            vm.name for vm in vms
            if vm.name not in final.running and not vm.confirmed_off(final)
        )
        appeared = sorted(final.alive() - {vm.name for vm in vms})
        if restarted or unconfirmed or appeared:
            if restarted:
                eprint("ERROR: The following VMs shut down but have started again:")
                for name in restarted:
                    eprint(f"    {name}")
            if unconfirmed:
                eprint(
                    "ERROR: The following VMs could not be confirmed shut off "
                    "(they may be paused, suspended, or in an unknown state):"
                )
                for name in unconfirmed:
                    eprint(f"    {name}")
                eprint("Check each with 'virsh domstate <vm_name>'.")
            if appeared:
                eprint(
                    "ERROR: The following VMs were not running when this script "
                    "started but are up now:"
                )
                for name in appeared:
                    eprint(f"    {name}")
            eprint()
            eprint(
                "Action required: Resolve them (shut down, or resume and shut"
                " down) before patching the hypervisor."
            )
            return 1

        print("SUCCESS: All Virtual Machines have safely shut down.")
        return 0

    except KeyboardInterrupt:
        print()
        print("Interrupted.", end="")
        if signals_sent:
            print(
                f" Shutdown signals were already sent to {signals_sent} VM(s);"
                " they continue shutting down in the background."
            )
        else:
            print()
        print("Check their state with 'virsh list'.")
        return 130


if __name__ == "__main__":
    sys.exit(main())
