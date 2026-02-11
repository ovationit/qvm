#!/usr/bin/env python3
"""QVM: Qubes-style Template/AppVM Manager for QEMU/KVM."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import secrets
import select
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import termios
import time
import tty
import urllib.request
from pathlib import Path
from typing import Any

# ── Constants ─────────────────────────────────────────────────────────────────

QVM_DIR: Path = Path.home() / ".qvm"
TEMPLATES_DIR: Path = QVM_DIR / "templates"
APPVMS_DIR: Path = QVM_DIR / "appvms"
CACHE_DIR: Path = QVM_DIR / "cache"
SSH_DIR: Path = QVM_DIR / "ssh"
SSH_KEY: Path = SSH_DIR / "id_ed25519"
SSH_PORT_MIN: int = 10022
SSH_PORT_MAX: int = 10999
ROOT_SIZE: str = "12G"
PRIVATE_SIZE: str = "8G"
QEMU_BIN: str = "qemu-system-x86_64"
QEMU_IMG: str = "qemu-img"
DEBIAN_IMAGE_FILENAME: str = "debian-13-generic-amd64.qcow2"
DEBIAN_IMAGE_URL: str = f"https://cloud.debian.org/images/cloud/trixie/latest/{DEBIAN_IMAGE_FILENAME}"
DEBIAN_SHA512SUMS_URL: str = "https://cloud.debian.org/images/cloud/trixie/latest/SHA512SUMS"

# ── Guest content ─────────────────────────────────────────────────────────────

QVM_SYSTEMD_UNIT: str = """\
[Unit]
Description=QVM AppVM setup
After=local-fs.target
Before=network.target

[Service]
Type=oneshot
ExecStart=/usr/local/bin/qvm-appvm-setup
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""

QVM_APPVM_SETUP_SCRIPT: str = r"""#!/bin/bash
set -e

[ -b /dev/vdb ] || exit 0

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

exit 0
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
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    runtime_dir().mkdir(parents=True, exist_ok=True)


# ── Debian image helpers ─────────────────────────────────────────────────────


def _download_with_progress(url: str, dest: Path) -> None:
    tmp = dest.with_suffix(".tmp")
    try:
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req) as resp:
            total = int(resp.headers.get("Content-Length", 0))
            downloaded = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    if total > 0:
                        pct = downloaded * 100 // total
                        mb = downloaded // (1024 * 1024)
                        total_mb = total // (1024 * 1024)
                        print(f"\r  {mb}/{total_mb} MB ({pct}%)", end="", flush=True)
            if total > 0:
                print()
        tmp.rename(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _verify_sha512(path: Path, expected: str) -> bool:
    h = hashlib.sha512()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest() == expected


def _ensure_debian_image() -> Path:
    cached = CACHE_DIR / DEBIAN_IMAGE_FILENAME
    ensure_dirs()

    # Fetch SHA512SUMS to get expected hash
    print("Fetching SHA512SUMS...")
    try:
        with urllib.request.urlopen(DEBIAN_SHA512SUMS_URL) as resp:
            sums_text = resp.read().decode()
    except Exception as e:
        if cached.is_file():
            print(f"Warning: could not fetch checksums ({e}), using cached image")
            return cached
        print(f"Error: could not fetch checksums: {e}", file=sys.stderr)
        sys.exit(1)

    expected_hash: str = ""
    for line in sums_text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == DEBIAN_IMAGE_FILENAME:
            expected_hash = parts[0]
            break

    if not expected_hash:
        print(f"Error: {DEBIAN_IMAGE_FILENAME} not found in SHA512SUMS", file=sys.stderr)
        sys.exit(1)

    # Check cache
    if cached.is_file():
        print("Verifying cached image...")
        if _verify_sha512(cached, expected_hash):
            print("Cached image OK.")
            return cached
        print("Cached image checksum mismatch, re-downloading...")
        cached.unlink()

    print(f"Downloading {DEBIAN_IMAGE_FILENAME}...")
    _download_with_progress(DEBIAN_IMAGE_URL, cached)

    print("Verifying download...")
    if not _verify_sha512(cached, expected_hash):
        cached.unlink(missing_ok=True)
        print("Error: downloaded image checksum mismatch", file=sys.stderr)
        sys.exit(1)

    print("Download verified OK.")
    return cached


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


def _create_cloud_init_iso(dest: Path, pubkey: str) -> None:
    """Create a cloud-init NoCloud seed ISO for template provisioning."""
    autologin_conf = (
        "[Service]\n"
        "ExecStart=\n"
        "ExecStart=-/sbin/agetty --autologin user --noclear %I 115200 linux\n"
    )
    user_data = (
        "#cloud-config\n"
        "growpart:\n"
        "  mode: auto\n"
        "  devices: ['/']\n"
        "resize_rootfs: true\n"
        "users:\n"
        "  - name: user\n"
        "    shell: /bin/bash\n"
        "    sudo: ALL=(ALL) NOPASSWD:ALL\n"
        "    lock_passwd: false\n"
        "    ssh_authorized_keys:\n"
        f"      - {pubkey}\n"
        "packages:\n"
        "  - e2fsprogs\n"
        "  - sudo\n"
        "  - cloud-guest-utils\n"
        "  - openssh-server\n"
        "write_files:\n"
        "  - path: /etc/systemd/system/qvm-appvm.service\n"
        "    content: |\n"
        + "".join(f"      {line}\n" for line in QVM_SYSTEMD_UNIT.splitlines())
        + "  - path: /usr/local/bin/qvm-appvm-setup\n"
        "    permissions: '0755'\n"
        "    content: |\n"
        + "".join(f"      {line}\n" for line in QVM_APPVM_SETUP_SCRIPT.splitlines())
        + "  - path: /etc/systemd/system/serial-getty@ttyS0.service.d/autologin.conf\n"
        "    content: |\n"
        + "".join(f"      {line}\n" for line in autologin_conf.splitlines())
        + "  - path: /etc/skel/.ssh/authorized_keys\n"
        "    permissions: '0600'\n"
        f"    content: {pubkey}\n"
        "runcmd:\n"
        "  - systemctl enable qvm-appvm.service\n"
        "  - systemctl enable serial-getty@ttyS0.service\n"
        "  - sed -i 's/^user:[^:]*:/user:*:/' /etc/shadow\n"
        "  - sed -i 's/^root:[^:]*:/root:*:/' /etc/shadow\n"
        "  - mkdir -p /home/user/.ssh\n"
        f"  - cp /etc/skel/.ssh/authorized_keys /home/user/.ssh/authorized_keys\n"
        "  - chown -R user:user /home/user/.ssh\n"
        "  - chmod 700 /home/user/.ssh\n"
        "  - apt-get clean\n"
        "  - cloud-init clean --logs\n"
        "power_state:\n"
        "  mode: poweroff\n"
        "  timeout: 30\n"
    )
    meta_data = "instance-id: qvm-template\nlocal-hostname: qvm\n"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        (tmp / "user-data").write_text(user_data)
        (tmp / "meta-data").write_text(meta_data)
        subprocess.run(
            [
                "genisoimage",
                "-output",
                str(dest),
                "-volid",
                "cidata",
                "-joliet",
                "-rock",
                str(tmp / "user-data"),
                str(tmp / "meta-data"),
            ],
            check=True,
            capture_output=True,
        )


def _normalize_share_tag(tag: str, source: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in tag.strip())
    cleaned = cleaned.strip("-.")
    if not cleaned:
        print(f"Error: invalid 9p tag in {source}: '{tag}'", file=sys.stderr)
        sys.exit(1)
    return cleaned


def _resolve_share(path_text: str, tag: str | None, source: str) -> tuple[str, str]:
    host_path = Path(path_text).expanduser()
    try:
        resolved = host_path.resolve(strict=True)
    except FileNotFoundError:
        print(f"Error: 9p path in {source} does not exist: '{path_text}'", file=sys.stderr)
        sys.exit(1)

    if not resolved.is_dir():
        print(f"Error: 9p path in {source} is not a directory: '{resolved}'", file=sys.stderr)
        sys.exit(1)

    resolved_text = str(resolved)
    if "," in resolved_text:
        print(f"Error: 9p path in {source} cannot contain ',' : '{resolved}'", file=sys.stderr)
        sys.exit(1)

    if tag is None:
        base = resolved.name or "host"
        mount_tag = _normalize_share_tag(base, source)
    else:
        mount_tag = _normalize_share_tag(tag, source)
    return resolved_text, mount_tag


def _parse_cli_share(spec: str, source: str) -> tuple[str, str]:
    path_text = spec
    tag: str | None = None
    if ":" in spec:
        path_text, tag = spec.rsplit(":", 1)
        if not path_text or tag == "":
            print(
                f"Error: invalid 9p share in {source}: '{spec}' (expected HOST_DIR[:TAG])",
                file=sys.stderr,
            )
            sys.exit(1)
    return _resolve_share(path_text, tag, source)


def _parse_meta_shares(raw: Any, source: str) -> list[tuple[str, str]]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        print(f"Error: 9p shares in {source} must be a list", file=sys.stderr)
        sys.exit(1)

    shares: list[tuple[str, str]] = []
    for idx, item in enumerate(raw):
        item_source = f"{source} shares[{idx}]"
        if isinstance(item, str):
            shares.append(_parse_cli_share(item, item_source))
            continue
        if isinstance(item, dict):
            if "path" not in item:
                print(f"Error: missing 'path' in {item_source}", file=sys.stderr)
                sys.exit(1)
            path_value = item["path"]
            if not isinstance(path_value, str):
                print(f"Error: 'path' in {item_source} must be a string", file=sys.stderr)
                sys.exit(1)
            tag_value: str | None = None
            if "tag" in item and item["tag"] is not None:
                if not isinstance(item["tag"], str):
                    print(f"Error: 'tag' in {item_source} must be a string", file=sys.stderr)
                    sys.exit(1)
                tag_value = item["tag"]
            shares.append(_resolve_share(path_value, tag_value, item_source))
            continue
        print(
            f"Error: invalid item in {source} shares (use string or object): {item!r}",
            file=sys.stderr,
        )
        sys.exit(1)
    return shares


def _combine_shares(
    meta_shares: list[tuple[str, str]], cli_specs: list[str] | None
) -> list[tuple[str, str]]:
    shares = list(meta_shares)
    for spec in cli_specs or []:
        shares.append(_parse_cli_share(spec, "--share"))

    seen: dict[str, str] = {}
    for path_text, tag in shares:
        prev = seen.get(tag)
        if prev is not None and prev != path_text:
            print(
                f"Error: duplicate 9p tag '{tag}' for paths '{prev}' and '{path_text}'",
                file=sys.stderr,
            )
            sys.exit(1)
        seen[tag] = path_text
    return shares


def _print_share_info(shares: list[tuple[str, str]]) -> None:
    if not shares:
        return
    print("9p shares:")
    for path_text, tag in shares:
        print(f"  {tag}: {path_text} -> /mnt/{tag}")


def _auto_mount_9p_shares(name: str, ssh_port: int, shares: list[tuple[str, str]]) -> bool:
    if not shares:
        return True

    key = str(ensure_ssh_key())
    tags = [tag for _, tag in shares]
    script = (
        "set -e\n"
        "sudo modprobe 9pnet_virtio >/dev/null 2>&1 || true\n"
        "for tag in \"$@\"; do\n"
        "  mp=\"/mnt/${tag}\"\n"
        "  sudo mkdir -p \"$mp\"\n"
        "  if ! mountpoint -q \"$mp\"; then\n"
        "    sudo mount -t 9p -o trans=virtio,version=9p2000.L \"$tag\" \"$mp\"\n"
        "  fi\n"
        "done\n"
    )

    deadline = time.time() + 60
    while time.time() < deadline:
        result = subprocess.run(
            [
                "ssh",
                *_base_ssh_args(key, ssh_port),
                "-o",
                "ConnectTimeout=3",
                "-p",
                str(ssh_port),
                "user@localhost",
                "bash",
                "-s",
                "--",
                *tags,
            ],
            input=script,
            text=True,
            capture_output=True,
        )
        if result.returncode == 0:
            return True
        time.sleep(1.0)

    print(
        f"Error: failed to auto-mount 9p shares in '{name}' within 60s",
        file=sys.stderr,
    )
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    return False


def build_qemu_cmd(
    name: str,
    drives: list[str],
    ram: str = "512M",
    cpus: int = 1,
    display: bool = False,
    netdev_extra: str = "",
    shares: list[tuple[str, str]] | None = None,
) -> list[str]:
    cmd = [QEMU_BIN, "-nodefaults", "-enable-kvm", "-m", ram, "-smp", str(cpus)]
    for drv in drives:
        cmd.extend(["-drive", drv])
    for idx, (path_text, tag) in enumerate(shares or []):
        cmd.extend(
            [
                "-virtfs",
                f"local,path={path_text},mount_tag={tag},security_model=none,id=fs{idx}",
            ]
        )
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
        cmd.extend(["-display", "none", "-vga", "std"])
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


def template_create(name: str) -> None:
    ensure_dirs()
    tpl = template_dir(name)

    if tpl.exists():
        print(f"Error: template '{name}' already exists", file=sys.stderr)
        sys.exit(1)

    # Phase 1: get Debian image and prepare disk
    src_image = _ensure_debian_image()

    tpl.mkdir(parents=True)
    disks = template_disks_dir(name)
    _mkdir_nocow(disks)
    root = disks / "root.qcow2"

    print("Copying base image...")
    shutil.copy2(str(src_image), str(root))

    subprocess.run(
        [QEMU_IMG, "resize", str(root), ROOT_SIZE],
        check=True,
        capture_output=True,
    )
    save_metadata(
        tpl / "metadata.json", {"head": "root.qcow2", "ram": "1G", "cpus": 2}
    )
    print("Prepared root.qcow2")

    # Phase 2: cloud-init provisioning
    pubkey = ssh_public_key()
    seed_iso = disks / "seed.iso"
    print("Creating cloud-init seed ISO...")
    _create_cloud_init_iso(seed_iso, pubkey)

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
        "-drive",
        f"file={seed_iso},format=raw,if=virtio,readonly=on",
        "-netdev",
        "user,id=net0",
        "-device",
        "virtio-net-pci,netdev=net0",
        "-serial",
        "mon:stdio",
        "-display",
        "none",
        "-vga",
        "std",
    ]
    print("Booting image for provisioning (this may take a few minutes)...")

    result = subprocess.run(qemu_cmd, timeout=600, stdin=subprocess.DEVNULL)
    seed_iso.unlink(missing_ok=True)

    if result.returncode != 0:
        shutil.rmtree(tpl, ignore_errors=True)
        print("Error: template provisioning failed", file=sys.stderr)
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


def template_destroy(name: str) -> None:
    ensure_dirs()
    tpl = template_dir(name)

    if not (tpl / "metadata.json").is_file():
        print(f"Error: template '{name}' not found", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: template '{name}' is running", file=sys.stderr)
        sys.exit(1)

    if APPVMS_DIR.is_dir():
        for d in sorted(APPVMS_DIR.iterdir()):
            meta_path = d / "metadata.json"
            if meta_path.is_file():
                meta = load_metadata(meta_path)
                if meta.get("template") == name:
                    print(
                        f"Error: appvm '{d.name}' depends on template '{name}'",
                        file=sys.stderr,
                    )
                    sys.exit(1)

    for vm_name, vm_data in list_running_vms():
        if vm_data.get("vm_type") == "dispvm" and vm_data.get("template") == name:
            print(
                f"Error: dispvm '{vm_name}' is using template '{name}'",
                file=sys.stderr,
            )
            sys.exit(1)

    _cleanup_runtime(name)
    shutil.rmtree(tpl)
    print(f"Template '{name}' destroyed.")


def template_rename(old_name: str, new_name: str) -> None:
    ensure_dirs()
    old_tpl = template_dir(old_name)
    new_tpl = template_dir(new_name)

    if not (old_tpl / "metadata.json").is_file():
        print(f"Error: template '{old_name}' not found", file=sys.stderr)
        sys.exit(1)

    if new_tpl.exists():
        print(f"Error: template '{new_name}' already exists", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(old_name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: template '{old_name}' is running", file=sys.stderr)
        sys.exit(1)

    if get_uncommitted_overlay(old_name) is not None:
        print(
            f"Error: template '{old_name}' has uncommitted changes",
            file=sys.stderr,
        )
        sys.exit(1)

    for vm_name, vm_data in list_running_vms():
        if vm_data.get("template") == old_name:
            print(
                f"Error: '{vm_name}' is running against template '{old_name}'",
                file=sys.stderr,
            )
            sys.exit(1)

    _do_flatten(old_name)
    old_tpl.rename(new_tpl)

    if APPVMS_DIR.is_dir():
        for d in APPVMS_DIR.iterdir():
            meta_path = d / "metadata.json"
            if meta_path.is_file():
                meta = load_metadata(meta_path)
                if meta.get("template") == old_name:
                    meta["template"] = new_name
                    save_metadata(meta_path, meta)

    _cleanup_runtime(old_name)
    print(f"Template '{old_name}' renamed to '{new_name}'.")


def template_clone(src_name: str, dst_name: str) -> None:
    ensure_dirs()
    src_tpl = template_dir(src_name)
    dst_tpl = template_dir(dst_name)

    if not (src_tpl / "metadata.json").is_file():
        print(f"Error: template '{src_name}' not found", file=sys.stderr)
        sys.exit(1)

    if dst_tpl.exists():
        print(f"Error: template '{dst_name}' already exists", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(src_name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: template '{src_name}' is running", file=sys.stderr)
        sys.exit(1)

    src_meta = load_metadata(src_tpl / "metadata.json")
    head = template_disks_dir(src_name) / str(src_meta["head"])

    dst_tpl.mkdir(parents=True)
    dst_disks = template_disks_dir(dst_name)
    _mkdir_nocow(dst_disks)
    dst_root = dst_disks / "root.qcow2"

    print(f"Cloning template '{src_name}' to '{dst_name}'...")
    subprocess.run(
        [QEMU_IMG, "convert", str(head), "-O", "qcow2", str(dst_root)],
        check=True,
        capture_output=True,
    )

    save_metadata(
        dst_tpl / "metadata.json",
        {"head": "root.qcow2", "ram": src_meta.get("ram", "1G"), "cpus": src_meta.get("cpus", 2)},
    )
    print(f"Template '{dst_name}' created from '{src_name}'.")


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
    name: str,
    display: bool = False,
    ports: list[str] | None = None,
    shares: list[str] | None = None,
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
    meta_shares = _parse_meta_shares(meta.get("shares"), f"appvm '{name}' metadata")
    all_shares = _combine_shares(meta_shares, shares)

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
        shares=all_shares,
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

    if not _auto_mount_9p_shares(name, ssh_port, all_shares):
        _shutdown_vm(name, proc.pid)
        _cleanup_runtime(name)
        sys.exit(1)

    print(f"AppVM '{name}' started (SSH on port {ssh_port}).")
    _print_share_info(all_shares)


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


def appvm_destroy(name: str) -> None:
    ensure_dirs()
    vm = appvm_dir(name)

    if not (vm / "metadata.json").is_file():
        print(f"Error: appvm '{name}' not found", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: appvm '{name}' is running", file=sys.stderr)
        sys.exit(1)

    _cleanup_runtime(name)
    shutil.rmtree(vm)
    print(f"AppVM '{name}' destroyed.")


def appvm_rename(old_name: str, new_name: str) -> None:
    ensure_dirs()
    old_vm = appvm_dir(old_name)
    new_vm = appvm_dir(new_name)

    if not (old_vm / "metadata.json").is_file():
        print(f"Error: appvm '{old_name}' not found", file=sys.stderr)
        sys.exit(1)

    if new_vm.exists():
        print(f"Error: appvm '{new_name}' already exists", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(old_name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: appvm '{old_name}' is running", file=sys.stderr)
        sys.exit(1)

    old_vm.rename(new_vm)
    _cleanup_runtime(old_name)
    print(f"AppVM '{old_name}' renamed to '{new_name}'.")


def appvm_clone(src_name: str, dst_name: str) -> None:
    ensure_dirs()
    src_vm = appvm_dir(src_name)
    dst_vm = appvm_dir(dst_name)

    if not (src_vm / "metadata.json").is_file():
        print(f"Error: appvm '{src_name}' not found", file=sys.stderr)
        sys.exit(1)

    if dst_vm.exists():
        print(f"Error: appvm '{dst_name}' already exists", file=sys.stderr)
        sys.exit(1)

    runtime = get_vm_runtime(src_name)
    if runtime is not None and runtime.get("running"):
        print(f"Error: appvm '{src_name}' is running", file=sys.stderr)
        sys.exit(1)

    src_meta = load_metadata(src_vm / "metadata.json")
    src_private = appvm_disks_dir(src_name) / "private.qcow2"

    dst_vm.mkdir(parents=True)
    dst_disks = appvm_disks_dir(dst_name)
    _mkdir_nocow(dst_disks)
    dst_private = dst_disks / "private.qcow2"

    print(f"Cloning appvm '{src_name}' to '{dst_name}'...")
    subprocess.run(
        [QEMU_IMG, "convert", str(src_private), "-O", "qcow2", str(dst_private)],
        check=True,
        capture_output=True,
    )

    save_metadata(dst_vm / "metadata.json", src_meta)
    print(f"AppVM '{dst_name}' created from '{src_name}'.")


# ── DispVM commands ───────────────────────────────────────────────────────────


def dispvm_start(
    template: str,
    display: bool = False,
    ports: list[str] | None = None,
    shares: list[str] | None = None,
) -> None:
    ensure_dirs()

    if not (template_dir(template) / "metadata.json").is_file():
        print(f"Error: template '{template}' not found", file=sys.stderr)
        sys.exit(1)
    tpl_meta = load_metadata(template_dir(template) / "metadata.json")
    meta_shares = _parse_meta_shares(
        tpl_meta.get("shares"), f"template '{template}' metadata"
    )
    all_shares = _combine_shares(meta_shares, shares)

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
        shares=all_shares,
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

    if not _auto_mount_9p_shares(name, ssh_port, all_shares):
        _shutdown_vm(name, proc.pid)
        private.unlink(missing_ok=True)
        _cleanup_runtime(name)
        sys.exit(1)

    print(f"DispVM '{name}' started (SSH on port {ssh_port}).")
    _print_share_info(all_shares)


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

    tc = tpl_sub.add_parser("create", help="Create template from Debian cloud image")
    tc.add_argument("name")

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

    tdestroy = tpl_sub.add_parser("destroy", help="Destroy template")
    tdestroy.add_argument("name")

    trename = tpl_sub.add_parser("rename", help="Rename template")
    trename.add_argument("old_name")
    trename.add_argument("new_name")

    tclone = tpl_sub.add_parser("clone", help="Clone template")
    tclone.add_argument("src")
    tclone.add_argument("dst")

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
    astart.add_argument(
        "--share",
        action="append",
        dest="shares",
        default=[],
        help="9p share HOST_DIR[:TAG] (repeatable)",
    )

    astop = app_sub.add_parser("stop", help="Stop AppVM")
    astop.add_argument("name")

    app_sub.add_parser("list", help="List AppVMs")

    adestroy = app_sub.add_parser("destroy", help="Destroy AppVM")
    adestroy.add_argument("name")

    arename = app_sub.add_parser("rename", help="Rename AppVM")
    arename.add_argument("old_name")
    arename.add_argument("new_name")

    aclone = app_sub.add_parser("clone", help="Clone AppVM")
    aclone.add_argument("src")
    aclone.add_argument("dst")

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
    ds.add_argument(
        "--share",
        action="append",
        dest="shares",
        default=[],
        help="9p share HOST_DIR[:TAG] (repeatable)",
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
            template_create(args.name)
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
        elif action == "destroy":
            template_destroy(args.name)
        elif action == "rename":
            template_rename(args.old_name, args.new_name)
        elif action == "clone":
            template_clone(args.src, args.dst)
        else:
            tpl.print_help()
    elif args.category == "appvm":
        action = getattr(args, "action", None)
        if action == "create":
            appvm_create(args.name, args.template)
        elif action == "start":
            appvm_start(args.name, args.display, args.ports, args.shares)
        elif action == "stop":
            appvm_stop(args.name)
        elif action == "list":
            appvm_list()
        elif action == "destroy":
            appvm_destroy(args.name)
        elif action == "rename":
            appvm_rename(args.old_name, args.new_name)
        elif action == "clone":
            appvm_clone(args.src, args.dst)
        else:
            app.print_help()
    elif args.category == "dispvm":
        action = getattr(args, "action", None)
        if action == "start":
            dispvm_start(args.template, args.display, args.ports, args.shares)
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
