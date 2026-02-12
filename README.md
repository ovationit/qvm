# qvm

Qubes-style Template/AppVM manager for QEMU/KVM. Run isolated VMs with shared base templates, copy-on-write overlays, and disposable instances.

## Requirements

- Python 3.10+
- QEMU/KVM (`qemu-system-x86_64`, `qemu-img`)
- `genisoimage` (for template creation)
- `ssh`, `scp`, `sftp`

## Usage

```
qvm template create <name>        # Create template from Debian cloud image
qvm template start <name>         # Boot template for editing
qvm template stop <name>          # Stop template VM
qvm template commit <name>        # Save template changes
qvm template discard <name>       # Discard template changes

qvm appvm create <name> --template <tpl>   # Create persistent AppVM
qvm appvm start <name> [--display] [--share DIR[:TAG]] [--port H:G]
qvm appvm stop <name>

qvm dispvm start <template>       # Launch disposable VM (destroyed on stop)
qvm dispvm stop <name>

qvm ssh <name>                    # SSH into running VM
qvm scp <name> <src> <dst>        # Copy files (use :path for VM side)
qvm send <name> <path>            # Send file/dir to VM ~/incoming/
qvm console <name>                # Attach serial console
qvm status                        # Show all VMs
qvm stop-all                      # Stop everything
```

## Concepts

- **Templates** are base images with overlay chains. Edit via `start`/`stop`/`commit`.
- **AppVMs** use a template root (read-only, snapshot mode) plus a persistent private disk mounted at `/rw`.
- **DispVMs** are ephemeral AppVMs — private disk is deleted on stop.
- **9p shares** mount host directories into the guest at `/mnt/<tag>`.
