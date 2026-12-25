# Desktop test build

An unsigned test build of a cgt-calc app with a window, for macOS, Windows and Linux. **It is not
for users.** It calculates one made-up example and nothing else, so never add your own exports to
it. It exists to find out whether an app made this way starts quickly, keeps its files in one place
and sends nothing, before any real screens are written.

To calculate your own tax, use the [command line](https://cgt-calc.uk).

## How it fits together

- `src/shell/` is the Electron program: the window, the menus, the save windows and the check
    results.
- `src/screens/` is what the window shows, written in Svelte. It can ask the shell only for the
    fixed list in `src/shell/preload.ts`.
- `core/service.py` is the calculation. `pyinstaller` packs it together with Python and `cgt_calc`,
    and the shell starts it as a separate process. They exchange one JSON message a line over the
    process's input and output.
- `tests/` drives the installed app and records what it does.

## Build it

You need [uv](https://docs.astral.sh/uv/) and Node 26. Run these commands in this folder:

```shell
npm ci
uv sync --frozen --no-dev --no-editable
uv pip install --require-hashes -r core/requirements.txt
npm run freeze
npm run build
npm run package
```

The package appears in `out/`. You can only build for the system you are on. Before you run the
repository's hooks, run `uv sync` to get its development tools back, and move `build/`, `dist/` and
`out/` out of this folder: the spelling hook would otherwise correct words inside the built files.

On Linux, unpack the archive and start `start.sh`. If Chromium reports that its sandbox helper is
not configured, give the helper the rights it names, in the unpacked folder:

```shell
sudo chown root:root chrome-sandbox
sudo chmod 4755 chrome-sandbox
```

Do not switch the sandbox off instead.

## Test it

Set `APP` to the installed app: the unpacked folder on Linux, the `.app` on macOS, or the
installation folder on Windows.

```shell
npm run check
APP=/path/to/the/app npm test
```

On Linux and Windows each test gives the app new folders of its own, so an app you already use keeps
its data. macOS offers no safe way to do that. The tests use the app's real folders there, and
refuse to start if it has kept data already. On Windows the tests also put a made-up file with a
new, unique name in your Downloads and Documents folders, and remove it at the end.

`tests/record.py` checks that the app writes only to its own two folders and contacts nothing. The
operating system records the app's first start, with every process it creates. The same recording
must also catch a stray file and requests planted in a copy of the app, or the result does not
count. It needs administrator rights and a machine where the app has never been started, so it is
meant for the GitHub workflow in `.github/workflows/desktop.yml`. Use Python 3.14, as that workflow
does. No other version has been tried. This starts the recorder:

```shell
python tests/record.py /path/to/the/app
```

It lists every file the app wrote and which program wrote it. It ends with `PASSED`, or lists each
reason under `FAILED` or `INCOMPLETE`. Incomplete means that the recording does not prove anything
either way. What the system itself keeps is listed as `Allowed outside`: the files that macOS keeps
for the app, named below, and on Windows the disk's own table of files and its journal, if Windows
names them. Devices and pipes are listed there too, as they are not files.

On Windows a pass can also include one file that the recording could not name. It is listed as
`Allowed without a name`, and only if the recording shows no program that opened or closed it, and
shows that Windows itself wrote to it too. What that file is has not been proven. A second file
without a name makes the result `INCOMPLETE`. So does a missing list of the files that were open
before the recording, or an entry in it that does not say which file it is about. The same goes if
Windows lost any events, or buffers full of them, or does not say whether it did.

The recording covers the start only: the app closes itself once the figures are shown. What a window
left open does later is not recorded. On Windows, a program can also change an existing file in
memory and leave the writing to Windows. The recording may not count that as the app's.

## What it measures

The Checks screen shows these figures, and "Save results…" writes them to a file. They stay on the
computer unless you pass that file on.

- **Start-up:** the time from the creation of the app's process until the window shows its first
    content, and until the calculation is ready. A start counts as a first start, and gets a line of
    its own, if no start is recorded yet or the last recorded one was of another build. The app
    remembers only that last build, so going back to an earlier one gives another first start. On
    Windows, installing the same build again can do so too. On macOS the first start after each
    restart of the computer counts as a cold start, unless it is a first start already. "Run checks"
    adds five warm starts.
- **The motion sample:** the time between its frames, while the calculation rests and while it
    works.
- **Frames in use:** for the first five seconds of each start, and then for each screen, how many
    frames came late and the longest wait for one. A frame is late after one and a half times the
    screen's usual interval; 60 Hz is assumed if the system does not tell the rate. A stretch ends
    one second after the last key, click, scroll or change of size. No limit is agreed, so these
    figures have no pass or miss. If the app closes during the first five seconds, as it does in
    "Run checks", or before a stretch ends, those frames are not recorded. Each line adds up the
    frames of all the builds you have used, not only of the one that is open.

The first start does not include what the system does before it creates the app's process, such as
checking a new download.

A delay between a key or click and the next frame is usually not counted. If it is longer than one
second, the app may record nothing at all for that key or click. So figures without late frames do
not rule out that the app was slow to answer.

The screen also lists checks to do by hand. One is "The top bar lets the desktop's colours through".
On macOS the bar is meant to be nearly solid, so expect no more than a hint of those colours. Choose
"Works" if the bar looks right to you.

## What it keeps

|         | Kept data                                           | What it can make again                 |
| ------- | --------------------------------------------------- | -------------------------------------- |
| macOS   | `~/Library/Application Support/cgt-calc test build` | `~/Library/Caches/cgt-calc test build` |
| Windows | `%LOCALAPPDATA%\cgt-calc test build`                | `Cache` inside that folder             |
| Linux   | `~/.local/share/cgt-calc test build`                | `~/.cache/cgt-calc test build`         |

Delete both folders to remove everything the app itself kept. A PDF or a results file is written
only where you choose to save it.

On Windows the installer also keeps a copy of itself, in
`%LOCALAPPDATA%\cgt-calc-testbuild-updater`. Uninstalling the app leaves that folder behind, so
delete it too.

macOS also keeps a few files of its own for the app, as it does for other apps. Their names start
with `uk.cgt-calc.testbuild`:

- its settings, in `~/Library/Preferences`;
- its list of recent documents, in
    `~/Library/Application Support/com.apple.sharedfilelist/com.apple.LSSharedFileList.ApplicationRecentDocuments`;
- compiled drawing code, in the folder that `getconf DARWIN_USER_CACHE_DIR` names.
