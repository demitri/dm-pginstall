# PostgreSQL Source Installer

A Python-based installer that automates building PostgreSQL and its dependencies from source on Linux and macOS.

## Why Build from Source?

- **Latest versions**: Get the newest PostgreSQL, ICU, and extensions without waiting for package managers
- **Consistent paths**: All components install to `/usr/local/<package>-<version>` with predictable symlinks
- **Full control**: Pin specific versions or always use the latest
- **JIT support**: Automatically enables LLVM JIT compilation when available, with the LLVM runtime copied into the installation so package upgrades cannot break it
- **Astronomy extensions**: Includes q3c and pgast for spatial/WCS queries

## Quick Start

```bash
# Install prerequisites (Debian/Ubuntu)
sudo apt install build-essential bison flex libreadline-dev zlib1g-dev libssl-dev liblz4-dev libzstd-dev patchelf git pkg-config

# Create source directory (one-time setup)
sudo mkdir -p /usr/local/src && sudo chown $(whoami) /usr/local/src

# Preview what will be installed
./pginstall.py --dry-run

# Install everything
./pginstall.py
```

## What Gets Installed

### Core Components

| Component | Description | Install Path |
|-----------|-------------|--------------|
| ICU | International Components for Unicode | `/usr/local/icu-x.y` |
| OpenSSL | Cryptographic library (required by pgcrypto); macOS only — Linux uses system `libssl-dev` | `/usr/local/openssl-x.y.z` |
| LLVM | LLVM + clang for JIT (only with `--build-llvm`) | `/usr/local/llvm-x.y.z` |
| PostgreSQL | PostgreSQL database server | `/usr/local/postgresql-x.y` |
| readline | GNU Readline (macOS only) | `/usr/local/readline-x.y` |

### PostgreSQL Extensions

| Extension | Description | Source |
|-----------|-------------|--------|
| btree_gist | GiST index support for scalar types | PostgreSQL contrib |
| citext | Case-insensitive text type | PostgreSQL contrib |
| cube | Multi-dimensional cube data type | PostgreSQL contrib |
| earthdistance | Great circle distance calculations | PostgreSQL contrib |
| ltree | Hierarchical tree-like data type | PostgreSQL contrib |
| pgcrypto | Cryptographic functions | PostgreSQL contrib |
| pg_trgm | Trigram text similarity | PostgreSQL contrib |
| q3c | Spatial indexing for astronomy | [segasai/q3c](https://github.com/segasai/q3c) |
| AST | Starlink AST library (WCS handling) | [Starlink/ast](https://github.com/Starlink/ast) |
| pgast | Starlink AST PostgreSQL extension | [demitri/pgast](https://github.com/demitri/pgast) |
| pgvector | Vector similarity search (separate script) | [pgvector/pgvector](https://github.com/pgvector/pgvector) |

Any other contrib module can be added by name with `--contrib`. It is built
from the PostgreSQL source tree in `/usr/local/src` into the PostgreSQL version
being built (the latest, or the one pinned with `--config`), and every name is
checked against that tree before anything is built. Some modules need a
server setting too: `pg_stat_statements`, for one, must be listed in
`shared_preload_libraries`, which takes a restart.

## Prerequisites

### Linux (Debian/Ubuntu)

```bash
sudo apt install build-essential bison flex libreadline-dev zlib1g-dev libssl-dev liblz4-dev libzstd-dev patchelf git pkg-config gfortran
```

For JIT support (optional but recommended):
```bash
sudo apt install llvm-dev clang
```

The runtime is copied into the PostgreSQL installation, so a later distro LLVM
upgrade cannot break JIT. To build a private LLVM instead (`--build-llvm`):
```bash
sudo apt install cmake ninja-build g++
```

> **Note**: `gfortran` is required for building the Starlink AST library. If using `--exclude-ast`, it can be omitted.

> **Note**: `liblz4-dev` and `libzstd-dev` enable LZ4 and Zstandard compression (`--with-lz4`, `--with-zstd`), used for
> TOAST compression, WAL compression, and `pg_basebackup`/`pg_dump` compression. They are Linux only; macOS builds omit them.

### Linux (Fedora/RHEL)

```bash
sudo dnf install gcc make bison flex readline-devel zlib-devel openssl-devel lz4-devel libzstd-devel patchelf git pkgconf-pkg-config gcc-gfortran
```

For JIT support:
```bash
sudo dnf install llvm-devel clang
```

To build a private LLVM instead (`--build-llvm`):
```bash
sudo dnf install cmake ninja-build gcc-c++
```

> **Note**: the base Fedora prerequisites above install `gcc` but not `gcc-c++`.
> LLVM is C++, so `--build-llvm` needs it explicitly.

### macOS

```bash
xcode-select --install
```

`pkg-config` is also required. Install from source (https://pkg-config.freedesktop.org/releases/) or via Homebrew (`brew install pkg-config`).

For building the Starlink AST library, `gfortran` is required. Download and install the appropriate version for your macOS from:

https://github.com/fxcoudert/gfortran-for-macOS/releases

> **Note**: If using `--exclude-ast`, gfortran can be omitted.

## Usage

### pginstall.py

```
./pginstall.py [options]

Options:
  --config FILE       Config file for version pinning (INI format)
  --dry-run           Show what would be done without executing
  --component NAME    Build only specific component
  --contrib MODULE... Build only these contrib modules (implies --component contrib)
  --skip-extensions   Skip q3c, ast, and pgast
  --exclude-ast       Exclude Starlink AST library and pgast extension
  --with-llvm         Enable LLVM/JIT support
  --build-llvm        Build LLVM from source rather than using the system LLVM
  --verbose           Show all build output
  --completions SHELL Output shell completion script (bash or zsh)
  -h, --help          Show help message
```

**Components:** `readline`, `openssl`, `icu`, `llvm`, `postgresql`, `contrib`, `q3c`, `ast`, `pgast`

#### Examples

```bash
# Preview what will be installed (recommended first step)
./pginstall.py --dry-run

# Install everything with auto-detected latest versions
./pginstall.py

# Install with verbose output
./pginstall.py --verbose

# Install only PostgreSQL (assumes ICU already installed)
./pginstall.py --component postgresql

# Add contrib modules beyond the default set, by name
./pginstall.py --contrib btree_gin pg_stat_statements pgstattuple

# Install without astronomy extensions
./pginstall.py --exclude-ast

# Use a config file for version pinning
./pginstall.py --config pginstall.conf

# Build a private LLVM (only needed when the distro's is unusable)
./pginstall.py --build-llvm
```

### The embedded LLVM runtime

PostgreSQL built with `--with-llvm` links `llvmjit.so` against a specific
versioned LLVM runtime. When that runtime is the *system* LLVM, the package
manager has no record of the dependency, so a distribution upgrade can retire it
and break JIT — silently, since the module is loaded lazily and only queries
above `jit_above_cost` fail.

Every JIT-enabled Linux build therefore **copies the LLVM runtime into the
installation's `lib/` directory** and rewrites `llvmjit.so`'s rpath to
`$ORIGIN`, so it loads the copy beside it rather than anything on the system
loader path. The dependency leaves the package manager's world entirely: apt can
upgrade, downgrade or remove its LLVM without touching this installation, and
the copy stays on the exact LLVM version the bitcode was compiled against.

What is placed is the library file itself, under the one name `llvmjit.so` asks
the loader for. Distributions often fill LLVM's own directory with symlinks to a
library kept elsewhere (`/usr/lib64`, `/usr/lib/x86_64-linux-gnu`), so those are
followed. If the LLVM found today is not the one PostgreSQL was built against,
the library the loader still finds for `llvmjit.so` is used. If there is none,
JIT is already broken; nothing is embedded, and PostgreSQL has to be rebuilt.

An existing installation is made self-contained without a rebuild by running
`pginstall.py` for it again, with its version pinned (otherwise the latest
release is built) and declining any rebuild that is offered:

```bash
printf '[versions]\npostgresql = 18.6\n' > pg18.conf
./pginstall.py --component postgresql --with-llvm --no-alias --config pg18.conf
```

If `llvmjit.so`'s rpath still has to be
set, stop the servers running from that installation first, since the module is
rewritten in place. If only the library is missing, they can stay up; sessions
that have already loaded JIT keep the runtime they started with.

This applies to the distro's LLVM (`apt install llvm-dev clang`) as well as a
private one — the library is a file, and placing it takes a second, not the hour
a source build takes.

When the LLVM runtime and the PostgreSQL installation are on one filesystem it
is **hard-linked**, not copied, so it costs no additional disk space. That is
safe because package managers replace a file by writing a new one and renaming
it over the old name: the link keeps pointing at the original inode, so the
runtime PostgreSQL was built against stays intact and stays reachable even after
apt upgrades or removes its own copy. (`du` will attribute the ~120 MB to
whichever copy it sees first; the blocks are shared until the last link goes.)
Across filesystems inodes cannot be shared, so a real copy is made instead.

Either way the installation stops receiving the distro's LLVM security updates
for that runtime, which is the deliberate trade: silently swapping the runtime
under a built JIT is the failure being prevented.

A build reports what it did:

```
  Would embed the LLVM runtime from /usr/lib/llvm-18/lib into pkglibdir (self-contained install)
```

One caveat: if `/usr/local/postgresql/lib` is added to the system loader path
(`/etc/ld.so.conf.d/`, as some setups do for `libpq`), the embedded copy becomes
visible to every program that needs that LLVM soname, not just PostgreSQL. It is
a copy of the same library, so nothing changes until the distro moves on — after
which those programs would find the older copy first. Keep the directory out of
the loader cache, or rely on the rpath that `psql` and friends already carry.

If embedding cannot be completed — no `patchelf`, or no runtime library where
`llvm-config --libdir` points — the build says so and falls back to the live
system dependency, and the JIT protection step below offers to guard it instead.

### Building a private LLVM

On Linux, with the runtime embedded, a private LLVM is no longer needed to
survive distro upgrades. `--build-llvm` remains useful when the distribution
ships no usable LLVM, when its LLVM is too old or too new for the PostgreSQL
being built, or when a specific LLVM version is wanted. LLVM and clang are built
from source into `/usr/local/llvm-<version>`, PostgreSQL is linked against that,
and the runtime is embedded from there in the same way.

**On macOS it still earns its keep.** Embedding is Linux-only — it relies on
`patchelf`, which is ELF-specific — so a build against a Homebrew LLVM keeps a
live dependency on `/opt/homebrew/opt/llvm`, and `brew upgrade llvm` can move
the runtime out from under `llvmjit.so`. `--build-llvm` puts LLVM somewhere
Homebrew does not manage, which is the same independence by a different route.

```bash
# Build LLVM, then PostgreSQL against it (implies --with-llvm)
./pginstall.py --build-llvm

# See exactly what would happen first
./pginstall.py --build-llvm --dry-run

# Build only LLVM
./pginstall.py --build-llvm --component llvm
```

Once built, the private LLVM is preferred over any system LLVM automatically, so
later PostgreSQL rebuilds keep using it with no extra flags. PostgreSQL records
the *versioned* path (`/usr/local/llvm-<version>/lib`) in its rpath rather than
the `/usr/local/llvm` alias, so building a newer LLVM later cannot break an
existing installation.

The newest stable LLVM is used by default, and PostgreSQL sometimes trails new
LLVM majors by a release or two. Pin a known-good version in the config file if
needed:

```ini
[versions]
llvm = 20.1.8
```

> **This is a long build.** Expect roughly 30–90 minutes and several GB under
> `/usr/local/src`. It needs `cmake`, `ninja`, and a C++ compiler. Only the host
> target is built, and link jobs are capped independently of compile jobs, since
> linking LLVM needs several GB per job and one link per core will exhaust
> memory on most machines.
>
> `ninja` is required rather than merely preferred: the link-job cap is a
> Ninja-only feature that Unix Makefiles silently ignore, so falling back to
> `make` would quietly remove the memory guard.

clang is built alongside LLVM and passed to `configure` as `CLANG=`. PostgreSQL
uses clang to emit the bitcode that `llvmjit.so` consumes, and the two must come
from the same LLVM — letting `configure` find an unrelated clang on `PATH` risks
a version mismatch between the bitcode and the runtime that reads it.

### install_pgvector.py

pgvector is installed separately since it may be added to an existing PostgreSQL installation.

```bash
# Preview what will be installed
./install_pgvector.py --dry-run

# Install latest pgvector
./install_pgvector.py

# Install specific version
./install_pgvector.py --version 0.8.0

# Use a different PostgreSQL installation
./install_pgvector.py --pg-config /opt/postgresql/bin/pg_config
```

### pgstatus.py

Discovers and manages PostgreSQL instances on Linux and macOS. Supports systemd services, Homebrew services, and pg_ctl-managed instances.

```bash
# List all instances (default command)
./pgstatus.py

# List with expanded details and commands
./pgstatus.py list --expand

# List as JSON
./pgstatus.py list --json

# Show detailed info for an instance (includes JIT/LLVM state)
./pgstatus.py info main

# Or just 'info': with one instance it is used, with several you are asked
./pgstatus.py info

# Report only what needs attention (silent when all is well)
./pgstatus.py check

# List PostgreSQL builds on disk, whether or not anything runs from them
./pgstatus.py installations

# Start/stop/restart an instance
./pgstatus.py start main
./pgstatus.py stop main
./pgstatus.py restart main

# Preview commands without executing
./pgstatus.py stop main --dry-run
```

Commands:
- `list` - List all PostgreSQL instances (default)
- `info <instance>` - Show detailed info about an instance
- `start <instance>` - Start an instance
- `stop <instance>` - Stop an instance
- `restart <instance>` - Restart an instance

Options:
- `--json` - Output as JSON (for list, info)
- `--expand`, `-e` - Show expanded details including commands (for list)
- `--dry-run` - Show what would be done (for start/stop/restart)
- `--completions` - Output shell completion script

Example output:
```
Instance  Status   Port   Version  Data Directory
--------  ------   ----   -------  --------------
main      running  5432   17.2     /usr/local/postgresql/data/main
dev       stopped  5433   17.2     /usr/local/postgresql/data/dev
```

A running instance's port is read from its `postmaster.pid`, a stopped one's
from `postgresql.conf` and `postgresql.auto.conf`; a stopped instance whose
config sets no port shows `-`. Nothing is assumed: when the data directory is
not readable by the user running pgstatus (typically `postgres`-owned, mode
0700), the port shows `?` and a footnote names those instances. Run with sudo
for the full picture. The version and installation an instance runs from come
from the binary its running process was started as.

### pgjitguard.py (Linux only)

Protects a JIT-enabled build against system LLVM upgrades.

> Builds made by current `pginstall.py` embed the LLVM runtime (see [The
> embedded LLVM runtime](#the-embedded-llvm-runtime)) and have no system LLVM
> dependency left to protect. This tool covers the installations that do: builds
> made before that change, builds where embedding could not be completed, and
> PostgreSQL installed by other means.

PostgreSQL built with `--with-llvm` produces `llvmjit.so`, which links against a
specific versioned LLVM runtime (e.g. `libLLVM.so.20.1`). The package manager has
no record of that dependency, so an ordinary system upgrade can retire the
runtime. The failure is easy to miss: `llvmjit.so` is loaded lazily, so the
server starts cleanly, `pg_isready` succeeds, and cheap queries work — only
queries costing more than `jit_above_cost` fail.

The tool reads `llvmjit.so`'s own `DT_NEEDED` entries, resolves them with `ldd`,
and asks `dpkg` which packages own them. The dependency set is always derived
from the built module, never hand-maintained.

```bash
# What does the JIT module depend on, and is anything protecting it?
./pgjitguard.py status

# Verify JIT still works, by running a query that forces JIT compilation
./pgjitguard.py check --live

# Declare the dependency to apt
sudo ./pgjitguard.py protect

# ... and remove it again
sudo ./pgjitguard.py unprotect

# Run the check automatically after every apt transaction
sudo ./pgjitguard.py install-hook

# ... and remove it again
sudo ./pgjitguard.py uninstall-hook
```

`status` compares what is actually enforced against what `llvmjit.so` needs
*now*, rather than just checking that some protection exists. After a rebuild
against a different LLVM it reports the old runtime as still protected and the
new one as exposed, which is the state that would otherwise go unnoticed until
the next upgrade. `check` warns about the same drift without failing.

`protect` generates a small `.deb` whose `Depends:` are the packages owning
`llvmjit.so`'s dependencies, and installs it. apt then models the dependency
properly: removal is refused, an upgrade that would break it warns first,
`autoremove` can never reap the runtime, and security updates still apply
normally.

> An earlier version also offered an `apt-mark hold` method. It was removed:
> holding a package pins it at a fixed version, so it blocks that package's
> security updates. Keeping known vulnerabilities on the system to protect a
> JIT module is not a good trade, and the generated package achieves the same
> protection without it.

`pginstall.py` runs this step after any JIT-enabled build. When the runtime was
embedded it reports that there is nothing to protect and only cleans up a pin
left from before; when a live system dependency remains, it offers to protect
it.

**After rebuilding PostgreSQL against a newer LLVM**, re-run `sudo ./pgjitguard.py
protect`. It re-derives the dependency set from the rebuilt module, protects the
new runtime, and releases the old one — `apt autoremove` then reclaims it. There
is nothing to unpin by hand.

Options:
- `--pg-config PATH` - Use a specific `pg_config` (default: `/usr/local/postgresql/bin`, then PATH)
- `--live` - `check` also runs a query that forces JIT compilation
- `--hook` - `check` warns loudly but always exits 0 (used by the apt hook)
- `--dry-run` - Show what would be done without executing

`protect` refuses to run against a module whose dependencies are already
unresolved — doing so would record the wrong set. Rebuild first, then protect.

If no dpkg package owns the LLVM runtime — the case once the runtime is
[embedded](#the-embedded-llvm-runtime), and after
[`--build-llvm`](#building-a-private-llvm) — every command reports that there is
nothing to protect, because no apt operation can remove it. A pin left over from
before the switch is then rebuilt around whatever the *remaining* installations
need, or removed outright if none do.

> **Side-by-side versions**: the generated package has a fixed name and is
> therefore system-wide, while PostgreSQL installations are per-version. It
> declares the *union* of what every at-risk installation needs, so protecting
> one does not unprotect another. An installation that cannot be inspected is
> reported and treated as still needing protection.

Run `./test_pgjitguard.py`, `./test_pginstall.py` and `./test_pgstatus.py` to
exercise the parsing, drift-detection, LLVM toolchain-selection and JIT
reporting logic. All three use recorded fixtures and need no dpkg, apt, LLVM,
network, or running PostgreSQL.

#### Installations vs instances

An *instance* is a data directory with a server; an *installation* is a build
under `/usr/local/postgresql-<version>`. They are not the same, and a build that
nothing runs from is still a live dependency — its JIT module can be the reason
an old system LLVM cannot be removed. `list` shows both, and `installations`
shows just the builds:

```
Installations:
Version  Path                         Alias  In use by  JIT
-------  ---------------------------  -----  ---------  --------------------------
18.6     /usr/local/postgresql-18.6   yes    18         embedded (libLLVM.so.18.1)
12.22    /usr/local/postgresql-12.22  -      -          system (libLLVM.so.18.1)
12.20    /usr/local/postgresql-12.20  -      -          system (libLLVM.so.18.1)
```

`Alias` marks what `/usr/local/postgresql` points at, `In use by` names the
instances running from that build, and `JIT` says whether the LLVM runtime is
embedded (nothing can take it away), comes from the system (a package must stay
installed for it), or is missing (JIT is already broken). `installations --json`
gives the same in machine-readable form.

#### Reporting on login

`check` prints nothing when everything is in order, and a short actionable
block when it is not:

```
PostgreSQL: 2 things to look at
  18 (port 5432):
    - stale postmaster.pid, but no server is running
      run: pgstatus.py start 18
    - JIT links an LLVM runtime outside this installation; a package upgrade can remove it
      run: pginstall.py --component postgresql
```

It exits 0 when it printed nothing and 1 when it printed something, so it can
gate a script or a timer. It reports breakage, not inventory: an idle build that
links the system LLVM is shown by `installations`, not warned about at every
login, while a runtime that has actually gone missing is reported either way. It makes no network calls (unlike `list`, which checks for a newer PostgreSQL
upstream) and takes about 0.4s.

**Put it where login shells run, not where every shell runs.** `~/.bashrc` and
`~/.zshrc` are read by each new terminal, tmux pane and subshell; the login
files are read once per session:

```bash
# ~/.bash_profile (bash), ~/.zprofile (zsh), or ~/.profile
/path/to/pgstatus.py check
```

> bash reads `~/.bash_profile` if it exists and falls back to `~/.profile`
> otherwise — so if you have only `~/.profile`, that is the file to edit, and
> adding a `~/.bash_profile` would stop the other one being read.

System-wide, `/etc/profile.d/*.sh` is sourced by login shells only (and by zsh
too, where Debian and Ubuntu's `/etc/zsh/zprofile` pulls in `/etc/profile`):

```bash
# /etc/profile.d/pgstatus.sh
/usr/local/bin/pgstatus.py check
```

On a server reached over SSH, the dynamic MOTD is the tidiest home — it runs
once per login, before the prompt, and nothing prints when there is nothing to
say:

```bash
# /etc/update-motd.d/99-pgstatus   (chmod +x, runs as root)
#!/bin/sh
exec /usr/local/bin/pgstatus.py check
```

For a machine-readable form, `check --json` returns the same issues keyed by
instance, plus any broken installations.

#### JIT/LLVM state

`info` reports what the JIT module actually links against, because that
dependency is invisible to the package manager and fails silently when it
breaks:

```
JIT (LLVM):
  Module:      /usr/local/postgresql-18.6/lib/llvmjit.so
  Runtime:     libLLVM.so.18.1
  Resolved:    /usr/local/postgresql-18.6/lib/libLLVM.so.18.1 (embedded in this installation)
  Installed:   LLVM 20.1.2 (newer than the 18.1 in use)
```

The same state appears as a one-line summary in `list --expand` and in
`list --json`. Resolution is asked of the loader (`ldd`), not guessed from the path, since an
rpath, an `ld.so.conf` entry or a removed package all change the answer. A note
is added when the runtime resolves outside the installation (a package upgrade
can remove it), when it cannot be resolved at all (JIT is already broken, and
only queries above `jit_above_cost` will show it), and when a newer LLVM is
installed than the one PostgreSQL was built against.

### create_pg_service.py (Linux only)

Creates systemd services to run PostgreSQL instances. Uses template units to support multiple instances running simultaneously. This script:
- Creates a `postgres` system user if it doesn't exist
- Initializes the database cluster for each instance
- Creates a systemd template unit (`postgresql@.service`)
- Creates per-instance configuration in `/etc/postgresql/<instance>/`
- Enables and starts the instance

```bash
# Create a "main" instance (prompts for settings)
sudo ./create_pg_service.py main

# Create a "dev" instance on a different port
sudo ./create_pg_service.py dev --port 5433

# Specify all options
sudo ./create_pg_service.py test --pgdata /data/test \
                                 --logfile /var/log/postgresql/test.log \
                                 --port 5434

# List all configured instances
./create_pg_service.py --list
```

Options:
- `instance` - Instance name (required, e.g., 'main', 'dev', 'test')
- `--pgdata` - Data directory (default: `/usr/local/postgresql/data/<instance>`)
- `--logfile` - Log file location (default: `/var/log/postgresql/<instance>.log`)
- `--port` - Port number (default: `5432`)
- `--list` - List all configured instances (no sudo required)

Managing instances:
```bash
sudo systemctl start postgresql@main     # Start instance
sudo systemctl stop postgresql@main      # Stop instance
sudo systemctl restart postgresql@main   # Restart instance
sudo systemctl status postgresql@main    # Check status
journalctl -u postgresql@main            # View logs
```

### create_pg_service_macos.py (macOS only)

Creates launchd services to run PostgreSQL instances on macOS. Similar to the Linux version but uses launchd instead of systemd. This script:
- Creates a `postgres` system user if it doesn't exist (or uses your specified user)
- Optionally adds your user to the `postgres` group for file access
- Initializes the database cluster for each instance
- Configures memory settings based on your system resources
- Creates a launchd plist in `/Library/LaunchDaemons/`
- Creates per-instance configuration in `/usr/local/etc/postgresql/<instance>/`
- Loads and starts the instance

```bash
# Create a "main" instance (prompts for settings)
sudo ./create_pg_service_macos.py main

# Create a "dev" instance on a different port
sudo ./create_pg_service_macos.py dev --port 5433

# Run as your own user (convenient for development)
sudo ./create_pg_service_macos.py dev --user $(whoami) --port 5433

# Specify all options including memory profile
sudo ./create_pg_service_macos.py test --pgdata /data/test \
                                       --logfile /usr/local/var/log/postgresql/test.log \
                                       --port 5434 \
                                       --user postgres \
                                       --memory medium

# List all configured instances
./create_pg_service_macos.py --list
```

Options:
- `instance` - Instance name (required, e.g., 'main', 'dev', 'test')
- `--pgdata` - Data directory (default: `/usr/local/postgresql/data/<instance>`)
- `--logfile` - Log file location (default: `/usr/local/var/log/postgresql/<instance>.log`)
- `--port` - Port number (default: `5432`)
- `--user` - User to run PostgreSQL as (default: `postgres`)
- `--memory` - Memory profile: `lite`, `medium`, `max`, or `skip` (default: prompt)
- `--list` - List all configured instances (no sudo required)

Memory profiles (percentage of system RAM for shared_buffers):
- `lite` - 10% of RAM, good for development or shared systems
- `medium` - 25% of RAM, balanced for dedicated development machines
- `max` - 40% of RAM, for dedicated database servers
- `skip` - Use PostgreSQL defaults (can configure later)

Managing instances:
```bash
sudo launchctl kickstart system/com.postgresql.main       # Start instance
sudo launchctl kill SIGTERM system/com.postgresql.main    # Stop instance
sudo launchctl kickstart -k system/com.postgresql.main    # Restart instance
sudo launchctl print system/com.postgresql.main           # Check status
tail -f /usr/local/var/log/postgresql/main.log            # View logs
```

To permanently remove an instance:
```bash
sudo launchctl bootout system/com.postgresql.main
sudo rm /Library/LaunchDaemons/com.postgresql.main.plist
sudo rm -r /usr/local/etc/postgresql/main
```

## Configuration File

Pin specific versions instead of auto-detecting latest:

```ini
# pginstall.conf
[versions]
postgresql = 17.2
openssl = 3.6.1    # macOS only; ignored on Linux (system libssl-dev is used)
icu = 76.1
readline = 8.2     # macOS only; ignored on Linux (system libreadline-dev is used)
q3c = 2.0.1
ast = 9.3.0
pgast = main
```

Copy `pginstall.conf.example` to `pginstall.conf` and modify as needed. Any version not specified will be auto-detected from upstream sources.

## Build Order

Components are built in dependency order:

```
1. readline (macOS only)
   └── Required by PostgreSQL for command-line editing

2. OpenSSL (macOS only; Linux links the system libssl-dev instead)
   └── Required by PostgreSQL for pgcrypto and SSL support

3. ICU
   └── Required by PostgreSQL for Unicode collation
   └── Automatically fixes library rpaths after install

4. PostgreSQL
   └── Links against ICU, OpenSSL, and readline
   └── Enables JIT if LLVM is detected

5. Contrib Extensions (from PostgreSQL source)
   ├── btree_gist
   ├── citext
   ├── cube
   ├── earthdistance
   ├── ltree
   ├── pgcrypto
   └── pg_trgm

6. External Extensions
   ├── q3c
   ├── Starlink AST library
   └── pgast (requires AST)
```

## Upgrading PostgreSQL

When installing a new PostgreSQL version, the script:

1. **Detects existing installations** in `/usr/local/postgresql-*`
2. **Shows what the current symlink points to** (e.g., `/usr/local/postgresql` → `postgresql-17.5`)
3. **Prompts whether to update the symlink** to the new version
4. **Never deletes existing installations** - you must remove old versions manually if desired

This allows you to have multiple PostgreSQL versions installed side-by-side and switch between them by updating the symlink.

To manually switch versions:
```bash
sudo ln -sfn /usr/local/postgresql-17.5 /usr/local/postgresql
```

To remove an old installation:
```bash
sudo rm -rf /usr/local/postgresql-17.5
```

## Post-Installation

### Add PostgreSQL to PATH

```bash
export PATH=/usr/local/postgresql/bin:$PATH
```

Add this to your `~/.bashrc` or `~/.zshrc` for persistence.

### Initialize Database

#### Option 1: Systemd Service (Recommended for Linux)

Use the included script to set up PostgreSQL as a system service:

```bash
sudo ./create_pg_service.py main
```

This creates a `postgres` user, initializes the database, and starts a PostgreSQL instance named "main" as a systemd service that starts automatically on boot. You can create additional instances (e.g., `dev`, `test`) on different ports.

#### Option 2: Manual Setup

```bash
# Create data directory
sudo mkdir -p /usr/local/postgresql/data
sudo chown $(whoami) /usr/local/postgresql/data

# Initialize database cluster
/usr/local/postgresql/bin/initdb -D /usr/local/postgresql/data

# Start PostgreSQL
/usr/local/postgresql/bin/pg_ctl -D /usr/local/postgresql/data -l logfile start
```

### Verify Installation

Run the included test script:

```bash
./test_install.sh
```

Or verify manually:

```bash
# Check PostgreSQL version
/usr/local/postgresql/bin/psql --version

# Check ICU is linked (Linux)
ldd /usr/local/postgresql/bin/postgres | grep icu

# Check ICU is linked (macOS)
otool -L /usr/local/postgresql/bin/postgres | grep icu
```

### Test Extensions

```sql
-- Connect to PostgreSQL
psql -d postgres

-- Test contrib extensions
CREATE EXTENSION btree_gist;
CREATE EXTENSION citext;
CREATE EXTENSION cube;
CREATE EXTENSION earthdistance;
CREATE EXTENSION ltree;
CREATE EXTENSION pgcrypto;
CREATE EXTENSION pg_trgm;

-- Test external extensions
CREATE EXTENSION q3c;
CREATE EXTENSION pgast;

-- Test pgvector (if installed separately)
CREATE EXTENSION vector;
```

## Shell Autocompletion

Both scripts support tab completion for bash and zsh.

### Bash

```bash
# Add to ~/.bashrc
eval "$(./pginstall.py --completions bash)"
eval "$(./install_pgvector.py --completions bash)"
eval "$(./pgstatus.py --completions)"
```

### Zsh

```bash
# Add to ~/.zshrc
eval "$(./pginstall.py --completions zsh)"
eval "$(./install_pgvector.py --completions zsh)"
eval "$(./pgstatus.py --completions)"
```

## Platform-Specific Notes

### Linux

- Readline is installed via system package manager (not built from source)
- Requires `patchelf` (system version, not anaconda) for rpath fixes
- LLVM/JIT: Auto-detected in `/usr/bin/llvm-config` or `/usr/lib/llvm-*/bin/llvm-config`

### macOS

- Readline is built from source (GNU version, not Apple's libedit)
- Uses `--with-bonjour` for PostgreSQL
- LLVM/JIT: Auto-detected in `/opt/homebrew/opt/llvm/bin/llvm-config` (Apple Silicon) or `/usr/local/opt/llvm/bin/llvm-config` (Intel)
- Automatically sets `SDKROOT` for gfortran compatibility across macOS versions
- No Homebrew dependencies required (but Homebrew paths are supported)

### Both Platforms

- PATH is sanitized during builds (removes `/usr/local/anaconda/bin` to avoid conflicts)
- Sources are downloaded and built in `/usr/local/src` (owned by your user)
- `sudo` is only used for `make install` steps

## Troubleshooting

### Source Directory Does Not Exist

```
Checking source directory (/usr/local/src)...
  Source directory does not exist: /usr/local/src

  To create it, run:
    sudo mkdir -p /usr/local/src && sudo chown $(whoami) /usr/local/src
```

### Missing Prerequisites

```
Checking prerequisites...
  Missing tools: make, gcc

To install missing prerequisites:
  sudo apt install build-essential
```

### LLVM Not Found

```
LLVM not found, building without JIT support
```

This is informational, not an error. PostgreSQL works fine without JIT. To enable JIT:

```bash
# Debian/Ubuntu
sudo apt install llvm-dev clang

# Fedora/RHEL
sudo dnf install llvm-devel clang
```

### Expensive Queries Fail After a System Upgrade

```
ERROR:  could not load library "/usr/local/postgresql/lib/llvmjit.so":
        libLLVM.so.20.1: cannot open shared object file: No such file or directory
```

A system upgrade replaced the LLVM that `llvmjit.so` was built against. Because
the JIT module is loaded lazily, the server starts normally and cheap queries
still succeed — only queries above `jit_above_cost` fail, which can go unnoticed
for a long time.

Confirm and fix:

```bash
# Confirm: shows exactly which dependency no longer resolves
./pgjitguard.py status

# Fix: rebuild the JIT module against the currently installed LLVM
./pginstall.py --component postgresql --with-llvm

# Then stop it happening again
sudo ./pgjitguard.py protect
```

See [pgjitguard.py](#pgjitguardpy-linux-only) for how the protection works. As an
immediate workaround, `jit = off` in `postgresql.conf` avoids the failure without
a rebuild — and is worth benchmarking regardless, since JIT is not a win for
every workload.

### patchelf Not Found (with sudo)

If you see `sudo: patchelf: command not found`, install the system patchelf:

```bash
sudo apt install patchelf  # Debian/Ubuntu
sudo dnf install patchelf  # Fedora/RHEL
```

The anaconda version of patchelf won't work with sudo.

### Stale SDK Path After Xcode Update (macOS)

After updating Xcode, you may see errors like:
```
clang: warning: no such sysroot directory: '/Applications/Xcode.app/.../MacOSX15.4.sdk'
ld: library 'z' not found
```

This happens because PostgreSQL's `configure` records the version-specific SDK path as `PG_SYSROOT` in the installed `lib/pgxs/src/Makefile.global`, and pgxs passes it to every extension build as `-isysroot`. Once an Xcode update removes that SDK, the path points nowhere. The installers (including `install_pgvector.py`) override it with the current SDK when building extensions. Setting `SDKROOT` does not help, because an explicit `-isysroot` takes precedence over it. To build some other pgxs extension by hand against an existing installation, override the variable on the make command line, or rebuild PostgreSQL:

```bash
make PG_SYSROOT=$(xcrun --show-sdk-path)
```

## Version Detection

The installer auto-detects latest versions from:

| Component | Source |
|-----------|--------|
| ICU | GitHub API: unicode-org/icu releases |
| OpenSSL | GitHub API: openssl/openssl releases (macOS only) |
| PostgreSQL | PostgreSQL FTP directory listing |
| readline | GNU FTP directory listing |
| q3c | GitHub API: segasai/q3c releases |
| AST | GitHub API: Starlink/ast releases |
| pgast | GitHub API: demitri/pgast releases |
| pgvector | GitHub API: pgvector/pgvector tags |

## Files

| File | Description |
|------|-------------|
| `pginstall.py` | Main installer script |
| `install_pgvector.py` | Separate pgvector installer |
| `create_pg_service.py` | Systemd service setup (Linux only) |
| `create_pg_service_macos.py` | Launchd service setup (macOS only) |
| `pgstatus.py` | Instance manager (list, info, start/stop/restart) |
| `pgjitguard.py` | Protects the JIT module's LLVM dependency from system upgrades (Linux) |
| `add_rpaths_to_dylibs.py` | Rpath fixer for shared libraries |
| `test_install.sh` | Post-installation verification script |
| `test_pgjitguard.py` | Fixture-based tests for `pgjitguard.py` (no apt required) |
| `test_pginstall.py` | Tests for LLVM toolchain selection (no LLVM or network required) |
| `pginstall.conf.example` | Example configuration file |

## License

This project is provided as-is for building PostgreSQL from source. PostgreSQL, ICU, and all extensions are subject to their respective licenses.
