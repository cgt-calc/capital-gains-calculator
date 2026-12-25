#!/usr/bin/env python3
"""The recorder must never pass a start that it did not see whole."""

from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import TYPE_CHECKING, Any
import unittest
from unittest import mock

import record

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Mapping, Sequence

if sys.platform == "win32":
    import _winapi

HOME = Path("/home/someone")
APP = Path("/apps/test build")
LEFT, OWN = HOME / "Library" / f"{record.BUNDLE}.plist", HOME / "Library" / "compiled"
SYSTEM = record.System(
    record.Recorder,
    HOME / "data",
    HOME / "cache" / "app",
    "start",
    "resources",
    [],
    (LEFT,),
    ((re.escape(str(OWN)), "start"),),
)
FIRST, CORE, HELPER = 10, 11, 12
SAID = json.dumps({"pid": FIRST, "figures": record.FIGURES})

CORE_NAME = "core.exe" if os.name == "nt" else "core"
STARTS = [
    record.Event("start", FIRST, str(APP / "start"), 1),
    record.Event("start", CORE, str(APP / "resources" / "core" / CORE_NAME), FIRST),
    record.Event("start", HELPER, str(APP / "start"), FIRST),
]
ENDS = [record.Event("end", pid) for pid in (HELPER, CORE, FIRST)]


def judge(events: list[record.Event], said: str = SAID) -> record.Finding:
    """Follow and judge these events as one start of the app."""
    start = record.follow(events, FIRST, str(APP / "start"))
    return record.judge(start, SYSTEM, APP, FIRST, said)


class JudgeTest(unittest.TestCase):
    """What one start's recording proves."""

    def test_a_whole_start_that_stays_in_its_folders_passes(self) -> None:
        """Files in the two folders, and the folder above one of them, are allowed."""
        writes = [
            record.Event("write", CORE, str(path))
            for path in (HOME / "cache", HOME / "cache" / "app" / "a", HOME / "data")
        ]
        assert judge([*STARTS, *writes, *ENDS]) == ([], [])

    def test_a_write_elsewhere_or_a_request_fails_and_names_the_program(self) -> None:
        """A name that only begins like an allowed one is somewhere else."""
        places = [
            str(HOME / "cache" / "app2"),
            f"/Users/someone/Downloads/{record.BUNDLE}-extra.csv",
            f"{OWN}-extra",
            str(OWN / "figures"),
            # Only another program may leave this file.
            str(LEFT),
            "/dev/shm/figures",  # noqa: S108 - shared memory holds files too
            r"\Device\Mup\server\share\figures",
            r"\Device\HarddiskVolume9\figures",
            "",
        ]
        events = [
            record.Event("connect", CORE, "192.0.2.1:443"),
            *(record.Event("write", HELPER, place) for place in places),
        ]
        finding = judge([*STARTS, *events, *ENDS])
        assert finding.failed == [
            f"contacted 192.0.2.1:443 (by {CORE_NAME})",
            *(
                f"wrote outside its folders: {place} (by start)"
                for place in sorted(places)
            ),
        ]
        assert finding.incomplete == []

    def test_all_writes_are_listed_with_what_is_allowed_outside(self) -> None:
        """The list tells the app's own writes from what another program left for it."""
        own = str(HOME / "data" / "own")
        writes = {
            own: CORE,
            str(OWN): HELPER,
            "/dev/null": CORE,
            r"\Device\NamedPipe\one": HELPER,
            "/elsewhere": HELPER,
        }
        events = [record.Event("write", pid, path) for path, pid in writes.items()]
        start = record.follow([*STARTS, *events, *ENDS], FIRST, str(APP / "start"))
        assert record.judge(start, SYSTEM, APP, FIRST, SAID).failed == [
            "wrote outside its folders: /elsewhere (by start)"
        ]
        # The other name is among the reasons for a failure, and not in this list.
        assert set(record.inventory(start, [str(LEFT), "/other"], SYSTEM)) == {
            f"Wrote: {own} (by {CORE_NAME})",
            f"Allowed outside: {OWN} (by start)",
            f"Allowed outside: {LEFT} (by another program)",
            f"Allowed outside: /dev/null (by {CORE_NAME})",
            r"Allowed outside: \Device\NamedPipe\one (by start)",
        }

    def test_what_macos_allows_is_what_was_recorded(self) -> None:
        """Each place is allowed only as it was seen, and only to the program seen there."""
        caches = Path("/caches").resolve()
        with (
            mock.patch.object(sys, "platform", "darwin"),
            mock.patch.object(subprocess, "check_output", return_value=f"{caches}\n"),
        ):
            system = record.this_system()
        window = f"{caches / record.BUNDLE}"
        helper = f"{window}.helper"
        metal = f"{helper}/com.apple.metal"
        starts = [
            record.Event("start", FIRST, f"/app/{record.NAME}", 1),
            record.Event("start", CORE, "/app/core", FIRST),
            record.Event("start", HELPER, f"/app/{record.NAME} Helper", FIRST),
        ]

        def failed(*writes: tuple[int, str]) -> list[str]:
            events = [*starts, *(record.Event("write", *one) for one in writes)]
            start = record.follow(events, FIRST, f"/app/{record.NAME}")
            return record.judge(start, system, Path("/app"), FIRST, SAID).failed

        # These are all that the recordings on macOS had.
        seen = [
            (FIRST, window),
            (FIRST, f"{window}/com.apple.metalfe"),
            *(
                (HELPER, path)
                for path in (
                    helper,
                    f"{helper}/com.apple.gpuarchiver",
                    f"{helper}/com.apple.metalfe",
                    metal,
                    f"{metal}/16777239_11",
                    f"{metal}/16777239_11/functions.data",
                    f"{metal}/16777239_11/functions.list",
                    f"{metal}/32023",
                    f"{metal}/32023/libraries.data",
                    f"{metal}/32023/libraries.list",
                )
            ),
        ]
        assert failed(*seen) == []
        [settings, recent] = system.left
        assert (settings.name, recent.name) == (
            f"{record.BUNDLE}.plist",
            f"{record.BUNDLE}.sfl4",
        )

        others = [
            *(
                (pid, path)
                for writer, path in seen
                for pid in (FIRST, CORE, HELPER)
                if pid != writer
            ),
            # A dot in a name stands for nothing but itself.
            *(
                (writer, f"{path[:at]}-{path[at + 1 :]}")
                for writer, path in seen
                for at, sign in enumerate(path)
                if sign == "."
            ),
            (CORE, str(recent)),
            (FIRST, str(recent)),
            (FIRST, str(settings)),
            (FIRST, f"{window}/figures.csv"),
            # A folder there has one number or two for its name, and only its own two files.
            *(
                (HELPER, f"{metal}/{path}")
                for path in (
                    "figures.csv",
                    "32023.csv",
                    "32023_",
                    "more/libraries.data",
                    "more_11/functions.data",
                    "16777239_more/functions.data",
                    "32023/figures.csv",
                    "32023/libraries.pdf",
                    "32023/libraries.data.csv",
                    "32023/functions.data",
                    "32023/more/libraries.data",
                    "16777239_11/functions.pdf",
                    "16777239_11/libraries.list",
                )
            ),
            (HELPER, f"{helper}.GPU"),
        ]
        for pid, path in others:
            with self.subTest(path, pid=pid):
                [reason] = failed((pid, path))
                assert reason.startswith(f"wrote outside its folders: {path} (by ")
        # One allowed program does not excuse another that wrote to the same file.
        path = f"{helper}/com.apple.metalfe"
        assert failed((HELPER, path), (CORE, path)) == [
            f"wrote outside its folders: {path} (by {record.NAME} Helper, core)"
        ]

    def test_windows_allows_only_the_disks_own_two_files(self) -> None:
        """Windows writes them in the name of any program that changes some file."""
        folders = {"LOCALAPPDATA": "/local", "APPDATA": "/roaming"}
        with (
            mock.patch.object(sys, "platform", "win32"),
            mock.patch.dict(os.environ, folders),
        ):
            system = record.this_system()
        disk = Path("/local").anchor
        assert system.left == ()
        for path, allowed in {
            f"{disk}$Mft": True,
            f"{disk}$LogFile": True,
            f"{disk}$MftMirr": False,
            f"{disk}$Mft-extra": False,
            f"{disk}$Mft{os.sep}figures": False,
            f"{disk}local{os.sep}$LogFile": False,
        }.items():
            with self.subTest(path):
                assert record.is_allowed_outside(path, {"core.exe"}, system) == allowed

    def test_a_write_to_something_unknown_is_incomplete(self) -> None:
        """It proves neither a write outside the folders nor that there was none."""
        what = f"{record.UNSEEN}: 0x10"
        finding = judge([*STARTS, record.Event("write", CORE, what), *ENDS])
        assert finding == ([], [f"wrote {what} (by {CORE_NAME})"])

    def test_a_write_to_one_of_two_files_passes_only_if_both_are_inside(self) -> None:
        """Otherwise nobody knows which one it was, so it is no failure either."""
        inside, also = str(HOME / "data" / "a"), str(HOME / "cache" / "app" / "b")
        both = f"{inside}{record.OR}{also}"
        events = [*STARTS, record.Event("write", CORE, both), *ENDS]
        assert judge(events) == ([], [])
        [line] = record.inventory(
            record.follow(events, FIRST, str(APP / "start")), [], SYSTEM
        )
        names = f"{Path('data') / 'a'} or {Path('cache') / 'b'}"
        assert record.shown(line, SYSTEM) == f"Wrote: {names} (by {CORE_NAME})"

        elsewhere, pipe = "/elsewhere", r"\Device\NamedPipe\one"
        for names in ((inside, elsewhere), (elsewhere, inside), (pipe, elsewhere)):
            with self.subTest(names):
                what = record.OR.join(names)
                finding = judge([*STARTS, record.Event("write", CORE, what), *ENDS])
                assert finding == ([], [f"wrote {what} (by {CORE_NAME})"])

    def test_a_missing_part_is_incomplete(self) -> None:
        """Each part that proves the recording whole is missed when it is left out."""
        first, core, helper = STARTS
        other = json.dumps({"pid": FIRST + 1, "figures": record.FIGURES})
        cases = {
            "first process is not": judge([core, helper, *ENDS]),
            "core is not": judge([first, helper, *ENDS]),
            "helpers are not": judge([first, core, *ENDS]),
            "no recorded end": judge([*STARTS, *ENDS[1:]]),
            "did not report": judge([*STARTS, *ENDS], ""),
            "another process": judge([*STARTS, *ENDS], other),
        }
        for reason, finding in cases.items():
            with self.subTest(reason):
                assert reason in " ".join(finding.incomplete)

    def test_another_program_with_an_ended_process_number_is_left_out(self) -> None:
        """The system gives a number out again; what follows is not the app's doing."""
        other = [
            record.Event("start", HELPER, "/usr/bin/other", 1),
            record.Event("write", HELPER, "/elsewhere"),
        ]
        assert judge([*STARTS, *ENDS, *other]) == ([], [])


class LeftBehindTest(unittest.TestCase):
    """What is found after a start."""

    def test_each_kind_of_planted_file_is_found(self) -> None:
        """The recorder checks the same thing in each run."""
        with tempfile.TemporaryDirectory() as folder:
            assert record.check_left_behind(Path(folder) / "planted") == []

    def test_a_folder_that_links_to_its_own_place_is_not_entered(self) -> None:
        """Windows has such links, and other systems have one of another kind."""
        with tempfile.TemporaryDirectory() as folder:
            place = Path(folder).resolve()
            app = place / "cgt-calc test build"
            (app / "Cache").mkdir(parents=True)
            stray = place / "other" / "cgt-calc.log"
            stray.parent.mkdir()
            stray.touch()
            link = place / "Application Data"
            if sys.platform == "win32":
                _winapi.CreateJunction(str(place), str(link))
            else:
                link.symlink_to(place)
            system = SYSTEM._replace(data=app, cache=app / "Cache", shared=[place])
            assert record.named_files(system) == {str(stray)}


class RecordTest(unittest.TestCase):
    """The whole recording."""

    def test_a_recording_that_breaks_off_is_still_closed(self) -> None:
        """Whatever it started would otherwise go on recording the machine."""
        recorder = mock.Mock()
        recorder.start.side_effect = TimeoutError
        system = SYSTEM._replace(recorder=mock.Mock(return_value=recorder))
        with (
            mock.patch.object(record, "make_control"),
            self.assertRaises(TimeoutError),  # noqa: PT027 - no pytest here
        ):
            record.record(APP, system, Path("raw"), [])
        recorder.close.assert_called_once_with()

    def recorded(
        self,
        home: Path,
        writes: list[str],
        leaves: list[str],
        control_does: list[record.Event],
        lost: list[str],
    ) -> record.Finding:
        """Record a stand-in for the app, which only leaves empty files, and its copy."""
        copy = Path("/copy")

        def run(program: Path, planted: dict[str, str]) -> tuple[int, str]:
            assert (program == copy / "start") == bool(planted)
            # What the broken copy leaves comes later and is not the app's.
            copies = ["data/copy.pdf", "shared/cgt-calc copy"]
            for name in copies if planted else leaves:
                (home / name).parent.mkdir(exist_ok=True)
                (home / name).touch()
            return FIRST, SAID

        recorder = mock.Mock(lost=lost)
        recorder.run.side_effect = run
        recorder.stop.return_value = (
            [*STARTS, *(record.Event("write", CORE, one) for one in writes), *ENDS],
            [record.Event("start", FIRST, str(copy / "start"), 1), *control_does],
        )
        system = SYSTEM._replace(
            recorder=lambda _: recorder,
            data=home / "data",
            cache=home / "cache",
            shared=[home / "shared"],
            left=(home / "shared" / "cgt-calc settings",),
            own=((re.escape(str(home / "shared" / "cgt-calc compiled")), CORE_NAME),),
        )
        (home / "raw").mkdir()
        (home / "shared").mkdir()
        (home / "shared" / "cgt-calc from before").touch()
        with mock.patch.object(record, "make_control", return_value=copy):
            return record.record(APP, system, home / "raw", [5, 6])

    def test_a_good_recording_passes(self) -> None:
        """Files from before, from the broken copy and from the system are not the app's."""
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            own = [home / "data" / "checks.json", home / "shared" / "cgt-calc compiled"]
            did = [
                record.Event("write", FIRST, str(home / "raw" / "planted.txt")),
                record.Event("connect", FIRST, "127.0.0.1:5"),
                record.Event("connect", FIRST, "127.0.0.1:6"),
                record.Event("connect", FIRST, "name planted.invalid"),
            ]
            said = io.StringIO()
            with contextlib.redirect_stdout(said):
                finding = self.recorded(
                    home,
                    [str(path) for path in own],
                    [*(str(path) for path in own), "shared/cgt-calc settings"],
                    did,
                    [],
                )
        assert finding == ([], [])
        assert f"Wrote: {Path('data') / 'checks.json'} (by {CORE_NAME})" in (
            said.getvalue()
        )
        assert "cgt-calc settings (by another program)" in said.getvalue()

    def test_each_reason_of_a_bad_recording_is_told(self) -> None:
        """The app left and wrote what it may not, and nothing the copy did was seen."""
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder).resolve()
            settings = home / "shared" / "cgt-calc settings"
            said = io.StringIO()
            with (
                mock.patch.object(record, "check_left_behind", return_value=["wrong"]),
                contextlib.redirect_stdout(said),
            ):
                failed, incomplete = self.recorded(
                    home,
                    # Only another program may leave this one.
                    [str(settings)],
                    [
                        "data/a.pdf",
                        "cache/b.pdf",
                        "shared/cgt-calc settings",
                        "shared/cgt-calc c",
                    ],
                    [],
                    ["some events"],
                )
        assert set(failed) == {
            f"wrote outside its folders: {settings} (by {CORE_NAME})",
            "a report was kept: a.pdf",
            "not a file the app may keep: a.pdf",
            "a report was kept: b.pdf",
            "not a file the app may keep: b.pdf",
            f"left outside its folders: {home / 'shared' / 'cgt-calc c'}",
        }
        assert "Allowed outside" not in said.getvalue()
        missed = ["127.0.0.1:5", "127.0.0.1:6"]
        if sys.platform == "win32":
            missed.append("name planted.invalid")
        assert set(incomplete) == {
            "the control's planted file was missed",
            *(f"the control's request was missed: {one}. Seen: []" for one in missed),
            "some events",
            "wrong",
        }

    def test_an_app_that_was_started_before_is_not_recorded(self) -> None:
        """A later start would miss what happens only once."""
        for name in ("data", "cache"):
            with self.subTest(name), tempfile.TemporaryDirectory() as folder:
                home = Path(folder)
                (home / name).mkdir()
                recorder = mock.Mock()
                system = SYSTEM._replace(
                    recorder=recorder, data=home / "data", cache=home / "cache"
                )
                assert record.record(APP, system, home, []) == (
                    [],
                    ["the app has already been started on this machine"],
                )
                recorder.assert_not_called()

    def test_only_a_recording_without_a_reason_ends_as_a_pass(self) -> None:
        """The exit status is what makes the job red."""
        bad, unsure = "FAILED: bad\n", "INCOMPLETE: unsure\n"
        broken = "INCOMPLETE: the recording broke off: OSError('broken')\n"
        cases = {
            "nothing": (record.Finding([], []), 0, "PASSED: "),
            "a failure": (record.Finding(["bad"], []), 1, bad),
            "a gap": (record.Finding([], ["unsure"]), 2, unsure),
            "both": (record.Finding(["bad"], ["unsure"]), 1, bad + unsure),
            "an error": (OSError("broken"), 2, broken),
        }
        for name, (result, status, text) in cases.items():
            said = io.StringIO()
            with (
                self.subTest(name),
                mock.patch.object(record, "this_system", return_value=SYSTEM),
                mock.patch.object(record, "record", side_effect=[result]),
                contextlib.redirect_stdout(said),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                assert record.main(APP) == status
                if status:
                    assert said.getvalue() == text
                else:
                    assert said.getvalue().startswith(text)


@unittest.skipIf(os.name == "nt", "a script cannot be started as a program there")
class RunTest(unittest.TestCase):
    """How a start is run, and how the recording ends."""

    def test_tools_that_never_record_are_ended(self) -> None:
        """Both tools run here but show nothing, and the reason tells how they are."""
        with tempfile.TemporaryDirectory() as folder:
            tools = Path(folder) / "tools"
            tools.mkdir()
            for name, does in {
                "sudo": 'exec "$@"',
                "eslogger": "exec sleep 60",
                "tcpdump": "echo no such interface >&2; exit 3",
            }.items():
                (tools / name).write_text(f"#!/bin/sh\n{does}\n")
                (tools / name).chmod(0o755)
            recorder = record.Eslogger(Path(folder))
            with (
                mock.patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"),
                mock.patch.object(record, "SECONDS_TO_BE_READY", 0.5),
            ):
                with self.assertRaises(TimeoutError) as raised:  # noqa: PT027 - no pytest here
                    recorder.start()
                recorder.close()
            assert "tcpdump: exit status 3" in str(raised.exception)
            assert "no such interface" in str(raised.exception)
            assert recorder.tools["eslogger"].returncode == -signal.SIGKILL

    def test_both_tools_are_ended_and_read(self) -> None:
        """On macOS sudo keeps the signal to itself, and eslogger may stop in a line."""

        def seen(number: int, event: dict) -> str:
            return json.dumps(
                {
                    "global_seq_num": number,
                    "time": f"2026-01-01T00:00:0{number}.123456789Z",
                    "process": {"audit_token": {"pid": 7}, "ppid": 1},
                    "event": event,
                }
            )

        lines = [
            seen(1, {"open": {"fflag": 1, "file": {"path": "/read"}}}),
            seen(2, {"open": {"fflag": 3, "file": {"path": "/written"}}}),
            seen(3, {"exit": {"stat": 0, "what we did": "marker-9"}}),
        ]
        # 2026-01-01 00:00:00 UTC, before all of these.
        packet = "1767225600.5 (proc app:7, out) IP 127.0.0.1.5 > 127.0.0.1.9: tcp 0"
        with tempfile.TemporaryDirectory() as folder:
            tools = Path(folder) / "tools"
            tools.mkdir()
            (Path(folder) / "lines").write_text("\n".join([*lines, lines[0][:9]]))
            for name, does in {
                "sudo": 'trap : INT; env "$@"',
                "eslogger": f"cat '{folder}/lines'; exec sleep 60",
                "tcpdump": f"echo '{packet}'\n"
                "trap 'echo 0 packets dropped by kernel >&2; exit 0' INT\n"
                "for _ in $(seq 600); do sleep 0.1; done",
            }.items():
                (tools / name).write_text(f"#!/bin/sh\n{does}\n")
                (tools / name).chmod(0o755)
            recorder = record.Eslogger(Path(folder))
            with (
                mock.patch.dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"),
                mock.patch.object(time, "monotonic_ns", return_value=9),
                mock.patch.object(
                    socket.socket, "getsockname", return_value=("127.0.0.1", 9)
                ),
            ):
                try:
                    recorder.start()
                    found, _ = recorder.stop()
                    left = [tool.poll() for tool in recorder.tools.values()]
                finally:
                    recorder.close()
        assert None not in left
        assert recorder.lost == []
        assert [(kind, pid, what) for kind, pid, what, _ in found] == [
            ("connect", 7, "127.0.0.1:9"),
            ("write", 7, "/written"),
            ("end", 7, ""),
        ]

    def test_one_tool_that_cannot_be_ended_does_not_keep_the_other(self) -> None:
        """Both are tried, and the reason why the recording broke off is not replaced."""
        recorder = record.Eslogger(Path("raw"))
        first, second = (mock.Mock(**{"poll.return_value": None}) for _ in range(2))
        recorder.tools = {"eslogger": first, "tcpdump": second}
        said = io.StringIO()
        with (
            mock.patch.object(
                record, "call", side_effect=[OSError("not allowed"), None]
            ),
            contextlib.redirect_stderr(said),
        ):
            recorder.close()
        assert said.getvalue() == "eslogger may still be running: not allowed\n"
        second.wait.assert_called_once()

    def test_what_the_app_says_is_kept_apart_and_shown(self) -> None:
        """Its messages go to a pipe made during the recording, not to our own."""
        with tempfile.TemporaryDirectory() as folder:
            app = Path(folder) / "app"
            app.write_text("#!/bin/sh\necho figures\necho a message >&2\n")
            app.chmod(0o755)
            messages = io.StringIO()
            with contextlib.redirect_stderr(messages):
                _, said = record.Recorder(Path(folder)).run(app, {})
        assert (said, messages.getvalue().strip()) == ("figures\n", "a message")

    def test_an_app_that_hangs_is_stopped(self) -> None:
        """The time limit ends the wait, and does not only note that it has passed."""
        with tempfile.TemporaryDirectory() as folder:
            hang = 20
            app = Path(folder) / "app"
            app.write_text(f"#!/bin/sh\nexec sleep {hang}\n")
            app.chmod(0o755)
            began = time.monotonic()
            with (
                mock.patch.object(record, "SECONDS_FOR_A_START", 0.5),
                self.assertRaises(subprocess.TimeoutExpired),  # noqa: PT027 - no pytest here
            ):
                record.Recorder(Path(folder)).run(app, {})
        assert time.monotonic() - began < hang


STRACE = """\
10<strace> execve("/apps/start", ["/apps/start"], 0x7ffd /* 9 vars */) = 0
10<start> clone(child_stack=NULL, flags=CLONE_CHILD_SETTID|SIGCHLD) = 11<start>
11<a thread> openat(AT_FDCWD</home>, "read only", O_RDONLY|O_CLOEXEC) = 3</home/read only>
11<a thread> openat(AT_FDCWD</home>, "there already", O_WRONLY|O_CLOEXEC <unfinished ...>
10<start> openat(AT_FDCWD</home>, "refused", O_RDWR|O_CREAT, 0666) = -1 EACCES (Permission denied)
11<a thread> <... openat resumed>)           = 4</home/there already>
11<a thread> rename("/home/before", "/home/after") = 0
11<a thread> connect(5<TCP:[1]>, {sa_family=AF_INET, sin_port=htons(443), \
sin_addr=inet_addr("192.0.2.1")}, 16) = -1 EINPROGRESS (Operation now in progress)
11<a thread> +++ killed by SIGTERM +++
10<start> +++ exited with 0 +++
"""


class StraceTest(unittest.TestCase):
    """What the Linux recorder reads out of a recording."""

    def test_writes_requests_and_both_kinds_of_end_are_read(self) -> None:
        """A call that failed wrote nothing, but one that failed to connect did try."""
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "strace-0").write_text(STRACE, encoding="utf-8")
            strace = record.Strace(Path(folder))
            strace.runs = 1
            (events,) = strace.stop()
        assert [
            (kind, pid, what.replace(os.sep, "/")) for kind, pid, what, _ in events
        ] == [
            ("exec", 10, "/apps/start"),
            ("start", 11, "a thread"),
            ("write", 11, "/home/there already"),
            ("write", 11, "/home/before"),
            ("write", 11, "/home/after"),
            ("connect", 11, "192.0.2.1:443"),
            ("end", 11, ""),
            ("end", 10, ""),
        ]


def traced(provider: str, number: int, pid: int = 0, **values: str) -> str:
    """Write one event the way Windows does."""
    data = "".join(f'<Data Name="{name}">{one}</Data>' for name, one in values.items())
    return (
        f'<Event xmlns="http://schemas.microsoft.com/win/2004/08/events/event"><System>'
        f'<Provider Name="Microsoft-Windows-{provider}"/><EventID>{number}</EventID>'
        f'<Execution ProcessID="{pid}"/></System><EventData>{data}</EventData></Event>'
    )


def opened(file: str, path: str) -> str:
    """Write that a program asked to open a file that is there already."""
    # 0x01 in the upper byte: only open what is there already.
    asked = {"Irp": "0x1", "FileObject": file, "CreateOptions": "0x1000020"}
    return traced("Kernel-File", 12, 7, **asked, FileName=path)


def done(status: str) -> str:
    """Write how the last opening ended."""
    return traced("Kernel-File", 24, 7, Irp="0x1", Status=status)


def wrote(file: str, key: str, pid: int = 7) -> str:
    """Write that a program, or the system in its place, wrote to a file."""
    return traced("Kernel-File", 16, pid, FileObject=file, FileKey=key)


def closed(file: str, key: str) -> str:
    """Write that nothing uses this opening of the file any more."""
    return traced("Kernel-File", 14, 7, FileObject=file, FileKey=key)


# The kinds of the system's older events.
ABOUT_FILES = "{90cbdc39-4a3e-11d1-84f4-0000f80464e3}"
ABOUT_THREADS = "{3d6fa8d1-fe05-11d0-9dda-00c04fd7ba7c}"
# What the first event says of a recording that lost nothing, padded as Windows does it.
WHOLE = {"EventsLost": "       0", "BuffersLost": "       0"}


def older(number: int = 36, kind: str = ABOUT_FILES, **values: str) -> str:
    """Write one of those. Number 36 about files lists one that is open at the end."""
    data = "".join(f'<Data Name="{name}">{one}</Data>' for name, one in values.items())
    space = "http://schemas.microsoft.com/win/2004/08/events"
    return (
        f'<Event xmlns="{space}/event"><System>'
        '<Provider Guid="{9e814aad-3204-11d2-9a82-006008a86939}"/><EventID>0</EventID>'
        f'<Opcode>{number}</Opcode><Execution ProcessID="4"/></System>'
        f'<EventData>{data}</EventData><ExtendedTracingInfo xmlns="{space}/trace">'
        f"<EventGuid>{kind}</EventGuid></ExtendedTracingInfo></Event>"
    )


def was_open(key: str, path: str) -> str:
    """Write that a file was open."""
    return older(FileObject=key, FileName=path)


class EventTracingTest(unittest.TestCase):
    """What the Windows recorder reads out of a recording."""

    DISK, PIPE = r"\Device\HarddiskVolume3", r"\Device\NamedPipe\one"
    SESSIONS = (record.EventTracing.LISTING, record.EventTracing.SESSION)

    @contextlib.contextmanager
    def recorder(
        self,
        *events: str,
        before: tuple[str, ...] = (was_open("0x900", r"\Device\Else\$Synthetic.csv"),),
        call: Callable[..., None] = lambda *_: None,
        losses: Sequence[Mapping[str, str]] = (WHOLE, WHOLE),
    ) -> Iterator[record.EventTracing]:
        """Stand in for a machine with one disk, with these events and open files.

        `losses` is how much Windows says it lost, of the open files and of the rest.
        """

        def name_of(drive: str, buffer: ctypes.Array[ctypes.c_wchar], _: int) -> int:
            buffer.value = self.DISK if drive == "C:" else ""
            return drive == "C:"

        system = mock.Mock()
        system.kernel32.QueryDosDeviceW.side_effect = name_of
        with (
            tempfile.TemporaryDirectory() as folder,
            mock.patch.object(record, "call", call),
            mock.patch.object(ctypes, "windll", system, create=True),
        ):
            files = {"open.xml": before, "all.xml": events}
            for (name, content), told in zip(files.items(), losses, strict=True):
                head = traced("Kernel-EventTracing", 0, **told)
                text = f"<Events>{head}{''.join(content)}</Events>"
                (Path(folder) / name).write_text(text, encoding="utf-8")
            yield record.EventTracing(Path(folder))

    def read(
        self, *events: str, lost: tuple[str, ...] = (), **machine: Any
    ) -> list[tuple[str, int, str]]:
        """Read these events. `lost` is what has to be told about missing evidence."""
        with self.recorder(*events, **machine) as recorder:
            recorder.start()
            found, _ = recorder.stop()
        assert tuple(recorder.lost) == lost
        return [(kind, pid, what) for kind, pid, what, _ in found]

    def test_a_write_has_the_name_of_what_is_open(self) -> None:
        """The system gives a closed file's number to the next file."""
        found = self.read(
            opened("0xA0", rf"{self.DISK}\apps\file"),
            done("0x0"),
            wrote("0xA0", "0x10"),
            closed("0xA0", "0x10"),
            wrote("0xA0", "0x20"),
            # The end that made the pipe comes before the one that opened it.
            wrote("0xB0", "0x31"),
            opened("0xC0", self.PIPE),
            wrote("0xC0", "0x30"),
            wrote("0xB0", "0x41"),
            # Not found, and a link to another place: neither is ever closed.
            opened("0xD0", rf"{self.DISK}\apps\missing"),
            done("0xC0000034"),
            wrote("0xD0", "0x50"),
            opened("0xD0", rf"{self.DISK}\apps\link"),
            done("0x104"),
            wrote("0xD0", "0x60"),
        )
        assert [(kind, pid, what.partition(" (")[0]) for kind, pid, what in found] == [
            ("write", 7, r"C:\apps\file"),
            ("write", 7, f"{record.UNSEEN}: 0x20"),
            ("write", 7, self.PIPE),
            ("write", 7, self.PIPE),
            ("write", 7, f"{record.UNSEEN}: 0x41"),
            ("write", 7, f"{record.UNSEEN}: 0x50"),
            ("write", 7, f"{record.UNSEEN}: 0x60"),
        ]

    def test_a_write_by_the_system_has_the_names_around_it(self) -> None:
        """The system writes through an opening of its own, which is in no recording.

        Its file is the one that had the number just before or the one that had it next.
        """

        def used(path: str, key: str) -> tuple[str, ...]:
            whole = opened("0xA0", rf"{self.DISK}\{path}")
            return whole, done("0x0"), wrote("0xA0", key), closed("0xA0", key)

        by_the_system = 4

        def late(key: str) -> str:
            return wrote("0xF0", key, by_the_system)

        found = self.read(
            # The same file on both sides. Others had the number earlier and later.
            *used("first", "0x10"),
            *used("same", "0x10"),
            late("0x10"),
            late("0x10"),
            *used("same", "0x10"),
            *used("last", "0x10"),
            # Another file on each side.
            *used("before", "0x20"),
            late("0x20"),
            *used("after", "0x20"),
            # A name on one side only.
            late("0x30"),
            *used("after", "0x30"),
            late("0x30"),
            # Something unknown had the number first, and was closed.
            late("0x40"),
            closed("0xB0", "0x40"),
            *used("after", "0x40"),
        )
        *named, unknown = [what for _, pid, what in found if pid == by_the_system]
        assert named == [
            r"C:\same",
            r"C:\same",
            rf"C:\after{record.OR}C:\before",
            r"C:\after",
            r"C:\after",
        ]
        # What is known of it is told, to find the cause, but not the names of other files.
        assert unknown.startswith(f"{record.UNSEEN}: 0x40")
        assert "first {'FileObject': '0xF0', 'FileKey': '0x40'}" in unknown
        assert "event 14 of process 7 on None" in unknown
        assert unknown.count("event 14 of process 7 on a named file") == 1
        assert "after" not in unknown

    def test_a_file_that_was_open_already_has_its_name_from_the_system(self) -> None:
        """The system lists the open files under the same numbers, with other events."""
        path = rf"{self.DISK}\$Mft"
        before = (
            was_open("0x10", path),
            # The end of a file, which is no open one.
            older(35, FileObject="0x20", FileName=rf"{self.DISK}\deleted"),
            # The same number about something else, with and without values like a file's.
            older(kind=ABOUT_THREADS, FileObject="0x30", FileName=rf"{self.DISK}\else"),
            older(kind=ABOUT_THREADS),
        )
        events = [wrote("0xF0", key) for key in ("0x10", "0x20", "0x30")]
        said = io.StringIO()
        with contextlib.redirect_stdout(said):
            known, *unknown = [what for _, _, what in self.read(*events, before=before)]
        assert known == r"C:\$Mft"
        assert [what.partition(" (")[0] for what in unknown] == [
            f"{record.UNSEEN}: 0x20",
            f"{record.UNSEEN}: 0x30",
        ]
        # The list is of every program's files, so the public log gets no name from it.
        assert said.getvalue() == "Open before: 1 files.\n"

    def test_a_pass_may_include_one_file_without_a_name(self) -> None:
        """Only if nobody opened or closed it, and Windows itself wrote to it too.

        Windows' own process has the number 4 on every machine.
        """

        def start(*events: str) -> list[record.Event]:
            found = [record.Event(*one) for one in self.read(*events)]
            return [*STARTS, *found, *ENDS]

        def by_both(key: str) -> tuple[str, str]:
            return wrote("0xF0", key, 4), wrote("0xF1", key, CORE)

        allowed = start(*by_both("0x10"))
        assert judge(allowed) == ([], [])
        [line] = record.inventory(
            record.follow(allowed, FIRST, str(APP / "start")), [], SYSTEM
        )
        assert line.startswith(f"Allowed without a name: {record.UNSEEN}")
        assert "0x10" in line

        refused = {
            "a second one": (2, [*by_both("0x10"), *by_both("0x20")]),
            "a second one that Windows did not write to": (
                2,
                [*by_both("0x10"), wrote("0xF1", "0x20", CORE)],
            ),
            "Windows did not write to it": (1, [wrote("0xF1", "0x10", CORE)]),
            "closed": (1, [*by_both("0x10"), closed("0xB0", "0x10")]),
            "opened, but by no name": (
                1,
                [opened("0xA0", ""), wrote("0xA0", "0x10"), *by_both("0x10")],
            ),
        }
        for reason, (files, events) in refused.items():
            with self.subTest(reason):
                failed, incomplete = judge(start(*events))
                assert failed == []
                assert len(incomplete) == files
                assert all(record.UNSEEN in one for one in incomplete)

    def test_without_the_whole_evidence_no_file_without_a_name_is_allowed(self) -> None:
        """What is missing could be the file's name. The recording goes on all the same."""
        ran = []

        def refuse(*command: str | Path) -> None:
            ran.append(command)
            # Only one program at a time can have this list, and then there is none to read.
            if "NT Kernel Logger" in command:
                raise OSError("in use")
            if any(Path(part).name == "open.etl" for part in command):
                raise OSError("no such file")

        none, unread = "the list of open files is empty", "cannot be read: "
        no_number = "invalid literal for int() with base 0: '?'"
        path = r"\Device\Else\a"
        unusable = ("open files listed without a key or name: 1",)
        again = traced("Kernel-EventTracing", 0, EventsLost="0", BuffersLost="3")
        cases: dict[str, tuple[dict[str, Any], tuple[str, ...]]] = {
            "refused": (
                {"call": refuse},
                (
                    "Windows did not list the open files: in use",
                    f"the list of open files {unread}no such file",
                ),
            ),
            "empty": ({"before": ()}, (none,)),
            "without an open one": (
                {"before": (older(35, FileObject="0x10", FileName=""),)},
                (none,),
            ),
            "not readable": (
                {"before": (was_open("1", path), was_open("?", path))},
                (f"the list of open files {unread}{no_number}",),
            ),
            # A file can have more than one event that counts, and each of them matters.
            "a later count": (
                {"before": (was_open("0x900", path), again)},
                ("the list of open files lost 3 buffers",),
            ),
        }
        # Each of these could be about the file that has no name in the recording.
        rows = {
            "an empty name": was_open("0x10", ""),
            "no name": older(FileObject="0x10"),
            "no key": older(FileName=path),
            "key 0": was_open("0x0", path),
            "no values": older(),
            "an empty kind": older(kind=""),
            "no kind": older().replace("EventGuid", "Else"),
        }
        for name, row in rows.items():
            cases[name] = {"before": (was_open("0x900", path), row)}, unusable
        # Windows counts the lost events and the lost buffers of each file by themselves.
        for place, file in enumerate(("the list of open files", "the recording")):
            for parts in ("events", "buffers"):
                count = f"{parts.title()}Lost"
                silent = {one: "0" for one in WHOLE if one != count}
                for told, reason in (
                    (silent | {count: "1"}, f"{file} lost 1 {parts}"),
                    (silent, f"{file} does not say whether {parts} were lost"),
                ):
                    losses = (told, WHOLE) if place == 0 else (WHOLE, told)
                    cases[reason] = {"losses": losses}, (reason,)
        for name, (how, lost) in cases.items():
            with self.subTest(name):
                both = wrote("0xF0", "0x10", 4), wrote("0xF1", "0x10", CORE)
                # With nothing missing, a pass may include this one, as shown above.
                _, (_, _, what) = self.read(*both, **how, lost=lost)
                assert what.startswith(f"{record.UNSEEN}: 0x10")
        assert any(record.EventTracing.SESSION in command for command in ran)
        # The installer's last writes have to be on the disk before any recording.
        assert "Write-VolumeCache" in str(ran[0])

    def test_a_write_without_a_key_stays_unknown(self) -> None:
        """Without one, no other event shows which file it was, or who else used it."""
        by_windows, by_core = wrote("0xF0", "0x0", 4), wrote("0xF1", "0x0", CORE)
        around = opened("0xA0", rf"{self.DISK}\else"), wrote("0xA0", "0x0")
        for name, events in {
            "without other events": (by_windows, by_core),
            "between two of a named file": (*around, by_windows, by_core, *around),
        }.items():
            with self.subTest(name):
                [what] = [one for _, pid, one in self.read(*events) if pid == CORE]
                assert what.startswith(f"{record.UNSEEN}: 0x0")

    def test_only_its_own_sessions_are_ended(self) -> None:
        """Another program's session has the same name when Windows refuses this one's."""
        listing, main = record.EventTracing.LISTING, record.EventTracing.SESSION
        for refused, wanted in {
            (): [listing, main],
            (("create", listing),): [main],
            (("create", main),): [listing],
            (("update", main),): [listing, main],
            (("stop", listing), ("update", main)): [listing, main],
            # An end that was refused is tried again, once the recording is over.
            (("stop", main),): [listing, main],
            (("stop", listing),): [main, listing],
            (("stop", listing), ("create", main)): [listing],
        }.items():
            with self.subTest(refused):
                assert self.ended(*refused) == wanted

    def test_a_session_that_cannot_be_ended_is_told(self) -> None:
        """The other one is ended all the same."""
        listing, main = record.EventTracing.LISTING, record.EventTracing.SESSION
        # In the second case the recording itself also needs a second try, and comes later.
        for others in ((), (("stop", main),)):
            said = io.StringIO()
            with self.subTest(others), contextlib.redirect_stderr(said):
                assert self.ended(*[("stop", listing)] * 2, *others) == [main]
                told = f"{listing} may still be recording: not allowed\n"
                assert said.getvalue() == told

    def ended(self, *refused: tuple[str, str]) -> list[str]:
        """Tell which sessions a recording ends if each of these steps fails once."""
        left, ended = list(refused), []

        def call(*command: str | Path) -> None:
            if command[0] != "logman":
                return
            step = command[1], next(one for one in command if one in self.SESSIONS)
            if step in left:
                left.remove(step)
                raise OSError("not allowed")
            if step[0] == "stop":
                ended.append(step[1])

        with self.recorder(call=call) as recorder:
            with contextlib.suppress(OSError):
                recorder.start()
                recorder.stop()
            recorder.close()
        assert left == []
        return ended

    def test_a_refused_connection_has_its_program_and_address(self) -> None:
        """Another process may ask for a program, so the socket's maker counts.

        An address is its kind (2 or 23, low byte first), the port (443 is 0x01BB) and
        the address, which has four more bytes before it in the newer kind.
        """
        newer = "170001BB00000000" + "20010DB8" + "00" * 11 + "01" + "00000000"
        assert self.read(
            traced("Winsock-AFD", 1000, 4, Endpoint="0xE0", ProcessId="7"),
            *(
                traced("Winsock-AFD", number, 4, Endpoint="0xE0", **address)
                for number, address in {
                    1021: {
                        "AddressLen": "16",
                        "Address": "020001BBC0000201" + "00" * 8,
                    },
                    1007: {"AddressLen": "28", "Address": f"0x{newer}"},
                    1018: {"AddressLen": "2", "Address": "0100"},
                    1013: {"AddressLen": "0", "Address": ""},
                }.items()
            ),
            *(
                traced(
                    "Winsock-AFD",
                    1021,
                    7,
                    Endpoint="0xE1",
                    AddressLen="28",
                    Address=text,
                )
                for text in ("192.0.2.2:443", "[2001:db8::2]:443")
            ),
            traced("DNS-Client", 3006, 7, QueryName="wpad"),
        ) == [
            ("connect", 7, "192.0.2.1:443"),
            ("connect", 7, "2001:db8::1:443"),
            ("connect", 7, "an address written as '0100'"),
            ("connect", 7, "192.0.2.2:443"),
            ("connect", 7, "2001:db8::2:443"),
            ("connect", 7, "name wpad"),
        ]


if __name__ == "__main__":
    unittest.main()
