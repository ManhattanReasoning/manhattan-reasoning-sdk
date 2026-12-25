# Changelog

## 0.9.0 (2026-12-25)

### Added
- Share links. `mrg share` (or `app.share()`) makes a public link to your
  session's live view and keyboard: anyone with the URL watches in a browser, with
  no account and nothing running on your machine. `--play`
  (`app.share("play")`) lets viewers' keys reach the design's virtual
  keyboard, `--watch` switches back, `--revoke` (`link.revoke()`) ends the
  link. A link ends with its session (`mrg reset` or the session's time
  limit, `link.ends_at`). `app.share_link()` returns the session's link, or
  None. `link.channels` lists what the link shares as `Channel`s, each
  with an `id`, a `name`, a `kind` (`region`: memory read over and over;
  `fifo`: words drained from or pushed to a port; `input`: viewer values
  written to registers) and a `view`, a hint for the page (`image`,
  `keys`, ...); `.raw` holds the server's whole descriptor, and kinds and
  views this SDK doesn't know are kept as given. `link.channel(name)` finds
  one: a design with the live view's adapter shares region "screen" (view
  `image`) and input "keys" (view `keys`). `link.channels_from` says where
  the channels came from (`detected`, `build` or `request`).
  `mrg run ... --view --share [--share-mode play]` makes the link as soon
  as the board is up, instead of opening a local view, prints it and opens
  it (`$MRG_NO_BROWSER` prints only). Clear errors when the design has
  nothing to share (`no_channels`) and from a server without share links
  (`ShareUnsupported`).
- The WebSocket transport handles a moved connection (close code 4412,
  sent when a share link is made or ends; your connection is then relayed
  next to the share page, or goes straight to the board again). The server
  answers every request it forwarded before closing, so the transport
  reconnects and re-sends the unanswered ones, pipelined reads included:
  `read`/`write`, `frames()` and the live view carry on. A board that stops
  answering (4503) still fails the call ("may or may not have run").
- SystemVerilog designs can set parameters on the ECP5 primitives they
  instantiate (for example `DP16KD #(.DATA_WIDTH_A(9))`), lifting the 0.8.1
  limitation.

### Fixed
- The pinned build image is now mrg-sandbox `e82c39351876` (Yosys 0.72,
  nextpnr 0.11.1), the one the cloud build runs. The previous Yosys built the
  wrong circuit, with no warning, for a 2- to 4-bit signed value compared
  with a negative constant (`<`, `<=`, `>`, `>=`): the result came out
  constant. Rebuild any design that does this. Large builds are also much
  faster (place and route especially).

## 0.8.1 (2026-12-21, not published: first released in 0.9.0)

### Added
- SystemVerilog designs. `App(design="top.sv")` and multi-file bundles with
  `.sv`/`.svh` sources build locally and in the cloud: the build reads them
  with yosys-slang. Pass `top=` when the bundle also holds testbenches.
  SV packages in other files are not discovered automatically (list them in
  `sources=`), `` `define `` macros don't carry across files, and an SV
  design can't yet set parameters on ECP5 primitives it instantiates.

### Changed
- The pinned build image is now mrg-sandbox `d412e969a43e`, the one the
  cloud build runs.

## 0.8.0 (2026-12-13)

### Added
- Per-session flash data. `App(..., flash_image="data.bin")` or
  `mrg run --flash-image FILE` sends a file (at most 15 MiB) with the build,
  cloud or local. The server writes it to your board's SPI flash at byte
  offset 0x100000 and verifies it before your bitstream is loaded, and
  erases it when the session ends. An oversize file is refused before
  anything is built (`FlashImageError`). A server without flash images
  raises `FlashImageUnsupported` and cancels the job.
- Live framebuffer view. `app.show()` and `mrg run --view` open a local page
  in your browser. It paints the design's framebuffer as it changes and
  sends the keys you press to the design's virtual keyboard. Frames use the
  App's own board connection, so your script's `read`/`write` calls keep
  working alongside. The page is served on 127.0.0.1 only and needs the
  random token in its URL. `--view-mode full` and `$MRG_NO_BROWSER` are
  also available.
- `app.frames()` yields `Frame`s: RGB332 `pixels`, the pages that changed,
  and `png()`/`save_png()`. `mode="dirty"` (default: only the pages the
  design marked) or `"full"`. Several frames are kept in flight: 6 when
  the server's relay says (in its WebSocket handshake,
  `X-MRG-Stream-Pipeline`) that it pipelines requests to the board, else 2;
  `depth=` sets it.
  `VgaLayout.detect(app)` finds the framebuffer.
- `app.firmware_info()` reports the board's protocol version, its
  bulk-read ops and the Ethernet link speed. With the ops (protocol version
  2, which every board answers), a frame is one request: on a live board,
  160 x 120 with 6 frames in flight streams at about 47 fps from a client
  250 ms from the service and at 250 fps or more from 14 ms away (README,
  "Live framebuffer view"). Older firmware is detected safely and gets the
  same frames from pipelined page reads, at a few frames per second.
- `app.read_fifo(addr, count)` reads one register `count` times, for a FIFO
  pop port. On new firmware that is one request of any length; otherwise
  the reads are pipelined.
- `app.press_key(key, down=True)` presses a key on the virtual keyboard.
  `mrg.cloud.key_code()` maps names (`"left"`, `"space"`, `"a"`) to codes.
- The WebSocket transport can pipeline: `transact_many()` and `iter_many()`
  keep several requests in flight. Other calls, from any thread, still get
  their own replies in order.
- `examples/vga_pong`: one-player pong drawn through `mrw_vga_adapter.v`, a
  reusable framebuffer + virtual keyboard module with the course VGA
  adapter's `x`/`y`/`colour`/`plot` port. It comes with a Verilator model
  (`vga_sim.py`) that stands in for the server and the firmware, so the
  view runs without a board.

### Changed
- The pinned build image is now mrg-sandbox `1b82941daa94` (the one the
  cloud build runs). It builds the board platform the service now runs: no
  CPU on the board, the network stack and an Etherbone bridge in gateware.
  Designs, the Wishbone contract and `read`/`write` are unchanged, and
  bitstreams built by older SDKs (on the previous image) still run.
  Its SoC also wires the read-only SPI flash ports, including the quad-read
  engine (`spiflash_rd_*`, mrg-sandbox `examples/spiflash_quad`).

## 0.7.1 (2026-12-04)

### Changed
- Without a terminal, `mrg login` now says to run `mrg login --wait` next,
  which returns as soon as the link is approved. An agent can show you the
  link and carry on by itself once you click Authorize, without you having
  to tell it you're done.

## 0.7.0 (2026-12-04)

### Changed
- `mrg login` now logs in by opening a link: it prints a dashboard link,
  you approve there (signed in with GitHub as usual), and the CLI gets a new
  API key. It only talks to the Manhattan Reasoning API, so it works in
  agent sandboxes, Codespaces and CI where github.com is out of reach. Needs
  a server with `/auth/cli`; against an older one it falls back to GitHub's
  device flow as before. `--no-browser` prints the link without opening a
  browser.
- Without a terminal (an agent, CI), `mrg login` prints the link and exits
  instead of waiting, keeping the pending login next to the credentials
  (mode 0600). The next `mrg login`, or any command that needs a key,
  finishes the login once it's approved. At a terminal it waits as before;
  `--wait` waits anyway.
- A `$GITHUB_TOKEN` the server refuses (401/403), such as an agent
  sandbox's proxy placeholder, now prints a warning and falls through to the
  link instead of exiting. It isn't retried while a link login is pending.
- `--client-id` now selects GitHub's device flow explicitly.

## 0.6.3 (2026-12-02)

### Added
- Local builds reuse the previous build in the build folder when nothing
  that decides the bitstream changed, instead of building again: the same
  source files and contents (single file or the multi-file bundle), build
  image digest, Docker platform, `sys_clk_freq`, timing target, top module,
  solve-cycle counter setting, build slot (older images that bake it in),
  and SDK build script. The run prints `design unchanged since the last
  build; reusing build/<name>/design.bit (use --rebuild to build again)` and
  uploads the same bitstream and manifest as when it was built. A successful
  build records its inputs in `build-cache.json` (as a sha256 key); a failed
  or interrupted build records nothing, and a missing or altered `design.bit`
  or `manifest.json` builds again. `mrg run --rebuild`, `App(rebuild=True)`
  or `$MRG_REBUILD=1` always build. `mrg synth`, `mrg pnr` and cloud builds
  are unchanged.
- After a refusal that follows a local build (such as the board quota), the
  `error:` lines add that running the same command again flashes the kept
  bitstream without rebuilding.

- `LocalBitstream` has `data` (the bitstream's bytes, as its manifest
  describes) and `log`; `_client.upload_bitstream` takes `bitstream=` bytes
  and `build_log=` as bytes too.

### Fixed
- Local builds (`mrg run --local`) and the build-slot identity patch no longer
  bind-mount the build folder into the container: the inputs are copied into
  a fresh container (`docker create` + `docker cp`), and when it ends the
  results (`design.bit`, `litex.log`, `stage_timeline.jsonl`, `result.json`;
  a failed build's logs too) are copied back out into the build folder, which
  is made again if it was removed. A build whose folder was deleted and
  recreated while it ran failed after place-and-route with
  `FileNotFoundError: /output/...` (seen on macOS Docker Desktop); it now
  finishes and writes its results into the new folder. The container is
  always removed (`docker rm -f`), also on failure or Ctrl-C; its name starts
  with `mrg-local-build-` (`mrg-local-patch-` for the patch).

- Two `mrg run` of the same app at once (same `build/<name>/`) no longer
  trip over each other. One crashed after its build with `FileNotFoundError`
  renaming `build/<name>/build-cache.json.tmp`, and since builds aren't
  bit-for-bit reproducible, one could upload a `design.bit` the other had
  overwritten (its sha256 not the one in its manifest). Each build (and slot
  patch) now runs in its own staging folder (`build/<name>/.staging-<random>/`,
  removed when it ends, also on failure or Ctrl-C; one left by a killed run is
  removed by a build a day later) and publishes its complete set of files into
  `build/<name>/` under a lock: the cache record is removed first and written
  last, so a reuse sees one build's files or builds again, never a mix. Each
  run uploads its own bitstream's bytes and log, not what the folder holds by
  then. The bitstream is still at `build/<name>/design.bit` afterwards. An
  interrupted build leaves the previous build in place (reusable).
- `mrg cancel JOB` on a job the server won't cancel (409: flashing or
  finished) prints the server's message as an `error:` line instead of a
  traceback, and if the job left you a board, the command that releases it
  (`mrg reset --session ID`).
- Ctrl-C after the job was created no longer leaves a board held with only a
  hint (`mrg cancel ID`) the server refuses once the job is flashing: the job
  is cancelled, or if it is past that, `mrg run` waits up to 30 s (a second
  Ctrl-C stops waiting) for its board and releases it; failing that it prints
  the exact `mrg reset --session ID` to run (or says to check `mrg status`).
  Ctrl-C during the upload of a local build is handled the same way.
- `mrg` prints `mrg: interrupted` and exits 130 on Ctrl-C instead of a
  `KeyboardInterrupt` traceback. `App` used from your own script still raises
  `KeyboardInterrupt` to it.
- After a refusal on a run that reused a saved build, the message no longer
  says the bitstream "was built": it says the saved build was reused (nothing
  was rebuilt) and where it is.

### Changed
- `mrg run` prints the server's refusal as one `error: ...` line and exits 1
  instead of a traceback: the board quota (`429 board_quota_exceeded`),
  billing and account refusals, no build capacity, whether from a local
  build (`_client.LocalBuildAPIError`) or a cloud submit (`requests.HTTPError`
  with the server's error code), and a missing or bad API key (401). The
  board quota adds "see 'mrg status'; 'mrg reset --session ID' releases a
  board, 'mrg cancel JOB' cancels a build", and a refusal after a local build
  says where the built bitstream was kept. Errors without the server's error
  code (a crash, a proxy's page) keep their traceback.
- `_client.LocalBuildAPIError` has `bitstream` (the path of a bitstream built
  or reused before the refusal, else None) and `reused`; `message` is now the server's message
  alone, and the error's text says where the bitstream is, as before.

## 0.6.2 (2026-12-02)

### Added
- `mrg admin online|offline <ids> --reason TEXT` (alias `--note`) and
  `_client.set_fpga_online(..., reason=...)` keep a note with the change in
  the server's audit log; the interactive `mrg admin` asks for one after the
  confirmation. A server without audited availability ignores it.

- `mrg --version` prints the installed SDK version, and
  `manhattan_reasoning_gym.__version__` holds it.
- `mrg run` prints the job's short id when it starts waiting for the board
  (`[name] job 9f8e7d6c`; `mrg job`/`logs`/`cancel` take it) and the
  session's short id on the ready line (`✓ ready · name · 12.3s · session
  1a2b3c4d`), as `mrg status` shows them.
- `mrg status --session ID`, the same as `mrg status ID`, like `run` and
  `reset` take it.

### Changed
- `mrg peripherals` shows whether a board with each peripheral is free now
  (AVAILABLE NOW yes/no) instead of how many boards have it and how many are
  free; the server no longer sends counts (`available` in
  `_client.list_peripherals`, read with `_client.peripheral_available`, which
  also understands an older server's counts).

- A bad `$MRG_BUILD` and an unknown `--peripheral` make `mrg run` print one
  `error: ...` line and exit 1 instead of a traceback. In Python they raise
  `_build_choice.BuildModeError` and `_app.UnknownPeripheral`, both
  `ValueError`s as before.
- The no-Docker error says how to start Docker ("macOS: open -a Docker",
  "Linux: sudo systemctl start docker"), and with `$DOCKER_HOST` or
  `$DOCKER_CONTEXT` set it names where it looked ("can't reach the Docker
  daemon at <host> (from $DOCKER_HOST)") or that the context doesn't exist.
  In Python, `LocalBuildUnavailable` names `App(..., local=False)` first;
  `mrg run` still names `--cloud` first.
- After a local build is uploaded the progress line says `flashing`, not
  `building and flashing`.
- When the server makes a finished local build wait for another of yours
  (`402 build_in_flight`, from servers that allow one local build in flight
  per user), the line says the bitstream is built and only flashing waits:
  `bitstream built; waiting to flash it: ... (retrying in 15s)`. The retry
  stays for those servers; newer ones run any number of flash-identity
  local builds at once.
- When you hold several sessions and don't pick one (`mrg reset`, `read`,
  `write`, `run --no-program`), the error lists each with how long you've
  held it and its board's peripherals.

### Fixed

- The local build summary's `tools:` line lists each tool once with the
  total of its runs (it showed `yosys 0s, yosys 22s` when the build ran a
  short yosys before synthesis).
- Docstrings and docs that still said auto builds in the cloud without
  Docker (`App`, `examples/app.py`, README, `examples/multi_file`).

## 0.6.1 (2026-12-02)

### Changed

- Auto mode (no `--local`/`--cloud`, no `local=`, no `$MRG_BUILD`) no longer
  falls back to a cloud build. When Docker is missing or not running, or the
  build image can't be pulled or can't build a multi-file design, `mrg run`
  stops with one line saying why and how to fix it (install or start Docker,
  or pass `--cloud` / set `MRG_BUILD=cloud`), and nothing is submitted. In
  Python, `App._program()` raises `mrg.cloud.LocalBuildUnavailable`. The cloud
  builds only when asked for: `--cloud`, `App(..., local=False)` or
  `MRG_BUILD=cloud`. Services and CI without Docker need one of those.

## 0.6.0 (2026-12-02)

The default build image is now mrg-sandbox `78f83a81342f` (user GPIO on header J39, structured nextpnr report).

### Added

- Board peripherals: `App(..., peripherals=["mpu6050"])` or `mrg run
  --peripheral mpu6050` gets you a board with that peripheral wired to it,
  and `mrg peripherals` lists them with their pins and how many boards are
  free (`_client.list_peripherals`), plus the standard equipment every board
  has (the LAN8720 Ethernet on J40, which needs no request). Without one you
  get a plain board, or one with peripherals when no plain board is free and
  nobody is waiting for them. `mrg status` shows a session's peripherals. A
  name no board has (or whose boards are all out of service), or a server
  too old to honour the request, is refused before anything is built. The design drives the pins through user GPIO
  (see `examples/mpu6050`).

- `examples/mpu6050`: read an MPU-6050 (GY-521) on header J39 over I2C. The
  design is an open-drain I2C sequencer on the user GPIO ports (optional
  `gpio_i` / `gpio_o` / `gpio_oe`); the host composes the transactions. It
  needs a build image with user GPIO (mrg-sandbox #43).
- `App.abort()` cuts short a `read`/`write` blocked waiting for the board's
  reply: call it from another thread (a watchdog timer, say) and the blocked
  call raises `mrg.cloud.CallAborted`, a `ConnectionError`, at once. It is
  thread-safe, keeps the session and its board (the next call reconnects),
  and replaces reaching into `app._connection._conn` to close the socket.
- README: one table of every environment variable the SDK reads, including
  the previously undocumented `MRG_POLL_TIMEOUT`, `MRG_SYS_CLK_FREQ`,
  `MRG_TIMING_TARGET_MHZ`, `MRG_GITHUB_CLIENT_ID` and `MRG_WORKSPACE`.
- Local builds say when they pull the build image: which image, its
  compressed size (about 1.7 GB for the sandbox image) and a live layer count,
  instead of a silent wait of a minute or more. Nothing is printed when the
  image is already current. `mrg synth`/`mrg pnr` now pull a missing image
  the same way (on stderr; stdout stays the JSON report).
- Local builds (`mrg synth`, `mrg pnr`, `mrg run --local`) all run on one
  build platform, by default this machine's native one (linux/arm64 on Apple
  silicon, linux/amd64 on x86). `--platform`, `$MRG_BUILD_PLATFORM`,
  `App(..., build_platform=...)` and `mrg.build.synth/pnr(..., platform=...)`
  choose another; use linux/amd64 to match the cloud build exactly, since a
  native arm64 build can give a different Fmax and bitstream. `synth`/`pnr`
  reports have a `platform` field and the local build summary a `platform:`
  line.
- When the chosen platform isn't this machine's (amd64 on Apple silicon),
  local builds print a one-line note that Docker emulates it and the build
  will be slow.
- A build image with no variant for the build platform is caught before the
  build: the native default falls back to a platform the image has (the
  cloud's linux/amd64 first) and says so; an explicitly chosen platform fails
  with a message listing the image's platforms. A variant only in the
  registry is pulled as before.
- The target FPGA is documented and reported: Lattice ECP5-5G
  `LFE5UM5G-85F-8BG381` (speed grade 8). `pnr` reports have a `part` field,
  the `mrg run --local` build summary has a `target:` line, and
  `mrg.build.FPGA_PART` / `FPGA_SPEED_GRADE` / `FPGA_PART_DESCRIPTION` hold it.
  nextpnr's default speed grade 6 gives much lower Fmax; use
  `--um5g-85k --package CABGA381 --speed 8` to match.
- `mrg run --local --build-dir DIR`, `$MRG_BUILD_DIR` and
  `App(..., build_dir=DIR)` choose where a local build's output goes.
- Local builds have no gateware time limit by default (the image's own
  default is 30 minutes, which large designs under emulation exceeded; the
  cloud allows 90). `mrg run --local --build-timeout SECONDS`, `$MRG_BUILD_TIMEOUT`
  and `App(..., build_timeout=SECONDS)` set one; a build that hits it says so
  and names these options.
- A local build's upload now carries what the web dashboard shows for it:
  the design file's name, command line and project (as a cloud build
  sends), the build's start time, the end of its `build.log` and its list of
  source files. They go as extra form fields, so an older server ignores
  them.

### Changed

- `mrg run` builds the bitstream locally by default. `App(local=None)` (the
  new default) means auto: build on this machine when Docker answers,
  otherwise build in the cloud and print one line saying why (Docker not
  found or not running, or the build image can't be pulled) and how to build
  locally. Auto's check is one
  `docker info` with a timeout: no image pull, no prompt, so callers without
  Docker (services, CI) keep building in the cloud. `--local` /
  `local=True` still force a local build (or fail); the new `--cloud` /
  `local=False` force a cloud build without checking Docker. `$MRG_BUILD`
  (`local`, `cloud` or `auto`) sets the default; the flag or argument wins
  over it. The first auto-chosen local build says it is downloading the build
  image before the pull progress, and a local build warns when Docker has
  under 4 GB of memory, naming the Docker Desktop setting. Set
  `MRG_BUILD=cloud` to keep the previous behaviour.
- Local builds take multi-file designs (`sources`, `include_dir`, discovered
  imports/instances/includes): `mrg run --local` builds the same source
  bundle a cloud build uploads (kept as `project.zip` in the build folder), so
  files outside the design's folder work too. Before, `--local` refused
  `sources`/`include_dir`. An image whose pipeline can't build bundles (a custom
  `$MRG_LOCAL_BUILD_IMAGE`) is caught before the build: auto mode builds in
  the cloud with a one-line note, `--local` fails. Selection, limits and
  errors (missing source, oversized bundle, escaping dependency) are the
  cloud's own, since both run `source_bundle`. (#49)
- Local builds no longer mount the design's folder: the container sees only
  the design file (read-only) or the source bundle. `manifest.json` lists
  the files the build used with their sha256 under `sources` (kept on disk,
  not uploaded: the server's manifest schema has no such field).

- Ctrl-C while waiting for a cloud build now says what happened to the job:
  "cancelled build <id> on the server", or, if the cancel request fails,
  that the build is still running and `mrg cancel <id>` stops it. The cancel
  request ignores a second Ctrl-C so it can't be cut short. (The SDK already
  sent the cancel, silently, and swallowed any error.)
- Giving up on a build after `poll_timeout` no longer cancels it, matching
  the timeout's own message ("The build has NOT been cancelled and may still
  complete").
- `mrg run --local` builds natively by default; it used to always build
  linux/amd64 (emulated on Apple silicon). `mrg synth`/`mrg pnr` now pass the
  same explicit platform; before, they ran whatever variant Docker picked, so
  `pnr` timing could disagree with the bitstream `mrg run --local` built.
- `mrg run --local` writes its output to `./build/<app name>/` in the current
  directory instead of a temporary folder, replacing the previous build's
  files there, and prints the bitstream and folder paths when the build
  finishes.
- Local builds are no longer stricter than the cloud. `mrg run --local` now
  also lifts the time limit on the three stages before the gateware stage
  (the image's default was 600 s each; the cloud allows 1800 s), and gives
  place-and-route the cloud's memory ceiling, 26624 MB, capped at the memory
  Docker has (the image's default was 8192 MB). `$MRG_BUILD_MAX_MEMORY_MB`
  sets another ceiling. Local builds have no time limit unless you set one;
  cloud builds keep the cloud's limits.
- The build/sandbox image is pinned by digest per SDK release instead of
  following `mrg-sandbox:latest`: the default is the image the cloud build
  pins (`ghcr.io/manhattanreasoning/mrg-sandbox@sha256:6ecaf8ad…`, commit
  `1d5e78d5346b`), for `mrg run --local`, `mrg synth`/`pnr` and
  `mrg.Sandbox`. `$MRG_LOCAL_BUILD_IMAGE`, `$MRG_SANDBOX_IMAGE` and
  `SandboxProfile(image=...)` still choose another (`...:latest` included).
- A cloud build waits as long as the server says: when the submit or job
  response carries `poll_deadline_s` (the build's budget from submission,
  excluding time queued for a build slot or board), it extends the 4 h
  default poll timeout if longer, and time the job spends `queued` doesn't
  count against it. A timeout you set (`App(poll_timeout=...)`, `$MRG_POLL_TIMEOUT`)
  still wins. `_client.submit` returns the job id as a `str` subclass that
  carries the deadline.

### Fixed

- Comments and docs that gave the cloud's build limits wrongly (it allows
  90 minutes for the gateware stage, not 30).

## 0.5.2

### Fixed

- `mrg status` failed with `TypeError: ... got multiple values for keyword
  argument 'timeout'` while listing active builds, and so did any call to
  `list_jobs` with a `timeout` (broken in 0.5.1).

## 0.5.1

### Fixed

- Every HTTP request now has a timeout (30 s; uploads connect in 10 s and may
  take 5 min between bytes). Before, board reads and writes, build submission,
  status, sessions, sign-in and several other calls could wait forever if a
  connection died silently (a Wi-Fi drop, a proxy reset), freezing the caller.
  A stalled request now raises `requests.Timeout`, which callers can retry.

## 0.5.0

### Added

- `App(..., solve_cycle_counter=True)`, `mrg run --solve-cycle-counter` and
  `$MRG_SOLVE_CYCLE_COUNTER` build the SoC with the FPSAT solve-cycle counter
  (register map v1, words 10-11, answered by the SoC instead of your design).
  `app.solve_cycles()` reads it (HI/LO/HI, safe while it runs) and
  `app.design_clock_hz` is the achieved design clock to divide it by. It is
  set from the finished build and updated by `app.reclock()`;
  `app.has_solve_cycle_counter` says whether the server built the counter.
  Works with `mrg run --local`. Needs a server with the counter; an older server builds
  without it and the SDK says so.
- `mrg job` shows the achieved design clock and whether the counter is on.

### Changed

- `mrg job`, `mrg jobs` and `mrg status` never show board ids, in text or
  `--json`, for any caller (#42). Board ids stay in `mrg admin` and
  `mrg status --board/--boards`.

## 0.4.0

### Changed

- `mrg run --local` / `App(local=True)` builds in the public
  `ghcr.io/manhattanreasoning/mrg-sandbox:latest` image by default, pulled
  for linux/amd64 on each run (a copy already on disk is used if the pull
  fails). The build pipeline is now public (`cloud_fpga_firmware.compiler` in
  mrg-sandbox), so you no longer need to build a `mrg-local-build` image from
  the private Cloud repo. Pin a version with `$MRG_LOCAL_BUILD_IMAGE` (a sha
  tag or a digest). An older `mrg-local-build` image still works: the build
  falls back to the pipeline's old import path, and local tags are not pulled.

## 0.3.0

### Changed

- `mrg run --local` / `App(local=True)` builds first and only then creates
  the job and uploads, when the build image has the flash-time identity ROM.
  A long build can no longer outlive its reservation. Against a server that
  still reserves a build slot, the slot's identity is written into the
  finished bitstream (no rebuild); with an older image the old
  reserve-then-build order is kept. After the build, a full server
  (`503 no_build_capacity`) or another build of yours still flashing
  (`402 build_in_flight`) is retried for up to 10 minutes; if it still fails,
  the error says where the built bitstream is.
- A flash-time-identity image whose placeholder is not the pinned one
  (sha256 `e54a7cff...`) is refused before building: the board host would
  refuse to flash its bitstreams.
- A successful local build prints a timing/utilisation summary and writes it
  to `build.log` (which used to be empty on success).

### Fixed

- `app.write()` splits writes longer than 256 words into 256-word bursts (same
  address with `fixed_address=True`, consecutive addresses otherwise). A
  4096-word burst made the board host fail with 4502 "Board link failed".

## 0.2.1

### Fixed

- `mrg job`, `mrg logs` and `mrg cancel` accept the short job id that
  `mrg jobs` prints (any unique prefix), instead of failing with a 422.
- Waiting for a build no longer gives up on the first dropped connection or
  gateway error: it keeps polling through up to 5 minutes of outage (for
  example a server restart), since the build keeps running server-side.
- `mrg logs`, and the log shown when a build fails, print as text instead of
  one line of escaped `\n`s.

## 0.2.0

Boards are now reached through **sessions**, not board numbers. You never
choose a board or learn which one you got: the server assigns one when your
build is flashed, and each reservation gets a random session id that stops
working when the session ends.

### Changed

- `App(session=...)` reconnects to a session you hold without rebuilding.
  After a build, `app.session_id` holds the session's id.
- `App(fpga_id=...)` and `app.fpga_id` are no longer used. They emit a
  `FutureWarning`, are ignored, and will be removed in a later release.
- `mrg run --session ID` reconnects to that session; `mrg run --no-program`
  reconnects to the one you hold. `--fpga-id` was removed and exits with a
  message explaining the change.
- `mrg status` lists your sessions (no board numbers); `mrg status SESSION`
  shows one. A session id can be shortened to its first 8 characters.
- `mrg reset [SESSION]`, `mrg read ADDRESS [--count N]` and
  `mrg write ADDRESS VALUE` act on your session; pick one with `--session ID`
  if you hold several. The old forms that led with a board number exit with a
  message.
- `mrg jobs` shows a SESSION column instead of FPGA; `mrg job` shows the
  session instead of the board.
- The build progress line and connection errors no longer name a board.
- New `cloud.list_sessions()`. `get_session`, `release_session`, `reset_session`,
  `reclock`, `read` and `write` in the client take a session id.
- Builds send `X-MRG-Client-Features: sessions` so the server knows this client
  reaches its board by session.

### Operators

Admin accounts can still address a board by number: `mrg status --board N`,
`mrg status --boards`, and `--board N` on `reset`, `read` and `write`. The
client functions accept an `int` board id in place of a session id. The server
refuses these to anyone else.

### Upgrading

Older SDKs keep working until the server stops accepting board-addressed
requests; after that they get an "upgrade required" error. Upgrade with
`pip install -U manhattan-reasoning-gym`.
