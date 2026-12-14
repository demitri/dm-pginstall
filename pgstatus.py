#!/usr/bin/env python3
"""
PostgreSQL Instance Manager

Discovers and manages PostgreSQL instances on Linux and macOS.
Supports systemd services, Homebrew services, and pg_ctl-managed instances.
Scans well-known filesystem locations for dormant data directories (e.g.
after a reboot when no service is configured) and shows advisory notes.

Usage:
    pgstatus.py                     # List all instances
    pgstatus.py list                # List all instances
    pgstatus.py info <instance>     # Show detailed info
    pgstatus.py start <instance>    # Start an instance
    pgstatus.py stop <instance>     # Stop an instance
    pgstatus.py restart <instance>  # Restart an instance
    pgstatus.py -D /path/to/pgdata  # Scan a specific data directory
    pgstatus.py databases           # List instances with their databases
    pgstatus.py databases main      # Databases for a specific instance

Options:
    --json          Output as JSON (for list, info, databases)
    --expand        Show expanded details (for list, databases)
    --dry-run       Show what would be done (for start/stop/restart)
    -D, --pgdata    Additional data directory to scan (repeatable)
"""
import sys
if sys.version_info < (3, 10):
    v = ".".join(map(str, sys.version_info[:3]))
    print(f"Error: Python 3.10+ required (found {v}: {sys.executable})", file=sys.stderr)
    print("  Hint: try running with an explicit path, e.g.: sudo /usr/local/anaconda/bin/python3 pgstatus.py", file=sys.stderr)
    sys.exit(1)

import argparse
import getpass
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import urllib.request
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional

# ANSI color helpers (disabled when output is not a terminal)
_USE_COLOR = hasattr(sys.stdout, "isatty") and sys.stdout.isatty()


def _red(text: str) -> str:
    return f"\033[1;31m{text}\033[0m" if _USE_COLOR else text


_ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def _visible_len(text: str) -> int:
    """Return the visible length of a string, ignoring ANSI escape codes."""
    return len(_ANSI_RE.sub("", text))


# Constants - match the project conventions
PG_BASE = Path("/usr/local/postgresql")
PG_BIN = PG_BASE / "bin"
# Where this project installs PostgreSQL: /usr/local/postgresql-<version>
INSTALL_BASE = Path("/usr/local")
PG_CONFIG_BASE = Path("/etc/postgresql")
PG_MACOS_CONFIG_BASE = Path("/usr/local/etc/postgresql")


class InstanceStatus(Enum):
    """Status of a PostgreSQL instance."""
    RUNNING = "running"
    STOPPED = "stopped"
    DORMANT = "dormant"
    UNKNOWN = "unknown"


class ServiceType(Enum):
    """Type of service management for the instance."""
    SYSTEMD = "systemd"
    HOMEBREW = "homebrew"
    LAUNCHD = "launchd"
    PGCTL = "pg_ctl"
    UNKNOWN = "unknown"


@dataclass
class DatabaseInfo:
    """Represents a database within a PostgreSQL instance."""
    name: str
    owner: str
    size: Optional[str] = None  # human-readable, e.g. "1.2 GB"
    encoding: Optional[str] = None
    connections: Optional[int] = None  # active connection count
    allows_connections: bool = True

    def to_dict(self) -> dict:
        return {k: v for k, v in self.__dict__.items()}


@dataclass
class JitInfo:
    """What a JIT-enabled build actually links against, right now.

    The dependency is invisible to the package manager and the module is loaded
    lazily, so a broken one shows up as nothing at all until a query crosses
    jit_above_cost. Reporting it here is the cheap way to notice.
    """
    built: bool = False
    module: Optional[Path] = None
    soname: Optional[str] = None            # e.g. 'libLLVM.so.18.1'
    runtime_path: Optional[Path] = None     # where the loader actually finds it
    resolved: bool = False
    embedded: bool = False                  # inside this installation's lib dir
    system_version: Optional[str] = None    # newest llvm-config on the machine

    @property
    def runtime_version(self) -> Optional[str]:
        """The major.minor the module was built against, read off the soname."""
        if not self.soname:
            return None
        match = re.search(r"(\d+)\.(\d+)$", self.soname)
        return f"{match.group(1)}.{match.group(2)}" if match else None

    @property
    def update_available(self) -> bool:
        """Is there a newer LLVM on the machine than the one in use?"""
        current, system = self.runtime_version, self.system_version
        if not (current and system):
            return False
        try:
            cur = tuple(int(x) for x in current.split(".")[:2])
            sys_ = tuple(int(x) for x in system.split(".")[:2])
        except ValueError:
            return False
        return sys_ > cur

    def to_dict(self) -> dict:
        data = {k: (str(v) if isinstance(v, Path) else v)
                for k, v in self.__dict__.items()}
        data["runtime_version"] = self.runtime_version
        data["update_available"] = self.update_available
        return data


@dataclass
class Installation:
    """A PostgreSQL build on disk, whether or not anything is running from it.

    Instances (data directories) and installations (binary trees) are different
    things, and an installation nothing runs from is still a live dependency:
    its JIT module can be what keeps an old system LLVM pinned on the machine.
    """
    version: str
    path: Path
    pg_config: Path
    is_alias_target: bool = False           # what /usr/local/postgresql points at
    used_by: list[str] = field(default_factory=list)   # instance names
    jit: Optional[JitInfo] = None

    def to_dict(self) -> dict:
        return {
            "version": self.version,
            "path": str(self.path),
            "pg_config": str(self.pg_config),
            "is_alias_target": self.is_alias_target,
            "used_by": self.used_by,
            "jit": self.jit.to_dict() if self.jit else None,
        }


@dataclass
class PostgreSQLInstance:
    """Represents a discovered PostgreSQL instance."""
    name: str
    pid: Optional[int] = None
    status: InstanceStatus = InstanceStatus.UNKNOWN
    data_directory: Optional[Path] = None
    port: Optional[int] = None
    version: Optional[str] = None
    server_version: Optional[str] = None
    latest_version: Optional[str] = None
    service_type: ServiceType = ServiceType.UNKNOWN
    service_name: Optional[str] = None
    config_file: Optional[Path] = None
    env_file: Optional[Path] = None
    log_file: Optional[Path] = None
    pg_ctl_path: Optional[Path] = None
    stale_postmaster_pid: bool = False
    limited_access: bool = False  # True when data directory couldn't be read
    icu_status: Optional[str] = None  # None=not checked, "ok", "unavailable", "broken:<details>"
    broken_extensions: Optional[list[str]] = None  # None=not checked, []=ok, ["q3c: ..."]
    notes: list[str] = field(default_factory=list)
    databases: Optional[list[DatabaseInfo]] = None
    databases_error: Optional[str] = None  # auth failure message, if any
    jit: Optional[JitInfo] = None

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization."""
        result = {}
        for k, v in asdict(self).items():
            if k == "databases" and self.databases is not None:
                result[k] = [db.to_dict() for db in self.databases]
            elif k == "jit":
                result[k] = self.jit.to_dict() if self.jit else None
            elif isinstance(v, Path):
                result[k] = str(v) if v else None
            elif isinstance(v, Enum):
                result[k] = v.value
            else:
                result[k] = v
        return result


def get_platform() -> str:
    """Return 'linux' or 'darwin'."""
    system = platform.system().lower()
    if system == "darwin":
        return "darwin"
    elif system == "linux":
        return "linux"
    else:
        return "unknown"


# =============================================================================
# Process Detection (cross-platform)
# =============================================================================


def get_running_postgres_processes() -> list[dict]:
    """
    Find running postmaster processes and extract their info.
    Returns list of dicts with keys: pid, data_dir, port, executable
    (the postgres binary as the process was started, or None when it was
    started by a bare name).
    """
    processes = []
    try:
        result = subprocess.run(
            ["ps", "-eo", "pid=,args="],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return processes

        for line in result.stdout.splitlines():
            pid_str, _, cmd_line = line.strip().partition(" ")
            cmd_line = cmd_line.strip()
            # The postmaster is the process started with -D; its children
            # retitle themselves ("postgres: checkpointer") and carry no -D.
            program = cmd_line.split(" ", 1)[0]
            if Path(program).name != "postgres" or "-D" not in cmd_line:
                continue

            match = re.search(r"-D\s+(\S+)", cmd_line)
            data_dir = match.group(1) if match else None
            match = re.search(r"-p\s+(\d+)", cmd_line)
            port = int(match.group(1)) if match else None

            processes.append({
                "pid": int(pid_str),
                "data_dir": data_dir,
                "port": port,
                "executable": Path(program) if program.startswith("/") else None,
            })

    except (subprocess.TimeoutExpired, subprocess.SubprocessError, ValueError):
        pass

    return processes


# =============================================================================
# Linux: Systemd Detection
# =============================================================================


def discover_systemd_instances() -> list[PostgreSQLInstance]:
    """Discover PostgreSQL instances managed by systemd on Linux."""
    instances = []

    if get_platform() != "linux":
        return instances

    if not PG_CONFIG_BASE.exists():
        return instances

    # Scan /etc/postgresql/<instance>/postgresql.conf environment files
    for instance_dir in PG_CONFIG_BASE.iterdir():
        if not instance_dir.is_dir():
            continue

        env_file = instance_dir / "postgresql.conf"
        if not env_file.exists():
            continue

        instance_name = instance_dir.name
        instance = PostgreSQLInstance(
            name=instance_name,
            service_type=ServiceType.SYSTEMD,
            service_name=f"postgresql@{instance_name}",
            env_file=env_file,
        )

        # Parse environment file for PGDATA, PGPORT, PGLOG
        try:
            config = {}
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    config[key.strip()] = value.strip()

            if "PGDATA" in config:
                instance.data_directory = Path(config["PGDATA"])
            if "PGPORT" in config:
                try:
                    instance.port = int(config["PGPORT"])
                except ValueError:
                    pass
            if "PGLOG" in config:
                instance.log_file = Path(config["PGLOG"])

        except PermissionError:
            instance.limited_access = True
        except (OSError, IOError):
            pass

        # Get status from systemctl
        instance.status = get_systemd_status(instance.service_name)

        # Get PID if running
        if instance.status == InstanceStatus.RUNNING:
            instance.pid = get_systemd_pid(instance.service_name)

        # Read version from PG_VERSION file
        if instance.data_directory:
            instance.version = read_pg_version(instance.data_directory)
            instance.config_file = instance.data_directory / "postgresql.conf"
            set_port(instance)

        # Find pg_ctl
        instance.pg_ctl_path = find_pg_ctl()

        instances.append(instance)

    return instances


def get_systemd_status(service_name: str) -> InstanceStatus:
    """Get the status of a systemd service."""
    try:
        result = subprocess.run(
            ["systemctl", "is-active", service_name],
            capture_output=True,
            text=True,
            timeout=5,
        )
        status = result.stdout.strip()
        if status == "active":
            return InstanceStatus.RUNNING
        elif status in ("inactive", "failed"):
            return InstanceStatus.STOPPED
        else:
            return InstanceStatus.UNKNOWN
    except (subprocess.TimeoutExpired, subprocess.SubprocessError):
        return InstanceStatus.UNKNOWN


def get_systemd_pid(service_name: str) -> Optional[int]:
    """Get the main PID of a systemd service."""
    try:
        result = subprocess.run(
            ["systemctl", "show", "-p", "MainPID", service_name],
            capture_output=True,
            text=True,
            timeout=5,
        )
        match = re.search(r"MainPID=(\d+)", result.stdout)
        if match:
            pid = int(match.group(1))
            return pid if pid > 0 else None
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, ValueError):
        pass
    return None


# =============================================================================
# macOS: Homebrew and launchd Detection
# =============================================================================


def discover_homebrew_instances() -> list[PostgreSQLInstance]:
    """Discover PostgreSQL instances managed by Homebrew on macOS."""
    instances = []

    if get_platform() != "darwin":
        return instances

    try:
        # Check if brew is available
        result = subprocess.run(
            ["brew", "services", "list"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return instances

        # Parse output for postgresql entries
        for line in result.stdout.splitlines():
            if "postgresql" in line.lower():
                parts = line.split()
                if len(parts) < 2:
                    continue

                service_name = parts[0]
                status_str = parts[1] if len(parts) > 1 else "unknown"

                # Determine instance name (strip version suffix if present)
                instance_name = service_name.replace("postgresql@", "").replace("postgresql", "homebrew")
                if not instance_name or instance_name == "homebrew":
                    instance_name = "homebrew"

                instance = PostgreSQLInstance(
                    name=instance_name,
                    service_type=ServiceType.HOMEBREW,
                    service_name=service_name,
                )

                # Set status
                if status_str == "started":
                    instance.status = InstanceStatus.RUNNING
                elif status_str in ("stopped", "none"):
                    instance.status = InstanceStatus.STOPPED
                else:
                    instance.status = InstanceStatus.UNKNOWN

                # Try to find data directory from Homebrew
                instance.data_directory = find_homebrew_data_dir(service_name)

                if instance.data_directory:
                    instance.version = read_pg_version(instance.data_directory)
                    instance.config_file = instance.data_directory / "postgresql.conf"
                    set_port(instance)

                instance.pg_ctl_path = find_pg_ctl()

                instances.append(instance)

    except (subprocess.TimeoutExpired, subprocess.SubprocessError, FileNotFoundError):
        pass

    return instances


def discover_launchd_instances() -> list[PostgreSQLInstance]:
    """Discover PostgreSQL instances from launchd on macOS."""
    instances = []

    if get_platform() != "darwin":
        return instances

    # Check both user LaunchAgents and system LaunchDaemons
    # create_pg_service_macos.py creates plists in /Library/LaunchDaemons/
    launchd_dirs = [
        Path.home() / "Library" / "LaunchAgents",
        Path("/Library/LaunchDaemons"),
    ]

    for launchd_dir in launchd_dirs:
        if not launchd_dir.exists():
            continue

        for plist in launchd_dir.glob("*postgres*.plist"):
            try:
                # Extract instance name from plist filename
                # com.postgresql.main.plist -> main
                # homebrew.mxcl.postgresql.plist -> postgresql
                stem = plist.stem
                if stem.startswith("com.postgresql."):
                    instance_name = stem.replace("com.postgresql.", "")
                elif stem.startswith("homebrew.mxcl."):
                    instance_name = stem.replace("homebrew.mxcl.", "")
                else:
                    instance_name = stem.replace(".", "-")

                instance = PostgreSQLInstance(
                    name=instance_name,
                    service_type=ServiceType.LAUNCHD,
                    service_name=stem,
                    env_file=plist,
                )

                # Parse plist for data directory (simplified - would need plistlib for full parsing)
                plist_content = plist.read_text()
                match = re.search(r"-D[</string>\s]*<string>([^<]+)", plist_content)
                if match:
                    instance.data_directory = Path(match.group(1))

                # Check if running via launchctl
                instance.status = get_launchd_status(stem)

                if instance.data_directory:
                    instance.version = read_pg_version(instance.data_directory)
                    instance.config_file = instance.data_directory / "postgresql.conf"
                    set_port(instance)

                instance.pg_ctl_path = find_pg_ctl()

                instances.append(instance)

            except (OSError, IOError):
                continue

    return instances


def find_homebrew_data_dir(service_name: str) -> Optional[Path]:
    """Find the data directory for a Homebrew PostgreSQL installation."""
    # Common Homebrew data directory locations
    candidates = [
        Path.home() / "Library" / "Application Support" / "Postgres" / "var-17",
        Path.home() / "Library" / "Application Support" / "Postgres" / "var-16",
        Path.home() / "Library" / "Application Support" / "Postgres" / "var-15",
        Path("/usr/local/var/postgres"),
        Path("/opt/homebrew/var/postgres"),
        Path("/usr/local/var/postgresql@17"),
        Path("/opt/homebrew/var/postgresql@17"),
    ]

    for candidate in candidates:
        if candidate.exists() and (candidate / "PG_VERSION").exists():
            return candidate

    return None


def get_launchd_status(service_label: str) -> InstanceStatus:
    """Get the status of a launchd service."""
    try:
        # Check user-level services first
        result = subprocess.run(
            ["launchctl", "list"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if service_label in result.stdout:
            return InstanceStatus.RUNNING

        # Check system-level services (for LaunchDaemons)
        # launchctl print returns 0 if the service is loaded
        result = subprocess.run(
            ["launchctl", "print", f"system/{service_label}"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            return InstanceStatus.RUNNING

        return InstanceStatus.STOPPED
    except (subprocess.TimeoutExpired, subprocess.SubprocessError):
        return InstanceStatus.UNKNOWN


# =============================================================================
# Process-based Discovery (fallback for both platforms)
# =============================================================================


def discover_process_instances(known_instances: list[PostgreSQLInstance]) -> list[PostgreSQLInstance]:
    """
    Discover PostgreSQL instances from running processes.
    Only adds instances not already found by other methods.
    """
    instances = []
    known_by_dir = {str(i.data_directory): i for i in known_instances if i.data_directory}
    known_data_dirs = set(known_by_dir)

    processes = get_running_postgres_processes()

    for proc in processes:
        data_dir = proc.get("data_dir")
        if not data_dir:
            continue
        if data_dir in known_data_dirs:
            # Found already through its service: the process still names the
            # binary it runs, which the service discovery had to guess.
            known = known_by_dir.get(data_dir)
            pg_ctl, untrusted = pg_ctl_of_process(proc)
            if known and pg_ctl:
                known.pg_ctl_path = pg_ctl
            elif known and untrusted:
                known.pg_ctl_path = None
                known.notes.append(untrusted)
            continue

        data_path = Path(data_dir)
        permission_denied = False
        try:
            if not data_path.exists():
                continue
        except (OSError, PermissionError):
            permission_denied = True

        # Generate instance name from data directory
        instance_name = data_path.name
        if instance_name in ("data", "pgdata"):
            instance_name = data_path.parent.name

        instance = PostgreSQLInstance(
            name=instance_name,
            pid=proc.get("pid"),
            status=InstanceStatus.RUNNING,
            data_directory=data_path,
            port=proc.get("port"),
            service_type=ServiceType.PGCTL,
        )

        if permission_denied:
            instance.limited_access = True
        else:
            instance.version = read_pg_version(data_path)
            instance.config_file = data_path / "postgresql.conf"
            set_port(instance)

        # The process names its own binary; any other pg_ctl is a guess that
        # misreports the version and the installation the instance runs from.
        pg_ctl, untrusted = pg_ctl_of_process(proc)
        if untrusted:
            instance.notes.append(untrusted)
        else:
            instance.pg_ctl_path = pg_ctl or find_pg_ctl()

        instances.append(instance)
        known_data_dirs.add(data_dir)

    return instances


# =============================================================================
# Utility Functions
# =============================================================================


def find_pg_ctl() -> Optional[Path]:
    """Find pg_ctl binary."""
    # Check project's standard location first
    if (PG_BIN / "pg_ctl").exists():
        return PG_BIN / "pg_ctl"

    # Check PATH
    try:
        result = subprocess.run(
            ["which", "pg_ctl"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return Path(result.stdout.strip())
    except (subprocess.TimeoutExpired, subprocess.SubprocessError):
        pass

    # Common locations
    candidates = [
        Path("/usr/bin/pg_ctl"),
        Path("/usr/local/bin/pg_ctl"),
        Path("/opt/homebrew/bin/pg_ctl"),
    ]
    # Also check alternate symlink name (postgres -> postgresql-X.Y)
    alt_symlink = PG_BASE.parent / "postgres" / "bin" / "pg_ctl"
    if alt_symlink != PG_BIN / "pg_ctl":
        candidates.append(alt_symlink)
    # Scan versioned installations (e.g. /usr/local/postgresql-17.5/bin/pg_ctl)
    def _ver_key(path: Path) -> tuple:
        return tuple(int(n) for n in re.findall(r"\d+", path.parents[1].name))
    for path in sorted(PG_BASE.parent.glob("postgresql-*/bin/pg_ctl"),
                       key=_ver_key, reverse=True):
        candidates.append(path)
    for candidate in candidates:
        if candidate.exists():
            return candidate

    return None


def read_pg_version(data_dir: Path) -> Optional[str]:
    """Read PostgreSQL major version from PG_VERSION file."""
    version_file = data_dir / "PG_VERSION"
    try:
        if version_file.exists():
            return version_file.read_text().strip()
    except (OSError, IOError, PermissionError):
        pass
    return None


def get_server_version(pg_ctl_path: Optional[Path]) -> Optional[str]:
    """
    Get the full PostgreSQL server version (e.g. '18.2') from the postgres binary
    located alongside pg_ctl.
    """
    if not pg_ctl_path:
        return None

    postgres_bin = pg_ctl_path.parent / "postgres"
    if not postgres_bin.exists():
        return None

    try:
        result = subprocess.run(
            [str(postgres_bin), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            # Output: "postgres (PostgreSQL) 18.2"
            match = re.search(r"(\d+\.\d+)", result.stdout)
            if match:
                return match.group(1)
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
        pass
    return None


# =============================================================================
# JIT / LLVM runtime inspection
# =============================================================================


def find_llvm_configs() -> list[Path]:
    """Every llvm-config on this machine, in no particular order."""
    found = []
    for pattern in ("/usr/lib/llvm-*/bin/llvm-config",
                    "/usr/local/llvm-*/bin/llvm-config",
                    "/opt/homebrew/opt/llvm*/bin/llvm-config",
                    "/usr/local/opt/llvm*/bin/llvm-config"):
        base, _, glob = pattern.partition("*")
        parent = Path(base).parent
        try:
            found.extend(p for p in parent.glob(Path(pattern).relative_to(parent).as_posix())
                         if p.is_file())
        except (OSError, ValueError):
            continue
    on_path = shutil.which("llvm-config")
    if on_path:
        found.append(Path(on_path))
    return found


_newest_llvm_version: Optional[str] = None
_newest_llvm_checked = False


def newest_llvm_version() -> Optional[str]:
    """The highest LLVM version installed, whatever provides it.

    Cached: the answer is a property of the machine, not of an instance, and a
    listing would otherwise re-run every llvm-config once per instance.
    """
    global _newest_llvm_version, _newest_llvm_checked
    if _newest_llvm_checked:
        return _newest_llvm_version

    versions = []
    for llvm_config in find_llvm_configs():
        try:
            result = subprocess.run([str(llvm_config), "--version"],
                                    capture_output=True, text=True, timeout=5)
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
            continue
        if result.returncode == 0 and result.stdout.strip():
            versions.append(result.stdout.strip())

    def key(v: str):
        parts = []
        for piece in v.split("."):
            digits = re.match(r"\d+", piece)
            parts.append(int(digits.group()) if digits else 0)
        return tuple(parts)

    _newest_llvm_version = max(versions, key=key) if versions else None
    _newest_llvm_checked = True
    return _newest_llvm_version


def inspect_jit(pg_ctl_path: Optional[Path]) -> Optional[JitInfo]:
    """Report what this installation's JIT module links against.

    Resolution is asked of the loader (ldd) rather than assumed from the path:
    the whole question is which libLLVM would actually be loaded, and an rpath,
    an ld.so.conf entry or a removed package all change that answer.
    """
    if not pg_ctl_path:
        return None

    pg_config = pg_ctl_path.parent / "pg_config"
    pkglibdir = None
    if pg_config.is_file():
        try:
            result = subprocess.run([str(pg_config), "--pkglibdir"],
                                    capture_output=True, text=True, timeout=5)
            if result.returncode == 0 and result.stdout.strip():
                pkglibdir = Path(result.stdout.strip())
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
            pass
    if pkglibdir is None:
        pkglibdir = pg_ctl_path.parent.parent / "lib"

    info = JitInfo(module=pkglibdir / "llvmjit.so")
    if not info.module.is_file():
        return info                      # built without --with-llvm
    info.built = True
    info.system_version = newest_llvm_version()

    try:
        result = subprocess.run(["ldd", str(info.module)],
                                capture_output=True, text=True, timeout=10)
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
        return info                      # no ldd (macOS, or a stripped image)

    for line in result.stdout.splitlines():
        if "libLLVM" not in line:
            continue
        # '\tlibLLVM.so.18.1 => /path/to/libLLVM.so.18.1 (0x...)' or '=> not found'
        soname, _, rest = line.strip().partition(" => ")
        info.soname = soname.strip()
        target = rest.split(" (")[0].strip()
        if target and target != "not found":
            info.runtime_path = Path(target)
            info.resolved = True
            info.embedded = info.runtime_path.parent == pkglibdir
        break

    return info


def _dependency_listing(binary_path: Path) -> Optional[str]:
    """Raw ldd (Linux) or otool -L (macOS) output, or None if it could not run."""
    cmd = ["otool", "-L", str(binary_path)] if get_platform() == "darwin" \
        else ["ldd", str(binary_path)]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
        return None
    return result.stdout if result.returncode == 0 else None


def _find_missing_deps(binary_path: Path) -> Optional[list[str]]:
    """Library names whose shared-object dependencies are not satisfied.

    Returns None if the check itself fails, [] if all deps are satisfied.
    """
    output = _dependency_listing(binary_path)
    if output is None:
        return None
    return [line.strip().split()[0] for line in output.splitlines()
            if "not found" in line and line.strip()]


def check_icu_status(pg_ctl_path: Optional[Path]) -> Optional[str]:
    """
    Check whether the postgres binary's ICU dependencies are satisfied.
    ICU breakage prevents the server from starting at all.

    Returns:
        "ok"              – ICU deps present and satisfied
        "unavailable"     – postgres not linked against ICU
        "broken:<detail>" – ICU library missing
        None              – could not determine
    """
    if not pg_ctl_path:
        return None

    postgres_bin = pg_ctl_path.parent / "postgres"
    if not postgres_bin.exists():
        return None

    output = _dependency_listing(postgres_bin)
    if output is None:
        return None

    icu_missing = [
        line.strip().split()[0] for line in output.splitlines()
        if "not found" in line and "icu" in line.lower() and line.strip()
    ]
    if icu_missing:
        return f"broken:{', '.join(icu_missing)}"
    return "ok" if "libicu" in output else "unavailable"


# Extensions that ship with PostgreSQL source (contrib + core modules).
# Third-party extensions not in this set get their deps checked.
# Keep in sync with pginstall._CORE_PG_MODULES.
_CORE_PG_LIBS = {
    "btree_gin", "btree_gist", "cube", "dict_snowball", "earthdistance",
    "fuzzystrmatch", "hstore", "intarray", "isn", "lo", "ltree",
    "pageinspect", "passwordcheck", "pg_buffercache", "pgcrypto",
    "pg_freespacemap", "pgoutput", "pg_prewarm", "pgrowlocks",
    "pg_stat_statements", "pgstattuple", "pg_trgm", "pg_visibility",
    "pg_walinspect", "plpgsql", "plpython3u", "pltcl", "plperl",
    "postgres_fdw", "seg", "sslinfo", "tablefunc", "tcn",
    "tsm_system_rows", "tsm_system_time", "unaccent", "uuid-ossp",
    "xml2", "auto_explain", "auth_delay", "basebackup_to_shell",
    "basic_archive", "bloom", "citext", "dblink", "file_fdw",
    "amcheck", "old_snapshot", "pg_surgery",
    # Core encoding conversion modules
    "cyrillic_and_mic", "euc2004_sjis2004", "euc_cn_and_mic",
    "euc_jp_and_sjis", "euc_kr_and_mic", "euc_tw_and_big5",
    "latin2_and_win1250", "latin_and_mic",
    "utf8_and_big5", "utf8_and_cyrillic", "utf8_and_euc2004",
    "utf8_and_euc_cn", "utf8_and_euc_jp", "utf8_and_euc_kr",
    "utf8_and_euc_tw", "utf8_and_gb18030", "utf8_and_gbk",
    "utf8_and_iso8859", "utf8_and_iso8859_1", "utf8_and_johab",
    "utf8_and_sjis", "utf8_and_sjis2004", "utf8_and_uhc",
    "utf8_and_win",
    # Names that differ from the extension name, plus remaining contrib
    "plpython3", "pgxml", "_int", "dict_int", "dict_xsyn", "intagg",
    "test_decoding", "hstore_plperl", "hstore_plpython3", "jsonb_plperl",
    "jsonb_plpython3", "ltree_plpython3",
    # Internal shared libs (not extensions)
    "libpqwalreceiver", "llvmjit",
}


def check_extension_deps(pg_ctl_path: Optional[Path]) -> Optional[list[str]]:
    """
    Check third-party extension .so files for missing shared-library deps.

    Returns:
        []                 – all extensions OK (or no third-party extensions found)
        ["q3c: libfoo..."] – list of broken extensions with details
        None               – could not determine
    """
    if not pg_ctl_path:
        return None

    lib_dir = pg_ctl_path.parent.parent / "lib"
    if not lib_dir.is_dir():
        return None

    plat = get_platform()
    ext_suffix = ".dylib" if plat == "darwin" else ".so"
    broken = []

    for so_file in sorted(lib_dir.iterdir()):
        if not so_file.name.endswith(ext_suffix):
            continue
        # Skip core PG libraries (libpq, libecpg, etc.)
        if so_file.name.startswith("lib"):
            continue
        # Derive extension name from filename
        ext_name = so_file.stem  # e.g. "q3c" from "q3c.so"
        if ext_name in _CORE_PG_LIBS:
            continue

        missing = _find_missing_deps(so_file)
        if missing:
            broken.append(f"{ext_name}: {', '.join(missing)}")

    return broken


def get_latest_postgresql_version() -> Optional[str]:
    """Fetch the latest PostgreSQL version from the FTP listing."""
    url = "https://ftp.postgresql.org/pub/source/"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "pgstatus/1.0"})
        with urllib.request.urlopen(req, timeout=10) as response:
            html = response.read().decode()
        versions = re.findall(r'href="v(\d+\.\d+)/"', html)
        if versions:
            versions.sort(key=lambda v: tuple(map(int, v.split("."))), reverse=True)
            return versions[0]
    except Exception:
        pass
    return None


def read_port_from_config(config_file: Path) -> Optional[int]:
    """The port set in postgresql.conf, or in postgresql.auto.conf beside it
    (ALTER SYSTEM, which wins).

    None when neither file sets one: the server then uses its compiled-in
    default or PGPORT from its environment, which cannot be read from here.
    Raises PermissionError when a file exists but cannot be read; the caller
    marks the instance limited_access rather than reporting a port.
    """
    if not config_file:
        return None

    port = None
    for path in (config_file, config_file.with_name("postgresql.auto.conf")):
        try:
            content = path.read_text()
        except FileNotFoundError:
            continue
        # Look for: port = 5432 (with optional quotes and comments)
        for match in re.finditer(r"^\s*port\s*=\s*['\"]?(\d+)['\"]?", content, re.MULTILINE):
            port = int(match.group(1))  # the last setting in a file wins
    return port


def is_trusted_binary(path: Path) -> bool:
    """True when the binary, and every directory above it, is owned by root or
    by the user running pgstatus and writable by no one else.

    pgstatus runs `postgres --version` and ldd on an instance's binary. The
    path comes from the process table, which any user can fill with a process
    named postgres; under sudo, running a binary from such a path would run
    that user's code as root.
    """
    try:
        current = path.resolve(strict=True)
    except OSError:
        return False
    allowed = {0, os.geteuid()}
    for p in (current, *current.parents):
        try:
            st = p.stat()
        except OSError:
            return False
        if st.st_uid not in allowed or st.st_mode & 0o022:
            return False
    return True


def pg_ctl_of_process(proc: dict) -> tuple[Optional[Path], Optional[str]]:
    """The pg_ctl beside the binary a postmaster was started as.

    Returns (path, None), or (None, reason) when it is unknown or not trusted.
    """
    executable = proc.get("executable")
    if not executable:
        return None, None
    sibling = executable.parent / "pg_ctl"
    if not sibling.exists():
        return None, None
    if not (is_trusted_binary(executable) and is_trusted_binary(sibling)):
        return None, (f"Runs from {executable.parent}, which is writable by, or "
                      f"owned by, another user; it was not run to read its version.")
    return sibling, None


def set_port(instance: "PostgreSQLInstance") -> None:
    """Set instance.port from what the data directory records, never a default.

    A running server's port comes from postmaster.pid, which overrides a port
    preset from a service file (that file may have been edited since the
    server started); its config files are never consulted, since a server
    can be started with a port they do not show. A stopped server's port
    comes from its configuration unless one is already set. When the data
    directory cannot be read, the instance is marked limited_access, which
    the output reports as a footnote.
    """
    if not instance.data_directory:
        return
    try:
        if instance.status == InstanceStatus.RUNNING:
            live = read_postmaster_port(instance.data_directory)
            if live is not None:
                instance.port = live
        elif instance.port is None:
            instance.port = read_port_from_config(
                instance.config_file or instance.data_directory / "postgresql.conf")
    except PermissionError:
        instance.limited_access = True


def read_postmaster_port(data_dir: Path) -> Optional[int]:
    """The port a running server is listening on, from line 4 of postmaster.pid.

    None when there is no postmaster.pid or it has no port line. Raises
    PermissionError when it cannot be read.
    """
    try:
        lines = (data_dir / "postmaster.pid").read_text().splitlines()
    except FileNotFoundError:  # absent, or removed by a shutdown just now
        return None
    if len(lines) > 3 and lines[3].strip().isdigit():
        return int(lines[3].strip())
    return None


# =============================================================================
# Dormant Instance Discovery Helpers
# =============================================================================


def is_pg_data_directory(path: Path) -> bool:
    """Return True if directory contains PG_VERSION (is a PostgreSQL data dir)."""
    try:
        return path.is_dir() and (path / "PG_VERSION").exists()
    except (OSError, PermissionError):
        return False


def check_stale_postmaster_pid(data_dir: Path) -> tuple[bool, Optional[int], Optional[int]]:
    """
    Parse postmaster.pid and check if the PID is still running.
    Returns (is_stale, pid, port).
    is_stale is True if postmaster.pid exists but the process is not running.
    """
    pid_file = data_dir / "postmaster.pid"
    if not pid_file.exists():
        return (False, None, None)

    try:
        lines = pid_file.read_text().splitlines()
        pid = int(lines[0].strip()) if len(lines) > 0 else None
        port = int(lines[3].strip()) if len(lines) > 3 else None
    except (OSError, ValueError, IndexError, PermissionError):
        return (False, None, None)

    if pid is None:
        return (False, None, port)

    # Check if the process is still running
    try:
        os.kill(pid, 0)
        return (False, pid, port)  # Process is running — not stale
    except ProcessLookupError:
        return (True, pid, port)  # PID doesn't exist — stale
    except PermissionError:
        return (False, pid, port)  # Can't signal it, assume running


def get_pg_ctl_version(pg_ctl_path: Path) -> Optional[int]:
    """Run pg_ctl --version and extract the major version number."""
    try:
        result = subprocess.run(
            [str(pg_ctl_path), "--version"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            match = re.search(r"(\d+)(?:\.\d+)?", result.stdout)
            if match:
                return int(match.group(1))
    except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
        pass
    return None


def read_postmaster_opts(data_dir: Path) -> Optional[str]:
    """Read postmaster.opts to show how the instance was previously started."""
    opts_file = data_dir / "postmaster.opts"
    try:
        if opts_file.exists():
            return opts_file.read_text().strip()
    except (OSError, PermissionError):
        pass
    return None


def scan_directory_for_pg_data(base_path: Path, max_depth: int = 2) -> list[Path]:
    """
    Recursively scan a directory up to max_depth levels for subdirectories
    containing PG_VERSION. Skips symlinks. Returns list of Paths.
    """
    results = []
    if not base_path.is_dir():
        return results

    def _scan(path: Path, depth: int):
        if depth > max_depth:
            return
        try:
            for entry in path.iterdir():
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    if is_pg_data_directory(entry):
                        results.append(entry)
                    else:
                        _scan(entry, depth + 1)
        except PermissionError:
            pass

    # Check the base_path itself first
    if is_pg_data_directory(base_path):
        results.append(base_path)
    else:
        _scan(base_path, 0)

    return results


def scan_log_dirs_for_data_paths() -> list[tuple[Path, Optional[int], Optional[str], Path]]:
    """
    Scan log directories for PostgreSQL log files that contain breadcrumbs
    about data directories.

    Returns list of (data_dir, port, version, log_file_path) tuples.
    """
    log_dirs = [
        Path("/var/log/postgresql/"),
        Path("/usr/local/var/log/postgresql/"),
    ]

    results = []
    seen_data_dirs = set()

    for log_dir in log_dirs:
        if not log_dir.is_dir():
            continue
        try:
            for log_file in log_dir.glob("*.log"):
                if not log_file.is_file():
                    continue
                try:
                    data_dir = None
                    port = None
                    version = None

                    # Read just the first ~50 lines (startup messages)
                    with open(log_file) as f:
                        for line_num, line in enumerate(f):
                            if line_num >= 50:
                                break

                            # Extract data dir from pg_hba.conf references
                            # Format in logs: (/path/to/pg_hba.conf:121)
                            m = re.search(r'(/[^():\s]+/pg_hba\.conf)', line)
                            if m:
                                hba_path = Path(m.group(1))
                                data_dir = hba_path.parent

                            # Extract version from startup line
                            m = re.search(r"starting PostgreSQL (\d+(?:\.\d+)?)", line)
                            if m:
                                version = m.group(1)

                            # Extract port from listening line
                            m = re.search(r"listening on .+ port (\d+)", line)
                            if m:
                                port = int(m.group(1))

                    if data_dir and str(data_dir) not in seen_data_dirs:
                        seen_data_dirs.add(str(data_dir))
                        results.append((data_dir, port, version, log_file))

                except (OSError, PermissionError):
                    continue
        except (OSError, PermissionError):
            continue

    return results


# =============================================================================
# Dormant / Unconfigured Instance Discovery
# =============================================================================


def discover_dormant_instances(
    known_instances: list[PostgreSQLInstance],
    extra_paths: Optional[list[Path]] = None,
) -> list[PostgreSQLInstance]:
    """
    Scan well-known locations + log breadcrumbs for data directories not
    already found by service-based or process-based discovery.
    """
    instances = []
    known_data_dirs = {str(i.data_directory) for i in known_instances if i.data_directory}

    plat = get_platform()

    # Scan paths common to both platforms
    scan_paths = [
        Path("/usr/local/postgresql/data/"),
        Path("/usr/local/pgdata/"),
        Path("/usr/local/pgsql/data/"),       # source install default
    ]

    if plat == "linux":
        scan_paths.extend([
            Path("/var/lib/postgresql/"),      # Debian/Ubuntu
            Path("/var/lib/pgsql/"),           # RHEL/CentOS/Fedora
            Path("/var/lib/pgsql/data/"),      # older RHEL single-instance
        ])

    if plat == "darwin":
        scan_paths.extend([
            Path("/usr/local/var/postgres/"),          # Homebrew (Intel)
            Path("/opt/homebrew/var/postgres/"),        # Homebrew (Apple Silicon)
            Path("/usr/local/var/postgresql@17/"),      # Homebrew versioned (Intel)
            Path("/usr/local/var/postgresql@16/"),
            Path("/usr/local/var/postgresql@15/"),
            Path("/opt/homebrew/var/postgresql@17/"),   # Homebrew versioned (Apple Silicon)
            Path("/opt/homebrew/var/postgresql@16/"),
            Path("/opt/homebrew/var/postgresql@15/"),
            Path.home() / "Library" / "Application Support" / "Postgres",  # Postgres.app
        ])

    # Add user-provided paths
    if extra_paths:
        scan_paths.extend(extra_paths)

    # Filesystem scan
    found_dirs: list[Path] = []
    for base in scan_paths:
        found_dirs.extend(scan_directory_for_pg_data(base))

    # Log breadcrumb scan
    log_results = scan_log_dirs_for_data_paths()
    log_map: dict[str, tuple[Optional[int], Optional[str], Path]] = {}
    for data_dir, port, version, log_path in log_results:
        log_map[str(data_dir)] = (port, version, log_path)
        # If the data dir wasn't found by filesystem scan but exists on disk, add it
        if str(data_dir) not in {str(d) for d in found_dirs} and data_dir.is_dir():
            found_dirs.append(data_dir)

    pg_ctl_path = find_pg_ctl()
    pg_ctl_major = get_pg_ctl_version(pg_ctl_path) if pg_ctl_path else None

    for data_dir in found_dirs:
        dir_str = str(data_dir)
        if dir_str in known_data_dirs:
            # Attach log file to the existing instance if found in log scan
            if dir_str in log_map:
                _, _, log_path = log_map[dir_str]
                for inst in known_instances:
                    if str(inst.data_directory) == dir_str and inst.log_file is None:
                        inst.log_file = log_path
            continue

        # Generate instance name from directory structure
        instance_name = data_dir.name
        if instance_name in ("data", "pgdata"):
            instance_name = data_dir.parent.name

        notes: list[str] = []

        # Read version from PG_VERSION
        version = read_pg_version(data_dir)

        # Read port from postgresql.conf
        config_file = data_dir / "postgresql.conf"
        limited_access = False
        try:
            port = read_port_from_config(config_file)
        except PermissionError:
            port = None
            limited_access = True

        # Log breadcrumb enrichment
        log_file = None
        if dir_str in log_map:
            log_port, log_version, log_path = log_map[dir_str]
            log_file = log_path
            if port is None and log_port is not None:
                port = log_port
            if version is None and log_version is not None:
                version = log_version

        # Check for stale postmaster.pid
        is_stale, stale_pid, pid_port = check_stale_postmaster_pid(data_dir)
        stale_postmaster = False
        if is_stale:
            stale_postmaster = True
            notes.append(
                f"Stale postmaster.pid found (PID {stale_pid} is not running). "
                f"Remove {data_dir}/postmaster.pid before starting."
            )
            if pid_port and port is None:
                port = pid_port

        # Read postmaster.opts
        prev_opts = read_postmaster_opts(data_dir)
        if prev_opts:
            notes.append(f"Previously started as: {prev_opts}")

        # Check pg_ctl version compatibility
        if pg_ctl_path and pg_ctl_major and version:
            try:
                data_major = int(version.split(".")[0])
                if data_major != pg_ctl_major:
                    notes.append(
                        f"Version mismatch: data directory is PG {version} "
                        f"but pg_ctl is PG {pg_ctl_major}. "
                        f"Use a matching pg_ctl to start this instance."
                    )
            except ValueError:
                pass

        # Reboot warning
        if plat == "darwin":
            notes.append(
                "No service configured — starting with pg_ctl won't survive reboot. "
                "Use create_pg_service_macos.py to create a persistent service."
            )
        else:
            notes.append(
                "No service configured — starting with pg_ctl won't survive reboot. "
                "Use create_pg_service.py to create a persistent service."
            )

        instance = PostgreSQLInstance(
            name=instance_name,
            status=InstanceStatus.DORMANT,
            data_directory=data_dir,
            port=port,
            version=version,
            service_type=ServiceType.PGCTL,
            config_file=config_file if config_file.exists() else None,
            log_file=log_file,
            pg_ctl_path=pg_ctl_path,
            stale_postmaster_pid=stale_postmaster,
            limited_access=limited_access,
            notes=notes,
        )

        instances.append(instance)
        known_data_dirs.add(dir_str)

    return instances


def discover_macos_config_instances(
    known_instances: list[PostgreSQLInstance],
) -> list[PostgreSQLInstance]:
    """
    Scan /usr/local/etc/postgresql/<instance>/ config dirs created by
    create_pg_service_macos.py. If the config exists but no launchd plist
    is loaded, report as DORMANT.
    """
    instances = []

    if get_platform() != "darwin":
        return instances

    if not PG_MACOS_CONFIG_BASE.exists():
        return instances

    known_data_dirs = {str(i.data_directory) for i in known_instances if i.data_directory}
    known_names = {i.name for i in known_instances}

    for instance_dir in PG_MACOS_CONFIG_BASE.iterdir():
        if not instance_dir.is_dir():
            continue

        env_file = instance_dir / "postgresql.conf"
        if not env_file.exists():
            continue

        instance_name = instance_dir.name

        # Parse the environment file for PGDATA, PGPORT, PGLOG
        config = {}
        try:
            for line in env_file.read_text().splitlines():
                line = line.strip()
                if "=" in line and not line.startswith("#"):
                    key, value = line.split("=", 1)
                    config[key.strip()] = value.strip()
        except (OSError, PermissionError):
            continue

        data_dir = Path(config["PGDATA"]) if "PGDATA" in config else None

        # Skip if already known
        if instance_name in known_names:
            continue
        if data_dir and str(data_dir) in known_data_dirs:
            continue

        port = None
        if "PGPORT" in config:
            try:
                port = int(config["PGPORT"])
            except ValueError:
                pass

        log_file = Path(config["PGLOG"]) if "PGLOG" in config else None

        # Check if launchd plist is loaded
        plist_label = f"com.postgresql.{instance_name}"
        status = get_launchd_status(plist_label)

        if status == InstanceStatus.RUNNING:
            continue  # Already running, should have been found by launchd discovery

        version = read_pg_version(data_dir) if data_dir and data_dir.is_dir() else None

        notes = [
            f"Config exists at {env_file} but launchd service is not loaded. "
            f"Run: sudo launchctl bootstrap system /Library/LaunchDaemons/{plist_label}.plist"
        ]

        instance = PostgreSQLInstance(
            name=instance_name,
            status=InstanceStatus.DORMANT,
            data_directory=data_dir,
            port=port,
            version=version,
            service_type=ServiceType.LAUNCHD,
            service_name=plist_label,
            env_file=env_file,
            log_file=log_file,
            config_file=data_dir / "postgresql.conf" if data_dir else None,
            pg_ctl_path=find_pg_ctl(),
            notes=notes,
        )

        instances.append(instance)
        if data_dir:
            known_data_dirs.add(str(data_dir))

    return instances


def discover_disabled_systemd_instances(
    known_instances: list[PostgreSQLInstance],
) -> list[PostgreSQLInstance]:
    """
    Find disabled/failed systemd template units not caught by
    discover_systemd_instances(). Reports them as STOPPED with notes.
    """
    instances = []

    if get_platform() != "linux":
        return instances

    known_names = {i.name for i in known_instances}

    try:
        result = subprocess.run(
            ["systemctl", "list-units", "--all", "--type=service",
             "--no-legend", "--no-pager", "postgresql@*"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode != 0:
            return instances

        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue

            unit_name = parts[0]  # e.g. postgresql@foo.service
            active_state = parts[2]  # active, inactive, failed
            sub_state = parts[3]  # running, dead, failed, etc.

            # Extract instance name from unit
            match = re.match(r"postgresql@(.+)\.service", unit_name)
            if not match:
                continue
            instance_name = match.group(1)

            if instance_name in known_names:
                continue

            notes = []
            if active_state == "failed" or sub_state == "failed":
                notes.append(
                    f"Service {unit_name} is in failed state. "
                    f"Check: journalctl -u {unit_name}"
                )

            status = InstanceStatus.STOPPED

            # Try to get data dir from config
            env_file = PG_CONFIG_BASE / instance_name / "postgresql.conf"
            data_dir = None
            port = None
            log_file = None
            version = None
            limited_access = False

            if env_file.exists():
                try:
                    config = {}
                    for cfg_line in env_file.read_text().splitlines():
                        cfg_line = cfg_line.strip()
                        if "=" in cfg_line and not cfg_line.startswith("#"):
                            key, value = cfg_line.split("=", 1)
                            config[key.strip()] = value.strip()
                    if "PGDATA" in config:
                        data_dir = Path(config["PGDATA"])
                    if "PGPORT" in config:
                        try:
                            port = int(config["PGPORT"])
                        except ValueError:
                            pass
                    if "PGLOG" in config:
                        log_file = Path(config["PGLOG"])
                except PermissionError:
                    limited_access = True
                except OSError:
                    pass

            if data_dir:
                version = read_pg_version(data_dir)

            instance = PostgreSQLInstance(
                name=instance_name,
                status=status,
                data_directory=data_dir,
                port=port,
                version=version,
                service_type=ServiceType.SYSTEMD,
                service_name=f"postgresql@{instance_name}",
                env_file=env_file if env_file.exists() else None,
                log_file=log_file,
                config_file=data_dir / "postgresql.conf" if data_dir else None,
                pg_ctl_path=find_pg_ctl(),
                limited_access=limited_access,
                notes=notes,
            )
            set_port(instance)

            instances.append(instance)

    except (subprocess.TimeoutExpired, subprocess.SubprocessError):
        pass

    return instances


# =============================================================================
# Database Listing
# =============================================================================

# SQL query to list databases with size, owner, encoding, and connection count.
# Uses pg_size_pretty for human-readable sizes and a LEFT JOIN on pg_stat_activity
# for active connection counts (which requires no special privileges beyond
# connecting to the database).
_DB_LIST_SQL = """\
SELECT d.datname,
       pg_catalog.pg_get_userbyid(d.datdba) AS owner,
       pg_catalog.pg_size_pretty(pg_catalog.pg_database_size(d.datname)) AS size,
       pg_catalog.pg_encoding_to_char(d.encoding) AS encoding,
       d.datallowconn,
       (SELECT count(*) FROM pg_catalog.pg_stat_activity a
        WHERE a.datname = d.datname) AS connections
FROM pg_catalog.pg_database d
ORDER BY d.datname;
"""


def parse_pgstatus_hints(env_file: Path) -> dict[str, str]:
    """Parse '# pgstatus:key=value' comments from an instance env file.

    These optional hints let administrators tell pgstatus how to connect
    without requiring sudo or .pgpass.  Recognised keys:

        # pgstatus:user=monitor_role
        # pgstatus:dbname=postgres
    """
    hints: dict[str, str] = {}
    try:
        for line in env_file.read_text().splitlines():
            line = line.strip()
            m = re.match(r"^#\s*pgstatus:(\w+)\s*=\s*(.+)$", line)
            if m:
                hints[m.group(1)] = m.group(2).strip()
    except (OSError, PermissionError):
        pass
    return hints


def _run_psql_query(
    port: int,
    sql: str,
    user: Optional[str] = None,
    dbname: str = "postgres",
    pg_bin: Optional[Path] = None,
    as_system_user: Optional[str] = None,
) -> Optional[str]:
    """Run a psql query and return raw CSV output, or None on failure.

    If *as_system_user* is set (e.g. "postgres"), the command is wrapped in
    ``sudo -u <user> ...`` which works when pgstatus is run as root and the
    target user has peer authentication in pg_hba.conf.
    """
    psql = str(pg_bin / "psql") if pg_bin else "psql"
    cmd: list[str] = []
    if as_system_user:
        cmd = ["sudo", "-n", "-u", as_system_user]
    cmd.extend([
        psql, "-h", "localhost", "-p", str(port),
        "-d", dbname, "-t", "-A", "-F", "|",
        "-c", sql,
    ])
    if user:
        cmd.extend(["-U", user])
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=5,
            env={**os.environ, "PGCONNECT_TIMEOUT": "3"},
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    except (subprocess.TimeoutExpired, OSError):
        pass
    return None


def _parse_db_rows(raw: str) -> list[DatabaseInfo]:
    """Parse psql CSV output into DatabaseInfo objects."""
    databases = []
    for line in raw.splitlines():
        parts = line.split("|")
        if len(parts) < 6:
            continue
        name, owner, size, encoding, allowconn, connections = (
            parts[0], parts[1], parts[2], parts[3], parts[4], parts[5],
        )
        databases.append(DatabaseInfo(
            name=name,
            owner=owner,
            size=size if size else None,
            encoding=encoding if encoding else None,
            connections=int(connections) if connections.isdigit() else None,
            allows_connections=(allowconn == "t"),
        ))
    return databases


def query_instance_databases(instance: PostgreSQLInstance) -> None:
    """Try to list databases for a running instance.

    Attempts connection strategies in order:
      1. Env-file pgstatus:user hint (if env file exists)
      2. Peer auth as current OS user
      3. sudo -u postgres (if running as root)
      4. .pgpass credentials (implicit via libpq when no user is specified)

    On success, sets instance.databases.  On failure, sets
    instance.databases_error with a short explanation.
    """
    if instance.status != InstanceStatus.RUNNING:
        return
    if instance.port is None:
        instance.databases_error = (
            "port not readable without sudo — try: sudo pgstatus.py databases"
            if instance.limited_access else "port unknown, databases not queried")
        return

    pg_bin = instance.pg_ctl_path.parent if instance.pg_ctl_path else None

    # Strategy 1: env-file hints
    if instance.env_file and instance.env_file.exists():
        hints = parse_pgstatus_hints(instance.env_file)
        if "user" in hints:
            dbname = hints.get("dbname", "postgres")
            raw = _run_psql_query(
                instance.port, _DB_LIST_SQL,
                user=hints["user"], dbname=dbname, pg_bin=pg_bin,
            )
            if raw:
                instance.databases = _parse_db_rows(raw)
                return

    # Strategy 2: peer auth as current user
    raw = _run_psql_query(instance.port, _DB_LIST_SQL, pg_bin=pg_bin)
    if raw:
        instance.databases = _parse_db_rows(raw)
        return

    # Strategy 3: sudo -u postgres (only if we are root)
    if os.geteuid() == 0:
        raw = _run_psql_query(
            instance.port, _DB_LIST_SQL,
            pg_bin=pg_bin, as_system_user="postgres",
        )
        if raw:
            instance.databases = _parse_db_rows(raw)
            return

    # Build actionable remediation hints
    hints: list[str] = ["could not authenticate — try one of:"]
    hints.append("  sudo pgstatus.py databases")
    hints.append(f"  Add to ~/.pgpass:  localhost:{instance.port}:*:<user>:<password>")
    if instance.env_file:
        hints.append(f"  Add to {instance.env_file}:  # pgstatus:user=<role>")
    instance.databases_error = "\n".join(hints)


def enrich_databases(instances: list[PostgreSQLInstance]) -> None:
    """Query databases for all running instances."""
    for inst in instances:
        query_instance_databases(inst)


# =============================================================================
# Instance Resolution
# =============================================================================


def jit_summary(jit: Optional[JitInfo]) -> Optional[str]:
    """One line for a listing: what JIT links, and whether that is a problem."""
    if jit is None:
        return None
    if not jit.built:
        return "not built (configured without --with-llvm)"

    soname = jit.soname or "unknown runtime"
    if jit.soname and not jit.resolved:
        return f"{soname} — NOT FOUND, JIT is broken"
    if jit.embedded:
        state = f"{soname} (embedded in this installation)"
    elif jit.resolved:
        state = f"{soname} (outside this installation)"
    else:
        state = soname
    if jit.update_available:
        state += f"; LLVM {jit.system_version} available"
    return state


def instance_issues(instance: PostgreSQLInstance) -> list[tuple[str, Optional[str]]]:
    """Things worth interrupting someone about, as (problem, suggested command).

    Deliberately short of the full note text: this is read at login, where a
    paragraph is noise and an unactioned warning is worse than none.
    """
    issues: list[tuple[str, Optional[str]]] = []

    if instance.stale_postmaster_pid:
        issues.append((
            "stale postmaster.pid, but no server is running",
            f"pgstatus.py start {instance.name}",
        ))

    if instance.icu_status and instance.icu_status.startswith("broken:"):
        issues.append((
            f"ICU broken: {instance.icu_status.split(':', 1)[1]} "
            f"(server will not start)",
            "pginstall.py --repair",
        ))
    for ext in instance.broken_extensions or []:
        issues.append((f"extension broken: {ext}", "pginstall.py --repair"))

    jit = instance.jit
    if jit and jit.built:
        if jit.soname and not jit.resolved:
            issues.append((
                f"JIT is broken: {jit.soname} cannot be found "
                f"(queries above jit_above_cost fail)",
                "pginstall.py --component postgresql",
            ))
        elif jit.resolved and not jit.embedded:
            issues.append((
                "JIT links an LLVM runtime outside this installation; "
                "a package upgrade can remove it",
                "pginstall.py --component postgresql",
            ))
        if jit.update_available:
            issues.append((
                f"LLVM {jit.system_version} is installed, this build uses "
                f"{jit.runtime_version}",
                "pginstall.py --component postgresql",
            ))

    return issues


def format_check(instances: list[PostgreSQLInstance],
                 installations: Optional[list[Installation]] = None
                 ) -> tuple[str, int]:
    """The login report: what needs attention, and how many things that is."""
    blocks = []
    total = 0
    for instance in instances:
        issues = instance_issues(instance)
        if not issues:
            continue
        total += len(issues)
        where = f"port {instance.port}" if instance.port else instance.status.value
        blocks.append(f"  {instance.name} ({where}):")
        for problem, fix in issues:
            blocks.append(f"    - {problem}")
            if fix:
                blocks.append(f"      run: {fix}")

    install_lines = []
    for install in installations or []:
        for problem, fix in installation_issues(install, breaking_only=True):
            total += 1
            install_lines.append(f"    - {problem}")
            if fix:
                install_lines.append(f"      run: {fix}")
    if install_lines:
        blocks.append("  installations:")
        blocks.extend(install_lines)

    if not blocks:
        return "", 0
    header = (f"PostgreSQL: {total} thing{'s' if total != 1 else ''} to look at")
    return "\n".join([header] + blocks), total


def discover_installations(instances: Optional[list[PostgreSQLInstance]] = None
                           ) -> list[Installation]:
    """Every PostgreSQL build under INSTALL_BASE, newest first.

    Independent of whether anything is running: a build with no instance is
    invisible to instance discovery, yet still pins whatever its JIT module
    links against.
    """
    alias_target = None
    if PG_BASE.is_symlink():
        try:
            alias_target = PG_BASE.resolve()
        except OSError:
            alias_target = None

    found = []
    for path in sorted(INSTALL_BASE.glob("postgresql-*")):
        if path.is_symlink() or not path.is_dir():
            continue
        pg_config = path / "bin" / "pg_config"
        if not pg_config.is_file():
            continue
        version = path.name.replace("postgresql-", "")
        install = Installation(
            version=version,
            path=path,
            pg_config=pg_config,
            is_alias_target=(alias_target == path),
        )
        install.jit = inspect_jit(path / "bin" / "pg_ctl")
        for inst in instances or []:
            # An instance belongs to the installation its pg_ctl came from,
            # following the alias so a symlinked pg_ctl is not orphaned.
            if not inst.pg_ctl_path:
                continue
            try:
                owner = inst.pg_ctl_path.resolve().parent.parent
            except OSError:
                continue
            if owner == path:
                install.used_by.append(inst.name)
        found.append(install)

    def version_key(install: Installation):
        parts = []
        for piece in install.version.split("."):
            digits = re.match(r"\d+", piece)
            parts.append(int(digits.group()) if digits else 0)
        return parts

    found.sort(key=version_key, reverse=True)
    return found


def installation_issues(install: Installation, breaking_only: bool = False
                        ) -> list[tuple[str, Optional[str]]]:
    """Problems with a build on disk, phrased for someone skimming.

    breaking_only is for the login report: a build that links the system LLVM
    is a fact worth listing in an inventory, but it is not broken, and a daily
    warning nobody can act on is how people learn to ignore warnings. What does
    belong there is a runtime that has already gone missing.
    """
    issues: list[tuple[str, Optional[str]]] = []
    jit = install.jit
    if not (jit and jit.built):
        return issues

    if jit.soname and not jit.resolved:
        issues.append((
            f"{install.path.name}: JIT is broken, {jit.soname} cannot be found",
            None,
        ))
    elif jit.resolved and not jit.embedded and not breaking_only:
        issues.append((
            f"{install.path.name}: JIT links the system LLVM "
            f"({jit.soname}), which must stay installed for this build",
            "pgjitguard.py status",
        ))
    return issues


def enrich_jit(instances: list[PostgreSQLInstance]) -> None:
    """Attach JIT/LLVM state, and say plainly when something is wrong with it.

    Only for detailed views: it shells out per instance, and an instance
    listing should stay fast.
    """
    for instance in instances:
        info = inspect_jit(instance.pg_ctl_path)
        instance.jit = info
        if not info or not info.built:
            continue

        if info.soname and not info.resolved:
            instance.notes.append(
                f"JIT is broken: {info.soname} cannot be found by the loader. "
                f"The server runs normally until a query costs more than "
                f"jit_above_cost, which then fails. Rebuild PostgreSQL."
            )
        elif info.resolved and not info.embedded:
            instance.notes.append(
                f"The LLVM runtime lives outside this installation "
                f"({info.runtime_path}), so a package upgrade can remove it and "
                f"break JIT. Rebuilding with pginstall.py embeds a copy; "
                f"pgjitguard.py can protect it in place instead."
            )
        if info.update_available:
            instance.notes.append(
                f"LLVM {info.system_version} is installed; this build uses "
                f"{info.runtime_version}. Rebuild PostgreSQL to use the newer one."
            )


def discover_all_instances(
    extra_paths: Optional[list[Path]] = None,
    check_latest: bool = False,
) -> list[PostgreSQLInstance]:
    """Discover all PostgreSQL instances on the system."""
    instances = []

    plat = get_platform()

    if plat == "linux":
        instances.extend(discover_systemd_instances())
        instances.extend(discover_disabled_systemd_instances(instances))
    elif plat == "darwin":
        instances.extend(discover_homebrew_instances())
        instances.extend(discover_launchd_instances())
        instances.extend(discover_macos_config_instances(instances))

    # Add process-based instances (running instances not found by other methods)
    instances.extend(discover_process_instances(instances))

    # Dormant discovery: filesystem + log breadcrumb scan as final catch-all
    instances.extend(discover_dormant_instances(instances, extra_paths=extra_paths))

    # Enrich instances with full server version from the postgres binary.
    # Group by pg_ctl_path to avoid running postgres --version multiple times
    # for the same binary.
    version_cache: dict[str, Optional[str]] = {}
    for inst in instances:
        if inst.pg_ctl_path:
            key = str(inst.pg_ctl_path)
            if key not in version_cache:
                version_cache[key] = get_server_version(inst.pg_ctl_path)
            sv = version_cache[key]
            if sv:
                # Only set server_version if the major version matches the
                # data directory's PG_VERSION (otherwise it's a mismatch).
                if inst.version is None or sv.startswith(inst.version.split(".")[0]):
                    inst.server_version = sv

    # Check library health for each unique pg_ctl_path (JIT is enrich_jit's job)
    icu_cache: dict[str, Optional[str]] = {}
    ext_cache: dict[str, Optional[list[str]]] = {}
    for inst in instances:
        if inst.pg_ctl_path:
            key = str(inst.pg_ctl_path)
            if key not in icu_cache:
                icu_cache[key] = check_icu_status(inst.pg_ctl_path)
            inst.icu_status = icu_cache[key]
            if inst.icu_status and inst.icu_status.startswith("broken:"):
                missing = inst.icu_status.split(":", 1)[1]
                inst.notes.append(f"ICU broken: {missing} (server will not start)")

            if key not in ext_cache:
                ext_cache[key] = check_extension_deps(inst.pg_ctl_path)
            inst.broken_extensions = ext_cache[key]
            if inst.broken_extensions:
                for ext_detail in inst.broken_extensions:
                    inst.notes.append(f"Extension broken: {ext_detail}")

    # Fetch latest available version if requested
    if check_latest:
        latest = get_latest_postgresql_version()
        if latest:
            for inst in instances:
                inst.latest_version = latest

    # Sort: running first, then stopped, then dormant, then unknown;
    # alphabetical within each group
    status_order = {
        InstanceStatus.RUNNING: 0,
        InstanceStatus.STOPPED: 1,
        InstanceStatus.DORMANT: 2,
        InstanceStatus.UNKNOWN: 3,
    }
    instances.sort(key=lambda i: (status_order.get(i.status, 99), i.name))

    return instances


def stdin_is_interactive() -> bool:
    """Is there a person at the other end who can answer a prompt?"""
    try:
        return sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        return False


def choose_instance(instances: list[PostgreSQLInstance]) -> Optional[PostgreSQLInstance]:
    """Ask which instance was meant, when the answer is not already obvious.

    Returns the chosen instance, or None if the choice cannot be made here --
    nothing to choose from, or no terminal to ask at (a pipe, a script, or
    --json output that a prompt would corrupt). Callers print guidance then.
    """
    if not instances:
        return None
    if len(instances) == 1:
        return instances[0]
    if not stdin_is_interactive():
        return None

    print("Which instance?\n")
    for i, inst in enumerate(instances, start=1):
        detail = f"{inst.status.value}, port {inst.port}" if inst.port else inst.status.value
        print(f"  {i}. {inst.name}  ({detail})")
    print()

    while True:
        try:
            answer = input(f"Select [1-{len(instances)}], or q to quit: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if answer.lower() in ("q", "quit", "exit", ""):
            return None
        # A name is as good an answer as a number, and likelier to be typed.
        by_name = resolve_instance(answer, instances)
        if by_name:
            return by_name
        if answer.isdigit() and 1 <= int(answer) <= len(instances):
            return instances[int(answer) - 1]
        print(f"  Not one of the choices: {answer}")


def resolve_instance(name: str, instances: list[PostgreSQLInstance]) -> Optional[PostgreSQLInstance]:
    """Find an instance by name (exact or partial match)."""
    # Exact match first
    for instance in instances:
        if instance.name == name:
            return instance

    # Partial match
    matches = [i for i in instances if name in i.name]
    if len(matches) == 1:
        return matches[0]

    return None


# =============================================================================
# Service Management
# =============================================================================


def is_system_launchd(instance: PostgreSQLInstance) -> bool:
    """Check if this is a system-level launchd service (in /Library/LaunchDaemons/)."""
    if instance.env_file:
        return str(instance.env_file).startswith("/Library/LaunchDaemons")
    return False


def get_start_command(instance: PostgreSQLInstance) -> list[str]:
    """Get the command to start an instance."""
    if instance.service_type == ServiceType.SYSTEMD:
        return ["sudo", "systemctl", "start", instance.service_name]
    elif instance.service_type == ServiceType.HOMEBREW:
        return ["brew", "services", "start", instance.service_name]
    elif instance.service_type == ServiceType.LAUNCHD:
        if is_system_launchd(instance):
            # System service: use kickstart
            return ["sudo", "launchctl", "kickstart", f"system/{instance.service_name}"]
        else:
            # User service: use load
            return ["launchctl", "load", str(instance.env_file)]
    elif instance.service_type == ServiceType.PGCTL and instance.pg_ctl_path and instance.data_directory:
        cmd = [str(instance.pg_ctl_path), "start", "-D", str(instance.data_directory)]
        if instance.log_file:
            cmd.extend(["-l", str(instance.log_file)])
        return cmd
    return []


def get_stop_command(instance: PostgreSQLInstance) -> list[str]:
    """Get the command to stop an instance."""
    if instance.service_type == ServiceType.SYSTEMD:
        return ["sudo", "systemctl", "stop", instance.service_name]
    elif instance.service_type == ServiceType.HOMEBREW:
        return ["brew", "services", "stop", instance.service_name]
    elif instance.service_type == ServiceType.LAUNCHD:
        if is_system_launchd(instance):
            # System service: use kill SIGTERM
            return ["sudo", "launchctl", "kill", "SIGTERM", f"system/{instance.service_name}"]
        else:
            # User service: use unload
            return ["launchctl", "unload", str(instance.env_file)]
    elif instance.service_type == ServiceType.PGCTL and instance.pg_ctl_path and instance.data_directory:
        return [str(instance.pg_ctl_path), "stop", "-D", str(instance.data_directory), "-m", "fast"]
    return []


def get_restart_command(instance: PostgreSQLInstance) -> list[str]:
    """Get the command to restart an instance."""
    if instance.service_type == ServiceType.SYSTEMD:
        return ["sudo", "systemctl", "restart", instance.service_name]
    elif instance.service_type == ServiceType.HOMEBREW:
        return ["brew", "services", "restart", instance.service_name]
    elif instance.service_type == ServiceType.LAUNCHD:
        if is_system_launchd(instance):
            # System service: kickstart -k restarts
            return ["sudo", "launchctl", "kickstart", "-k", f"system/{instance.service_name}"]
        else:
            # User service: no direct restart, return empty (caller can stop then start)
            return []
    elif instance.service_type == ServiceType.PGCTL and instance.pg_ctl_path and instance.data_directory:
        cmd = [str(instance.pg_ctl_path), "restart", "-D", str(instance.data_directory), "-m", "fast"]
        if instance.log_file:
            cmd.extend(["-l", str(instance.log_file)])
        return cmd
    return []


def run_service_command(cmd: list[str], dry_run: bool = False) -> bool:
    """Execute a service management command."""
    if not cmd:
        print("Error: No command available for this service type.", file=sys.stderr)
        return False

    cmd_str = " ".join(cmd)

    if dry_run:
        print(f"Would run: {cmd_str}")
        return True

    print(f"Running: {cmd_str}")
    try:
        result = subprocess.run(cmd, timeout=60)
        return result.returncode == 0
    except subprocess.TimeoutExpired:
        print("Error: Command timed out.", file=sys.stderr)
        return False
    except subprocess.SubprocessError as e:
        print(f"Error: {e}", file=sys.stderr)
        return False


# =============================================================================
# Output Formatting
# =============================================================================


def service_type_label(service_type: ServiceType) -> str:
    """Return a friendly label for the service type."""
    labels = {
        ServiceType.SYSTEMD: "systemd",
        ServiceType.HOMEBREW: "homebrew",
        ServiceType.LAUNCHD: "launchd",
        ServiceType.PGCTL: "manual",
        ServiceType.UNKNOWN: "-",
    }
    return labels.get(service_type, "-")


def _format_databases_block(instance: PostgreSQLInstance, indent: str = "    ") -> list[str]:
    """Format database listing lines for an instance."""
    lines: list[str] = []
    if instance.databases is not None:
        lines.append("")
        lines.append(f"{indent}Databases:")
        for db in instance.databases:
            parts = [f"owner: {db.owner}"]
            if db.size:
                parts.append(db.size)
            if not db.allows_connections:
                parts.append("no connections")
            elif db.connections is not None and db.connections > 0:
                parts.append(f"{db.connections} conn{'s' if db.connections != 1 else ''}")
            lines.append(f"{indent}  {db.name:<24s}({', '.join(parts)})")
    elif instance.databases_error:
        lines.append("")
        lines.append(f"{indent}Databases:")
        for err_line in instance.databases_error.splitlines():
            lines.append(f"{indent}  {err_line}")
    return lines


def _format_lib_status(status: str) -> str:
    """Format a library status string for display."""
    if status.startswith("broken:"):
        detail = status.split(":", 1)[1]
        return _red(f"[!] broken ({detail})")
    return status


def _has_broken_deps(inst: 'PostgreSQLInstance') -> bool:
    """Return True if the instance has any broken library dependencies."""
    jit = inst.jit
    if jit and jit.built and jit.soname and not jit.resolved:
        return True
    if inst.icu_status and inst.icu_status.startswith("broken:"):
        return True
    if inst.broken_extensions:
        return True
    return False


UNREADABLE_MARK = "?"


def port_display(inst: PostgreSQLInstance) -> str:
    """The port, '?' when it could not be read, '-' when none is set."""
    if inst.port:
        return str(inst.port)
    return UNREADABLE_MARK if inst.limited_access else "-"


def limited_access_footnote(instances: list[PostgreSQLInstance]) -> list[str]:
    """Footnote naming the instances whose details this user could not read."""
    limited = [i.name for i in instances if i.limited_access]
    if not limited:
        return []
    try:
        user = getpass.getuser()
    except Exception:  # no login name for this uid
        user = f"uid {os.getuid()}"
    return [
        "",
        f"{UNREADABLE_MARK} Not readable by {user}: the data directory (or service "
        f"config) of {', '.join(limited)}.",
        "  What they record (port, config) is not shown rather than guessed. "
        "Run with sudo for complete details.",
    ]


def format_list_table(instances: list[PostgreSQLInstance]) -> str:
    """Format instances as a table."""
    if not instances:
        return (
            "No PostgreSQL instances found.\n"
            "Tip: Use -D /path/to/pgdata to check a specific data directory."
        )

    # Check if database info has been queried (i.e. 'databases' command)
    has_db_info = any(i.databases is not None or i.databases_error for i in instances)

    # Column headers and widths
    # "Instance" is Linux terminology (systemd template units); use "Name" on macOS
    name_header = "Instance" if get_platform() == "linux" else "Name"
    headers = [name_header, "Status", "Port", "Version", "Managed", "Data Directory"]
    if has_db_info:
        headers.append("Databases")
    rows = []

    for inst in instances:
        # Show full server version (e.g. "18.2") if available, otherwise
        # fall back to the major version from PG_VERSION.
        version_str = inst.server_version or inst.version or "-"
        if inst.latest_version and inst.server_version:
            try:
                current = tuple(map(int, inst.server_version.split(".")))
                latest = tuple(map(int, inst.latest_version.split(".")))
                if latest > current:
                    version_str += f" ({inst.latest_version} available)"
            except ValueError:
                pass

        name_display = f"{_red('[!]')} {inst.name}" if _has_broken_deps(inst) else inst.name
        row = [
            name_display,
            inst.status.value,
            port_display(inst),
            version_str,
            service_type_label(inst.service_type),
            str(inst.data_directory) if inst.data_directory else "-",
        ]
        if has_db_info:
            if inst.databases is not None:
                db_names = [db.name for db in inst.databases
                            if db.name not in ("template0", "template1")]
                row.append(", ".join(db_names) if db_names else "(templates only)")
            elif inst.databases_error and inst.port is None:
                row.append(UNREADABLE_MARK if inst.limited_access else "-")
            elif inst.databases_error:
                row.append("(auth failed)")
            else:
                row.append("-")
        rows.append(row)

    # Calculate column widths (using visible length to ignore ANSI codes)
    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], _visible_len(cell))

    # Build output
    lines = []

    # Header
    header_line = "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
    lines.append(header_line)
    lines.append("  ".join("-" * w for w in widths))

    # Rows — pad using visible length so ANSI codes don't misalign columns
    for row in rows:
        parts = []
        for i, cell in enumerate(row):
            padding = widths[i] - _visible_len(cell)
            parts.append(cell + " " * padding)
        lines.append("  ".join(parts))

    # Auth hints footer for instances where database listing failed
    auth_failed = [i for i in instances if i.databases_error]
    if auth_failed:
        lines.append("")
        for inst in auth_failed:
            for err_line in inst.databases_error.splitlines():
                lines.append(f"  {inst.name}: {err_line}")

    # Notes footer
    instances_with_notes = [i for i in instances if i.notes]
    if instances_with_notes:
        lines.append("")
        lines.append("Notes:")
        for inst in instances_with_notes:
            for note in inst.notes:
                lines.append(f"  {inst.name}: {note}")

    lines.extend(limited_access_footnote(instances))

    return "\n".join(lines)


def jit_column(jit: Optional[JitInfo]) -> str:
    """The JIT state, short enough for a table cell."""
    if jit is None:
        return "-"
    if not jit.built:
        return "none"
    if jit.soname and not jit.resolved:
        return f"BROKEN ({jit.soname} not found)"
    if jit.embedded:
        return f"embedded ({jit.soname})"
    return f"system ({jit.soname})"


def format_installations_table(installations: list[Installation]) -> str:
    """Format the builds on disk, running or not."""
    if not installations:
        return ""

    headers = ["Version", "Path", "Alias", "In use by", "JIT"]
    rows = []
    for install in installations:
        rows.append([
            install.version,
            str(install.path),
            "yes" if install.is_alias_target else "-",
            ", ".join(install.used_by) if install.used_by else "-",
            jit_column(install.jit),
        ])

    widths = [len(h) for h in headers]
    for row in rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    lines = ["Installations:"]
    lines.append("  ".join(h.ljust(widths[i]) for i, h in enumerate(headers)))
    lines.append("  ".join("-" * w for w in widths))
    for row in rows:
        lines.append("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)))

    notes = []
    for install in installations:
        for problem, fix in installation_issues(install):
            notes.append(f"  {problem}")
            if fix:
                notes.append(f"    run: {fix}")
    if notes:
        lines.append("")
        lines.append("Notes:")
        lines.extend(notes)

    return "\n".join(lines)


def format_list_json(instances: list[PostgreSQLInstance]) -> str:
    """Format instances as JSON."""
    return json.dumps([i.to_dict() for i in instances], indent=2)


def _display_notes(instance: PostgreSQLInstance) -> list[str]:
    """Notes for the detail views. ICU and extension breakage already has its
    own line there, so repeating it as a note would say it twice."""
    return [n for n in instance.notes
            if not n.startswith(("ICU broken:", "Extension broken:"))]


def format_list_expanded(instances: list[PostgreSQLInstance]) -> str:
    """Format instances with expanded details."""
    if not instances:
        return (
            "No PostgreSQL instances found.\n"
            "Tip: Use -D /path/to/pgdata to check a specific data directory."
        )

    lines = []

    for i, inst in enumerate(instances):
        if i > 0:
            lines.append("")  # Blank line between instances

        # Instance header
        if inst.status == InstanceStatus.RUNNING:
            status_indicator = "+"
        elif inst.status == InstanceStatus.DORMANT:
            status_indicator = "~"
        else:
            status_indicator = "-"
        lines.append(f"[{status_indicator}] {inst.name}")
        lines.append("-" * (len(inst.name) + 4))

        # Status
        lines.append(f"    Status:      {inst.status.value}")
        if inst.pid:
            lines.append(f"    PID:         {inst.pid}")
        if inst.stale_postmaster_pid:
            lines.append(f"    Stale PID:   yes (postmaster.pid exists but process not running)")

        # Configuration
        lines.append(f"    Port:        {port_display(inst)}")
        version_display = inst.server_version or inst.version or "-"
        lines.append(f"    Version:     {version_display}")
        if inst.latest_version and inst.server_version:
            try:
                current = tuple(map(int, inst.server_version.split(".")))
                latest = tuple(map(int, inst.latest_version.split(".")))
                if latest > current:
                    lines.append(f"    Upgrade:     {inst.latest_version} available")
            except ValueError:
                pass
        lines.append(f"    Service:     {inst.service_type.value}")
        if inst.icu_status:
            lines.append(f"    ICU:         {_format_lib_status(inst.icu_status)}")
        if inst.broken_extensions:
            for ext_detail in inst.broken_extensions:
                name, _, detail = ext_detail.partition(": ")
                lines.append(f"    Extension:   {name} broken ({detail})")

        # Paths
        lines.append(f"    Data Dir:    {inst.data_directory or '-'}")
        if inst.config_file:
            lines.append(f"    Config:      {inst.config_file}")
        if inst.env_file:
            lines.append(f"    Env File:    {inst.env_file}")
        if inst.log_file:
            lines.append(f"    Log:         {inst.log_file}")

        summary = jit_summary(inst.jit)
        if summary:
            lines.append(f"    JIT (LLVM):  {summary}")

        # Commands
        start_cmd = get_start_command(inst)
        stop_cmd = get_stop_command(inst)
        restart_cmd = get_restart_command(inst)

        lines.append("")
        lines.append("    Commands:")
        if start_cmd:
            lines.append(f"      Start:     {' '.join(start_cmd)}")
        if stop_cmd:
            lines.append(f"      Stop:      {' '.join(stop_cmd)}")
        if restart_cmd:
            lines.append(f"      Restart:   {' '.join(restart_cmd)}")

        if inst.service_type == ServiceType.SYSTEMD:
            lines.append(f"      Status:    systemctl status {inst.service_name}")
            lines.append(f"      Logs:      journalctl -u {inst.service_name}")

        # Databases (shown when enriched via 'databases' command)
        if inst.databases is not None or inst.databases_error:
            lines.extend(_format_databases_block(inst, indent="    "))

        # Notes
        notes = _display_notes(inst)
        if notes:
            lines.append("")
            lines.append("    Notes:")
            for note in notes:
                lines.append(f"      - {note}")

    lines.extend(limited_access_footnote(instances))
    return "\n".join(lines)


def format_info(instance: PostgreSQLInstance) -> str:
    """Format detailed instance info."""
    lines = []
    lines.append(f"Instance: {instance.name}")
    lines.append("=" * 50)
    lines.append("")

    # Status section
    lines.append("Status:")
    lines.append(f"  Running:     {instance.status.value}")
    if instance.pid:
        lines.append(f"  PID:         {instance.pid}")
    if instance.stale_postmaster_pid:
        lines.append(f"  Stale PID:   yes (postmaster.pid exists but process not running)")
    lines.append("")

    # Configuration section
    lines.append("Configuration:")
    lines.append(f"  Port:        {port_display(instance)}")
    version_display = instance.server_version or instance.version or "-"
    lines.append(f"  Version:     {version_display}")
    if instance.latest_version and instance.server_version:
        try:
            current = tuple(map(int, instance.server_version.split(".")))
            latest = tuple(map(int, instance.latest_version.split(".")))
            if latest > current:
                lines.append(f"  Upgrade:     {instance.latest_version} available")
        except ValueError:
            pass
    lines.append(f"  Data Dir:    {instance.data_directory or '-'}")
    if instance.icu_status:
        lines.append(f"  ICU:         {_format_lib_status(instance.icu_status)}")
    if instance.broken_extensions:
        for ext_detail in instance.broken_extensions:
            name, _, detail = ext_detail.partition(": ")
            lines.append(f"  Extension:   {name} broken ({detail})")
    lines.append("")

    # Service section
    lines.append("Service:")
    lines.append(f"  Type:        {instance.service_type.value}")
    if instance.service_name:
        lines.append(f"  Name:        {instance.service_name}")
    if instance.service_type == ServiceType.SYSTEMD:
        lines.append(f"  Unit File:   /etc/systemd/system/postgresql@.service")
    lines.append("")

    # Files section
    lines.append("Files:")
    if instance.config_file:
        lines.append(f"  Config:      {instance.config_file}")
    if instance.env_file:
        lines.append(f"  Env File:    {instance.env_file}")
    if instance.log_file:
        lines.append(f"  Log:         {instance.log_file}")
    lines.append("")

    # Management commands section
    lines.append("Management Commands:")
    start_cmd = get_start_command(instance)
    stop_cmd = get_stop_command(instance)
    restart_cmd = get_restart_command(instance)

    if start_cmd:
        lines.append(f"  Start:       {' '.join(start_cmd)}")
    if stop_cmd:
        lines.append(f"  Stop:        {' '.join(stop_cmd)}")
    if restart_cmd:
        lines.append(f"  Restart:     {' '.join(restart_cmd)}")

    if instance.service_type == ServiceType.SYSTEMD:
        lines.append(f"  Status:      systemctl status {instance.service_name}")
        lines.append(f"  Logs:        journalctl -u {instance.service_name}")

    # JIT section (shown when enriched via 'info')
    if instance.jit is not None:
        jit = instance.jit
        lines.append("")
        lines.append("JIT (LLVM):")
        if not jit.built:
            lines.append("  Module:      not built (configured without --with-llvm)")
        else:
            lines.append(f"  Module:      {jit.module}")
            lines.append(f"  Runtime:     {jit.soname or 'unknown'}")
            if jit.resolved:
                where = ("embedded in this installation" if jit.embedded
                         else "outside this installation; a package upgrade can remove it")
                lines.append(f"  Resolved:    {jit.runtime_path} ({where})")
            elif jit.soname:
                lines.append(f"  Resolved:    NOT FOUND — JIT is broken")
            if jit.system_version:
                installed = f"  Installed:   LLVM {jit.system_version}"
                if jit.update_available:
                    installed += f" (newer than the {jit.runtime_version} in use)"
                lines.append(installed)

    # Databases section (shown when enriched via 'databases' command)
    if instance.databases is not None or instance.databases_error:
        lines.extend(_format_databases_block(instance, indent="  "))

    # Notes section
    # ICU and extension breakage already has its own line above.
    notes = _display_notes(instance)
    if notes:
        lines.append("")
        lines.append("Notes:")
        for note in notes:
            lines.append(f"  - {note}")

    lines.extend(limited_access_footnote([instance]))
    return "\n".join(lines)


def format_info_json(instance: PostgreSQLInstance) -> str:
    """Format detailed instance info as JSON."""
    data = instance.to_dict()
    data["commands"] = {
        "start": get_start_command(instance),
        "stop": get_stop_command(instance),
        "restart": get_restart_command(instance),
    }
    return json.dumps(data, indent=2)


# =============================================================================
# Shell Completions
# =============================================================================


def generate_bash_completion() -> str:
    """Generate bash completion script."""
    return '''# Bash completion for pgstatus.py
# Add to ~/.bashrc: eval "$(./pgstatus.py --completions)"

_pgstatus_completions() {
    local cur prev commands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"
    commands="list check installations databases info start stop restart"

    case "${prev}" in
        databases|info|start|stop|restart)
            # Complete with instance names
            local instances=$(./pgstatus.py list --json 2>/dev/null | python3 -c "import sys,json; print(' '.join(i['name'] for i in json.load(sys.stdin)))" 2>/dev/null)
            COMPREPLY=( $(compgen -W "${instances}" -- "${cur}") )
            return 0
            ;;
        -D|--pgdata)
            # Complete with directories
            COMPREPLY=( $(compgen -d -- "${cur}") )
            return 0
            ;;
        pgstatus.py|./pgstatus.py)
            COMPREPLY=( $(compgen -W "${commands} --json --expand --dry-run --completions --pgdata -D --help" -- "${cur}") )
            return 0
            ;;
    esac

    if [[ "${cur}" == -* ]]; then
        COMPREPLY=( $(compgen -W "--json --expand --dry-run --completions --pgdata -D --help" -- "${cur}") )
        return 0
    fi

    COMPREPLY=( $(compgen -W "${commands}" -- "${cur}") )
}

complete -F _pgstatus_completions pgstatus.py
complete -F _pgstatus_completions ./pgstatus.py
'''


def generate_zsh_completion() -> str:
    """Generate zsh completion script."""
    return '''#compdef pgstatus.py
# Zsh completion for pgstatus.py
# Add to ~/.zshrc: eval "$(./pgstatus.py --completions)"

_pgstatus() {
    local -a commands instances
    commands=(
        'list:List all PostgreSQL instances'
        'check:Report only what needs attention (for login shells)'
        'installations:List PostgreSQL builds on disk, running or not'
        'databases:List databases in each running instance'
        'info:Show detailed info about an instance'
        'start:Start an instance'
        'stop:Stop an instance'
        'restart:Restart an instance'
    )

    _arguments -s \\
        '--json[Output as JSON]' \\
        '--expand[Show expanded details with commands]' \\
        '--dry-run[Show what would be done]' \\
        '--completions[Output shell completion script]' \\
        '--help[Show help message]' \\
        '*-D[Additional data directory to scan]:directory:_files -/' \\
        '*--pgdata[Additional data directory to scan]:directory:_files -/' \\
        '1:command:->command' \\
        '2:instance:->instance'

    case "$state" in
        command)
            _describe 'command' commands
            ;;
        instance)
            instances=(${(f)"$(./pgstatus.py list --json 2>/dev/null | python3 -c "import sys,json; [print(i['name']) for i in json.load(sys.stdin)]" 2>/dev/null)"})
            _describe 'instance' instances
            ;;
    esac
}

compdef _pgstatus pgstatus.py
'''


# =============================================================================
# CLI
# =============================================================================


def parse_args() -> argparse.Namespace:
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description="PostgreSQL Instance Manager - Discover and manage PostgreSQL instances",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                      # List all instances (same as 'list')
  %(prog)s list                 # List all instances
  %(prog)s list --expand        # List with full details and commands
  %(prog)s list --json          # List as JSON
  %(prog)s check                # Print only what needs attention (for login)
  %(prog)s installations        # List PostgreSQL builds on disk, running or not
  %(prog)s databases            # List instances with their databases
  %(prog)s databases main       # Databases for a specific instance
  %(prog)s info main            # Show detailed info for 'main' instance
  %(prog)s start main           # Start the 'main' instance
  %(prog)s stop main            # Stop the 'main' instance
  %(prog)s restart main         # Restart the 'main' instance
  %(prog)s stop main --dry-run  # Show what would be done
  %(prog)s -D /path/to/pgdata   # Scan a specific data directory

Service management commands (start/stop/restart) may require sudo for
systemd-managed instances.
""",
    )

    parser.add_argument(
        "command",
        nargs="?",
        choices=["list", "check", "installations", "databases", "info",
                 "start", "stop", "restart"],
        default="list",
        help="Command to run (default: list)",
    )
    parser.add_argument(
        "instance",
        nargs="?",
        help="Instance name (required for info/start/stop/restart)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output as JSON (for list, info)",
    )
    parser.add_argument(
        "--expand", "-e",
        action="store_true",
        help="Show expanded details including commands (for list)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be done (for start/stop/restart)",
    )
    parser.add_argument(
        "--completions",
        action="store_true",
        help="Output shell completion script",
    )
    parser.add_argument(
        "-D", "--pgdata",
        action="append",
        metavar="DIR",
        help="Additional data directory to scan (repeatable)",
    )

    return parser.parse_args()


def main() -> int:
    """Main entry point."""
    args = parse_args()

    # Handle completions
    if args.completions:
        # Detect shell from environment
        shell = os.environ.get("SHELL", "")
        if "zsh" in shell:
            print(generate_zsh_completion())
        else:
            print(generate_bash_completion())
        return 0

    # Discover instances
    extra_paths = [Path(p) for p in args.pgdata] if args.pgdata else None
    # 'check' deliberately skips the upstream version query: it is meant for
    # login shells, where reaching the network is a hang waiting to happen.
    check_latest = args.command in ("list", "databases", "info")
    instances = discover_all_instances(extra_paths=extra_paths, check_latest=check_latest)

    # Handle commands
    if args.command == "check":
        enrich_jit(instances)
        # Builds with nothing running are still worth reporting: an idle one
        # can be the reason an old system LLVM cannot be removed.
        installations = discover_installations(instances)
        if args.json:
            payload = {
                "issues": {i.name: [{"problem": p, "run": fix}
                                    for p, fix in instance_issues(i)]
                           for i in instances if instance_issues(i)},
                "installations": {
                    str(inst.path): [
                        {"problem": p, "run": fix}
                        for p, fix in installation_issues(inst, breaking_only=True)]
                    for inst in installations
                    if installation_issues(inst, breaking_only=True)},
            }
            print(json.dumps(payload, indent=2))
            return 1 if (payload["issues"] or payload["installations"]) else 0
        report, count = format_check(instances, installations)
        if report:
            print(report)
        return 1 if count else 0

    if args.command == "installations":
        installations = discover_installations(instances)
        if args.json:
            print(json.dumps([i.to_dict() for i in installations], indent=2))
        elif not installations:
            print(f"No PostgreSQL installations found under {INSTALL_BASE}.")
        else:
            print(format_installations_table(installations))
        return 0

    if args.command == "list":
        if args.json or args.expand:
            # Detail views report JIT state; the plain table has no room for it.
            enrich_jit(instances)
        if args.json:
            # Shape kept as an array of instances for existing consumers;
            # 'installations --json' carries the builds on disk.
            print(format_list_json(instances))
            return 0
        if args.expand:
            print(format_list_expanded(instances))
        else:
            print(format_list_table(instances))
        installations = format_installations_table(discover_installations(instances))
        if installations:
            print()
            print(installations)
        return 0

    elif args.command == "databases":
        enrich_databases(instances if not args.instance else [
            inst for inst in instances if inst == resolve_instance(args.instance, instances)
        ])
        if args.instance:
            instance = resolve_instance(args.instance, instances)
            if not instance:
                print(f"Error: Instance '{args.instance}' not found.", file=sys.stderr)
                if instances:
                    print(f"Available instances: {', '.join(i.name for i in instances)}", file=sys.stderr)
                return 1
            enrich_jit([instance])
            if args.json:
                print(format_info_json(instance))
            else:
                print(format_info(instance))
        else:
            if args.json or args.expand:
                enrich_jit(instances)
            if args.json:
                print(format_list_json(instances))
            elif args.expand:
                print(format_list_expanded(instances))
            else:
                print(format_list_table(instances))
        return 0

    elif args.command == "info":
        if not args.instance:
            # One instance needs no disambiguating; several can be picked from,
            # as long as this is a terminal and not a pipe feeding JSON.
            chosen = None if args.json else choose_instance(instances)
            if not chosen:
                print("Error: Instance name required for 'info' command.",
                      file=sys.stderr)
                if instances:
                    print(f"  Available: {', '.join(i.name for i in instances)}",
                          file=sys.stderr)
                    print(f"  For example: {Path(sys.argv[0]).name} info "
                          f"{instances[0].name}", file=sys.stderr)
                    print(f"  To see them all: {Path(sys.argv[0]).name} list",
                          file=sys.stderr)
                else:
                    print("  No instances were found to describe.", file=sys.stderr)
                return 1
            args.instance = chosen.name

        instance = resolve_instance(args.instance, instances)
        if not instance:
            print(f"Error: Instance '{args.instance}' not found.", file=sys.stderr)
            if instances:
                print(f"Available instances: {', '.join(i.name for i in instances)}", file=sys.stderr)
            return 1

        enrich_jit([instance])

        if args.json:
            print(format_info_json(instance))
        else:
            print(format_info(instance))
        return 0

    elif args.command in ("start", "stop", "restart"):
        if not args.instance:
            print(f"Error: Instance name required for '{args.command}' command.", file=sys.stderr)
            return 1

        instance = resolve_instance(args.instance, instances)
        if not instance:
            print(f"Error: Instance '{args.instance}' not found.", file=sys.stderr)
            if instances:
                print(f"Available instances: {', '.join(i.name for i in instances)}", file=sys.stderr)
            return 1

        if args.command == "start":
            cmd = get_start_command(instance)
        elif args.command == "stop":
            cmd = get_stop_command(instance)
        else:  # restart
            cmd = get_restart_command(instance)

        if not cmd:
            print(f"Error: Cannot {args.command} instance '{instance.name}' - unknown service type.", file=sys.stderr)
            if instance.notes:
                for note in instance.notes:
                    print(f"  Note: {note}", file=sys.stderr)
            return 1

        success = run_service_command(cmd, args.dry_run)
        return 0 if success else 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
