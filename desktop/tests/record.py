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

SECONDS_FOR_A_START = 120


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
    writes: set[str] = field(default_factory=set)
    requests: set[str] = field(default_factory=set)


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
        elif event.kind == "write":
            start.writes.add(event.what)
        else:
            start.requests.add(event.what)
    return start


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
            env={**os.environ, **planted},
            encoding="utf-8",
        ) as process:
            try:
                said, _ = process.communicate(timeout=SECONDS_FOR_A_START)
            except subprocess.TimeoutExpired:
                # Leaving this block waits for the app, however long it takes.
                process.kill()
                raise
        # The helpers may outlive the first process by a moment.
        time.sleep(3)
        return process.pid, said

    def stop(self) -> list[list[Event]]:
        """Stop, and return what happened during each run, or more than that."""
        raise NotImplementedError


class Strace(Recorder):
    """Linux: `strace` follows a program and all its children, and nothing else."""

    LINE = re.compile(r"(\d+)\s+(.*)")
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
            *("-u", getpass.getuser(), "-f", "-y", "-q", "-s", "300", "-o", recording),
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
            return int(lines.readline().split()[0]), run.stdout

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
                pid, text = self._split(line)
                first = first or pid
                if pid not in seen:
                    seen.add(pid)
                    # strace follows only the children of the program it started.
                    if pid != first:
                        yield Event("start", pid, parent=first)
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

    def _split(self, line: str) -> tuple[int, str]:
        match = self.LINE.match(line)
        if not match:
            raise ValueError("strace wrote a line without a process.")
        return int(match[1]), match[2].strip()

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

    def start(self) -> None:
        """Start both, and wait until each shows that it is running."""
        # eslogger leaves out its own process group, so it cannot share this one.
        self.files = self._start("eslogger", *self.WATCHED.split())
        # N, P and D: each packet's program, its process number and the direction.
        self.network = self._start(
            "tcpdump", "-i", "pktap,all", "-kNPD", "-n", "-l", "-tt"
        )
        self._wait_for("tcpdump.err", "listening on")
        self._flush()

    def _start(self, program: str, *options: str) -> subprocess.Popen[bytes]:
        with (
            (self.raw / program).open("wb") as output,
            (self.raw / f"{program}.err").open("wb") as errors,
        ):
            return subprocess.Popen(
                ["sudo", program, *options],
                stdout=output,
                stderr=errors,
                start_new_session=True,
            )

    def _wait_for(self, name: str, text: str) -> None:
        for _ in range(100):
            if text in (self.raw / name).read_text(errors="replace"):
                return
            time.sleep(0.2)
        errors = (self.raw / name).read_text(errors="replace")
        raise TimeoutError(f"{name} did not start: {errors[:300]}")

    def _flush(self) -> None:
        """Run a program of our own until eslogger has written that it saw it."""
        marker = self.raw / f"marker-{time.monotonic_ns()}"
        for _ in range(100):
            subprocess.run(["/bin/test", "-e", marker], check=False)
            with (self.raw / "eslogger").open("rb") as output:
                output.seek(max(0, output.seek(0, os.SEEK_END) - 2_000_000))
                if marker.name.encode() in output.read():
                    return
            time.sleep(0.2)
        errors = (self.raw / "eslogger.err").read_text()
        raise TimeoutError(f"eslogger shows no events: {errors[:300]}")

    def stop(self) -> list[list[Event]]:
        """Stop both once the last events are written, and read them."""
        self._flush()
        for process in (self.files, self.network):
            subprocess.run(["sudo", "kill", "-INT", str(process.pid)], check=True)
            process.wait(timeout=30)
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
    """Windows: the event tracing built into the system, for all four subjects."""

    SESSION = "cgt-calc-test-build"
    PROCESS, FILE, NETWORK, NAMES = (
        f"Microsoft-Windows-{name}"
        for name in ("Kernel-Process", "Kernel-File", "Kernel-Network", "DNS-Client")
    )
    # Starts and ends; opening, writing, renaming and making files; both IP versions; all.
    # The names' only mark is in the upper half, so a shorter mask would leave them out.
    SUBJECTS = (
        (PROCESS, "0x10"),
        (FILE, "0x1A80"),
        (NETWORK, "0x30"),
        (NAMES, "0xFFFFFFFFFFFFFFFF"),
    )
    OPENED, WRITTEN, RENAMED, LINKED, MADE = "12", "16", "27", "28", "30"
    # The ways of opening a file that replace what it held.
    REPLACING = (0, 4, 5)
    # Connecting and sending, over TCP and UDP and both IP versions.
    CONTACTS = ("10", "12", "26", "28", "42", "58")
    NAME_ASKED = "3006"

    def start(self) -> None:
        """Start the session. `logman` returns once it is running."""
        where = ["-ow", "-o", self.raw / "all.etl", "-bs", "1024", "-nb", "64", "512"]
        for number, (subject, what) in enumerate(self.SUBJECTS):
            action = "update" if number else "create"
            extra = [] if number else where
            subject_and_level = ["-p", subject, what, "5"]
            self._logman(action, "trace", self.SESSION, *subject_and_level, *extra)

    def _logman(self, *command: str | Path) -> None:
        subprocess.run(
            ["logman", *command, "-ets"], check=True, stdout=subprocess.DEVNULL
        )

    def stop(self) -> list[list[Event]]:
        """Stop the session and read it."""
        self._logman("stop", self.SESSION)
        text = self.raw / "all.xml"
        subprocess.run(
            ["tracerpt", self.raw / "all.etl", "-o", text, "-of", "XML", "-lr", "-y"],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        self.drives = self._drives()
        self.opened: dict[str, str] = {}
        events = [event for one in self._found(text) if (event := self._event(*one))]
        # One recording covers both runs.
        return [events] * 2

    def _drives(self) -> dict[str, str]:
        """Map the system's own names of the drives to their letters."""
        names = {}
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            buffer = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.QueryDosDeviceW(f"{letter}:", buffer, 1024):
                names[buffer.value] = f"{letter}:"
        return names

    def _found(self, text: Path) -> Iterator[tuple[str, str, int, dict[str, str]]]:
        """Return each event's provider, number, process and values."""
        space = "{http://schemas.microsoft.com/win/2004/08/events/event}"
        counted = False
        for _, element in ET.iterparse(text):  # noqa: S314 - our own recording
            if element.tag != f"{space}Event":
                continue
            values = {
                str(item.get("Name")): (item.text or "").strip()
                for item in element.iter(f"{space}Data")
            }
            if "EventsLost" in values:
                counted = True
                if values["EventsLost"] != "0":
                    self.lost.append(f"tracing lost {values['EventsLost']} events")
            system = element.find(f"{space}System")
            provider = system.find(f"{space}Provider") if system is not None else None
            execution = system.find(f"{space}Execution") if system is not None else None
            if system is not None and provider is not None and execution is not None:
                number = system.findtext(f"{space}EventID", "")
                pid = int(execution.get("ProcessID", "0"), 0)
                yield provider.get("Name", ""), number, pid, values
            element.clear()
        if not counted:
            self.lost.append("the recording does not say whether events were lost")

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
        if provider == self.NAMES and number == self.NAME_ASKED:
            return Event("connect", pid, f"name {values['QueryName']}")
        return None

    def _file(self, number: str, pid: int, values: dict[str, str]) -> Event | None:
        path = self._path(values.get("FileName") or values.get("FilePath") or "")
        if number == self.OPENED:
            self.opened[values["FileObject"]] = path
            if int(values["CreateOptions"], 0) >> 24 not in self.REPLACING:
                return None
        elif number == self.WRITTEN:
            path = self.opened.get(values["FileObject"], "a file opened earlier")
        elif number not in {self.RENAMED, self.LINKED, self.MADE}:
            return None
        return Event("write", pid, path)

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


class System(NamedTuple):
    """Where one system keeps things."""

    recorder: type[Recorder]
    data: Path
    cache: Path
    program: str  # what a user starts, inside the app
    resources: str
    # Where the system's services leave files for an app.
    shared: list[Path]


def this_system() -> System:
    """Describe the system this runs on."""
    home = Path.home()
    if sys.platform == "darwin":
        library = home / "Library"
        places = ("DARWIN_USER_TEMP_DIR", "DARWIN_USER_CACHE_DIR")
        own = [
            subprocess.check_output(["getconf", place], text=True) for place in places
        ]
        return System(
            Eslogger,
            library / "Application Support" / NAME,
            library / "Caches" / NAME,
            f"Contents/MacOS/{NAME}",
            "Contents/Resources",
            [library, *(Path(place.strip()) for place in own)],
        )
    if sys.platform == "win32":
        local = Path(os.environ["LOCALAPPDATA"])
        shared = [local, Path(os.environ["APPDATA"]), Path(tempfile.gettempdir())]
        program = f"{NAME}.exe"
        data = local / NAME
        return System(EventTracing, data, data / "Cache", program, "resources", shared)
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
    return {
        path
        for place in system.shared
        for folder, folders, names in os.walk(place)
        for name in (*folders, *names)
        if "cgt-calc" in name.lower()
        and not is_inside(path := str(Path(folder) / name), system)
    }


def is_inside(path: str, system: System) -> bool:
    """Tell whether a path is one of the app's two folders, in them, or above them.

    What is above them is itself a folder, which a new home may not have yet.
    """
    place = os.path.normcase(path)
    return any(
        place == folder
        or place.startswith(folder + os.sep)
        or folder.startswith(place + os.sep)
        for folder in (os.path.normcase(system.data), os.path.normcase(system.cache))
    )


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
    failed = [f"contacted {address}" for address in sorted(start.requests)]
    failed += [
        f"wrote outside its folders: {path}"
        for path in sorted(start.writes)
        if not is_inside(path, system) and not is_system_place(path)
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
    try:
        told = json.loads(said)
    except ValueError:
        incomplete.append("the app did not report its figures")
    else:
        if told != {"pid": first, "figures": FIGURES}:
            incomplete.append("the app reported other figures or another process")
    return Finding(failed, incomplete)


def is_system_place(path: str) -> bool:
    """Tell whether a path is a device, or what macOS itself records for an app."""
    if sys.platform == "win32":
        # Pipes, sockets and consoles, but not a network share or a disk without a letter.
        files = ("\\Device\\Mup", "\\Device\\Harddisk")
        return path.startswith("\\Device\\") and not path.startswith(files)
    if path.startswith(("/dev/", "/proc/")):
        # Files in shared memory are files like any other.
        return "/shm/" not in path
    return sys.platform == "darwin" and any(
        part.startswith(BUNDLE) for part in Path(path).parts
    )


def check_left_behind(folder: Path) -> list[str]:
    """Show that a planted report and planted figures would be found."""
    folder.mkdir()
    (folder / "report.bin").write_bytes(b"%PDF-1.7")
    (folder / "checks.json").write_text('{"gain": 25170.57}')
    found = left_behind([folder])
    wanted = ("a report was kept: report.bin", "figures were kept: checks.json")
    return [
        f"the planted fault was missed: {one}" for one in wanted if one not in found
    ]


def shown(path: str) -> str:
    """Leave the user's name and numbered items out of a printed path."""
    return path.replace(str(Path.home()), "~")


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
    recorder.start()
    first, said = recorder.run(app / system.program, {})
    kept = left_behind({system.data, system.cache})
    after = named_files(system) - before
    control_first, _ = recorder.run(
        control / system.program,
        {"PLANTED_FILE": planted_file, "PLANTED_PORTS": ",".join(map(str, ports))},
    )
    app_events, control_events = recorder.stop()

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

    system_files = {path for path in after if is_system_place(path)}
    finding.failed.extend(
        f"left outside its folders: {path}" for path in sorted(after - system_files)
    )
    system_files |= {
        path
        for path in start.writes
        if is_system_place(path)
        and not path.startswith(("/dev/", "/proc/", "\\Device"))
    }
    processes = len({pid for pid, _ in start.programs})
    print(f"Processes: {processes}. Files written: {len(start.writes)}.")
    for path in sorted(system_files):
        print(f"Recorded by the system: {shown(path)}")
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
        print(f"FAILED: {shown(reason)}")
    for reason in finding.incomplete:
        print(f"INCOMPLETE: {shown(reason)}")
    if finding.failed:
        return 1
    if finding.incomplete:
        return 2
    print("PASSED: files only in the app's two folders, no request, nothing kept.")
    return 0


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    sys.exit(main(Path(sys.argv[1]).resolve()))
