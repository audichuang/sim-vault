# sim-vault

Keep resident iOS simulators parked as tar archives on another volume (for example a NAS
share) and get them back later, app data and logins included. It also serializes work on a
device with `flock` locks and per-owner leases, so several agents or scripts can share one
simulator without shutting it down under each other.

Pure Python standard library, a single module, no runtime dependencies.

## Requirements

- macOS with Xcode (`xcrun simctl`)
- Python 3.9 or newer
- An archive directory on a **different volume** than `~/Library/Developer/CoreSimulator`.
  The default is `/Volumes/WorkSpace/ios-sim`; set `SIM_VAULT_DIR` to use another one. An
  unmounted share is refused instead of silently filling the local disk.

## Install

```sh
uv tool install git+https://github.com/audichuang/sim-vault@v4.1.0
sim-vault --version
```

`pipx install git+https://github.com/audichuang/sim-vault@v4.1.0` works the same way.

### Upgrade

```sh
TAG=v4.1.0   # the tag you want
uv tool install --force "git+https://github.com/audichuang/sim-vault@$TAG"
```

### Roll back

Install the previous tag the same way (set `TAG` to it). A previous tag exists only from the
second release on; v3.1.0 is the first.

## Commands

| Command   | What it does |
|-----------|--------------|
| `ensure`  | Get a simulator by name: use the local one, restore the archive, or create it (`--create`); optional `--boot` and `--lease` |
| `run`     | Acquire a simulator as in `ensure` and run a command under a held lease |
| `restore` | Restore an archived simulator and print its UDID |
| `park`    | Archive a simulator to the vault, verify the read-back, then delete the local device |
| `release` | Give up a lease taken by `ensure --lease` (optionally shut down) |
| `whoami`  | Show the current anchor and matching session lease for a worktree |
| `shutdown`| Shut a device down under its lock |
| `status`  | Show the local device, archive and leases for a name |
| `list`    | List archives in the vault |
| `gc`      | Remove what interrupted runs left behind (use `--dry-run` first) |
| `reap`    | `--report`: classify every local simulator as in use, reclaimable, undetermined or skip; changes nothing |

Commands other than `run` take `--json`. `sim-vault --help` is the reference for subcommands, flags,
environment variables (`SIM_VAULT_DIR`, `SIM_VAULT_HISTORY`) and the exit-code table that
tells a caller what to do next; `sim-vault <command> --help` has the per-command flags.

### Manual sessions

From the same session and worktree, acquire the simulator, do your work, and release it.

```sh
sim-vault ensure "My Test Device" --boot --lease auto --lease-scope "$PWD"
# Work with the simulator.
sim-vault release "My Test Device" --lease auto --lease-scope "$PWD" --shutdown
```

`ensure` prints the UDID on stdout and the lease token on stderr. Use
`whoami "My Test Device" --lease-scope "$PWD"` to look up the token. A session
lease stays until you release it. If your session was resumed under a new process,
release the previous token with `release --lease <token>`. For non-interactive SSH,
pass an explicit `--lease <owner>` to both `ensure` and `release`.
When sim-vault cannot identify the session (no Claude Code, Codex, login, sshd or tmux
ancestor, e.g. a launchd or cron job), `ensure --lease auto` exits 2 and `whoami` and
`release --lease auto` find no lease; use an explicit `--lease <owner>` there too.

### Run a command with a held lease

```sh
sim-vault run "My Test Device" --lease project:test --boot --deny-other-leases -- ./run-tests
```

The command inherits `SIM_VAULT_NAME`, `SIM_VAULT_UDID`, the full owner in
`SIM_VAULT_LEASE` and the lock descriptor in `SIM_VAULT_LEASE_FD`. With
`--deny-other-leases` or `--exclusive`, the held lease blocks other owners'
`ensure` calls. `--allow-lease` applies during acquisition.

Pass `int(os.environ["SIM_VAULT_LEASE_FD"])` in Python's `subprocess.Popen`
`pass_fds` tuple for any launcher that needs to keep the lease alive. Background
helpers must close the descriptor. In bash, use numeric redirection for macOS
`/bin/bash` 3.2. Put the background operator inside the `eval` string.

```bash
eval "helper ... ${SIM_VAULT_LEASE_FD}>&- &"
```

The shell manages job control for `run` and its command as one job. While
waiting, `run` only records SIGINT and SIGHUP sent to its PID alone. Send
SIGTERM to that PID to forward it to the command.

The final stderr line and optional `--result-file` JSON give the stage, exit code, child
exit code and teardown result. Teardown leaves the device running. If a
background process still holds the lock, `run` reports `teardown=held-by-other`
and leaves the process running. Use the reported `lsof <lock path>` command
to find candidates and verify ownership before using `kill <pid>`.
The next command that takes the device lock removes the lease after the last
holder exits.

### Idle report

`sim-vault reap --report [--json] [--recent 30m]` looks at every local simulator and says
whether it is in use. It only reads: no lock, lease, shutdown, park or history line.

A device is **in use** when it has a live lease, its name or UDID appears in
`heavy status` (holder or waiter), a host-side tool (`xcodebuild`, `xcrun`/`simctl`,
`sim-vault`, `xctrace`) names it on its command line, or `history.jsonl` used it within
`--recent`. Processes running from inside CoreSimulator (`launchd_sim`, apps in the device)
always carry the UDID and are ignored. When a signal cannot be read (process list, lease
file, history, or a `heavy` that is installed but fails), the device is **undetermined**
rather than reclaimable. A name whose first word never appears in sim-vault's archives or
history is **skip**: reported, never a candidate. Roles: `temp` (`<prefix> tmp ...`),
`resident` (has an archive), `extra` (known prefix, no archive). `overHardLimit` marks a
booted device without a lease whose history has been quiet for 6 hours.

When `$SIM_VAULT_LOKI` (default `~/.config/sim-vault/loki.json`, `{"url":
"http://host:port", "host": "<label>"}`) exists, each run pushes its summary, plus name, verdict, idle
time and size of every device not in use, as one line to Loki under `{job="sim-vault-reap", host=<label>}`; a failed push prints one line and
does not change the exit code. `contrib/launchd/` has a LaunchAgent that runs the report
every 15 minutes.

## Security

An archive contains the simulator's app data, logins and keychain. Restrict the share that
holds the archive directory (ACL) so that only your own account can read it. sim-vault
creates new vault directories with mode `0700` and new archive files (`.tar`, `.json` and
their `.partial` files) with mode `0600`; existing vault directories and archives are not
changed (`chmod` them yourself if needed).
On an SMB share (`smbfs`) the modes shown by macOS are synthesized by the client and the
server's ACL is what actually controls access, so set the ACL there.

## Tests

```sh
python -m unittest discover -s tests -v
```

The tests run against a fake `xcrun simctl` and a vault under `/tmp`; they never touch real
simulators.

## License

MIT
