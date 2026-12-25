#!/usr/bin/env python3
"""The recorder must never pass a start that it did not see whole."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import record

HOME = Path("/home/someone")
APP = Path("/apps/test build")
SYSTEM = record.System(
    record.Recorder, HOME / "data", HOME / "cache" / "app", "start", "resources", []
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

    def test_a_write_elsewhere_or_a_request_fails(self) -> None:
        """A folder whose name only begins like the app's own is somewhere else."""
        beside = str(HOME / "cache" / "app2")
        events = [
            record.Event("write", HELPER, beside),
            record.Event("connect", CORE, "192.0.2.1:443"),
        ]
        assert judge([*STARTS, *events, *ENDS]).failed == [
            "contacted 192.0.2.1:443",
            f"wrote outside its folders: {beside}",
        ]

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


@unittest.skipIf(os.name == "nt", "a script cannot be started as a program there")
class RunTest(unittest.TestCase):
    """How a start is run."""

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
10 execve("/apps/start", ["/apps/start"], 0x7ffd /* 9 vars */) = 0
10 clone(child_stack=NULL, flags=CLONE_CHILD_SETTID|SIGCHLD) = 11
11 openat(AT_FDCWD</home>, "read only", O_RDONLY|O_CLOEXEC) = 3</home/read only>
11 openat(AT_FDCWD</home>, "there already", O_WRONLY|O_CLOEXEC <unfinished ...>
10 openat(AT_FDCWD</home>, "refused", O_RDWR|O_CREAT, 0666) = -1 EACCES (Permission denied)
11 <... openat resumed>)           = 4</home/there already>
11 rename("/home/before", "/home/after") = 0
11 connect(5<TCP:[1]>, {sa_family=AF_INET, sin_port=htons(443), \
sin_addr=inet_addr("192.0.2.1")}, 16) = -1 EINPROGRESS (Operation now in progress)
11 +++ killed by SIGTERM +++
10 +++ exited with 0 +++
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
            ("start", 11, ""),
            ("write", 11, "/home/there already"),
            ("write", 11, "/home/before"),
            ("write", 11, "/home/after"),
            ("connect", 11, "192.0.2.1:443"),
            ("end", 11, ""),
            ("end", 10, ""),
        ]


if __name__ == "__main__":
    unittest.main()
