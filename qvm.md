# QVM: Qubes-style Template/AppVM Manager for QEMU/KVM

## Context

Build a Python CLI tool that replicates the Qubes OS template/appvm architecture on top of plain QEMU/KVM. Templates hold the OS and packages (Alpine Linux). AppVMs share the template's root disk ephemerally (via QEMU `snapshot=on`) and keep only user data persistent on a separate private disk.

## Architecture Overview

### Storage Layout

```
~/.qvm/
  templates/
    alpine/
      root.qcow2           # The Alpine root filesystem (read-write only when template boots)
      metadata.json         # Template config (RAM, CPUs, etc.)
  appvms/
    work/
      private.qcow2        # Persistent user data (/home, /usr/local, /rw/config)
      metadata.json         # AppVM config (which template, RAM, CPUs, overrides)
    personal/
      private.qcow2
      metadata.json
```

### How the Two Disk Types Work

**Root disk (from template) — ephemeral in AppVMs:**
- AppVM boots with: `-drive file=<head>,format=qcow2,snapshot=on` (read lock + temp overlay in /tmp)
- `snapshot=on` opens the image in **read mode** (shared lock), so multiple AppVMs share it simultaneously
- All writes go to a temporary qcow2 in /tmp, discarded when QEMU exits
- Result: AppVMs always boot from a clean template state

**Root disk — template updates (concurrent with running appvms):**
- Template does NOT open root.qcow2 directly (that would need an exclusive write lock)
- Instead, `qvm template start` creates an explicit overlay: `qemu-img create -f qcow2 -b <head> -F qcow2 update-NNN.qcow2`
- Template boots from this overlay → **read lock** on the head (same as appvms), write lock on its own overlay
- No conflict! Template and appvms run simultaneously.
- On template shutdown, the overlay becomes the new "head" — new appvm starts target it
- Running appvms continue on the old head (they see the old version until restarted, just like Qubes)

**Head tracking:**
```
templates/alpine/metadata.json:
  "head": "root.qcow2"          ← initially points to root.qcow2
  After template update:
  "head": "update-001.qcow2"    ← overlay backed by root.qcow2
  After another update:
  "head": "update-002.qcow2"    ← overlay backed by update-001.qcow2
```
The chain grows with each template update. Flatten periodically (see below).

**Flattening the chain** (automatic + manual `qvm template flatten <name>`):
- On every `qvm appvm start`, check if chain depth > 1 AND no VMs are currently using any layer
- If so, auto-flatten before starting the appvm
- Also available as explicit `qvm template flatten <name>`
- Flatten process:
  - `qemu-img convert <head> -O qcow2 root-new.qcow2` (creates standalone image)
  - Replace root.qcow2 with root-new.qcow2, delete all update-*.qcow2
  - Reset head to root.qcow2

**Private disk — persistent per AppVM:**
- Each AppVM gets its own `private.qcow2` (created on appvm creation)
- Attached as the second drive: `-drive file=private.qcow2,format=qcow2`
- Appears as `/dev/vdb` inside the VM
- Mounted at `/rw` by an init script inside the guest

### In-VM Plumbing (Alpine guest-side)

An OpenRC init script (`/etc/init.d/qvm-appvm`) baked into the template handles the AppVM boot logic:

```
1. Detect /dev/vdb (private disk)
   - If absent → this is a template boot, do nothing special
   - If present → this is an AppVM boot, continue:

2. Mount /dev/vdb → /rw
   - First boot: mkfs.ext4 /dev/vdb, create /rw/{home,usrlocal,config,bind-dirs}

3. Bind-mount persistent dirs over ephemeral root:
   - /rw/home       → /home
   - /rw/usrlocal   → /usr/local
   - /rw/config/resolv.conf → /etc/resolv.conf  (if exists)

4. Process bind-dirs (optional):
   - Read /rw/config/bind-dirs.conf
   - For each entry: copy from root to /rw/bind-dirs/... if first time, then bind-mount

5. Run /rw/config/rc.local (if exists)
```

### QEMU Invocation

**Template VM** (for installing/updating software):
```bash
# 1. Create overlay first:
qemu-img create -f qcow2 -b <head> -F qcow2 update-NNN.qcow2

# 2. Boot from overlay (read lock on head, write lock on overlay):
qemu-system-x86_64 \
  -enable-kvm -m 1G -smp 2 \
  -drive file=update-NNN.qcow2,format=qcow2,if=virtio \
  -netdev user,id=net0 -device virtio-net-pci,netdev=net0 \
  -nographic                              # default; -display gtk with --display
```

**AppVM** (ephemeral root + persistent private):
```bash
qemu-system-x86_64 \
  -enable-kvm -m 512M -smp 1 \
  -drive file=<head>,format=qcow2,if=virtio,snapshot=on \
  -drive file=private.qcow2,format=qcow2,if=virtio \
  -netdev user,id=net0[,hostfwd=tcp::PORT-:PORT] -device virtio-net-pci,netdev=net0 \
  -nographic                              # default; -display gtk with --display
```

### Architecture: Manager + Client

**Manager (daemon)** — long-lived process that owns all VM lifecycle:
- Listens on `$XDG_RUNTIME_DIR/qvm/qvm.sock` (Unix domain socket, JSON-line protocol)
- Spawns and monitors QEMU processes
- Each VM gets dedicated sockets:
  - `$XDG_RUNTIME_DIR/qvm/<name>.serial.sock` — serial console (for interactive use)
  - `$XDG_RUNTIME_DIR/qvm/<name>.monitor.sock` — QEMU monitor (for graceful shutdown via `system_powerdown`)
- Tracks running VMs, detects QEMU crashes, cleans up
- Handles auto-flatten logic on appvm start
- Does pexpect automation for template creation

**Client (CLI)** — thin layer that talks to the manager:
- Sends JSON requests to manager, prints responses
- For interactive sessions (template start, appvm start): connects to the VM's serial socket and forwards terminal I/O
- If manager isn't running, prints error

```
qvm daemon                                    # Start manager in foreground (run in tmux/screen/systemd)

qvm template create <name> --iso <path>        # Manager: automated install + init script injection
qvm template start <name> [--display]         # Manager: boot template; client: attach to serial console
qvm template stop <name>                      # Manager: graceful shutdown, overlay becomes new head
qvm template flatten <name>                   # Manager: merge chain (also auto on appvm start)
qvm template list                             # List templates + chain depth

qvm appvm create <name> --template <tpl>      # Manager: create private.qcow2 + metadata
qvm appvm start <name> [--display] [--port H:G]  # Manager: boot VM; client: attach to serial console
qvm appvm stop <name>                         # Manager: graceful shutdown
qvm appvm list                                # List appvms + running status
```

**QEMU invocation by manager** — each VM gets:
```bash
-serial unix:$XDG_RUNTIME_DIR/qvm/<name>.serial.sock,server,nowait
-monitor unix:$XDG_RUNTIME_DIR/qvm/<name>.monitor.sock,server,nowait
-nographic                    # or -display gtk if --display
```
Client attaches to serial socket for interactive console. Detaching doesn't kill the VM.

**Communication protocol** (JSON lines over Unix socket):
```
→ {"cmd": "appvm_start", "name": "work"}
← {"status": "ok", "serial": "/home/user/.qvm/run/work.serial.sock"}

→ {"cmd": "list"}
← {"vms": [{"name": "work", "type": "appvm", "state": "running", "pid": 12345}, ...]}

→ {"cmd": "template_create", "name": "alpine", "iso": "/path/to/iso"}
← {"status": "progress", "msg": "Booting ISO..."}
← {"status": "progress", "msg": "Running setup-alpine..."}
← {"status": "ok"}
```

This separation means a future TUI/GUI just speaks the same socket protocol.

Single file for now: `qvm.py` (both manager and client in one script, selected by subcommand).

### What is Persistent vs. Ephemeral (Summary)

| Path in AppVM | Source | Survives reboot? |
|---------------|--------|-----------------|
| `/` (root fs) | Template root.qcow2 via snapshot=on | **No** |
| `/home` | Bind-mount from private disk /rw/home | **Yes** |
| `/usr/local` | Bind-mount from private disk /rw/usrlocal | **Yes** |
| `/rw/config/*` | Private disk directly | **Yes** |
| Custom bind-dirs entries | Copied + bind-mounted from private disk | **Yes** |
| `/tmp`, swap, etc. | Ephemeral | **No** |

### Template Update Flow

1. `qvm template start alpine` — boots with root.qcow2 read-write
2. User runs `apk update && apk upgrade` inside the template
3. `qvm template stop alpine` — shuts down, changes saved to root.qcow2
4. Next `qvm appvm start work` — AppVM boots from the updated root.qcow2
5. AppVM's /home and /rw are untouched — only the OS layer changed

### Key Design Decisions

1. **Hybrid approach**: AppVMs use `snapshot=on` (simplest, auto-cleanup). Template uses explicit qcow2 overlays backed by the current head — this way both hold only **read locks** on the shared base, allowing concurrent operation. The overlay chain is flattened when convenient.

2. **No libvirt dependency**: Direct QEMU invocation via subprocess. Keeps it simple and portable.

3. **Guest-side init script baked into template**: The template must contain the `/etc/init.d/qvm-appvm` script. This is installed during template creation. It's the only "magic" inside the guest.

4. **Alpine Linux**: Minimal footprint (~130MB), fast boot, OpenRC (simple init scripts), apk package manager.

5. **Networking**: User-mode networking only (`-netdev user`). No root required. Outbound works natively, inbound via `--port` forwarding (e.g., `--port 2222:22`).

6. **Display**: Default to `-nographic` (serial console in terminal). Support `--display` flag to get a QEMU graphical window (SDL/GTK).

### Automated Template Creation (`qvm template create alpine`)

The entire process is hands-free. Python drives QEMU's serial console via `pexpect` to automate the Alpine installer.

**Phase 1 — Setup:**
```
1. ISO is provided by the user: qvm template create alpine --iso /path/to/alpine-virt.iso
2. Create root.qcow2 (2G, qcow2 format) via qemu-img
```

**Phase 2 — Install Alpine (pexpect over serial console):**
```
1. Boot QEMU with:
   - ISO as CDROM
   - root.qcow2 as primary disk
   - -nographic (serial console on stdio)
   - user-mode networking

2. pexpect automation sequence:
   a. Wait for login prompt → send "root"
   b. Wait for shell prompt →
   c. Write answerfile to /tmp/answerfile:
      KEYMAPOPTS="none"
      HOSTNAMEOPTS="alpine"
      INTERFACESOPTS="auto lo
      iface lo inet loopback
      auto eth0
      iface eth0 inet dhcp"
      DNSOPTS="-d local 8.8.8.8"
      TIMEZONEOPTS="UTC"
      PROXYOPTS="none"
      APKREPOSOPTS="-1 -c"     # first mirror + community repo
      SSHDOPTS="openssh"
      NTPOPTS="busybox"
      DISKOPTS="-m sys /dev/vda"
   d. Run: ERASE_DISKS=/dev/vda setup-alpine -f /tmp/answerfile
   e. Wait for install to complete (watch for "Installation is complete" or shell prompt return)
   f. poweroff
```

**Phase 3 — Inject guest init script (second boot):**
```
1. Boot QEMU from installed root.qcow2 (no ISO), serial console
2. pexpect automation:
   a. Login as root
   b. Write /etc/init.d/qvm-appvm (the OpenRC init script — see below)
   c. chmod +x /etc/init.d/qvm-appvm
   d. rc-update add qvm-appvm boot
   e. Install any extra packages: apk add e2fsprogs  (for mkfs.ext4 on first appvm boot)
   f. Set root password or configure SSH key (optional)
   g. poweroff
```

After this, `root.qcow2` is a ready-to-use template. The whole process takes ~2 minutes.

**The answerfile writes to /dev/vda using `-m sys`** which creates a standard partition layout:
- /dev/vda1 = /boot
- /dev/vda2 = swap
- /dev/vda3 = / (root filesystem, ext4)

### Guest Init Script (`/etc/init.d/qvm-appvm`)

OpenRC init script baked into the template. Runs at boot, detects if it's an AppVM:

```sh
#!/sbin/openrc-run
description="QVM AppVM setup"
depend() {
    need localmount
    before networking
}
start() {
    # Detect private disk
    [ -b /dev/vdb ] || return 0   # Not an AppVM, skip

    ebegin "Setting up AppVM private storage"

    # First boot: format the private disk
    if ! blkid /dev/vdb | grep -q ext4; then
        mkfs.ext4 -q -L private /dev/vdb
    fi

    # Mount private disk
    mkdir -p /rw
    mount /dev/vdb /rw

    # Create directory structure on first boot
    mkdir -p /rw/home /rw/usrlocal /rw/config /rw/bind-dirs

    # Bind-mount persistent directories
    mount --bind /rw/home /home
    mount --bind /rw/usrlocal /usr/local

    # Process bind-dirs config
    if [ -f /rw/config/bind-dirs.conf ]; then
        while read -r dir; do
            [ -z "$dir" ] && continue
            [ "${dir#\#}" != "$dir" ] && continue  # skip comments
            bdir="/rw/bind-dirs${dir}"
            if [ ! -e "$bdir" ]; then
                mkdir -p "$(dirname "$bdir")"
                cp -a "$dir" "$bdir" 2>/dev/null || mkdir -p "$bdir"
            fi
            mount --bind "$bdir" "$dir"
        done < /rw/config/bind-dirs.conf
    fi

    # Run user startup script
    [ -x /rw/config/rc.local ] && /rw/config/rc.local

    eend 0
}
```

### Components to Build

All in a single `qvm` Python file:

1. **CLI layer** — argparse with subcommands (template/appvm × create/start/stop/list)
2. **Template creation** — ISO download + pexpect-driven automated install + init script injection
3. **AppVM creation** — Create private.qcow2 via qemu-img, write metadata.json
4. **VM lifecycle** — Start QEMU processes, track via PID files in $XDG_RUNTIME_DIR/qvm/, stop via QEMU monitor or SIGTERM
5. **pexpect helpers** — Reusable functions for serial console automation (wait for prompt, send command, etc.)

### Dependencies

- Python 3.8+
- `pexpect` (pip install pexpect) — for serial console automation
- `qemu-system-x86_64` and `qemu-img` — must be installed on host
- No libvirt, no root required (user-mode networking)

### Verification

1. `qvm template create alpine` — should download ISO, install, inject script, all automatically
2. `qvm template start alpine` — should boot to a login prompt (serial console)
3. `qvm appvm create work --template alpine` — should create private.qcow2
4. `qvm appvm start work` — should boot, show /home mounted from private disk
5. Create a file in /home, reboot → file persists
6. Install a package (apk add something), reboot → package is gone (root is ephemeral)
7. Start two appvms simultaneously from the same template → both work
