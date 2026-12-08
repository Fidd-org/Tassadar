# pxc_docker

Docker adapter, called through `pxc_container`. Uses existing /usr/bin/docker
without replacing Docker CE/Marketplace packages; installs Ubuntu docker.io only
if absent. Starts/enables docker.service without changing daemon.json. Requires
Docker >=24, rootful Linux amd64 and no user namespace remapping. All CLI calls
pin unix:///var/run/docker.sock, including SQL transport; no TCP API is exposed.

The common preparation validates the same pinned image and data-free probes as
Podman. `configure.yml` installs ordinary pxc.service and pxc-bootstrap.service;
only normal startup is enabled. It is wanted by both multi-user.target and
docker.service: a Docker stop/start pulls normal PXC back in. Bootstrap is never
wanted by Docker. Missing Docker startup links on already enabled installations
are repaired with systemctl reenable, without --now or a MySQL restart. Explicit
PXC maintenance stops remain stopped while Docker stays active.
Systemd owns restart policy, Docker uses --restart=no. Mount identity, bootstrap
authorization, cluster-ready marker,
UID/GID 1001, host networking, read-only rootfs, dropped capabilities,
no-new-privileges and the 120-second stop grace match the Podman path.

The lifecycle helper removes only a stopped container with the managed label;
it refuses a running or unrelated container and never force-removes one.
Data is an explicit host bind mount. `rm --volumes` cleans only anonymous image
volumes, never the mounted DigitalOcean volume. Log/tmp directories are tmpfs.
No database passwords are embedded in units, images or argv.

Verified on fresh Ubuntu 24.04 VMs: three-node bootstrap and replication,
unprivileged restricted runtime, writes during an outage and node recovery,
full recovery with monitoring, crash restart, and VM reboot/rejoin.
The VM image was ordinary Ubuntu; Ansible installed Ubuntu docker.io before
PXC deployment. Marketplace Docker CE images and an isolated Docker daemon
restart were not tested. A Docker-preinstalled VM image is optional; adding
the selector did not change the OpenTofu image.

To check the dependency lifecycle locally without touching a Docker daemon:

```bash
ANSIBLE_CONFIG=ansible/ansible.cfg ansible-playbook -i localhost, ansible/tests/pxc-docker-systemd.yml
```

This manual regression needs a running user systemd manager. It renders the
production units, adapts only fixture names/marker paths/network/mount prerequisites,
and replaces process commands with sleep stubs. It checks stop/start, restart,
upgrade enablement, bootstrap conditions and maintenance stops, then removes all
owned units. It is not a real Docker/PXC VM or package-upgrade test. The manual
regression is not part of the automatic Validate code workflow.
