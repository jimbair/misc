#!/usr/bin/env python3
"""Unit tests for shutdown_vms.py"""

import importlib.util
import io
import os
import subprocess
import sys
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

# The script normally lives in ../python/ relative to this test file, but
# also support a copy/symlink placed alongside the tests.
_HERE = Path(__file__).resolve().parent
_SCRIPT_CANDIDATES = [
    _HERE / "shutdown_vms.py",
    _HERE.parent / "python" / "shutdown_vms.py",
]
SCRIPT_PATH = next((p for p in _SCRIPT_CANDIDATES if p.exists()), _SCRIPT_CANDIDATES[0])
spec = importlib.util.spec_from_file_location("shutdown_vms", SCRIPT_PATH)
shutdown_vms = importlib.util.module_from_spec(spec)
sys.modules["shutdown_vms"] = shutdown_vms  # required for dataclasses to resolve cls.__module__
spec.loader.exec_module(shutdown_vms)


class TestGetRunningVMs(unittest.TestCase):
    """Tests for get_running_vms()."""

    @patch.object(shutdown_vms.subprocess, "run")
    def test_parses_multiple_names(self, mock_run):
        mock_run.return_value.stdout = "web01\ndb01\nbuild-runner\n"
        result = shutdown_vms.get_running_vms()
        self.assertEqual(result, ["web01", "db01", "build-runner"])

    @patch.object(shutdown_vms.subprocess, "run")
    def test_empty_output_returns_empty_list(self, mock_run):
        mock_run.return_value.stdout = ""
        result = shutdown_vms.get_running_vms()
        self.assertEqual(result, [])

    @patch.object(shutdown_vms.subprocess, "run")
    def test_skips_blank_lines(self, mock_run):
        # virsh occasionally pads output with blank lines; don't treat
        # those as VM names.
        mock_run.return_value.stdout = "web01\n\ndb01\n"
        result = shutdown_vms.get_running_vms()
        self.assertEqual(result, ["web01", "db01"])

    @patch.object(shutdown_vms.subprocess, "run")
    def test_propagates_called_process_error(self, mock_run):
        mock_run.side_effect = subprocess.CalledProcessError(1, ["virsh"])
        with self.assertRaises(subprocess.CalledProcessError):
            shutdown_vms.get_running_vms()


class TestVM(unittest.TestCase):
    """Tests for the VM dataclass."""

    def test_elapsed_before_shutdown_sent_is_zero(self):
        vm = shutdown_vms.VM(name="web01")
        self.assertEqual(vm.elapsed(now=100.0), 0.0)

    def test_elapsed_while_still_running(self):
        vm = shutdown_vms.VM(name="web01", shutdown_sent_at=10.0)
        self.assertEqual(vm.elapsed(now=15.5), 5.5)

    def test_elapsed_freezes_once_stopped(self):
        # Elapsed time should stop advancing once the VM is confirmed off,
        # even if `now` keeps moving forward in later poll ticks.
        vm = shutdown_vms.VM(name="web01", shutdown_sent_at=10.0, stopped_at=13.0)
        self.assertEqual(vm.elapsed(now=50.0), 3.0)

    def test_status_line_contains_name_and_state(self):
        # Relies on status_line()'s default name width; callers that know
        # the terminal geometry pass name_width explicitly.
        vm = shutdown_vms.VM(name="web01", state=shutdown_vms.VMState.SHUTDOWN_SENT, shutdown_sent_at=0.0)
        line = vm.status_line(now=2.0)
        self.assertIn("web01", line)
        self.assertIn("shutdown signal sent", line)
        self.assertIn("2.0s elapsed", line)

    @patch.object(shutdown_vms, "tty_enabled", lambda: True)
    def test_status_line_is_colorized(self):
        # Colorization is suppressed on non-TTY stdout, so force TTY mode;
        # otherwise this test would depend on how/where the suite runs.
        vm = shutdown_vms.VM(name="web01", state=shutdown_vms.VMState.OFF, shutdown_sent_at=0.0, stopped_at=1.0)
        line = vm.status_line(now=5.0)
        self.assertIn(shutdown_vms.COLOR_GREEN, line)
        self.assertIn(shutdown_vms.COLOR_RESET, line)

    def test_state_color_distinct_per_state(self):
        colors = {
            state: shutdown_vms.VM(name="x", state=state).state_color()
            for state in shutdown_vms.VMState
        }
        # Every state should map to a distinct color so they're visually
        # distinguishable in the live display. This matters semantically:
        # paused/suspended wants `virsh resume`, timed-out wants
        # `virsh destroy` -- they must not look identical.
        self.assertEqual(len(set(colors.values())), len(colors))


class TestAnsiAwarePadding(unittest.TestCase):
    """Tests for visible_length() and pad_visible(), which must ignore ANSI
    escape codes when measuring/padding so colored lines still align."""

    def test_visible_length_ignores_color_codes(self):
        with patch.object(shutdown_vms, "tty_enabled", lambda: True):
            colored = shutdown_vms.colorize("off", shutdown_vms.COLOR_GREEN)
        self.assertEqual(shutdown_vms.visible_length(colored), 3)

    def test_visible_length_plain_text_unaffected(self):
        self.assertEqual(shutdown_vms.visible_length("hello"), 5)

    @patch.object(shutdown_vms, "tty_enabled", lambda: True)
    def test_pad_visible_pads_colored_text_to_full_width(self):
        colored = shutdown_vms.colorize("off", shutdown_vms.COLOR_GREEN)
        padded = shutdown_vms.pad_visible(colored, 10)
        self.assertEqual(shutdown_vms.visible_length(padded), 10)
        # The color codes themselves must be preserved, not stripped.
        self.assertIn(shutdown_vms.COLOR_GREEN, padded)

    def test_pad_visible_does_not_truncate_when_already_long_enough(self):
        text = "this is already long enough"
        padded = shutdown_vms.pad_visible(text, 5)
        self.assertEqual(padded, text)


class TestRenderLines(unittest.TestCase):
    """Tests for render_lines(), which builds the status block as a list of
    logical lines (formerly render_status(), which returned one string)."""

    def test_includes_all_vms(self):
        vms = [
            shutdown_vms.VM(name="web01"),
            shutdown_vms.VM(name="db01"),
        ]
        lines = shutdown_vms.render_lines(
            vms, now=0.0, elapsed_total=0.0,
            name_width=shutdown_vms.NAME_WIDTH_MAX, notice=None,
        )
        block = "\n".join(lines)
        self.assertIn("web01", block)
        self.assertIn("db01", block)

    def test_includes_timeout_limit(self):
        lines = shutdown_vms.render_lines(
            [], now=0.0, elapsed_total=0.0,
            name_width=shutdown_vms.NAME_WIDTH_MAX, notice=None,
        )
        block = "\n".join(lines)
        # Displayed with its unit, without a trailing .0 for whole numbers.
        self.assertIn(f"(timeout: {shutdown_vms.TIMEOUT_SECONDS:g}s)", block)
        self.assertNotIn("300.0", block)

    def test_notice_is_included(self):
        lines = shutdown_vms.render_lines(
            [], now=0.0, elapsed_total=0.0,
            name_width=shutdown_vms.NAME_WIDTH_MAX, notice="WARNING: libvirt blip",
        )
        self.assertTrue(any("libvirt blip" in line for line in lines))


class TestUpdateStates(unittest.TestCase):
    """Tests for the state machine that interprets each domain inventory.

    OFF requires confirmation (listed as shut off, or a transient guest
    that no longer exists); a tracked guest that is neither running nor
    confirmed off (paused, pmsuspended, crashed) surfaces as SUSPENDED
    instead of being treated as safely down."""

    def _updated(self, state, running, shutoff, present=None, transient=False):
        """Apply one inventory to a VM named web01. `present` defaults to
        running + shutoff, i.e. no other domains exist on the host."""
        vm = shutdown_vms.VM(
            name="web01", state=state, shutdown_sent_at=0.0, transient=transient
        )
        running, shutoff = frozenset(running), frozenset(shutoff)
        inventory = shutdown_vms.Inventory(
            running=running,
            shutoff=shutoff,
            present=running | shutoff if present is None else frozenset(present),
        )
        shutdown_vms.update_states([vm], inventory, now=5.0)
        return vm

    def test_shutoff_confirms_off(self):
        vm = self._updated(shutdown_vms.VMState.SHUTDOWN_SENT, [], ["web01"])
        self.assertIs(vm.state, shutdown_vms.VMState.OFF)
        self.assertEqual(vm.stopped_at, 5.0)

    def test_absence_without_shutoff_surfaces_suspended(self):
        vm = self._updated(shutdown_vms.VMState.SHUTDOWN_SENT, [], [])
        self.assertIs(vm.state, shutdown_vms.VMState.SUSPENDED)

    def test_resume_returns_to_shutdown_sent(self):
        vm = self._updated(shutdown_vms.VMState.SUSPENDED, ["web01"], [])
        self.assertIs(vm.state, shutdown_vms.VMState.SHUTDOWN_SENT)

    def test_off_is_never_revisited(self):
        # Once confirmed off, later inventories (including a restart seen
        # mid-wait) must not flip the state back; the final verification
        # is what catches restarts.
        vm = self._updated(shutdown_vms.VMState.OFF, ["web01"], [])
        self.assertIs(vm.state, shutdown_vms.VMState.OFF)

    def test_transient_vm_gone_from_host_is_off(self):
        # A transient domain is never listed as shut off: powering off
        # makes it cease to exist.
        vm = self._updated(
            shutdown_vms.VMState.SHUTDOWN_SENT, [], [], transient=True
        )
        self.assertIs(vm.state, shutdown_vms.VMState.OFF)

    def test_transient_vm_still_present_is_not_off(self):
        # e.g. paused: it still exists, it just is not running.
        vm = self._updated(
            shutdown_vms.VMState.SHUTDOWN_SENT, [], [], present=["web01"],
            transient=True,
        )
        self.assertIs(vm.state, shutdown_vms.VMState.SUSPENDED)


class TestDisplayGeometry(unittest.TestCase):
    """Tests for fitting_name_width(), the narrow-terminal shrink logic."""

    def test_clamps_to_maximum(self):
        self.assertEqual(
            shutdown_vms.fitting_name_width(200), shutdown_vms.NAME_WIDTH_MAX
        )

    def test_exact_fit_at_floor(self):
        cols = shutdown_vms.FIXED_LINE_OVERHEAD + shutdown_vms.MIN_NAME_WIDTH
        self.assertEqual(shutdown_vms.fitting_name_width(cols), shutdown_vms.MIN_NAME_WIDTH)

    def test_none_below_floor(self):
        cols = shutdown_vms.FIXED_LINE_OVERHEAD + shutdown_vms.MIN_NAME_WIDTH - 1
        self.assertIsNone(shutdown_vms.fitting_name_width(cols))


class FakeClock:
    """Deterministic stand-in for time.monotonic()/time.sleep(): virtual
    time advances only when the script sleeps, so poll/repaint/timeout
    counts are exact and machine-independent."""

    def __init__(self):
        self.now = 0.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class FakeVirsh:
    """Stand-in for subprocess.run that answers virsh calls from scripted
    host snapshots.

    Each snapshot is the host as one inventory poll sees it: either a
    (running_names, shutoff_names) pair, or a {name: state} dict for other
    states ("paused", "pmsuspended", ...). A domain missing from a snapshot
    does not exist at that point. A snapshot may instead be an exception,
    raised by the query that starts that poll.

    A `--state-running` query STARTS a poll: it selects the next snapshot
    (the last one repeats once exhausted), and every other `virsh list`
    query is answered from that same snapshot until the next poll starts,
    matching the script's contract that one poll reflects one host
    snapshot. Startup discovery and send_shutdown()'s already-off re-check
    each start a poll too.

    `virsh shutdown [--] NAME` succeeds unless `shutdown` maps NAME to a
    non-zero exit status or to an exception to raise. Each call first
    takes `shutdown_seconds` of virtual time on `clock`, when one is set
    (TestMain sets it), as a call through a guest agent can block. Every
    argv is recorded in `calls`. Accepts **kwargs so the
    timeout/check/capture options the script passes don't break the stub.
    """

    def __init__(self, snapshots, transient=(), shutdown=None, shutdown_seconds=0.0):
        self.snapshots = list(snapshots)
        self.transient = set(transient)
        self.shutdown = dict(shutdown or {})
        self.shutdown_seconds = shutdown_seconds
        self.clock = None
        self.polls = 0
        self.calls = []
        self._snapshot = {}

    def _start_poll(self):
        entry = self.snapshots[min(self.polls, len(self.snapshots) - 1)]
        self.polls += 1
        if isinstance(entry, BaseException):
            raise entry
        if isinstance(entry, dict):
            self._snapshot = dict(entry)
        else:
            running, shutoff = entry
            self._snapshot = {name: "running" for name in running}
            self._snapshot.update({name: "shut off" for name in shutoff})

    def _listed(self, flag, name, state):
        if flag == "--all":
            return True
        if flag == "--transient":
            return name in self.transient
        return {
            "--state-running": state == "running",
            "--state-paused": state == "paused",
            "--state-shutoff": state == "shut off",
            "--state-other": state not in ("running", "paused", "shut off"),
        }[flag]

    def __call__(self, cmd, **kwargs):
        self.calls.append(list(cmd))
        args = cmd[3:] if cmd[1:2] == ["--connect"] else cmd[1:]
        result = MagicMock(returncode=0, stdout="", stderr="")
        if args[0] == "list":
            (flag,) = [arg for arg in args[1:] if arg != "--name"]
            if flag == "--state-running":
                self._start_poll()
            names = [
                name for name, state in self._snapshot.items()
                if self._listed(flag, name, state)
            ]
            # Like virsh: one name per line, then a blank line.
            result.stdout = "".join(f"{name}\n" for name in names) + "\n"
        elif args[0] == "shutdown":
            # Like virsh, a "--" ends the options; the domain name follows.
            names = args[1:]
            if names[:1] == ["--"]:
                names = names[1:]
            (name,) = names
            if self.clock is not None:
                self.clock.sleep(self.shutdown_seconds)
            outcome = self.shutdown.get(name, 0)
            if isinstance(outcome, BaseException):
                raise outcome
            result.returncode = outcome
            if outcome:
                result.stderr = f"error: Failed to shutdown domain '{name}'\n"
        return result


class TestSendShutdown(unittest.TestCase):
    """Tests for send_shutdown(), whose result decides whether a VM is
    waited on, already off, or a reason to stop before waiting."""

    def _send(self, fake, transient=False, name="web01"):
        vm = shutdown_vms.VM(name=name, transient=transient)
        with patch.object(shutdown_vms.subprocess, "run", side_effect=fake), \
             patch("builtins.print"):
            return shutdown_vms.send_shutdown(vm)

    def test_success_is_sent(self):
        result = self._send(FakeVirsh([(["web01"], [])]))
        self.assertIs(result, shutdown_vms.SignalResult.SENT)

    def test_error_for_vm_already_shut_off_is_not_a_failure(self):
        # The re-check trusts libvirt's state, not its (localized) error text.
        fake = FakeVirsh([([], ["web01"])], shutdown={"web01": 1})
        self.assertIs(self._send(fake), shutdown_vms.SignalResult.ALREADY_OFF)

    def test_error_for_vanished_vm_depends_on_transience(self):
        # Gone from the host: off for a transient VM; for a persistent one
        # it cannot be confirmed shut off, so it stays a failure.
        fake = FakeVirsh([([], [])], shutdown={"web01": 1})
        self.assertIs(
            self._send(fake, transient=True), shutdown_vms.SignalResult.ALREADY_OFF
        )
        fake = FakeVirsh([([], [])], shutdown={"web01": 1})
        self.assertIs(self._send(fake), shutdown_vms.SignalResult.FAILED)

    def test_error_for_vm_still_running_is_a_failure(self):
        fake = FakeVirsh([(["web01"], [])], shutdown={"web01": 1})
        self.assertIs(self._send(fake), shutdown_vms.SignalResult.FAILED)

    def test_unrunnable_virsh_is_a_failure(self):
        fake = FakeVirsh(
            [(["web01"], [])], shutdown={"web01": PermissionError("denied")}
        )
        self.assertIs(self._send(fake), shutdown_vms.SignalResult.FAILED)

    def test_timeout_is_no_answer(self):
        # Not an ordinary failure: libvirt outlasted its own limits, so
        # main() stops instead of trying the remaining VMs.
        fake = FakeVirsh(
            [(["web01"], [])],
            shutdown={"web01": subprocess.TimeoutExpired(["virsh"], 90)},
        )
        self.assertIs(self._send(fake), shutdown_vms.SignalResult.NO_ANSWER)

    def test_name_is_passed_after_end_of_options(self):
        # virsh reads any argument starting with "--" as an option: without
        # the "--", a VM named "--domain=db01" would shut down db01 instead.
        fake = FakeVirsh([(["--domain=db01", "db01"], [])])
        self.assertIs(
            self._send(fake, name="--domain=db01"), shutdown_vms.SignalResult.SENT
        )
        self.assertEqual(fake.calls[-1][3:], ["shutdown", "--", "--domain=db01"])


class TestCommandLine(unittest.TestCase):
    """Tests for the command line, where -h/--help is the only option.
    Asking for help must not shut anything down, and neither may an
    argument the script has no option for."""

    def _exit(self, *argv):
        """Run main() with `argv`, which must exit without calling virsh.
        Returns (exit status, stdout, stderr)."""
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.object(shutdown_vms.subprocess, "run") as run, \
             redirect_stdout(stdout), redirect_stderr(stderr), \
             self.assertRaises(SystemExit) as caught:
            shutdown_vms.main(list(argv))
        run.assert_not_called()
        return caught.exception.code, stdout.getvalue(), stderr.getvalue()

    def test_help_documents_the_run_without_touching_vms(self):
        # Before -h/--help existed, `shutdown_vms.py --help` shut down
        # every VM on the host.
        status, out, err = self._exit("--help")
        self.assertEqual(status, 0)
        self.assertEqual(err, "")
        self.assertIn("usage:", out)
        self.assertIn(f"{shutdown_vms.TIMEOUT_SECONDS:g}s", out)
        self.assertIn("LIBVIRT_DEFAULT_URI", out)
        self.assertIn(shutdown_vms.DEFAULT_LIBVIRT_URI, out)
        self.assertIn("exit status:", out)

    def test_short_option_matches_long(self):
        self.assertEqual(self._exit("-h"), self._exit("--help"))

    def test_other_arguments_are_rejected(self):
        # Ignoring them would be worse: `shutdown_vms.py web01` would shut
        # down every VM, not just web01.
        status, out, err = self._exit("web01")
        self.assertEqual(status, 2)
        self.assertEqual(out, "")
        self.assertIn("unrecognized arguments: web01", err)


class TestMain(unittest.TestCase):
    """Integration-style tests for main(), mocking subprocess and time.

    Each test passes main() an empty argv: called without one, it would
    parse the test runner's own command line."""

    @contextmanager
    def _runtime(self, tty=True, columns=200, lines=100):
        """Pin the script's clock, TTY detection, and terminal size so the
        display mode and loop timing are chosen by the test, not by the
        environment it happens to run in."""
        clock = FakeClock()
        term = SimpleNamespace(columns=columns, lines=lines)
        with patch.object(shutdown_vms.time, "monotonic", clock.monotonic), \
             patch.object(shutdown_vms.time, "sleep", clock.sleep), \
             patch.object(shutdown_vms, "tty_enabled", lambda: tty), \
             patch.object(shutdown_vms.shutil, "get_terminal_size", lambda: term):
            yield clock

    def _run_main(self, fake, **runtime):
        """Run main() against `fake` in a pinned runtime, sharing its clock
        with `fake`. Returns the exit code and everything it print()ed,
        stdout and stderr alike; the cursor-addressed status block is
        swallowed."""
        printed = []

        def capture(*args, **kwargs):
            printed.append(" ".join(str(arg) for arg in args))

        with self._runtime(**runtime) as clock, \
             patch.object(shutdown_vms.subprocess, "run", side_effect=fake), \
             patch.object(shutdown_vms.sys.stdout, "write"), \
             patch("builtins.print", side_effect=capture):
            fake.clock = clock
            result = shutdown_vms.main([])
        return result, "\n".join(printed)

    def setUp(self):
        self._orig_timeout = shutdown_vms.TIMEOUT_SECONDS
        self._orig_interval = shutdown_vms.CHECK_INTERVAL_SECONDS
        self._orig_refresh = shutdown_vms.DISPLAY_REFRESH_SECONDS
        shutdown_vms.TIMEOUT_SECONDS = 1.0
        shutdown_vms.CHECK_INTERVAL_SECONDS = 0.2
        shutdown_vms.DISPLAY_REFRESH_SECONDS = 0.2

    def tearDown(self):
        shutdown_vms.TIMEOUT_SECONDS = self._orig_timeout
        shutdown_vms.CHECK_INTERVAL_SECONDS = self._orig_interval
        shutdown_vms.DISPLAY_REFRESH_SECONDS = self._orig_refresh

    @patch.object(shutdown_vms.subprocess, "run")
    def test_display_refreshes_more_often_than_polling(self, mock_run):
        # CHECK_INTERVAL bumped to 1.0 (== TIMEOUT) so the decoupling is
        # provable: with a virtual clock, TIMEOUT=1.0 and REFRESH=0.2 give
        # exactly six refresh ticks plus the final "timed out" repaint,
        # while virsh is queried only for discovery, the first poll as the
        # wait starts, the one scheduled poll at t=1.0, and the mandatory
        # final confirmation.
        shutdown_vms.CHECK_INTERVAL_SECONDS = 1.0
        fake = FakeVirsh([(["build-runner"], [])])
        mock_run.side_effect = fake
        writes = []
        with self._runtime(), patch.object(
            shutdown_vms.sys.stdout, "write", side_effect=lambda s: writes.append(s)
        ):
            shutdown_vms.main([])
        repaints = sum(1 for w in writes if "elapsed" in w)
        self.assertEqual(repaints, 7)
        self.assertEqual(fake.polls, 4)
        self.assertGreater(repaints, fake.polls)

    def test_no_vms_running_exits_zero(self):
        result, output = self._run_main(FakeVirsh([([], ["web01"])]))
        self.assertEqual(result, 0)
        self.assertIn("No running VMs found.", output)

    def test_all_vms_shut_down_exits_zero(self):
        fake = FakeVirsh([(["web01", "db01"], []), ([], ["web01", "db01"])])
        result, _ = self._run_main(fake)
        self.assertEqual(result, 0)
        # discovery + one confirming poll + final verification
        self.assertEqual(fake.polls, 3)

    def test_timeout_leaves_vm_running_exits_one(self):
        # build-runner never disappears from `virsh list`, forcing a timeout.
        result, _ = self._run_main(FakeVirsh([(["build-runner"], [])]))
        self.assertEqual(result, 1)

    def test_partial_shutdown_only_stragglers_reported(self):
        # web01 shuts down after tick 1; build-runner never does.
        result, output = self._run_main(FakeVirsh([
            (["web01", "build-runner"], []),
            (["build-runner"], ["web01"]),
        ]))
        self.assertEqual(result, 1)
        report = output.split("Time-out reached", 1)[1]
        self.assertIn("build-runner", report)
        self.assertNotIn("web01", report)

    @patch.object(shutdown_vms.subprocess, "run")
    def test_transient_poll_failures_are_tolerated(self, mock_run):
        # Two consecutive `virsh list` blips warn but do not abort; the
        # third poll recovers, web01 is confirmed off, and the run succeeds.
        mock_run.side_effect = FakeVirsh([
            (["web01"], []),
            subprocess.CalledProcessError(1, ["virsh"]),
            subprocess.CalledProcessError(1, ["virsh"]),
            ([], ["web01"]),
        ])
        writes = []
        # The first blip comes before the status block is first drawn, so
        # its warning also goes to stderr; keep that out of the test output.
        with self._runtime(), patch.object(
            shutdown_vms.sys.stdout, "write", side_effect=lambda s: writes.append(s)
        ), redirect_stderr(io.StringIO()):
            result = shutdown_vms.main([])
        self.assertEqual(result, 0)
        output = "".join(writes)
        self.assertIn("1/3", output)
        self.assertIn("2/3", output)
        self.assertNotIn("giving up", output)

    def test_poll_failure_does_not_mix_snapshots(self):
        # Regression test for the old flaky-poll stub, which answered the
        # shutoff half of a poll from the NEXT snapshot: here that made
        # web01 look both running and shut off, and confirmed it off one
        # poll early.
        fake = FakeVirsh([
            (["web01"], []),
            subprocess.CalledProcessError(1, ["virsh"]),
            (["web01"], []),
            ([], ["web01"]),
        ])
        seen = []
        real_update = shutdown_vms.update_states

        def spy(vms, inventory, now):
            seen.append(inventory)
            real_update(vms, inventory, now)

        with patch.object(shutdown_vms, "update_states", spy):
            result, _ = self._run_main(fake)
        self.assertEqual(result, 0)
        self.assertEqual(
            [(set(i.running), set(i.shutoff)) for i in seen],
            [({"web01"}, set()), (set(), {"web01"})],
        )

    def test_persistent_poll_failures_give_up(self):
        # Three consecutive failures after a healthy start abort the run.
        result, output = self._run_main(FakeVirsh([
            (["web01"], []),
            subprocess.CalledProcessError(1, ["virsh"]),
            subprocess.CalledProcessError(1, ["virsh"]),
            subprocess.CalledProcessError(1, ["virsh"]),
        ]))
        self.assertEqual(result, 1)
        self.assertIn("giving up", output)

    def test_restarted_vm_fails_final_verification(self):
        # web01 powers off, then comes back before the final verification:
        # success must not be declared for a pre-patch gate.
        result, output = self._run_main(FakeVirsh(
            [(["web01"], []), ([], ["web01"]), (["web01"], [])]
        ))
        self.assertEqual(result, 1)
        # Must be the restart gate, not the timeout branch, that produced
        # the exit code -- both return 1.
        self.assertNotIn("Time-out reached", output)
        self.assertIn("started again", output)
        self.assertIn("web01", output)

    @patch.object(shutdown_vms.subprocess, "run")
    def test_narrow_terminal_degrades_to_append_output(self, mock_run):
        # At 40 columns the status table cannot fit; the script must fall
        # back to append-style output (printed only on state change, never
        # cursor-addressed) instead of corrupting the screen.
        # Discovery, then web01 still running at the first poll and off at
        # the next one.
        mock_run.side_effect = FakeVirsh(
            [(["web01"], []), (["web01"], []), ([], ["web01"])]
        )
        writes = []
        with self._runtime(columns=40), patch.object(
            shutdown_vms.sys.stdout, "write", side_effect=lambda s: writes.append(s)
        ):
            result = shutdown_vms.main([])
        self.assertEqual(result, 0)
        output = "".join(writes)
        # Two append blocks (initial + one state change), two "elapsed"
        # lines per block (header + VM row). No per-tick spam.
        self.assertEqual(sum(1 for w in writes if "elapsed" in w), 4)
        # No cursor addressing ever reaches a narrow terminal.
        self.assertNotRegex(output, r"\x1b\[\d+A")

    def test_paused_vm_at_verification_fails(self):
        # web01 powers off, then ends up alive-but-not-running (e.g.
        # `virsh start --paused` or on_crash=pause): a running-only final
        # check would wave it through; the gate must refuse.
        result, output = self._run_main(FakeVirsh(
            [(["web01"], []), ([], ["web01"]), {"web01": "paused"}]
        ))
        self.assertEqual(result, 1)
        self.assertNotIn("Time-out reached", output)
        self.assertIn("confirmed shut off", output)
        self.assertIn("web01", output)

    def test_every_virsh_call_names_the_system_hypervisor(self):
        # Plain `virsh` run without root talks to qemu:///session, where the
        # host's VMs are invisible and the run would end "No running VMs
        # found." with exit 0.
        fake = FakeVirsh([(["web01"], []), ([], ["web01"])])
        with patch.dict(os.environ):
            os.environ.pop("LIBVIRT_DEFAULT_URI", None)
            result, output = self._run_main(fake)
        self.assertEqual(result, 0)
        self.assertIn("qemu:///system", output)
        for cmd in fake.calls:
            self.assertEqual(cmd[:3], ["virsh", "--connect", "qemu:///system"])

    def test_libvirt_default_uri_overrides_the_connection(self):
        fake = FakeVirsh([([], [])])
        uri = "qemu+ssh://kvm1/system"
        with patch.dict(os.environ, {"LIBVIRT_DEFAULT_URI": uri}):
            result, _ = self._run_main(fake)
        self.assertEqual(result, 0)
        for cmd in fake.calls:
            self.assertEqual(cmd[:3], ["virsh", "--connect", uri])

    def test_paused_vm_at_startup_stops_before_any_shutdown(self):
        fake = FakeVirsh([{"web01": "running", "db01": "paused"}])
        result, output = self._run_main(fake)
        self.assertEqual(result, 1)
        self.assertIn("db01", output)
        self.assertIn("No shutdown signals were sent", output)
        self.assertEqual([c for c in fake.calls if c[3] == "shutdown"], [])

    def test_suspended_vm_alone_is_not_reported_as_no_vms(self):
        # pmsuspended is in libvirt's "other" state bucket, not "paused".
        # With nothing running, the old check said "No running VMs found."
        result, output = self._run_main(FakeVirsh([{"db01": "pmsuspended"}]))
        self.assertEqual(result, 1)
        self.assertNotIn("No running VMs found", output)
        self.assertIn("db01", output)

    def test_transient_vm_that_vanishes_counts_as_off(self):
        # A transient domain ceases to exist when it powers off and is
        # never listed as shut off; it must not wait out the timeout.
        fake = FakeVirsh([(["web01"], []), ([], [])], transient={"web01"})
        result, output = self._run_main(fake)
        self.assertEqual(result, 0)
        self.assertIn("SUCCESS", output)
        self.assertEqual(fake.polls, 3)  # discovery, one poll, final check

    def test_persistent_vm_that_vanishes_still_fails(self):
        # Deliberate: a persistent VM undefined mid-run cannot be confirmed
        # shut off, so the run must not report success.
        result, output = self._run_main(FakeVirsh([(["web01"], []), ([], [])]))
        self.assertEqual(result, 1)
        self.assertNotIn("SUCCESS", output)

    def test_paused_transient_vm_is_not_counted_as_off(self):
        # Still present (just not running), so not gone, so not off.
        fake = FakeVirsh(
            [(["web01"], []), {"web01": "paused"}], transient={"web01"}
        )
        result, output = self._run_main(fake)
        self.assertEqual(result, 1)
        self.assertIn("virsh resume", output)

    def test_vm_started_during_wait_fails_final_check(self):
        result, output = self._run_main(FakeVirsh([
            (["web01"], ["db01"]),
            {"web01": "shut off", "db01": "running"},  # e.g. db01 autostarted
        ]))
        self.assertEqual(result, 1)
        self.assertNotIn("SUCCESS", output)
        self.assertIn("not running when this script started", output)
        self.assertIn("db01", output)

    def test_failed_shutdown_stops_before_waiting(self):
        fake = FakeVirsh([(["web01", "db01"], [])], shutdown={"db01": 1})
        result, output = self._run_main(fake)
        self.assertEqual(result, 1)
        self.assertIn("could not be shut down gracefully", output)
        # web01 still got its signal, and the only polls were discovery and
        # db01's already-off re-check: no waiting.
        signalled = [c[-1] for c in fake.calls if c[3] == "shutdown"]
        self.assertEqual(signalled, ["web01", "db01"])
        self.assertEqual(fake.polls, 2)

    def test_shutdown_timeout_stops_signalling_the_rest(self):
        # A `virsh shutdown` that outlasts SHUTDOWN_TIMEOUT_SECONDS means
        # libvirt is most likely stuck: rather than wait that long again for
        # each remaining VM, report them as not signalled and stop.
        fake = FakeVirsh(
            [(["web01", "db01", "build-runner"], [])],
            shutdown={"web01": subprocess.TimeoutExpired(["virsh"], 90)},
        )
        result, output = self._run_main(fake)
        self.assertEqual(result, 1)
        self.assertIn("were not sent a shutdown signal", output)
        report = output.split("were not sent a shutdown signal", 1)[1]
        self.assertIn("db01", report)
        self.assertIn("build-runner", report)
        signalled = [c[-1] for c in fake.calls if c[3] == "shutdown"]
        self.assertEqual(signalled, ["web01"])
        self.assertEqual(fake.polls, 1)  # discovery only: no re-check, no waiting

    def test_timeout_counts_from_the_last_signal(self):
        # Through a guest agent, `virsh shutdown` returns only once the
        # guest stops its agent, so sending the signals can take a while:
        # here 1.0s for two VMs, the whole TIMEOUT. Both power off 0.5s
        # into the wait, which must count as in time. Intervals that are
        # exact in binary keep the virtual clock free of rounding.
        shutdown_vms.CHECK_INTERVAL_SECONDS = 0.25
        shutdown_vms.DISPLAY_REFRESH_SECONDS = 0.25
        fake = FakeVirsh(
            [
                (["web01", "db01"], []),  # discovery
                (["web01", "db01"], []),  # first poll, as the wait starts
                (["web01", "db01"], []),
                ([], ["web01", "db01"]),
            ],
            shutdown_seconds=0.5,
        )
        result, output = self._run_main(fake)
        self.assertEqual(result, 0)
        self.assertNotIn("Time-out reached", output)

    def test_virsh_missing_at_startup_exits_one(self):
        result, output = self._run_main(FakeVirsh([FileNotFoundError("virsh")]))
        self.assertEqual(result, 1)
        self.assertIn("'virsh' was not found", output)

    def test_ctrl_c_exits_130_and_reports_signals_sent(self):
        result, output = self._run_main(
            FakeVirsh([(["web01"], []), KeyboardInterrupt()])
        )
        self.assertEqual(result, 130)
        self.assertIn("already sent to 1 VM(s)", output)

    def test_failed_final_verification_refuses_success(self):
        result, output = self._run_main(FakeVirsh([
            (["web01"], []),
            ([], ["web01"]),
            subprocess.CalledProcessError(1, ["virsh"]),
        ]))
        self.assertEqual(result, 1)
        self.assertIn("Refusing to report success", output)


if __name__ == "__main__":
    unittest.main()
