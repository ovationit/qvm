#!/usr/bin/env python3
"""QVM: Qubes-style Template/AppVM Manager for QEMU/KVM."""
from __future__ import annotations

import argparse
import json
import os
import select
import signal
import socket
import subprocess
import sys
import termios
import threading
import time
import tty
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

import pexpect  # type: ignore[import-untyped]

# ── Constants ─────────────────────────────────────────────────────────────────

QVM_DIR: Path = Path.home() / ".qvm"
TEMPLATES_DIR: Path = QVM_DIR / "templates"
APPVMS_DIR: Path = QVM_DIR / "appvms"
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


def sock_path() -> Path:
    return runtime_dir() / "qvm.sock"


def serial_sock_path(name: str) -> Path:
    return runtime_dir() / f"{name}.serial.sock"


def monitor_sock_path(name: str) -> Path:
    return runtime_dir() / f"{name}.monitor.sock"


def template_dir(name: str) -> Path:
    return TEMPLATES_DIR / name


def appvm_dir(name: str) -> Path:
    return APPVMS_DIR / name


def ensure_dirs() -> None:
    TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
    APPVMS_DIR.mkdir(parents=True, exist_ok=True)
    runtime_dir().mkdir(parents=True, exist_ok=True)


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


def get_head(tpl_name: str) -> Path:
    meta = load_metadata(template_dir(tpl_name) / "metadata.json")
    return template_dir(tpl_name) / str(meta["head"])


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
    tpl = template_dir(tpl_name)
    existing = sorted(tpl.glob("update-*.qcow2"))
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


# ── VMRecord ─────────────────────────────────────────────────────────────────


@dataclass
class VMRecord:
    name: str
    vm_type: str  # "template" or "appvm"
    pid: int
    process: subprocess.Popen[bytes]
    template: str = ""
    head_at_start: str = ""
    overlay: str = ""


# ── Manager ──────────────────────────────────────────────────────────────────


class Manager:
    """QVM daemon: manages VM lifecycle over a Unix socket."""

    def __init__(self) -> None:
        self.vms: dict[str, VMRecord] = {}
        self.lock: threading.Lock = threading.Lock()
        self._running: bool = True

    def run(self) -> None:
        ensure_dirs()
        sp = sock_path()

        if sp.exists():
            try:
                test = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                test.connect(str(sp))
                test.close()
                print("Error: daemon already running", file=sys.stderr)
                sys.exit(1)
            except (ConnectionRefusedError, OSError):
                sp.unlink()

        reaper = threading.Thread(target=self._reaper_loop, daemon=True)
        reaper.start()

        server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        server.bind(str(sp))
        server.listen(5)
        server.settimeout(1.0)

        def handle_signal(sig: int, frame: FrameType | None) -> None:
            self._running = False

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)

        print(f"QVM daemon listening on {sp}")

        while self._running:
            try:
                conn, _ = server.accept()
                t = threading.Thread(
                    target=self._handle_client, args=(conn,), daemon=True
                )
                t.start()
            except socket.timeout:
                continue
            except OSError:
                break

        server.close()
        sp.unlink(missing_ok=True)
        self._stop_all_vms()
        print("QVM daemon stopped")

    def _reaper_loop(self) -> None:
        while self._running:
            time.sleep(2)
            with self.lock:
                dead: list[str] = []
                for name, rec in self.vms.items():
                    if rec.process.poll() is not None:
                        dead.append(name)
                for name in dead:
                    rec = self.vms.pop(name)
                    serial_sock_path(name).unlink(missing_ok=True)
                    monitor_sock_path(name).unlink(missing_ok=True)
                    if rec.vm_type == "template" and rec.overlay:
                        try:
                            meta_path = template_dir(rec.name) / "metadata.json"
                            meta = load_metadata(meta_path)
                            meta["head"] = rec.overlay
                            save_metadata(meta_path, meta)
                        except Exception:
                            pass

    def _send(self, conn: socket.socket, obj: dict[str, Any]) -> None:
        conn.sendall((json.dumps(obj) + "\n").encode())

    def _handle_client(self, conn: socket.socket) -> None:
        try:
            f = conn.makefile("r")
            line = f.readline()
            if not line.strip():
                return
            req: dict[str, Any] = json.loads(line)
            cmd = req.get("cmd", "")
            dispatch: dict[str, Any] = {
                "template_create": self.cmd_template_create,
                "template_start": self.cmd_template_start,
                "template_stop": self.cmd_template_stop,
                "template_flatten": self.cmd_template_flatten,
                "template_list": self.cmd_template_list,
                "appvm_create": self.cmd_appvm_create,
                "appvm_start": self.cmd_appvm_start,
                "appvm_stop": self.cmd_appvm_stop,
                "appvm_list": self.cmd_appvm_list,
            }
            handler = dispatch.get(cmd)
            if handler is None:
                self._send(conn, {"status": "error", "msg": f"unknown command: {cmd}"})
                return
            handler(req, conn)
        except Exception as e:
            try:
                self._send(conn, {"status": "error", "msg": str(e)})
            except Exception:
                pass
        finally:
            conn.close()

    # ── Template commands ─────────────────────────────────────────────────

    def cmd_template_create(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]
        iso: str = req["iso"]
        tpl = template_dir(name)

        if tpl.exists():
            self._send(
                conn, {"status": "error", "msg": f"template '{name}' already exists"}
            )
            return
        if not Path(iso).is_file():
            self._send(conn, {"status": "error", "msg": f"ISO not found: {iso}"})
            return

        tpl.mkdir(parents=True)
        root = tpl / "root.qcow2"

        # Phase 1: create disk
        subprocess.run(
            [QEMU_IMG, "create", "-f", "qcow2", str(root), ROOT_SIZE],
            check=True,
            capture_output=True,
        )
        save_metadata(
            tpl / "metadata.json", {"head": "root.qcow2", "ram": "1G", "cpus": 2}
        )
        self._send(conn, {"status": "progress", "msg": "Created root.qcow2"})

        # Phase 2: install Alpine via pexpect
        qemu_cmd = [
            QEMU_BIN,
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
            "-nographic",
        ]
        self._send(conn, {"status": "progress", "msg": "Booting ISO..."})

        try:
            child: Any = pexpect.spawn(
                qemu_cmd[0], args=qemu_cmd[1:], timeout=300, encoding="utf-8"
            )

            child.expect("login:", timeout=120)
            child.sendline("root")
            child.expect("#")
            self._send(
                conn, {"status": "progress", "msg": "Logged in, writing answerfile..."}
            )

            _write_file_via_serial(child, "/tmp/answerfile", ANSWERFILE)

            # Pre-set root password so setup-alpine won't prompt
            child.sendline("echo 'root:root' | chpasswd")
            child.expect("#")

            child.sendline("ERASE_DISKS=/dev/vda setup-alpine -f /tmp/answerfile")
            self._send(
                conn,
                {
                    "status": "progress",
                    "msg": "Running setup-alpine (this takes a few minutes)...",
                },
            )

            # Handle any remaining interactive prompts + wait for completion
            # Stream console output line-by-line for real-time feedback
            while True:
                idx: int = child.expect(
                    [
                        r"(?i)new password",       # 0
                        r"(?i)retype password",     # 1
                        r"(?i)again",               # 2
                        r"Installation is complete", # 3 - done
                        r"localhost:~#",            # 4 - done
                        r"\r?\n",                   # 5 - any line of output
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
                        self._send(conn, {"status": "progress", "msg": f"  {line}"})

            child.sendline("poweroff")
            child.expect(pexpect.EOF, timeout=120)
            child.wait()
            self._send(
                conn,
                {"status": "progress", "msg": "Alpine installed, rebooting to inject init script..."},
            )

        except (pexpect.TIMEOUT, pexpect.EOF) as e:
            try:
                child.close(force=True)
            except Exception:
                pass
            import shutil

            shutil.rmtree(tpl, ignore_errors=True)
            self._send(conn, {"status": "error", "msg": f"Phase 2 failed: {e}"})
            return

        # Phase 3: inject guest init script (second boot from installed disk)
        qemu_cmd_p3 = [
            QEMU_BIN,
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

            self._send(
                conn, {"status": "progress", "msg": "Writing init script..."}
            )

            _write_file_via_serial(child, "/etc/init.d/qvm-appvm", QVM_INIT_SCRIPT)

            child.sendline("chmod +x /etc/init.d/qvm-appvm")
            child.expect("#")
            child.sendline("rc-update add qvm-appvm boot")
            child.expect("#")

            self._send(
                conn, {"status": "progress", "msg": "Installing e2fsprogs and doas..."}
            )
            child.sendline("apk add e2fsprogs doas")
            child.expect("#", timeout=120)

            self._send(
                conn, {"status": "progress", "msg": "Setting up user account..."}
            )

            # Create user account and lock passwords
            child.sendline("adduser -D -s /bin/sh user")
            child.expect("#")
            child.sendline("passwd -l user")
            child.expect("#")
            child.sendline("passwd -l root")
            child.expect("#")

            # Configure doas for passwordless root
            child.sendline("echo 'permit nopass user' > /etc/doas.conf")
            child.expect("#")

            # Set up serial auto-login
            self._send(
                conn, {"status": "progress", "msg": "Configuring auto-login..."}
            )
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
            self._send(conn, {"status": "error", "msg": f"Phase 3 failed: {e}"})
            return

        self._send(conn, {"status": "ok"})

    def cmd_template_start(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]
        display: bool = req.get("display", False)
        tpl = template_dir(name)

        if not (tpl / "metadata.json").is_file():
            self._send(
                conn, {"status": "error", "msg": f"template '{name}' not found"}
            )
            return

        with self.lock:
            if name in self.vms:
                self._send(
                    conn,
                    {"status": "error", "msg": f"'{name}' is already running"},
                )
                return

        meta = load_metadata(tpl / "metadata.json")
        head = tpl / str(meta["head"])

        overlay_name = next_overlay_name(name)
        overlay_path = tpl / overlay_name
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

        cmd = self._build_qemu_cmd(
            name=name,
            drives=[f"file={overlay_path},format=qcow2,if=virtio"],
            ram=str(meta.get("ram", "1G")),
            cpus=int(meta.get("cpus", 2)),
            display=display,
        )

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        time.sleep(0.5)
        if proc.poll() is not None:
            overlay_path.unlink(missing_ok=True)
            self._send(
                conn,
                {
                    "status": "error",
                    "msg": f"QEMU failed to start (exit {proc.returncode})",
                },
            )
            return

        rec = VMRecord(
            name=name,
            vm_type="template",
            pid=proc.pid,
            process=proc,
            overlay=overlay_name,
        )
        with self.lock:
            self.vms[name] = rec

        self._send(conn, {"status": "ok", "serial": str(serial_sock_path(name))})

    def cmd_template_stop(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]

        with self.lock:
            rec = self.vms.get(name)
        if rec is None or rec.vm_type != "template":
            self._send(
                conn,
                {"status": "error", "msg": f"template '{name}' is not running"},
            )
            return

        self._stop_vm(name, rec)

        if rec.overlay:
            meta_path = template_dir(name) / "metadata.json"
            meta = load_metadata(meta_path)
            meta["head"] = rec.overlay
            save_metadata(meta_path, meta)

        self._send(conn, {"status": "ok"})

    def cmd_template_flatten(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]
        tpl = template_dir(name)

        if not (tpl / "metadata.json").is_file():
            self._send(
                conn, {"status": "error", "msg": f"template '{name}' not found"}
            )
            return

        with self.lock:
            for rec in self.vms.values():
                if rec.vm_type == "template" and rec.name == name:
                    self._send(
                        conn,
                        {"status": "error", "msg": f"template '{name}' is running"},
                    )
                    return
                if rec.vm_type == "appvm" and rec.template == name:
                    self._send(
                        conn,
                        {
                            "status": "error",
                            "msg": f"appvm '{rec.name}' is using this template",
                        },
                    )
                    return

        self._do_flatten(name)
        self._send(conn, {"status": "ok"})

    def cmd_template_list(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        templates: list[dict[str, Any]] = []
        if TEMPLATES_DIR.is_dir():
            for d in sorted(TEMPLATES_DIR.iterdir()):
                meta_path = d / "metadata.json"
                if not meta_path.is_file():
                    continue
                meta = load_metadata(meta_path)
                with self.lock:
                    running = d.name in self.vms
                try:
                    depth = overlay_chain_depth(d.name)
                except Exception:
                    depth = -1
                templates.append(
                    {
                        "name": d.name,
                        "head": meta.get("head", ""),
                        "chain_depth": depth,
                        "running": running,
                    }
                )
        self._send(conn, {"status": "ok", "templates": templates})

    # ── AppVM commands ────────────────────────────────────────────────────

    def cmd_appvm_create(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]
        tpl_name: str = req["template"]
        vm_dir = appvm_dir(name)

        if vm_dir.exists():
            self._send(
                conn, {"status": "error", "msg": f"appvm '{name}' already exists"}
            )
            return
        if not (template_dir(tpl_name) / "metadata.json").is_file():
            self._send(
                conn, {"status": "error", "msg": f"template '{tpl_name}' not found"}
            )
            return

        vm_dir.mkdir(parents=True)
        private = vm_dir / "private.qcow2"
        subprocess.run(
            [QEMU_IMG, "create", "-f", "qcow2", str(private), PRIVATE_SIZE],
            check=True,
            capture_output=True,
        )
        save_metadata(
            vm_dir / "metadata.json",
            {"template": tpl_name, "ram": "512M", "cpus": 1},
        )
        self._send(conn, {"status": "ok"})

    def cmd_appvm_start(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]
        display: bool = req.get("display", False)
        ports: list[str] = req.get("ports", [])
        vm_dir = appvm_dir(name)

        if not (vm_dir / "metadata.json").is_file():
            self._send(
                conn, {"status": "error", "msg": f"appvm '{name}' not found"}
            )
            return

        with self.lock:
            if name in self.vms:
                self._send(
                    conn,
                    {"status": "error", "msg": f"'{name}' is already running"},
                )
                return

        meta = load_metadata(vm_dir / "metadata.json")
        tpl_name: str = str(meta["template"])

        if not (template_dir(tpl_name) / "metadata.json").is_file():
            self._send(
                conn, {"status": "error", "msg": f"template '{tpl_name}' not found"}
            )
            return

        self._maybe_auto_flatten(tpl_name)

        head = get_head(tpl_name)
        private = vm_dir / "private.qcow2"

        netdev_extra = ""
        for p in ports:
            try:
                host_port, guest_port = p.split(":")
            except ValueError:
                self._send(
                    conn,
                    {"status": "error", "msg": f"invalid port format: {p} (expected H:G)"},
                )
                return
            netdev_extra += f",hostfwd=tcp::{host_port}-:{guest_port}"

        cmd = self._build_qemu_cmd(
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
        )
        time.sleep(0.5)
        if proc.poll() is not None:
            self._send(
                conn,
                {
                    "status": "error",
                    "msg": f"QEMU failed to start (exit {proc.returncode})",
                },
            )
            return

        rec = VMRecord(
            name=name,
            vm_type="appvm",
            pid=proc.pid,
            process=proc,
            template=tpl_name,
            head_at_start=head.name,
        )
        with self.lock:
            self.vms[name] = rec

        self._send(conn, {"status": "ok", "serial": str(serial_sock_path(name))})

    def cmd_appvm_stop(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        name: str = req["name"]

        with self.lock:
            rec = self.vms.get(name)
        if rec is None or rec.vm_type != "appvm":
            self._send(
                conn,
                {"status": "error", "msg": f"appvm '{name}' is not running"},
            )
            return

        self._stop_vm(name, rec)
        self._send(conn, {"status": "ok"})

    def cmd_appvm_list(
        self, req: dict[str, Any], conn: socket.socket
    ) -> None:
        appvms: list[dict[str, Any]] = []
        if APPVMS_DIR.is_dir():
            for d in sorted(APPVMS_DIR.iterdir()):
                meta_path = d / "metadata.json"
                if not meta_path.is_file():
                    continue
                meta = load_metadata(meta_path)
                with self.lock:
                    rec = self.vms.get(d.name)
                running = rec is not None and rec.vm_type == "appvm"
                appvms.append(
                    {
                        "name": d.name,
                        "template": meta.get("template", ""),
                        "running": running,
                        "pid": rec.pid if rec else None,
                    }
                )
        self._send(conn, {"status": "ok", "appvms": appvms})

    # ── Internal helpers ──────────────────────────────────────────────────

    def _build_qemu_cmd(
        self,
        name: str,
        drives: list[str],
        ram: str = "512M",
        cpus: int = 1,
        display: bool = False,
        netdev_extra: str = "",
    ) -> list[str]:
        cmd = [QEMU_BIN, "-enable-kvm", "-m", ram, "-smp", str(cpus)]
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

    def _stop_vm(self, name: str, rec: VMRecord) -> None:
        try:
            qemu_monitor_command(monitor_sock_path(name), "system_powerdown")
        except OSError:
            pass

        try:
            rec.process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            rec.process.terminate()
            try:
                rec.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                rec.process.kill()
                rec.process.wait()

        with self.lock:
            self.vms.pop(name, None)
        serial_sock_path(name).unlink(missing_ok=True)
        monitor_sock_path(name).unlink(missing_ok=True)

    def _do_flatten(self, tpl_name: str) -> None:
        tpl = template_dir(tpl_name)
        meta = load_metadata(tpl / "metadata.json")
        if meta["head"] == "root.qcow2":
            return

        head_path = tpl / str(meta["head"])
        new_root = tpl / "root-new.qcow2"

        subprocess.run(
            [QEMU_IMG, "convert", str(head_path), "-O", "qcow2", str(new_root)],
            check=True,
            capture_output=True,
        )

        for f in tpl.glob("update-*.qcow2"):
            f.unlink()

        old_root = tpl / "root.qcow2"
        if old_root.exists():
            old_root.unlink()
        new_root.rename(old_root)

        meta["head"] = "root.qcow2"
        save_metadata(tpl / "metadata.json", meta)

    def _maybe_auto_flatten(self, tpl_name: str) -> None:
        try:
            depth = overlay_chain_depth(tpl_name)
        except Exception:
            return
        if depth <= 1:
            return
        with self.lock:
            for rec in self.vms.values():
                if rec.vm_type == "template" and rec.name == tpl_name:
                    return
                if rec.vm_type == "appvm" and rec.template == tpl_name:
                    return
        self._do_flatten(tpl_name)

    def _stop_all_vms(self) -> None:
        with self.lock:
            names = list(self.vms.keys())
        for name in names:
            with self.lock:
                rec = self.vms.get(name)
            if rec is None:
                continue
            try:
                qemu_monitor_command(monitor_sock_path(name), "system_powerdown")
                rec.process.wait(timeout=10)
            except Exception:
                rec.process.kill()
                try:
                    rec.process.wait(timeout=5)
                except Exception:
                    pass
            if rec.vm_type == "template" and rec.overlay:
                try:
                    meta_path = template_dir(rec.name) / "metadata.json"
                    meta = load_metadata(meta_path)
                    meta["head"] = rec.overlay
                    save_metadata(meta_path, meta)
                except Exception:
                    pass
            serial_sock_path(name).unlink(missing_ok=True)
            monitor_sock_path(name).unlink(missing_ok=True)
        with self.lock:
            self.vms.clear()


# ── Client ───────────────────────────────────────────────────────────────────


class Client:
    """CLI client that communicates with the QVM daemon."""

    def send_command(self, cmd: dict[str, Any]) -> list[dict[str, Any]]:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(sock_path()))
        except (ConnectionRefusedError, FileNotFoundError, OSError):
            print(
                "Error: qvm daemon is not running. Start with: qvm daemon",
                file=sys.stderr,
            )
            sys.exit(1)
        s.sendall((json.dumps(cmd) + "\n").encode())
        f = s.makefile("r")
        responses: list[dict[str, Any]] = []
        for line in f:
            line = line.strip()
            if not line:
                continue
            resp: dict[str, Any] = json.loads(line)
            responses.append(resp)
            if resp.get("status") == "progress":
                print(resp.get("msg", ""), file=sys.stderr)
            elif resp.get("status") == "error":
                print(f"Error: {resp.get('msg', 'unknown')}", file=sys.stderr)
                s.close()
                sys.exit(1)
            else:
                break
        s.close()
        if not responses:
            print("Error: daemon closed connection without response", file=sys.stderr)
            sys.exit(1)
        return responses

    def attach_console(self, serial_path: str) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        for _ in range(30):
            try:
                sock.connect(serial_path)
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

    def template_create(self, name: str, iso: str) -> None:
        self.send_command(
            {"cmd": "template_create", "name": name, "iso": str(Path(iso).resolve())}
        )
        print(f"Template '{name}' created successfully.")

    def template_start(self, name: str, display: bool = False) -> None:
        self.send_command(
            {"cmd": "template_start", "name": name, "display": display}
        )
        print(f"Template '{name}' started.")

    def template_stop(self, name: str) -> None:
        self.send_command({"cmd": "template_stop", "name": name})
        print(f"Template '{name}' stopped.")

    def template_flatten(self, name: str) -> None:
        self.send_command({"cmd": "template_flatten", "name": name})
        print(f"Template '{name}' flattened.")

    def template_list(self) -> None:
        resps = self.send_command({"cmd": "template_list"})
        templates: list[Any] = resps[-1].get("templates", [])
        if not templates:
            print("No templates.")
            return
        print(f"{'NAME':<15} {'HEAD':<25} {'DEPTH':<7} {'STATE':<10}")
        for t in templates:
            state = "running" if t["running"] else "stopped"
            print(
                f"{t['name']:<15} {t['head']:<25} {t['chain_depth']:<7} {state:<10}"
            )

    def appvm_create(self, name: str, template: str) -> None:
        self.send_command(
            {"cmd": "appvm_create", "name": name, "template": template}
        )
        print(f"AppVM '{name}' created.")

    def appvm_start(
        self, name: str, display: bool = False, ports: list[str] | None = None
    ) -> None:
        self.send_command(
            {
                "cmd": "appvm_start",
                "name": name,
                "display": display,
                "ports": ports or [],
            }
        )
        print(f"AppVM '{name}' started.")

    def appvm_stop(self, name: str) -> None:
        self.send_command({"cmd": "appvm_stop", "name": name})
        print(f"AppVM '{name}' stopped.")

    def appvm_list(self) -> None:
        resps = self.send_command({"cmd": "appvm_list"})
        appvms: list[Any] = resps[-1].get("appvms", [])
        if not appvms:
            print("No AppVMs.")
            return
        print(f"{'NAME':<15} {'TEMPLATE':<15} {'STATE':<10} {'PID':<10}")
        for vm in appvms:
            state = "running" if vm["running"] else "stopped"
            pid = str(vm.get("pid", "")) if vm["running"] else ""
            print(f"{vm['name']:<15} {vm['template']:<15} {state:<10} {pid:<10}")

    def console(self, name: str) -> None:
        serial = str(serial_sock_path(name))
        self.attach_console(serial)


# ── CLI ──────────────────────────────────────────────────────────────────────


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="qvm", description="Qubes-style VM manager for QEMU/KVM"
    )
    sub = parser.add_subparsers(dest="category")

    sub.add_parser("daemon", help="Start QVM daemon")

    con = sub.add_parser("console", help="Attach to VM serial console")
    con.add_argument("name", help="VM name (template or appvm)")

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

    args = parser.parse_args()

    if args.category == "daemon":
        Manager().run()
    elif args.category == "console":
        Client().console(args.name)
    elif args.category == "template":
        client = Client()
        action: str | None = getattr(args, "action", None)
        if action == "create":
            client.template_create(args.name, args.iso)
        elif action == "start":
            client.template_start(args.name, args.display)
        elif action == "stop":
            client.template_stop(args.name)
        elif action == "flatten":
            client.template_flatten(args.name)
        elif action == "list":
            client.template_list()
        else:
            tpl.print_help()
    elif args.category == "appvm":
        client = Client()
        action = getattr(args, "action", None)
        if action == "create":
            client.appvm_create(args.name, args.template)
        elif action == "start":
            client.appvm_start(args.name, args.display, args.ports)
        elif action == "stop":
            client.appvm_stop(args.name)
        elif action == "list":
            client.appvm_list()
        else:
            app.print_help()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
