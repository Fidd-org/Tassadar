# pxc_podman

Podman adapter, called through `pxc_container`. Installs rootful Podman >=4.9
on Ubuntu 24.04 amd64 and pulls the shared digest-pinned PXC image. An existing
/usr/bin/runc (including Docker CE's containerd.io bundle) is reused; Ubuntu's
runc package is installed only if the binary is absent. APT refuses removals
rather than replacing conflicting Docker packages.
`configure.yml` renders separate normal/bootstrap Quadlets without starting PXC.
Only normal startup has an Install target; bootstrap never starts on boot.

Shared image/runtime probes, identities, configuration, startup scripts and SQL
transport live in `pxc_container`. Use `playbooks/pxc/pxc-container-prepare.yml`
for preparation without database data or services, not this adapter directly.

The OCI runtime is explicitly runc: Ubuntu crun/AppArmor can block MySQL's own
shutdown signals under no-new-privileges. AppArmor stays enforcing, capabilities
stay dropped. The shared signal probe must pass before touching data.

Podman 4.9 requires `Mount=type=tmpfs,...,U=true` for a UID/GID 1001 private log
directory; U is never applied to the data volume. A 120-second graceful stop
precedes Quadlet force-remove cleanup; systemd allows 180 seconds for shutdown.
Runtime preparation and confined probes passed on Ubuntu VMs with Docker.io
already installed, leaving Docker package versions and the daemon unchanged.
The full refactored Podman/Quadlet cluster passed fresh deployment, outage writes
and recovery, full recovery with monitoring, crash restart, VM reboot and healthy
repeat-deploy checks on Ubuntu 24.04 VMs. Kernel capability sets stayed zero,
NoNewPrivs and AppArmor remained enabled, and container IDs stayed unchanged on
healthy repeat deploy. Local native Podman cluster checks also passed in WSL;
that local kernel has no enforcing AppArmor. Marketplace Docker CE/containerd.io
coexistence and replacement of a VM with a new IP remain unverified.
