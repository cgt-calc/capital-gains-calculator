#!/usr/bin/env python3
"""Record the packaged app's first start and judge all it wrote and contacted.

Usage: record.py APP, where APP is the unpacked folder (Linux), the app (macOS) or the
installed folder (Windows). The app must never have been started on this machine.

The operating system does the recording, for the window, its helpers and the Python core
alike. A copy of the app with planted faults then shows that the recorder works.
Exit status: 0 passed, 1 failed, 2 incomplete, which is never a pass.

The raw recordings hold details of the machine, so they stay in a temporary folder and
only paths and addresses of the app's own processes are printed.
"""

from __future__ import annotations

import contextlib
import ctypes
from dataclasses import dataclass, field
from datetime import datetime
from fnmatch import fnmatch
import getpass
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback
from typing import TYPE_CHECKING, NamedTuple
import xml.etree.ElementTree as ET

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

PACKAGE = json.loads((Path(__file__).parents[1] / "package.json").read_text())
NAME = PACKAGE["productName"]
BUNDLE = PACKAGE["build"]["appId"]

# The example's figures, as in the repository's golden report. The report leaves out the
# taxable gain, which is the gain less the 12,300 allowance.
FIGURES = {
    "disposals": "4",
    "proceeds": "£43,836.90",
    "costs": "£18,666.33",
    "gain": "£25,170.57",
    "taxable": "£12,870.57",
}

# What this start may leave behind. Chromium keeps the window's state in "window".
KEPT = [
    "checks.json",
    "rates.csv",
    "isins.csv",
    "fontconfig/CACHEDIR.TAG",
    "fontconfig/*.cache-*",
    "window/Local State",
    "window/Preferences",
    "window/DIPS*",
    "window/SharedStorage*",
    "window/Trust Tokens*",
    "window/Cookies*",
    "window/Network Persistent State",
    "window/TransportSecurity",
    "window/declarative_performance_observer.db*",
    "window/lockfile",
    "window/Network/*",
    "window/*Cache/*",
    "window/Crashpad/*",
    "window/Extension State/*",
    "window/Local Storage/*",
    "window/Session Storage/*",
    "window/Shared Dictionary/*",
    "window/blob_storage/*",
]

# Devices and pipes, which are no files. Shared memory is one, and so are Windows' network
# shares and its disks without a letter.
DEVICE = re.compile(r"/dev/(?!shm/)|/proc/|\\Device\\(?!Mup|Harddisk)")
# Not a pass, but no proof of a write outside the app's folders either.
UNSEEN = "something whose opening was not recorded"
# A pass may include one such file. The event of an opening does not say which key the file has,
# so an opening that no other event followed would not be known as one of this file.
NAMELESS = f"{UNSEEN}, which nobody closed and Windows itself wrote to"
# Between two names when a write was to one of them. No name can have this character.
OR = "\0"

SECONDS_FOR_A_START = 120
SECONDS_TO_BE_READY = 60


class Event(NamedTuple):
    """One thing a process did, in the order in which it happened."""

    kind: str  # start, exec, end, write or connect
    pid: int
    what: str = ""  # the program, the path or the address
    parent: int = 0


@dataclass
class Start:
    """All that one start of the app did, with every process that came from it."""

    programs: list[tuple[int, str]] = field(default_factory=list)
    running: dict[int, str] = field(default_factory=dict)
    # Each path and each address, with the programs that wrote to it or asked for it.
    writes: dict[str, set[str]] = field(default_factory=dict)
    requests: dict[str, set[str]] = field(default_factory=dict)


def follow(events: Iterable[Event], first: int, program: str) -> Start:
    """Follow the process `first` and its descendants from their start to their end."""
    start = Start()
    members: set[int] = set()
    for event in events:
        if event.kind in {"start", "exec"}:
            is_first = (
                event.pid == first
                and not members
                and os.path.normcase(event.what) == os.path.normcase(program)
            )
            same = event.kind == "exec" and event.pid in members
            if not (is_first or same or event.parent in members):
                # The system gave an ended process's number to another program.
                members.discard(event.pid)
                continue
            members.add(event.pid)
            start.running[event.pid] = event.what
            start.programs.append((event.pid, event.what))
        elif event.pid not in members:
            continue
        elif event.kind == "end":
            start.running.pop(event.pid, None)
        else:
            done = start.writes if event.kind == "write" else start.requests
            who = start.running.get(event.pid) or f"process {event.pid}"
            done.setdefault(event.what, set()).add(who)
    return start


def names_of(programs: Iterable[str]) -> list[str]:
    """Name programs without their places."""
    return sorted({re.split(r"[\\/]", one)[-1] for one in programs})


def by(programs: Iterable[str]) -> str:
    """Say whose doing it was."""
    return f"by {', '.join(names_of(programs))}"


def call(*command: str | Path) -> None:
    """Run one of the system's tools, and tell what it said if it fails."""
    done = subprocess.run(
        command, capture_output=True, encoding="utf-8", errors="replace", check=False
    )
    if done.returncode:
        said = f"{done.stdout[-500:]} {done.stderr[-500:]}"
        raise OSError(f"{command[0]} ended with {done.returncode}: {said}")


class Recorder:
    """Run programs, and tell afterwards what each of them did."""

    def __init__(self, raw: Path) -> None:
        """Keep the raw recording in `raw`."""
        self.raw = raw
        self.lost: list[str] = []

    def start(self) -> None:
        """Start recording, and return once the recorder is running."""

    def run(self, program: Path, planted: dict[str, str]) -> tuple[int, str]:
        """Run the app's measuring pass, and return its process and what it said."""
        with subprocess.Popen(
            [program, "--run-checks"],
            stdout=subprocess.PIPE,
            # Not this program's own: that was opened before the recording, so Windows could
            # not tell what the app's messages are written to.
            stderr=subprocess.PIPE,
            env={**os.environ, **planted},
            encoding="utf-8",
        ) as process:
            try:
                said, messages = process.communicate(timeout=SECONDS_FOR_A_START)
            except subprocess.TimeoutExpired:
                # Leaving this block waits for the app, however long it takes.
                process.kill()
                raise
        print(messages, file=sys.stderr)
        # The helpers may outlive the first process by a moment.
        time.sleep(3)
        return process.pid, said

    def stop(self) -> list[list[Event]]:
        """Stop, and return what happened during each run, or more than that."""
        raise NotImplementedError

    def close(self) -> None:
        """End whatever still records, however far the recording came."""


class Strace(Recorder):
    """Linux: `strace` follows a program and all its children, and nothing else."""

    LINE = re.compile(r"(\d+)<(.*?)>\s+(.*)")
    CALL = re.compile(r"(\w+)\((.*)\)\s+= (-?\d+|\?)", re.DOTALL)
    PATH = re.compile(r'(?:<([^<>]*)>, )?"((?:[^"\\]|\\.)*)"')
    ADDRESS = re.compile(r'sa_family=AF_INET6?, .*?htons\((\d+)\).*?"([^"]+)"')
    OPENED_TO_WRITE = re.compile(r"\b(O_WRONLY|O_RDWR|O_CREAT|O_TRUNC)\b")
    MAKES_FILES = (
        "open,openat,openat2,creat,rename,renameat,renameat2,link,linkat,symlink,"
        "symlinkat,mkdir,mkdirat,mknod,mknodat,truncate"
    )
    CONTACTS = "connect,sendto,sendmsg,sendmmsg"
    # Node asks for one ring of this size, and uses it only to wait for events.
    WAITING_RING = "io_uring_setup(256,"

    def __init__(self, raw: Path) -> None:
        """Count the runs, as each has a recording of its own."""
        super().__init__(raw)
        self.runs = 0

    def run(self, program: Path, planted: dict[str, str]) -> tuple[int, str]:
        """Run under strace. As root it lets Chromium's sandbox helper keep its rights."""
        kept = ("HOME", "PATH", "DISPLAY", "XAUTHORITY", "LANG")
        settings = {name: os.environ[name] for name in kept if name in os.environ}
        recording = self.raw / f"strace-{self.runs}"
        self.runs += 1
        strace = [
            str(shutil.which("strace")),
            # Y: each line names its thread, or its program where a thread has no name.
            *("-u", getpass.getuser(), "-f", "-yY", "-q", "-s", "300", "-o", recording),
            # Not signal=none: it also hides the end of a process that a signal stopped.
            "-e",
            f"trace=process,io_uring_setup,{self.MAKES_FILES},{self.CONTACTS}",
        ]
        given = [f"{name}={value}" for name, value in {**settings, **planted}.items()]
        # Only root may stop what root started, so the time limit is inside.
        limited = ["timeout", "--kill-after=5", str(SECONDS_FOR_A_START), *strace]
        run = subprocess.run(
            ["sudo", "env", "-i", *given, *limited, program, "--run-checks"],
            stdout=subprocess.PIPE,
            encoding="utf-8",
            check=False,
        )
        if run.returncode in {124, 137}:
            raise TimeoutError(f"the app did not end in {SECONDS_FOR_A_START} seconds")
        with recording.open(encoding="utf-8", errors="replace") as lines:
            return self._split(lines.readline())[0], run.stdout

    def stop(self) -> list[list[Event]]:
        """Read the recordings."""
        return [
            list(self._events(self.raw / f"strace-{run}")) for run in range(self.runs)
        ]

    def _events(self, recording: Path) -> Iterator[Event]:
        first = 0
        seen: set[int] = set()
        begun: dict[int, str] = {}
        with recording.open(encoding="utf-8", errors="replace") as lines:
            for line in lines:
                pid, name, text = self._split(line)
                first = first or pid
                if pid not in seen:
                    seen.add(pid)
                    # strace follows only the children of the program it started.
                    if pid != first:
                        yield Event("start", pid, name, first)
                if text.startswith("+++"):
                    seen.discard(pid)
                    yield Event("end", pid)
                elif text.endswith("<unfinished ...>"):
                    begun[pid] = text.removesuffix("<unfinished ...>")
                else:
                    resumed = re.match(r"<\.\.\. \w+ resumed>", text)
                    if resumed:
                        text = begun.pop(pid) + text[resumed.end() :]
                    yield from self._call(pid, text)

    def _split(self, line: str) -> tuple[int, str, str]:
        match = self.LINE.match(line)
        if not match:
            raise ValueError("strace wrote a line without a process.")
        return int(match[1]), match[2], match[3].strip()

    def _call(self, pid: int, text: str) -> Iterator[Event]:
        match = self.CALL.match(text)
        if not match:
            return
        name, values, result = match.groups()
        if name in self.CONTACTS.split(","):
            for port, address in self.ADDRESS.findall(values):
                yield Event("connect", pid, f"{address}:{port}")
        elif result.startswith("-") or result == "?":
            return
        elif name == "io_uring_setup":
            if not text.startswith(self.WAITING_RING):
                self.lost.append("a program could write files without strace seeing it")
        elif name in {"execve", "execveat"}:
            yield Event("exec", pid, self._paths(values)[0])
        elif name in self.MAKES_FILES.split(","):
            if name.startswith("open") and not self.OPENED_TO_WRITE.search(values):
                return
            # A link's other path is where it points, but a rename takes a file away.
            paths = self._paths(values)
            for path in paths if name.startswith("rename") else paths[-1:]:
                yield Event("write", pid, path)

    def _paths(self, values: str) -> list[str]:
        return [
            os.path.normpath(Path(folder) / path)
            for folder, path in self.PATH.findall(values)
        ]


class Eslogger(Recorder):
    """macOS: `eslogger` for processes and files, `tcpdump` for connections."""

    WATCHED = "fork exec exit create open rename link clone copyfile truncate"
    WRITING = 2  # FWRITE
    PACKET = re.compile(r"([\d.]+) \((.*?)\) IP6? \S+ > (\S+):")
    OWNER = re.compile(r"\be?proc [^:,]*:(\d+)")

    def __init__(self, raw: Path) -> None:
        """Keep the started tools, so that both can be ended again."""
        super().__init__(raw)
        self.tools: dict[str, subprocess.Popen[bytes]] = {}

    def start(self) -> None:
        """Start both, and wait until each has written something we did."""
        # eslogger leaves out its own process group, so it cannot share this one.
        self._start("eslogger", *self.WATCHED.split())
        # N, P and D: each packet's program, its process number and the direction. Written as
        # -kNPD they would be options of their own, and D lists the interfaces and ends.
        self._start("tcpdump", "-i", "pktap,all", "-k", "NPD", "-n", "-l", "-tt")
        self._flush()

    def _start(self, program: str, *options: str) -> None:
        with (
            (self.raw / program).open("wb") as output,
            (self.raw / f"{program}.err").open("wb") as errors,
        ):
            self.tools[program] = subprocess.Popen(
                ["sudo", program, *options],
                stdout=output,
                stderr=errors,
                start_new_session=True,
            )

    def _flush(self) -> None:
        """Run a program and ask for a connection until both have written it down."""
        marker = f"marker-{time.monotonic_ns()}"
        files = network = False
        ready = time.monotonic() + SECONDS_TO_BE_READY
        with socket.socket() as silent:
            silent.bind(("127.0.0.1", 0))
            address = silent.getsockname()
            while time.monotonic() < ready:
                subprocess.run(["/bin/test", "-e", marker], check=False)
                with socket.socket() as asking:
                    # macOS never answers for a port that nobody listens on but somebody
                    # holds. Waiting for it would take 75 seconds.
                    asking.settimeout(0)
                    asking.connect_ex(address)
                time.sleep(0.2)
                with (self.raw / "eslogger").open("rb") as output:
                    output.seek(max(0, output.seek(0, os.SEEK_END) - 2_000_000))
                    files = marker.encode() in output.read()
                asked = f"127.0.0.1:{address[1]}"
                network = any(asked == event.what for _, event in self._packets())
                if files and network:
                    return
        seen = f"files {files}, connections {network}"
        raise TimeoutError(f"not recording: {seen}. {self._state(address[1])}")

    def _state(self, port: int) -> str:
        """Tell how both tools are doing, with none of the machine's own traffic."""
        processes = subprocess.run(
            ["ps", "-A", "-o", "pgid=", "-o", "pid=", "-o", "stat=", "-o", "command="],
            capture_output=True,
            encoding="utf-8",
            check=False,
        ).stdout.splitlines()
        state = []
        for name, tool in self.tools.items():
            size = (self.raw / name).stat().st_size
            said = (self.raw / f"{name}.err").read_text(errors="replace")
            running = [one for one in processes if one.split()[0] == str(tool.pid)]
            state.append(
                f"{name}: exit status {tool.poll()}, processes {running}, "
                f"wrote {size} bytes, said {said[-500:]!r}"
            )
        ours = [
            line
            for line in (self.raw / "tcpdump").read_text(errors="replace").splitlines()
            if f"127.0.0.1.{port}" in line
        ]
        return "; ".join([*state, f"packets of our own: {ours[:3]}"])

    def close(self) -> None:
        """End both. Only root may, and sudo and its tool share a process group."""
        for name, tool in self.tools.items():
            if tool.poll() is not None:
                continue
            try:
                call("sudo", "kill", "-KILL", "--", f"-{tool.pid}")
                tool.wait(timeout=30)
            except (OSError, subprocess.TimeoutExpired) as error:
                # The other one has to end too, and an earlier error has to stay the last.
                print(f"{name} may still be running: {error}", file=sys.stderr)

    def stop(self) -> list[list[Event]]:
        """Stop both once the last events are written, and read them."""
        self._flush()
        # Asked this way, tcpdump tells how much it lost. sudo passes this signal on only
        # if the system says that a user sent it, and macOS does not say so.
        call("sudo", "kill", "-INT", "--", f"-{self.tools['tcpdump'].pid}")
        self.tools["tcpdump"].wait(timeout=30)
        self.close()
        dropped = re.search(
            r"(\d+) packets? dropped by kernel", (self.raw / "tcpdump.err").read_text()
        )
        if not dropped or dropped[1] != "0":
            self.lost.append("tcpdump lost packets, or did not say")
        timed = sorted([*self._files(), *self._packets()], key=lambda item: item[0])
        # One recording covers both runs.
        return [[event for _, event in timed]] * 2

    def _files(self) -> Iterator[tuple[float, Event]]:
        previous = None
        with (self.raw / "eslogger").open(encoding="utf-8") as lines:
            for line in lines:
                if not line.endswith("\n"):
                    # Cut off when eslogger was ended, so later than all that counts.
                    break
                message = json.loads(line)
                number = message["global_seq_num"]
                if previous is not None and number != previous + 1:
                    self.lost.append(f"eslogger lost {number - previous - 1} events")
                previous = number
                at = datetime.fromisoformat(message["time"]).timestamp()
                [(name, values)] = message["event"].items()
                event = self._event(name, message["process"], values)
                if event:
                    yield at, event
                if event and name == "rename":
                    # It also takes a file away from where it was.
                    yield at, event._replace(what=values["source"]["path"])

    def _event(self, name: str, process: dict, values: dict) -> Event | None:
        pid = process["audit_token"]["pid"]
        if name == "fork":
            # Until its exec the child runs its parent's program, which says nothing.
            return Event("start", values["child"]["audit_token"]["pid"], parent=pid)
        if name == "exec":
            new = values["target"]
            program = new["executable"]["path"]
            return Event("exec", new["audit_token"]["pid"], program, process["ppid"])
        if name == "exit":
            return Event("end", pid)
        if name == "open":
            if not values["fflag"] & self.WRITING:
                return None
            return Event("write", pid, values["file"]["path"])
        if name == "truncate":
            return Event("write", pid, values["target"]["path"])
        if name in {"create", "rename"}:
            made = values["destination"]
            if "existing_file" in made:
                return Event("write", pid, made["existing_file"]["path"])
            made = made["new_path"]
            return Event("write", pid, f"{made['dir']['path']}/{made['filename']}")
        # link, clone and copyfile
        file = values.get("target_filename") or values.get("target_name")
        return Event("write", pid, f"{values['target_dir']['path']}/{file}")

    def _packets(self) -> Iterator[tuple[float, Event]]:
        with (self.raw / "tcpdump").open(errors="replace") as lines:
            for line in lines:
                packet = self.PACKET.match(line)
                if not packet or re.search(r"\bin\b", packet[2]):
                    continue
                address = ":".join(packet[3].rsplit(".", 1))
                for pid in set(self.OWNER.findall(packet[2])):
                    yield float(packet[1]), Event("connect", int(pid), address)


class EventTracing(Recorder):
    """Windows: the event tracing built into the system, for all five subjects."""

    SESSION = "cgt-calc-test-build"
    PROCESS, FILE, NETWORK, SOCKETS, NAMES = (
        f"Microsoft-Windows-{name}"
        for name in (
            "Kernel-Process",
            "Kernel-File",
            "Kernel-Network",
            "Winsock-AFD",
            "DNS-Client",
        )
    )
    # Starts and ends; all that is done with files, as closing them comes only with the
    # rest; both IP versions; what programs ask of sockets; all.
    # The names' only mark is in the upper half, so a shorter mask would leave them out.
    SUBJECTS = (
        (PROCESS, "0x10"),
        (FILE, "0x18A0"),
        (NETWORK, "0x30"),
        (SOCKETS, "0x4"),
        (NAMES, "0xFFFFFFFFFFFFFFFF"),
    )
    OPENED, CLOSED, WRITTEN, RENAMED, LINKED, MADE = "12", "14", "16", "27", "28", "30"
    # The end of what was asked for, with its outcome. The second outcome is a link.
    DONE, FAILED, SENT_ELSEWHERE = "24", 0x80000000, 0x104
    # The ways of opening a file that replace what it held.
    REPLACING = (0, 4, 5)
    # Connecting and sending, over TCP and UDP and both IP versions.
    CONTACTS = ("10", "12", "26", "28", "42", "58")
    # A socket made, and an address given to it to send or connect to. The network's own
    # events do not name the program when a connection is refused.
    SOCKET_MADE, ADDRESSED = "1000", ("1007", "1013", "1018", "1021")
    IPV4, IPV6 = 2, 23
    NAME_ASKED = "3006"
    PIPE = "\\Device\\NamedPipe"
    # The number of Windows' own process, the same on every machine.
    WINDOWS = 4
    # The one session that can list the open files, and what it has to watch for that.
    LISTING, DISK_AND_FILE_NAMES, LISTED = "NT Kernel Logger", "0x300", "36"
    # Events of other kinds have that number too, such as a change of thread.
    ABOUT_FILES = "{90cbdc39-4a3e-11d1-84f4-0000f80464e3}"
    ROOM = ("-ow", "-bs", "1024", "-nb", "64", "512")
    SPACE = "{http://schemas.microsoft.com/win/2004/08/events/event}"

    def __init__(self, raw: Path) -> None:
        """Know nothing yet of any file, socket or pipe."""
        super().__init__(raw)
        self.drives = self._drives()
        self.opened: dict[str, str] = {}
        self.opening: dict[str, str] = {}
        self.pipes: dict[int, str] = {}
        self.owners: dict[str, int] = {}
        # The names each file's key had, one after the other. A write without a name is an
        # empty one among them, and `unseen` holds its key, its place and its values.
        self.names: dict[int, list[str]] = {}
        self.unseen: dict[str, tuple[int, int, dict[str, str]]] = {}
        # Each event of a file's key: its number, its process and the name it was opened by.
        self.about: dict[int, set[tuple[str, int, str | None]]] = {}
        # What this program started and has not ended yet. Nothing else is its to end.
        self.sessions: list[str] = []

    def start(self) -> None:
        """List the open files, then start. `logman` returns once a session is running."""
        # Windows keeps the installer's last writes in memory for a while, and could make
        # them in the name of the app when that loads the files. A recording without this
        # step had nine writes to the app's program files, and those with it had none.
        flush = f"Write-VolumeCache {Path.home().drive[:1]}"
        call("powershell", "-NoProfile", "-Command", flush)
        kernel = ("-p", "Windows Kernel Trace", self.DISK_AND_FILE_NAMES)
        try:
            self._begin(self.LISTING, *kernel, "-o", self.raw / "open.etl")
            # Windows lists them when such a session ends.
            self._end(self.LISTING)
        except OSError as error:
            # The recording goes on, to show what it can. Without the list it is no proof: a
            # file that was open already has no name then, or the name of a later one.
            self.lost.append(f"Windows did not list the open files: {error}")
        (subject, what), *others = self.SUBJECTS
        self._begin(self.SESSION, "-p", subject, what, "5", "-o", self.raw / "all.etl")
        for subject, what in others:
            added = ("-p", subject, what, "5")
            call("logman", "update", "trace", self.SESSION, *added, "-ets")

    def _begin(self, session: str, *what: str | Path) -> None:
        """Start a session. Windows refuses if somebody else's has the name."""
        call("logman", "create", "trace", session, *what, *self.ROOM, "-ets")
        self.sessions.append(session)

    def _end(self, session: str) -> None:
        call("logman", "stop", session, "-ets")
        self.sessions.remove(session)

    def _name_open_files(self) -> None:
        """Read the list from before the recording."""
        unusable = 0
        try:
            for system, values, event in self._read("open", "the list of open files"):
                number = system.findtext(f"{self.SPACE}Opcode")
                kind = event.findtext("{*}ExtendedTracingInfo/{*}EventGuid")
                # One that does not say its kind could be about a file.
                if number != self.LISTED or (kind and kind != self.ABOUT_FILES):
                    continue
                # What is called the object here is the key of the recording's writes.
                key = int(values.get("FileObject", "0"), 0)
                if key and (name := values.get("FileName")):
                    self.names[key] = [self._path(name)]
                else:
                    unusable += 1
        except (OSError, ValueError, ET.ParseError) as error:
            self.lost.append(f"the list of open files cannot be read: {error}")
        else:
            if unusable:
                self.lost.append(f"open files listed without a key or name: {unusable}")
            if not self.names:
                self.lost.append("the list of open files is empty")
        # Only how many: the list is of the whole machine, and most files are not the app's.
        print(f"Open before: {len(self.names)} files.")

    def close(self) -> None:
        """End the sessions this program started, as they would outlive it."""
        for session in list(self.sessions):
            try:
                self._end(session)
            except OSError as error:
                # An earlier failure led here, so the result is incomplete already.
                print(f"{session} may still be recording: {error}", file=sys.stderr)

    def stop(self) -> list[list[Event]]:
        """Stop the session and read it."""
        self._end(self.SESSION)
        self._name_open_files()
        events = [event for one in self._found() if (event := self._event(*one))]
        # One recording covers both runs.
        return [[self._explained(event) for event in events]] * 2

    def _drives(self) -> dict[str, str]:
        """Map the system's own names of the drives to their letters."""
        names = {}
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            buffer = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.QueryDosDeviceW(f"{letter}:", buffer, 1024):
                names[buffer.value] = f"{letter}:"
        return names

    def _found(self) -> Iterator[tuple[str, str, int, dict[str, str]]]:
        """Return each event's provider, number, process and values."""
        for system, values, _ in self._read("all", "the recording"):
            provider = system.find(f"{self.SPACE}Provider")
            execution = system.find(f"{self.SPACE}Execution")
            if provider is not None and execution is not None:
                number = system.findtext(f"{self.SPACE}EventID", "")
                pid = int(execution.get("ProcessID", "0"), 0)
                yield provider.get("Name", ""), number, pid, values

    def _read(
        self, name: str, what: str
    ) -> Iterator[tuple[ET.Element, dict[str, str], ET.Element]]:
        """Return what the system says of each event, its values and the event itself."""
        etl, text = self.raw / f"{name}.etl", self.raw / f"{name}.xml"
        call("tracerpt", etl, "-o", text, "-of", "XML", "-lr", "-y")
        # A lost buffer takes its events with it, and those are not among the lost events.
        counts = {"EventsLost": "events", "BuffersLost": "buffers"}
        said: set[str] = set()
        for _, element in ET.iterparse(text):  # noqa: S314 - our own recording
            if element.tag != f"{self.SPACE}Event":
                continue
            system = element.find(f"{self.SPACE}System")
            if system is not None:
                values = {
                    str(item.get("Name")): (item.text or "").strip()
                    for item in element.iter(f"{self.SPACE}Data")
                }
                for count, parts in counts.items():
                    if lost := values.get(count):
                        said.add(count)
                        if lost != "0":
                            self.lost.append(f"{what} lost {lost} {parts}")
                yield system, values, element
            element.clear()
        self.lost.extend(
            f"{what} does not say whether {parts} were lost"
            for count, parts in counts.items()
            if count not in said
        )

    def _event(
        self, provider: str, number: str, pid: int, values: dict[str, str]
    ) -> Event | None:
        if provider == self.PROCESS and number in {"1", "2"}:
            pid = int(values["ProcessID"], 0)
            if number == "2":
                return Event("end", pid)
            parent = int(values["ParentProcessID"], 0)
            return Event("start", pid, self._path(values["ImageName"]), parent)
        if provider == self.FILE:
            return self._file(number, pid, values)
        if provider == self.NETWORK and number in self.CONTACTS:
            return Event("connect", int(values["PID"], 0), self._address(values))
        if provider == self.SOCKETS and number == self.SOCKET_MADE:
            self.owners[values["Endpoint"]] = int(values["ProcessId"], 0)
        if provider == self.SOCKETS and number in self.ADDRESSED:
            # Without an address it goes where the socket is connected already.
            if not int(values["AddressLen"], 0):
                return None
            pid = self.owners.get(values["Endpoint"], pid)
            return Event("connect", pid, self._asked_for(values["Address"]))
        if provider == self.NAMES and number == self.NAME_ASKED:
            return Event("connect", pid, f"name {values['QueryName']}")
        return None

    def _file(self, number: str, pid: int, values: dict[str, str]) -> Event | None:
        path = self._path(values.get("FileName") or values.get("FilePath") or "")
        file, key = values.get("FileObject", ""), int(values.get("FileKey", "0"), 0)
        if self.opened.get(file, "").startswith(self.PIPE):
            self.pipes[key] = self.opened[file]
        self.about.setdefault(key, set()).add((number, pid, self.opened.get(file)))
        names = self.names.setdefault(key, [])
        # Closing something unknown gives its key free, so an earlier name says no more.
        name = self.opened.get(file) or (UNSEEN if number == self.CLOSED else "")
        if (name or number == self.WRITTEN) and names[-1:] != [name]:
            names.append(name)
        if number == self.DONE:
            # An open that failed or was sent elsewhere leaves nothing to close, and the
            # system gives its number to the next file too.
            file, status = self.opening.pop(values["Irp"], ""), int(values["Status"], 0)
            if status >= self.FAILED or status == self.SENT_ELSEWHERE:
                self.opened.pop(file, None)
            return None
        if number == self.OPENED:
            self.opened[file] = path
            self.opening[values["Irp"]] = file
            if int(values["CreateOptions"], 0) >> 24 not in self.REPLACING:
                return None
        elif number == self.CLOSED:
            # The system gives the closed file's number to the next one.
            self.opened.pop(file, None)
            return None
        elif number == self.WRITTEN:
            path = self.opened.get(file, "")
            if not path:
                path = f"{UNSEEN}: {key:#x} ({len(names)})"
                self.unseen.setdefault(path, (key, len(names) - 1, values))
        elif number not in {self.RENAMED, self.LINKED, self.MADE}:
            return None
        return Event("write", pid, path)

    def _explained(self, event: Event) -> Event:
        """Name a write whose file was not opened in the recording, or tell what is known.

        A program that makes a pipe does not open its own end. The system marks that end by
        adding one to the key of the other end, and no file has an odd key.

        The system also writes to a file by itself, after the program did. The file is then
        the one that had the key just before, or the one that had it next.
        """
        if event.what not in self.unseen:
            return event
        key, place, values = self.unseen[event.what]
        if not key:
            # Then nothing tells which other events were about the same file.
            return event._replace(what=f"{event.what}, first {values}")
        if key - 1 in self.pipes:
            return event._replace(what=self.pipes[key - 1])
        around = set(self.names[key][max(place - 1, 0) : place + 2]) - {""}
        if around and UNSEEN not in around:
            return event._replace(what=OR.join(sorted(around)))
        what, about = event.what, self.about[key]
        only_written = {(number, name) for number, _, name in about} == {
            (self.WRITTEN, None)
        }
        by_windows = self.WINDOWS in {pid for _, pid, _ in about}
        # What is missing from the recording could be what would have named the file.
        if only_written and by_windows and not self.lost:
            what = what.replace(UNSEEN, NAMELESS)
        # Any program can have opened a file under this key, so its name is not told.
        known = sorted(
            {
                f"event {number} of process {pid} on {'a named file' if name else None}"
                for number, pid, name in about
            }
        )
        return event._replace(what=", ".join([what, f"first {values}", *known]))

    def _path(self, path: str) -> str:
        for device, letter in self.drives.items():
            if path.startswith(f"{device}\\"):
                return letter + path.removeprefix(device)
        return path

    def _address(self, values: dict[str, str]) -> str:
        """Return the address and port, which may come as numbers in network order."""
        address, port = values["daddr"], int(values["dport"], 0)
        if address.isdecimal():
            address = str(ipaddress.IPv4Address(int(address).to_bytes(4, "little")))
            port = int.from_bytes(port.to_bytes(2, "little"), "big")
        return f"{address}:{port}"

    def _asked_for(self, written: str) -> str:
        """Return the address and port a program gave, written as bytes or as text."""
        if re.fullmatch(r"([\d.]+|\[[\da-fA-F:.]+\]):\d+", written):
            return re.sub(r"[\[\]]", "", written)
        with contextlib.suppress(ValueError):
            given = bytes.fromhex(written.removeprefix("0x"))
            kind, port = int.from_bytes(given[:2], "little"), int.from_bytes(given[2:4])
            if kind == self.IPV4:
                return f"{ipaddress.IPv4Address(given[4:8])}:{port}"
            if kind == self.IPV6:
                return f"{ipaddress.IPv6Address(given[8:24])}:{port}"
        return f"an address written as {written!r}"


class System(NamedTuple):
    """Where one system keeps things."""

    recorder: type[Recorder]
    data: Path
    cache: Path
    program: str  # what a user starts, inside the app
    resources: str
    # Where the system's services leave files for an app.
    shared: list[Path]
    # Allowed outside the app's folders: the files that other programs of the system leave for
    # the app, and the app's own writes, each as a regular expression for the path and a
    # pattern for the name of the program that writes there. A place on macOS is here only if
    # a recording had it.
    left: tuple[Path, ...] = ()
    own: tuple[tuple[str, str], ...] = ()


def this_system() -> System:
    """Describe the system this runs on."""
    home = Path.home()
    if sys.platform == "darwin":
        library = home / "Library"
        temporary, caches = (
            Path(
                subprocess.check_output(["getconf", place], text=True).strip()
            ).resolve()
            for place in ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR")
        )
        lists = library / "Application Support" / "com.apple.sharedfilelist"
        recent = lists / "com.apple.LSSharedFileList.ApplicationRecentDocuments"
        return System(
            Eslogger,
            library / "Application Support" / NAME,
            library / "Caches" / NAME,
            f"Contents/MacOS/{NAME}",
            "Contents/Resources",
            [library, temporary, caches],
            # The window's settings, and the list of recent documents that macOS keeps for
            # each app.
            (library / "Preferences" / f"{BUNDLE}.plist", recent / f"{BUNDLE}.sfl4"),
            # The drawing library's compiled code, for the window and for one of its helpers.
            # Every folder with a number for its name had only the two files allowed in it.
            tuple(
                (re.escape(str(caches / BUNDLE)) + place, program)
                for program, places in {
                    NAME: (r"(/com\.apple\.metalfe)?",),
                    f"{NAME} Helper": (
                        r"\.helper(/com\.apple\.(gpuarchiver|metalfe|metal))?",
                        r"\.helper/com\.apple\.metal/[0-9]+_[0-9]+(/functions\.(data|list))?",
                        r"\.helper/com\.apple\.metal/[0-9]+(/libraries\.(data|list))?",
                    ),
                }.items()
                for place in places
            ),
        )
    if sys.platform == "win32":
        local = Path(os.environ["LOCALAPPDATA"])
        shared = [local, Path(os.environ["APPDATA"]), Path(tempfile.gettempdir())]
        program = f"{NAME}.exe"
        data = local / NAME
        disk = Path(local.anchor)
        return System(
            EventTracing,
            data,
            data / "Cache",
            program,
            "resources",
            shared,
            # The disk's own table of files and its journal. Windows writes them itself, in
            # the name of whatever program changes a file.
            own=tuple(
                (re.escape(str(disk / name)), "*") for name in ("$Mft", "$LogFile")
            ),
        )
    return System(
        Strace,
        home / ".local" / "share" / NAME,
        home / ".cache" / NAME,
        "start.sh",
        "resources",
        [home],
    )


def named_files(system: System) -> set[str]:
    """List what carries the app's name outside its folders, whoever made it."""
    found = set()
    for place in system.shared:
        for folder, folders, names in os.walk(place):
            found |= {
                path
                for name in (*folders, *names)
                if "cgt-calc" in name.lower()
                and not is_inside(path := str(Path(folder) / name), system)
            }
            # Windows keeps old names of its folders as links, and one leads to the folder
            # it is in. os.walk leaves out only the other kind of link by itself.
            folders[:] = [
                name for name in folders if not os.path.isjunction(Path(folder) / name)
            ]
    return found


def is_within(path: str | Path, folder: str | Path) -> bool:
    """Tell whether a path is this folder or in it."""
    place, top = os.path.normcase(path), os.path.normcase(folder)
    # Without a name of its own, a folder would be the one above all others.
    return bool(top) and (place == top or place.startswith(top + os.sep))


def is_inside(path: str, system: System) -> bool:
    """Tell whether a path is one of the app's two folders, in them, or above them.

    What is above them is itself a folder, which a new home may not have yet.
    """
    return all(
        any(
            is_within(one, folder) or is_within(folder, one)
            for folder in (system.data, system.cache)
        )
        for one in path.split(OR)
    )


def is_allowed_outside(path: str, programs: Iterable[str], system: System) -> bool:
    """Tell whether a path is a device, or a place where each of these programs may write."""
    return OR not in path and (
        bool(DEVICE.match(path))
        or all(
            any(
                re.fullmatch(place, path) and fnmatch(name, who)
                for place, who in system.own
            )
            for name in names_of(programs)
        )
    )


def allowed_nameless(start: Start) -> list[str]:
    """Find the one file without a name that a pass may include, if it is the only one."""
    unseen = [path for path in start.writes if path.startswith(UNSEEN)]
    return unseen if len(unseen) == 1 and unseen[0].startswith(NAMELESS) else []


def left_behind(folders: Iterable[Path]) -> list[str]:
    """Find a report, the example's figures or an unexpected file in the app's folders."""
    amounts = [amount.lstrip("£") for amount in FIGURES.values() if "." in amount]
    spellings = [
        spelling.encode(encoding)
        for amount in amounts
        for spelling in (amount, amount.replace(",", ""))
        for encoding in ("utf-8", "utf-16-le")
    ]
    problems = []
    for folder in folders:
        for path in folder.rglob("*"):
            if not path.is_file() or path.is_symlink():
                continue
            name = path.relative_to(folder).as_posix()
            content = path.read_bytes()
            if path.suffix.lower() == ".pdf" or content.startswith(b"%PDF"):
                problems.append(f"a report was kept: {name}")
            if any(spelling in content for spelling in spellings):
                problems.append(f"figures were kept: {name}")
            # On Windows the cache folder is inside the other one.
            if not any(fnmatch(name.removeprefix("Cache/"), kind) for kind in KEPT):
                problems.append(f"not a file the app may keep: {name}")
    return problems


def make_control(app: Path, system: System, folder: Path) -> Path:
    """Copy the app and plant the faults in the copy."""
    control = folder / f"control{app.suffix}"
    if sys.platform == "linux":
        # Chromium's sandbox helper has to stay root's.
        subprocess.run(["sudo", "cp", "-a", app, control], check=True)
    else:
        shutil.copytree(app, control, symlinks=True)
    resources = control / system.resources
    (resources / "app.asar").rename(resources / "original.asar")
    shutil.copytree(Path(__file__).parent / "control", resources / "app")
    return control


class Finding(NamedTuple):
    """Why the proof did not pass."""

    failed: list[str]
    incomplete: list[str]


def judge(start: Start, system: System, app: Path, first: int, said: str) -> Finding:
    """Judge what the app's own start did, and whether the recording shows all of it."""
    outside = {
        path: by(programs)
        for path, programs in sorted(start.writes.items())
        if not is_inside(path, system)
        if not is_allowed_outside(path, programs, system)
        if path not in allowed_nameless(start)
    }
    unknown = {path for path in outside if path.startswith(UNSEEN) or OR in path}
    failed = [
        f"contacted {address} ({by(programs)})"
        for address, programs in sorted(start.requests.items())
    ]
    failed += [
        f"wrote outside its folders: {path} ({who})"
        for path, who in outside.items()
        if path not in unknown
    ]
    core = app / system.resources / "core" / ("core.exe" if os.name == "nt" else "core")
    others = [
        os.path.normcase(program) for pid, program in start.programs if pid != first
    ]
    helpers = [
        program
        for program in others
        # Chromium starts some helpers through this name of the running program.
        if program == "/proc/self/exe" or program.startswith(os.path.normcase(app))
        if program != os.path.normcase(core)
    ]
    incomplete = [
        reason
        for reason, missing in {
            "the app's first process is not in the recording": not start.programs,
            "the core is not among its children": os.path.normcase(core) not in others,
            "Chromium's helpers are not among its children": not helpers,
        }.items()
        if missing
    ]
    incomplete += [
        f"no recorded end: {program or 'a process'} ({pid})"
        for pid, program in start.running.items()
    ]
    incomplete += [
        f"wrote {what} ({who})" for what, who in outside.items() if what in unknown
    ]
    try:
        told = json.loads(said)
    except ValueError:
        incomplete.append("the app did not report its figures")
    else:
        if told != {"pid": first, "figures": FIGURES}:
            incomplete.append("the app reported other figures or another process")
    return Finding(failed, incomplete)


def inventory(start: Start, left: Iterable[str], system: System) -> list[str]:
    """List all that the app wrote, and what other programs left for it.

    What is allowed nowhere is not in this list, but among the reasons for a failure.
    """
    written = sorted(start.writes.items())
    return [
        *(
            f"Wrote: {path} ({by(programs)})"
            for path, programs in written
            if is_inside(path, system)
        ),
        *(
            f"Allowed outside: {path} (by another program)"
            for path in sorted(left)
            if Path(path) in system.left
        ),
        *(
            f"Allowed outside: {path} ({by(programs)})"
            for path, programs in written
            if not is_inside(path, system)
            if is_allowed_outside(path, programs, system)
        ),
        *(
            f"Allowed without a name: {path} ({by(start.writes[path])})"
            for path in allowed_nameless(start)
        ),
    ]


def check_left_behind(folder: Path) -> list[str]:
    """Show that each kind of planted report, figure and unknown file would be found."""
    planted = {
        "report.bin": b"%PDF-1.7",
        "report.pdf": b"a report in another form",
        "checks.json": b'{"gain": 25170.57}',
        "rates.csv": b"25,170.57",
        "isins.csv": "25,170.57".encode("utf-16-le"),
        "unknown.txt": b"nothing",
    }
    folder.mkdir()
    for name, content in planted.items():
        (folder / name).write_bytes(content)
    wanted = {
        "a report was kept: report.bin",
        "a report was kept: report.pdf",
        "figures were kept: checks.json",
        "figures were kept: rates.csv",
        "figures were kept: isins.csv",
        *(
            f"not a file the app may keep: {name}"
            for name in ("report.bin", "report.pdf", "unknown.txt")
        ),
    }
    missed = wanted.symmetric_difference(left_behind([folder]))
    return [f"wrong about a planted file: {one}" for one in sorted(missed)]


def shown(text: str, system: System) -> str:
    """Name the app's folders and the home folder instead of saying where they are."""
    # On Windows the cache folder is inside the other one, so it comes first.
    places = {system.cache: "cache", system.data: "data", Path.home(): "~"}
    for place, name in places.items():
        text = text.replace(str(place), name)
    return text.replace(OR, " or ")


def record(app: Path, system: System, raw: Path, ports: list[int]) -> Finding:
    """Record the app and then the control, and judge the control first."""
    if system.data.exists() or system.cache.exists():
        return Finding([], ["the app has already been started on this machine"])
    control = make_control(app, system, raw)
    # The copy carries the app's name too, so it comes first.
    before = named_files(system)
    planted_file = str(raw / "planted.txt")
    planted_requests = [f"127.0.0.1:{port}" for port in ports]
    if sys.platform == "win32":
        planted_requests.append("name planted.invalid")
    recorder = system.recorder(raw)
    try:
        recorder.start()
        first, said = recorder.run(app / system.program, {})
        kept = left_behind({system.data, system.cache})
        after = named_files(system) - before
        control_first, _ = recorder.run(
            control / system.program,
            {"PLANTED_FILE": planted_file, "PLANTED_PORTS": ",".join(map(str, ports))},
        )
        app_events, control_events = recorder.stop()
    finally:
        recorder.close()

    faulty = follow(control_events, control_first, str(control / system.program))
    start = follow(app_events, first, str(app / system.program))
    finding = judge(start, system, app, first, said)
    finding.failed.extend(kept)
    if planted_file not in faulty.writes:
        finding.incomplete.append("the control's planted file was missed")
    finding.incomplete.extend(
        f"the control's request was missed: {one}. Seen: {sorted(faulty.requests)}"
        for one in planted_requests
        if one not in faulty.requests
    )
    finding.incomplete.extend(recorder.lost)
    finding.incomplete.extend(check_left_behind(raw / "planted"))

    # What the app wrote itself is judged above, by who wrote it.
    left = after - start.writes.keys()
    finding.failed.extend(
        f"left outside its folders: {path}"
        for path in sorted(left)
        if Path(path) not in system.left
    )
    # On Linux each thread has a number of its own.
    processes = len({pid for pid, _ in start.programs})
    print(f"Processes and threads: {processes}. Requests: {len(start.requests)}.")
    for line in inventory(start, left, system):
        print(shown(line, system))
    return finding


def main(app: Path) -> int:
    """Record and print the result."""
    system = this_system()
    with (
        tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder,
        socket.create_server(("127.0.0.1", 0)) as answering,
        socket.socket() as refusing,
    ):
        # Nothing listens here, and nobody else can take the port.
        refusing.bind(("127.0.0.1", 0))
        ports = [one.getsockname()[1] for one in (answering, refusing)]
        try:
            finding = record(app, system, Path(folder).resolve(), ports)
        except Exception as error:  # noqa: BLE001 - whatever broke it, it is no pass
            traceback.print_exc()
            finding = Finding([], [f"the recording broke off: {error!r}"])
    for reason in finding.failed:
        print(f"FAILED: {shown(reason, system)}")
    for reason in finding.incomplete:
        print(f"INCOMPLETE: {shown(reason, system)}")
    if finding.failed:
        return 1
    if finding.incomplete:
        return 2
    print(
        "PASSED: files only in the app's two folders or allowed above, no request, "
        "nothing kept."
    )
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(main(Path(sys.argv[1]).resolve()))
