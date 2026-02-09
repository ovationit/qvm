#!/usr/bin/env python3
"""QVM: Qubes-style Template/AppVM Manager for QEMU/KVM."""
from __future__ import annotations

import argparse
import json
import os
import secrets
import select
import signal
import socket
import subprocess
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Any

import pexpect  # type: ignore[import-untyped]

# ── Constants ─────────────────────────────────────────────────────────────────

QVM_DIR: Path = Path.home() / ".qvm"
TEMPLATES_DIR: Path = QVM_DIR / "templates"
APPVMS_DIR: Path = QVM_DIR / "appvms"
SSH_DIR: Path = QVM_DIR / "ssh"
SSH_KEY: Path = SSH_DIR / "id_ed25519"
SSH_PORT_MIN: int = 10022
SSH_PORT_MAX: int = 10999
ROOT_SIZE: str = "2G"
PRIVATE_SIZE: str = "2G"
QEMU_BIN: str = "qemu-system-x86_64"
QEMU_IMG: str = "qemu-img"

# ── Guest content ─────────────────────────────────────────────────────────────

QVM_INIT_SCRIPT: str = r"""#!/sbin/openrc-run
description="QVM AppVM setup"
depend() {
    need localmount
    before networking
}
start() {
    [ -b /dev/vdb ] || return 0

    ebegin "Setting up AppVM private storage"

    if ! blkid /dev/vdb | grep -q ext4; then
        mkfs.ext4 -q -L private /dev/vdb
    fi

    mkdir -p /rw
    mount /dev/vdb /rw

    mkdir -p /rw/home /rw/usrlocal /rw/config /rw/bind-dirs

    mount --bind /rw/home /home
    mount --bind /rw/usrlocal /usr/local

    # Initialize home directory for user
    if [ ! -d /home/user ]; then
        mkdir -p /home/user
        cp -a /etc/skel/. /home/user/ 2>/dev/null || true
        chown -R user:user /home/user
        chmod 700 /home/user
    fi

    if [ -f /rw/config/bind-dirs.conf ]; then
        while read -r dir; do
            [ -z "$dir" ] && continue
            [ "${dir#\#}" != "$dir" ] && continue
            bdir="/rw/bind-dirs${dir}"
            if [ ! -e "$bdir" ]; then
                mkdir -p "$(dirname "$bdir")"
                cp -a "$dir" "$bdir" 2>/dev/null || mkdir -p "$bdir"
            fi
            mount --bind "$bdir" "$dir"
        done < /rw/config/bind-dirs.conf
    fi

    [ -x /rw/config/rc.local ] && /rw/config/rc.local

    eend 0
}
"""

AUTOLOGIN_SCRIPT: str = """\
#!/bin/sh
exec login -f user
"""

ANSWERFILE: str = """\
KEYMAPOPTS="none"
HOSTNAMEOPTS="alpine"
INTERFACESOPTS="auto lo
iface lo inet loopback
auto eth0
iface eth0 inet static
    address 10.0.2.15
    netmask 255.255.255.0
    gateway 10.0.2.2"
DNSOPTS="-d local 10.0.2.3"
TIMEZONEOPTS="UTC"
PROXYOPTS="none"
APKREPOSOPTS="-1 -c"
USEROPTS="none"
SSHDOPTS="openssh"
NTPOPTS="busybox"
DISKOPTS="-m sys /dev/vda"
"""

# ── Path helpers ──────────────────────────────────────────────────────────────


def runtime_dir() -> Path:
    xdg = os.environ.get("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    return Path(xdg) / "qvm"


def serial_sock_path(name: str) -> Path:
    return runtime_dir() / f"{name}.serial.sock"


def monitor_sock_path(name: str) -> Path:
    return runtime_dir() / f"{name}.monitor.sock"


def template_dir(name: str) -> Path:
    return TEMPLATES_DIR / name


def appvm_dir(name: str) -> Path:
    return APPVMS_DIR / name


def template_disks_dir(name: str) -> Path:
    return TEMPLATES_DIR / name / "disks"


def appvm_disks_dir(name: str) -> Path:
    return APPVMS_DIR / name / "disks"


def _mkdir_nocow(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["chattr", "+C", str(path)],
            capture_output=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        pass


def vm_runtime_path(name: str) -> Path:
    return runtime_dir() / f"{name}.json"


def ensure_dirs() -> None:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    APPVMS_DIR.mkdir(parents=True, exist_ok=True)
    runtime_dir().mkdir(parents=True, exist_ok=True)


# ── SSH helpers ──────────────────────────────────────────────────────────────


def ensure_ssh_key() -> Path:
    if SSH_KEY.exists():
        return SSH_KEY
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    SSH_DIR.chmod(0o700)
    subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-f", str(SSH_KEY), "-N", "", "-q"],
        check=True,
    )
    return SSH_KEY


def ssh_public_key() -> str:
    key = ensure_ssh_key()
    return key.with_suffix(".pub").read_text().strip()


def find_ssh_port() -> int:
    for port in range(SSH_PORT_MIN, SSH_PORT_MAX + 1):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            continue
    print("Error: no free port in range 10022-10999", file=sys.stderr)
    sys.exit(1)


# ── Metadata and overlay helpers ─────────────────────────────────────────────


def load_metadata(path: Path) -> dict[str, Any]:
    with open(path) as f:
        result: dict[str, Any] = json.load(f)
        return result


def save_metadata(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    tmp.rename(path)


def get_uncommitted_overlay(tpl_name: str) -> Path | None:
    """Return path to uncommitted template overlay if one exists, else None."""
    # Don't use an overlay that's being actively written to
    data = get_vm_runtime(tpl_name)
    if data is not None and data.get("vm_type") == "template" and data.get("running"):
        return None

    meta_path = template_dir(tpl_name) / "metadata.json"
    if not meta_path.is_file():
        return None
    meta = load_metadata(meta_path)
    head = str(meta["head"])

    disks = template_disks_dir(tpl_name)
    overlays = sorted(disks.glob("update-*.qcow2"))
    if not overlays:
        return None

    latest = overlays[-1]
    if latest.name == head:
        return None

    if head == "root.qcow2":
        return latest

    try:
        head_num = int(head.split("-")[1].split(".")[0])
        latest_num = int(latest.stem.split("-")[1])
        if latest_num > head_num:
            return latest
    except (IndexError, ValueError):
        pass

    return None


def get_head(tpl_name: str) -> Path:
    uncommitted = get_uncommitted_overlay(tpl_name)
    if uncommitted is not None:
        return uncommitted
    meta = load_metadata(template_dir(tpl_name) / "metadata.json")
    return template_disks_dir(tpl_name) / str(meta["head"])


def overlay_chain_depth(tpl_name: str) -> int:
    current = get_head(tpl_name)
    depth = 0
    while True:
        result = subprocess.run(
            [QEMU_IMG, "info", "--output=json", str(current)],
            capture_output=True,
            text=True,
            check=True,
        )
        info: dict[str, Any] = json.loads(result.stdout)
        backing = info.get("full-backing-filename") or info.get("backing-filename")
        if not backing:
            break
        depth += 1
        current = Path(str(backing))
    return depth


def next_overlay_name(tpl_name: str) -> str:
    disks = template_disks_dir(tpl_name)
    existing = sorted(disks.glob("update-*.qcow2"))
    if not existing:
        return "update-001.qcow2"
    last_num = int(existing[-1].stem.split("-")[1])
    return f"update-{last_num + 1:03d}.qcow2"


# ── QEMU helpers ─────────────────────────────────────────────────────────────


def qemu_monitor_command(path: Path, command: str) -> None:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.connect(str(path))
        s.recv(4096)  # read greeting
        s.sendall(f"{command}\n".encode())
        time.sleep(0.3)
    finally:
        s.close()


def _write_file_via_serial(child: Any, path: str, content: str) -> None:
    child.sendline(f"cat > {path} << 'QVMEOF'")
    time.sleep(0.1)
    for line in content.split("\n"):
        child.sendline(line)
        time.sleep(0.02)
    child.sendline("QVMEOF")
    child.expect(r"#", timeout=30)


def build_qemu_cmd(
    name: str,
    drives: list[str],
    ram: str = "512M",
    cpus: int = 1,
    display: bool = False,
    netdev_extra: str = "",
) -> list[str]:
    cmd = [QEMU_BIN, "-nodefaults", "-enable-kvm", "-m", ram, "-smp", str(cpus)]
    for drv in drives:
        cmd.extend(["-drive", drv])
    cmd.extend(
        [
            "-netdev",
            f"user,id=net0{netdev_extra}",
            "-device",
            "virtio-net-pci,netdev=net0",
        ]
    )
    cmd.extend(["-serial", f"unix:{serial_sock_path(name)},server,nowait"])
    cmd.extend(["-monitor", f"unix:{monitor_sock_path(name)},server,nowait"])
    if display:
        cmd.extend(["-display", "gtk"])
    else:
        cmd.append("-nographic")
    return cmd


# ── Runtime state ─────────────────────────────────────────────────────────────


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def get_vm_runtime(name: str) -> dict[str, Any] | None:
    path = vm_runtime_path(name)
    if not path.is_file():
        return None
    data = load_metadata(path)
    pid = data.get("pid")
    alive = pid is not None and _pid_alive(pid)
    if not alive and data.get("vm_type") != "template":
        if data.get("vm_type") == "dispvm" and data.get("private_path"):
            Path(data["private_path"]).unlink(missing_ok=True)
        _cleanup_runtime(name)
        return None
    data["running"] = alive
    return data


def list_running_vms() -> list[tuple[str, dict[str, Any]]]:
    result: list[tuple[str, dict[str, Any]]] = []
    rd = runtime_dir()
    if not rd.is_dir():
        return result
    for f in sorted(rd.glob("*.json")):
        name = f.stem
        data = get_vm_runtime(name)
        if data is not None:
            result.append((name, data))
    return result


# ── VM lifecycle ──────────────────────────────────────────────────────────────


def _shutdown_vm(name: str, pid: int) -> None:
    if not _pid_alive(pid):
        return

    try:
        qemu_monitor_command(monitor_sock_path(name), "system_powerdown")
    except OSError:
        pass

    for _ in range(60):
        if not _pid_alive(pid):
            return
        time.sleep(0.5)

    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        pass
    for _ in range(20):
        if not _pid_alive(pid):
            return
        time.sleep(0.5)

    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    time.sleep(0.5)


def _cleanup_runtime(name: str) -> None:
    vm_runtime_path(name).unlink(missing_ok=True)
    serial_sock_path(name).unlink(missing_ok=True)
    monitor_sock_path(name).unlink(missing_ok=True)


def _do_flatten(tpl_name: str) -> None:
    tpl = template_dir(tpl_name)
    disks = template_disks_dir(tpl_name)
    meta = load_metadata(tpl / "metadata.json")
    if meta["head"] == "root.qcow2":
        return

    head_path = disks / str(meta["head"])
    new_root = disks / "root-new.qcow2"

    subprocess.run(
        [QEMU_IMG, "convert", str(head_path), "-O", "qcow2", str(new_root)],
        check=True,
        capture_output=True,
    )

    for f in disks.glob("update-*.qcow2"):
        f.unlink()

    old_root = disks / "root.qcow2"
    if old_root.exists():
        old_root.unlink()
    new_root.rename(old_root)

    meta["head"] = "root.qcow2"
    save_metadata(tpl / "metadata.json", meta)


def _maybe_auto_flatten(tpl_name: str) -> None:
    try:
        depth = overlay_chain_depth(tpl_name)
    except Exception:
        return
    if depth <= 1:
        return
    for vm_name, vm_data in list_running_vms():
        if vm_data.get("vm_type") == "template" and vm_name == tpl_name:
            return
        if vm_data.get("vm_type") in ("appvm", "dispvm") and vm_data.get("template") == tpl_name:
            return
    _do_flatten(tpl_name)


# ── Template commands ─────────────────────────────────────────────────────────


def template_create(name: str, iso: str) -> None:
    ensure_dirs()
    tpl = template_dir(name)

    if tpl.exists():
        print(f"Error: template '{name}' already exists", file=sys.stderr)
        sys.exit(1)
    if not Path(iso).is_file():
        print(f"Error: ISO not found: {iso}", file=sys.stderr)
        sys.exit(1)

    tpl.mkdir(parents=True)
    disks = template_disks_dir(name)
    _mkdir_nocow(disks)
    root = disks / "root.qcow2"

    # Phase 1: create disk
    subprocess.run(
        [QEMU_IMG, "create", "-f", "qcow2", str(root), ROOT_SIZE],
        check=True,
        capture_output=True,
    )
    save_metadata(
        tpl / "metadata.json", {"head": "root.qcow2", "ram": "1G", "cpus": 2}
    )
    print("Created root.qcow2")

    # Phase 2: install Alpine via pexpect
    qemu_cmd = [
        QEMU_BIN,
        "-nodefaults",
        "-enable-kvm",
        "-m",
        "1G",
        "-smp",
        "2",
        "-drive",
        f"file={root},format=qcow2,if=virtio",
        "-cdrom",
        iso,
        "-boot",
        "d",
        "-netdev",
        "user,id=net0",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-serial",
        "mon:stdio",
        "-nographic",
    ]
    print("Booting ISO...")

    try:
        child: Any = pexpect.spawn(
            qemu_cmd[0], args=qemu_cmd[1:], timeout=300, encoding="utf-8"
        )

        child.expect("login:", timeout=120)
        child.sendline("root")
        child.expect("#")
        print("Logged in, writing answerfile...")

        _write_file_via_serial(child, "/tmp/answerfile", ANSWERFILE)

        # Pre-set root password so setup-alpine won't prompt
        child.sendline("echo 'root:root' | chpasswd")
        child.expect("#")

        child.sendline("ERASE_DISKS=/dev/vda setup-alpine -f /tmp/answerfile")
        print("Running setup-alpine (this takes a few minutes)...")

        while True:
            idx: int = child.expect(
                [
                    r"(?i)new password",        # 0
                    r"(?i)retype password",      # 1
                    r"(?i)again",                # 2
                    r"Installation is complete",  # 3 - done
                    r"localhost:~#",             # 4 - done
                    r"\r?\n",                    # 5 - any line of output
                ],
                timeout=600,
            )
            if idx <= 2:
                child.sendline("root")
            elif idx <= 4:
                break
            elif idx == 5:
                line = (child.before or "").strip()
                if line:
                    print(f"  {line}")

        child.sendline("poweroff")
        child.expect(pexpect.EOF, timeout=120)
        child.wait()
        print("Alpine installed, rebooting to inject init script...")

    except (pexpect.TIMEOUT, pexpect.EOF) as e:
        try:
            child.close(force=True)
        except Exception:
            pass
        import shutil

        shutil.rmtree(tpl, ignore_errors=True)
        print(f"Error: Phase 2 failed: {e}", file=sys.stderr)
        sys.exit(1)

    # Phase 3: inject guest init script (second boot from installed disk)
    qemu_cmd_p3 = [
        QEMU_BIN,
        "-nodefaults",
        "-enable-kvm",
        "-m",
        "1G",
        "-smp",
        "2",
        "-drive",
        f"file={root},format=qcow2,if=virtio",
        "-netdev",
        "user,id=net0",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-serial",
        "mon:stdio",
        "-nographic",
    ]

    try:
        child = pexpect.spawn(
            qemu_cmd_p3[0], args=qemu_cmd_p3[1:], timeout=300, encoding="utf-8"
        )

        child.expect("login:", timeout=120)
        child.sendline("root")

        idx = child.expect([r"Password:", r"#"], timeout=30)
        if idx == 0:
            child.sendline("root")
            child.expect("#")

        print("Writing init script...")

        _write_file_via_serial(child, "/etc/init.d/qvm-appvm", QVM_INIT_SCRIPT)

        child.sendline("chmod +x /etc/init.d/qvm-appvm")
        child.expect("#")
        child.sendline("rc-update add qvm-appvm boot")
        child.expect("#")

        print("Installing e2fsprogs and doas...")
        child.sendline("apk add e2fsprogs doas")
        child.expect("#", timeout=120)

        print("Setting up user account...")

        # Create user account with no password (use * not ! to avoid
        # OpenSSH 10+ treating the account as locked and rejecting pubkey)
        child.sendline("adduser -D -s /bin/sh user")
        child.expect("#")
        child.sendline("sed -i 's/^user:[^:]*:/user:*:/' /etc/shadow")
        child.expect("#")
        child.sendline("sed -i 's/^root:[^:]*:/root:*:/' /etc/shadow")
        child.expect("#")

        # Configure doas for passwordless root
        child.sendline("echo 'permit nopass user' > /etc/doas.conf")
        child.expect("#")

        # Set up serial auto-login
        print("Configuring auto-login...")
        _write_file_via_serial(child, "/usr/sbin/autologin", AUTOLOGIN_SCRIPT)
        child.sendline("chmod +x /usr/sbin/autologin")
        child.expect("#")
        child.sendline("sed -i '/^ttyS0/d' /etc/inittab")
        child.expect("#")
        child.sendline(
            "echo 'ttyS0::respawn:/sbin/getty -n -l /usr/sbin/autologin"
            " 115200 ttyS0 vt100' >> /etc/inittab"
        )
        child.expect("#")

        # Inject SSH public key for passwordless access
        print("Injecting SSH public key...")
        pubkey = ssh_public_key()
        for d in ["/etc/skel/.ssh", "/home/user/.ssh"]:
            child.sendline(f"mkdir -p {d}")
            child.expect("#")
            child.sendline(f"echo '{pubkey}' > {d}/authorized_keys")
            child.expect("#")
            child.sendline(f"chmod 700 {d}")
            child.expect("#")
            child.sendline(f"chmod 600 {d}/authorized_keys")
            child.expect("#")
        child.sendline("chown -R user:user /home/user/.ssh")
        child.expect("#")

        child.sendline("poweroff")
        child.expect(pexpect.EOF, timeout=120)
        child.wait()

    except (pexpect.TIMEOUT, pexpect.EOF) as e:
        try:
            child.close(force=True)
        except Exception:
            pass
        import shutil

        shutil.rmtree(tpl, ignore_errors=True)
        print(f"Error: Phase 3 failed: {e}", file=sys.stderr)
        sys.exit(1)

    print(f"Template '{name}' created successfully.")


def template_start(name: str, display: bool = False) -> None:
    ensure_dirs()
    tpl = template_dir(name)

    if not (tpl / "metadata.json").is_file():
        print(f"Error: template '{name}' not found", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: '{name}' is already running", file=sys.stderr)
        sys.exit(1)

    if get_uncommitted_overlay(name) is not None:
        print(
            f"Error: '{name}' has uncommitted changes"
            f" (use 'template commit {name}' or 'template discard {name}')",
            file=sys.stderr,
        )
        sys.exit(1)

    meta = load_metadata(tpl / "metadata.json")
    disks = template_disks_dir(name)
    head = disks / str(meta["head"])

    overlay_name = next_overlay_name(name)
    overlay_path = disks / overlay_name
    subprocess.run(
        [
            QEMU_IMG,
            "create",
            "-f",
            "qcow2",
            "-b",
            str(head.resolve()),
            "-F",
            "qcow2",
            str(overlay_path),
        ],
        check=True,
        capture_output=True,
    )

    ssh_port = find_ssh_port()

    cmd = build_qemu_cmd(
        name=name,
        drives=[f"file={overlay_path},format=qcow2,if=virtio"],
        ram=str(meta.get("ram", "1G")),
        cpus=int(meta.get("cpus", 2)),
        display=display,
        netdev_extra=f",hostfwd=tcp::{ssh_port}-:22",
    )

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.5)
    if proc.poll() is not None:
        overlay_path.unlink(missing_ok=True)
        print(
            f"Error: QEMU failed to start (exit {proc.returncode})", file=sys.stderr
        )
        sys.exit(1)

    save_metadata(
        vm_runtime_path(name),
        {
            "pid": proc.pid,
            "vm_type": "template",
            "overlay": overlay_name,
            "ssh_port": ssh_port,
        },
    )
    print(f"Template '{name}' started (SSH on port {ssh_port}).")


def template_stop(name: str) -> None:
    ensure_dirs()
    data = get_vm_runtime(name)
    if data is None or data.get("vm_type") != "template" or not data.get("running"):
        print(f"Error: template '{name}' is not running", file=sys.stderr)
        sys.exit(1)
    assert data is not None

    _shutdown_vm(name, data["pid"])
    serial_sock_path(name).unlink(missing_ok=True)
    monitor_sock_path(name).unlink(missing_ok=True)
    print(f"Template '{name}' stopped.")


def template_commit(name: str) -> None:
    ensure_dirs()
    runtime = get_vm_runtime(name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: template '{name}' is still running", file=sys.stderr)
        sys.exit(1)

    overlay_path = get_uncommitted_overlay(name)
    if overlay_path is None:
        print(f"Error: no uncommitted changes for '{name}'", file=sys.stderr)
        sys.exit(1)
    assert overlay_path is not None

    meta_path = template_dir(name) / "metadata.json"
    meta = load_metadata(meta_path)
    meta["head"] = overlay_path.name
    save_metadata(meta_path, meta)

    _cleanup_runtime(name)
    print(f"Template '{name}' changes committed.")


def template_discard(name: str) -> None:
    ensure_dirs()
    runtime = get_vm_runtime(name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: template '{name}' is still running", file=sys.stderr)
        sys.exit(1)

    overlay_path = get_uncommitted_overlay(name)
    if overlay_path is None:
        print(f"Error: no uncommitted changes for '{name}'", file=sys.stderr)
        sys.exit(1)
    assert overlay_path is not None

    for vm_name, vm_data in list_running_vms():
        if vm_data.get("vm_type") in ("appvm", "dispvm") and vm_data.get("template") == name:
            print(
                f"Error: '{vm_name}' is running against uncommitted changes from '{name}'",
                file=sys.stderr,
            )
            sys.exit(1)

    overlay_path.unlink(missing_ok=True)

    _cleanup_runtime(name)
    print(f"Template '{name}' changes discarded.")


def template_flatten(name: str) -> None:
    ensure_dirs()
    tpl = template_dir(name)

    if not (tpl / "metadata.json").is_file():
        print(f"Error: template '{name}' not found", file=sys.stderr)
        sys.exit(1)

    for vm_name, vm_data in list_running_vms():
        if vm_data.get("vm_type") == "template" and vm_name == name:
            if vm_data.get("running"):
                print(f"Error: template '{name}' is running", file=sys.stderr)
            else:
                print(
                    f"Error: template '{name}' has uncommitted changes",
                    file=sys.stderr,
                )
            sys.exit(1)
        if vm_data.get("vm_type") == "appvm" and vm_data.get("template") == name:
            print(
                f"Error: appvm '{vm_name}' is using this template", file=sys.stderr
            )
            sys.exit(1)

    _do_flatten(name)
    print(f"Template '{name}' flattened.")


def template_list() -> None:
    ensure_dirs()
    templates: list[dict[str, Any]] = []
    if TEMPLATES_DIR.is_dir():
        for d in sorted(TEMPLATES_DIR.iterdir()):
            meta_path = d / "metadata.json"
            if not meta_path.is_file():
                continue
            meta = load_metadata(meta_path)
            runtime = get_vm_runtime(d.name)
            if runtime is not None and runtime.get("running"):
                state = "running"
            elif get_uncommitted_overlay(d.name) is not None:
                state = "uncommitted"
            else:
                state = "stopped"
            try:
                depth = overlay_chain_depth(d.name)
            except Exception:
                depth = -1
            templates.append(
                {
                    "name": d.name,
                    "head": meta.get("head", ""),
                    "chain_depth": depth,
                    "state": state,
                }
            )
    if not templates:
        print("No templates.")
        return
    print(f"{'NAME':<15} {'HEAD':<25} {'DEPTH':<7} {'STATE':<12}")
    for t in templates:
        print(
            f"{t['name']:<15} {t['head']:<25} {t['chain_depth']:<7} {t['state']:<12}"
        )


# ── AppVM commands ────────────────────────────────────────────────────────────


def appvm_create(name: str, template: str) -> None:
    ensure_dirs()
    vm = appvm_dir(name)

    if vm.exists():
        print(f"Error: appvm '{name}' already exists", file=sys.stderr)
        sys.exit(1)
    if not (template_dir(template) / "metadata.json").is_file():
        print(f"Error: template '{template}' not found", file=sys.stderr)
        sys.exit(1)

    vm.mkdir(parents=True)
    disks = appvm_disks_dir(name)
    _mkdir_nocow(disks)
    private = disks / "private.qcow2"
    subprocess.run(
        [QEMU_IMG, "create", "-f", "qcow2", str(private), PRIVATE_SIZE],
        check=True,
        capture_output=True,
    )
    save_metadata(
        vm / "metadata.json",
        {"template": template, "ram": "512M", "cpus": 1},
    )
    print(f"AppVM '{name}' created.")


def appvm_start(
    name: str, display: bool = False, ports: list[str] | None = None
) -> None:
    ensure_dirs()
    vm = appvm_dir(name)

    if not (vm / "metadata.json").is_file():
        print(f"Error: appvm '{name}' not found", file=sys.stderr)
        sys.exit(1)

    if get_vm_runtime(name) is not None:
        print(f"Error: '{name}' is already running", file=sys.stderr)
        sys.exit(1)

    meta = load_metadata(vm / "metadata.json")
    tpl_name: str = str(meta["template"])

    if not (template_dir(tpl_name) / "metadata.json").is_file():
        print(f"Error: template '{tpl_name}' not found", file=sys.stderr)
        sys.exit(1)

    _maybe_auto_flatten(tpl_name)

    head = get_head(tpl_name)
    if get_uncommitted_overlay(tpl_name) is not None:
        print(f"Note: using uncommitted template changes from '{tpl_name}'")
    private = appvm_disks_dir(name) / "private.qcow2"

    ssh_port = find_ssh_port()

    netdev_extra = f",hostfwd=tcp::{ssh_port}-:22"
    for p in ports or []:
        try:
            host_port, guest_port = p.split(":")
        except ValueError:
            print(
                f"Error: invalid port format: {p} (expected H:G)", file=sys.stderr
            )
            sys.exit(1)
        netdev_extra += f",hostfwd=tcp::{host_port}-:{guest_port}"

    cmd = build_qemu_cmd(
        name=name,
        drives=[
            f"file={head.resolve()},format=qcow2,if=virtio,snapshot=on",
            f"file={private},format=qcow2,if=virtio",
        ],
        ram=str(meta.get("ram", "512M")),
        cpus=int(meta.get("cpus", 1)),
        display=display,
        netdev_extra=netdev_extra,
    )

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.5)
    if proc.poll() is not None:
        print(
            f"Error: QEMU failed to start (exit {proc.returncode})", file=sys.stderr
        )
        sys.exit(1)

    save_metadata(
        vm_runtime_path(name),
        {
            "pid": proc.pid,
            "vm_type": "appvm",
            "template": tpl_name,
            "ssh_port": ssh_port,
        },
    )
    print(f"AppVM '{name}' started (SSH on port {ssh_port}).")


def appvm_stop(name: str) -> None:
    ensure_dirs()
    data = get_vm_runtime(name)
    if data is None or data.get("vm_type") != "appvm" or not data.get("running"):
        print(f"Error: appvm '{name}' is not running", file=sys.stderr)
        sys.exit(1)
    assert data is not None

    _shutdown_vm(name, data["pid"])
    _cleanup_runtime(name)
    print(f"AppVM '{name}' stopped.")


def appvm_list() -> None:
    ensure_dirs()
    appvms: list[dict[str, Any]] = []
    if APPVMS_DIR.is_dir():
        for d in sorted(APPVMS_DIR.iterdir()):
            meta_path = d / "metadata.json"
            if not meta_path.is_file():
                continue
            meta = load_metadata(meta_path)
            runtime = get_vm_runtime(d.name)
            running = runtime is not None and runtime.get("vm_type") == "appvm"
            appvms.append(
                {
                    "name": d.name,
                    "template": meta.get("template", ""),
                    "running": running,
                    "pid": runtime["pid"] if runtime else None,
                }
            )
    if not appvms:
        print("No AppVMs.")
        return
    print(f"{'NAME':<15} {'TEMPLATE':<15} {'STATE':<10} {'PID':<10}")
    for vm in appvms:
        state = "running" if vm["running"] else "stopped"
        pid = str(vm.get("pid", "")) if vm["running"] else ""
        print(f"{vm['name']:<15} {vm['template']:<15} {state:<10} {pid:<10}")


# ── DispVM commands ───────────────────────────────────────────────────────────


def dispvm_start(
    template: str, display: bool = False, ports: list[str] | None = None
) -> None:
    ensure_dirs()

    if not (template_dir(template) / "metadata.json").is_file():
        print(f"Error: template '{template}' not found", file=sys.stderr)
        sys.exit(1)

    _maybe_auto_flatten(template)

    for _ in range(10):
        name = f"disp-{secrets.token_hex(2)}"
        if get_vm_runtime(name) is None:
            break
    else:
        print("Error: could not generate unique dispvm name", file=sys.stderr)
        sys.exit(1)

    head = get_head(template)
    if get_uncommitted_overlay(template) is not None:
        print(f"Note: using uncommitted template changes from '{template}'")

    private = runtime_dir() / f"{name}.private.qcow2"
    subprocess.run(
        [QEMU_IMG, "create", "-f", "qcow2", str(private), PRIVATE_SIZE],
        check=True,
        capture_output=True,
    )

    ssh_port = find_ssh_port()

    netdev_extra = f",hostfwd=tcp::{ssh_port}-:22"
    for p in ports or []:
        try:
            host_port, guest_port = p.split(":")
        except ValueError:
            print(
                f"Error: invalid port format: {p} (expected H:G)", file=sys.stderr
            )
            private.unlink(missing_ok=True)
            sys.exit(1)
        netdev_extra += f",hostfwd=tcp::{host_port}-:{guest_port}"

    cmd = build_qemu_cmd(
        name=name,
        drives=[
            f"file={head.resolve()},format=qcow2,if=virtio,snapshot=on",
            f"file={private},format=qcow2,if=virtio",
        ],
        ram="512M",
        cpus=1,
        display=display,
        netdev_extra=netdev_extra,
    )

    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    time.sleep(0.5)
    if proc.poll() is not None:
        private.unlink(missing_ok=True)
        print(
            f"Error: QEMU failed to start (exit {proc.returncode})", file=sys.stderr
        )
        sys.exit(1)

    save_metadata(
        vm_runtime_path(name),
        {
            "pid": proc.pid,
            "vm_type": "dispvm",
            "template": template,
            "ssh_port": ssh_port,
            "private_path": str(private),
        },
    )
    print(f"DispVM '{name}' started (SSH on port {ssh_port}).")


def dispvm_stop(name: str) -> None:
    ensure_dirs()
    data = get_vm_runtime(name)
    if data is None or data.get("vm_type") != "dispvm" or not data.get("running"):
        print(f"Error: dispvm '{name}' is not running", file=sys.stderr)
        sys.exit(1)
    assert data is not None

    _shutdown_vm(name, data["pid"])

    private_path = data.get("private_path")
    if private_path:
        Path(private_path).unlink(missing_ok=True)

    _cleanup_runtime(name)
    print(f"DispVM '{name}' destroyed.")


def dispvm_list() -> None:
    ensure_dirs()
    dispvms: list[dict[str, Any]] = []
    for name, data in list_running_vms():
        if data.get("vm_type") == "dispvm":
            dispvms.append(
                {
                    "name": name,
                    "template": data.get("template", ""),
                    "pid": data.get("pid"),
                    "ssh_port": data.get("ssh_port"),
                }
            )
    if not dispvms:
        print("No running DispVMs.")
        return
    print(f"{'NAME':<15} {'TEMPLATE':<15} {'SSH':<8} {'PID':<10}")
    for vm in dispvms:
        print(
            f"{vm['name']:<15} {vm['template']:<15}"
            f" {vm['ssh_port'] or '':<8} {vm['pid'] or '':<10}"
        )


# ── Console & stop-all ────────────────────────────────────────────────────────


def attach_console(name: str) -> None:
    serial = str(serial_sock_path(name))
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    for _ in range(30):
        try:
            sock.connect(serial)
            break
        except (FileNotFoundError, ConnectionRefusedError):
            time.sleep(0.5)
    else:
        print("Error: could not connect to serial console", file=sys.stderr)
        return

    old_settings: list[Any] = termios.tcgetattr(sys.stdin)
    try:
        tty.setraw(sys.stdin.fileno())
        sys.stdout.write("\r\n[Connected. Press Ctrl+] to detach]\r\n")
        sys.stdout.flush()
        while True:
            readable, _, _ = select.select([sys.stdin, sock], [], [], 0.1)
            for fd in readable:
                if fd is sys.stdin:
                    data = os.read(sys.stdin.fileno(), 1024)
                    if not data or b"\x1d" in data:
                        return
                    sock.sendall(data)
                else:
                    data = sock.recv(4096)
                    if not data:
                        sys.stdout.write("\r\n[Connection closed]\r\n")
                        sys.stdout.flush()
                        return
                    os.write(sys.stdout.fileno(), data)
    finally:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old_settings)
        sock.close()
        print("\n[Detached]")


def status_all() -> None:
    ensure_dirs()
    rows: list[tuple[str, str, str, str, str]] = []

    if TEMPLATES_DIR.is_dir():
        for d in sorted(TEMPLATES_DIR.iterdir()):
            meta_path = d / "metadata.json"
            if not meta_path.is_file():
                continue
            runtime = get_vm_runtime(d.name)
            if runtime is not None and runtime.get("running"):
                state = "running"
                ssh = str(runtime.get("ssh_port", ""))
                pid = str(runtime.get("pid", ""))
            elif get_uncommitted_overlay(d.name) is not None:
                state = "uncommitted"
                ssh = ""
                pid = ""
            else:
                state = "stopped"
                ssh = ""
                pid = ""
            rows.append((d.name, "template", state, ssh, pid))

    if APPVMS_DIR.is_dir():
        for d in sorted(APPVMS_DIR.iterdir()):
            meta_path = d / "metadata.json"
            if not meta_path.is_file():
                continue
            meta = load_metadata(meta_path)
            runtime = get_vm_runtime(d.name)
            running = runtime is not None and runtime.get("vm_type") == "appvm"
            state = "running" if running else "stopped"
            ssh = str(runtime["ssh_port"]) if running and runtime else ""
            pid = str(runtime["pid"]) if running and runtime else ""
            rows.append((d.name, f"appvm({meta.get('template', '')})", state, ssh, pid))

    for name, data in list_running_vms():
        if data.get("vm_type") == "dispvm":
            rows.append((
                name,
                f"dispvm({data.get('template', '')})",
                "running",
                str(data.get("ssh_port", "")),
                str(data.get("pid", "")),
            ))

    if not rows:
        print("No VMs.")
        return
    print(f"{'NAME':<20} {'TYPE':<20} {'STATE':<12} {'SSH':<8} {'PID':<10}")
    for name, typ, state, ssh, pid in rows:
        print(f"{name:<20} {typ:<20} {state:<12} {ssh:<8} {pid:<10}")


def stop_all() -> None:
    ensure_dirs()
    vms = list_running_vms()
    if not vms:
        print("No running VMs.")
        return
    for name, data in vms:
        print(f"Stopping '{name}'...")
        _shutdown_vm(name, data["pid"])
        if data.get("vm_type") == "template" and data.get("overlay"):
            overlay_path = template_disks_dir(name) / data["overlay"]
            overlay_path.unlink(missing_ok=True)
        elif data.get("vm_type") == "dispvm" and data.get("private_path"):
            Path(data["private_path"]).unlink(missing_ok=True)
        _cleanup_runtime(name)
    print("All VMs stopped.")


# ── SSH / SCP / SFTP ─────────────────────────────────────────────────────────


def _ssh_opts(name: str) -> tuple[str, int]:
    data = get_vm_runtime(name)
    if data is None or not data.get("running"):
        print(f"Error: '{name}' is not running", file=sys.stderr)
        sys.exit(1)
    assert data is not None
    if "ssh_port" not in data:
        print(
            f"Error: '{name}' has no SSH port (started before SSH support?)",
            file=sys.stderr,
        )
        sys.exit(1)
    port: int = int(data["ssh_port"])
    return str(ensure_ssh_key()), port


def _base_ssh_args(key: str, port: int) -> list[str]:
    return [
        "-i", key,
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "LogLevel=ERROR",
    ]


def ssh_connect(name: str, extra_args: list[str] | None = None) -> None:
    key, port = _ssh_opts(name)
    cmd = ["ssh", *_base_ssh_args(key, port), "-p", str(port), "user@localhost"]
    if extra_args:
        cmd.extend(extra_args)
    os.execvp("ssh", cmd)


def scp_transfer(name: str, args: list[str]) -> None:
    key, port = _ssh_opts(name)
    cmd = ["scp", *_base_ssh_args(key, port), "-P", str(port)]
    for arg in args:
        if arg.startswith(":"):
            cmd.append(f"user@localhost{arg}")
        else:
            cmd.append(arg)
    os.execvp("scp", cmd)


def send_to_vm(name: str, path: str) -> None:
    key, port = _ssh_opts(name)
    src = Path(path)
    if not src.exists():
        print(f"Error: '{path}' not found", file=sys.stderr)
        sys.exit(1)
    base = _base_ssh_args(key, port)
    subprocess.run(
        ["ssh", *base, "-p", str(port), "user@localhost", "mkdir -p ~/incoming"],
        check=True,
    )
    cmd = ["scp", *base, "-P", str(port)]
    if src.is_dir():
        cmd.append("-r")
    cmd.extend([str(src), "user@localhost:incoming/"])
    os.execvp("scp", cmd)


def sftp_connect(name: str, extra_args: list[str] | None = None) -> None:
    key, port = _ssh_opts(name)
    cmd = ["sftp", *_base_ssh_args(key, port), "-P", str(port)]
    if extra_args:
        cmd.extend(extra_args)
    cmd.append("user@localhost")
    os.execvp("sftp", cmd)


# ── CLI ──────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="qvm", description="Qubes-style VM manager for QEMU/KVM"
    )
    sub = parser.add_subparsers(dest="category")

    sub.add_parser("status", help="Show status of all VMs")
    sub.add_parser("stop-all", help="Stop all running VMs")

    con = sub.add_parser("console", help="Attach to VM serial console")
    con.add_argument("name", help="VM name (template or appvm)")

    ssh_p = sub.add_parser("ssh", help="SSH into a running VM")
    ssh_p.add_argument("name")
    ssh_p.add_argument("extra", nargs=argparse.REMAINDER)

    scp_p = sub.add_parser("scp", help="Copy files to/from a VM (use :path for VM)")
    scp_p.add_argument("name")
    scp_p.add_argument("args", nargs=argparse.REMAINDER)

    send_p = sub.add_parser("send", help="Send file/dir to VM ~/incoming/")
    send_p.add_argument("name")
    send_p.add_argument("path", help="Local file or directory to send")

    sftp_p = sub.add_parser("sftp", help="SFTP into a running VM")
    sftp_p.add_argument("name")
    sftp_p.add_argument("extra", nargs=argparse.REMAINDER)

    tpl = sub.add_parser("template", help="Template management")
    tpl_sub = tpl.add_subparsers(dest="action")

    tc = tpl_sub.add_parser("create", help="Create template from ISO")
    tc.add_argument("name")
    tc.add_argument("--iso", required=True, help="Path to Alpine ISO")

    ts = tpl_sub.add_parser("start", help="Start template VM")
    ts.add_argument("name")
    ts.add_argument("--display", action="store_true", help="Graphical display")

    tstop = tpl_sub.add_parser("stop", help="Stop template VM")
    tstop.add_argument("name")

    tcommit = tpl_sub.add_parser("commit", help="Save template changes")
    tcommit.add_argument("name")

    tdiscard = tpl_sub.add_parser("discard", help="Discard template changes")
    tdiscard.add_argument("name")

    tf = tpl_sub.add_parser("flatten", help="Flatten overlay chain")
    tf.add_argument("name")

    tpl_sub.add_parser("list", help="List templates")

    app = sub.add_parser("appvm", help="AppVM management")
    app_sub = app.add_subparsers(dest="action")

    ac = app_sub.add_parser("create", help="Create AppVM")
    ac.add_argument("name")
    ac.add_argument("--template", required=True, help="Template to use")

    astart = app_sub.add_parser("start", help="Start AppVM")
    astart.add_argument("name")
    astart.add_argument("--display", action="store_true", help="Graphical display")
    astart.add_argument(
        "--port",
        action="append",
        dest="ports",
        default=[],
        help="Port forward H:G (repeatable)",
    )

    astop = app_sub.add_parser("stop", help="Stop AppVM")
    astop.add_argument("name")

    app_sub.add_parser("list", help="List AppVMs")

    disp = sub.add_parser("dispvm", help="Disposable VM management")
    disp_sub = disp.add_subparsers(dest="action")

    ds = disp_sub.add_parser("start", help="Start a disposable VM")
    ds.add_argument("template", help="Template to use")
    ds.add_argument("--display", action="store_true", help="Graphical display")
    ds.add_argument(
        "--port",
        action="append",
        dest="ports",
        default=[],
        help="Port forward H:G (repeatable)",
    )

    dstop = disp_sub.add_parser("stop", help="Stop and destroy a disposable VM")
    dstop.add_argument("name", help="DispVM name")

    disp_sub.add_parser("list", help="List running disposable VMs")

    args = parser.parse_args()

    if args.category == "status":
        status_all()
    elif args.category == "stop-all":
        stop_all()
    elif args.category == "console":
        attach_console(args.name)
    elif args.category == "ssh":
        extra = [a for a in args.extra if a != "--"]
        ssh_connect(args.name, extra or None)
    elif args.category == "scp":
        scp_args = [a for a in args.args if a != "--"]
        if not scp_args:
            print("Usage: qvm scp <name> <src> <dst> (use :path for VM)", file=sys.stderr)
            sys.exit(1)
        scp_transfer(args.name, scp_args)
    elif args.category == "send":
        send_to_vm(args.name, args.path)
    elif args.category == "sftp":
        extra = [a for a in args.extra if a != "--"]
        sftp_connect(args.name, extra or None)
    elif args.category == "template":
        action: str | None = getattr(args, "action", None)
        if action == "create":
            template_create(args.name, args.iso)
        elif action == "start":
            template_start(args.name, args.display)
        elif action == "stop":
            template_stop(args.name)
        elif action == "commit":
            template_commit(args.name)
        elif action == "discard":
            template_discard(args.name)
        elif action == "flatten":
            template_flatten(args.name)
        elif action == "list":
            template_list()
        else:
            tpl.print_help()
    elif args.category == "appvm":
        action = getattr(args, "action", None)
        if action == "create":
            appvm_create(args.name, args.template)
        elif action == "start":
            appvm_start(args.name, args.display, args.ports)
        elif action == "stop":
            appvm_stop(args.name)
        elif action == "list":
            appvm_list()
        else:
            app.print_help()
    elif args.category == "dispvm":
        action = getattr(args, "action", None)
        if action == "start":
            dispvm_start(args.template, args.display, args.ports)
        elif action == "stop":
            dispvm_stop(args.name)
        elif action == "list":
            dispvm_list()
        else:
            disp.print_help()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
