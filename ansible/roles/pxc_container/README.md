# pxc_container

Shared PXC container preparation, called by `pxc` after fresh-deploy or
single-node recovery authorization. `main.yml` validates the platform, engine,
existing service metadata and native-installation absence, dispatches to
`pxc_podman` or `pxc_docker`, then checks image metadata, server version, private
tmpfs ownership and confined self-signalling without database mounts.

`configure.yml` runs only after storage validation. It creates matching UID/GID
1001, owns only an inspected empty volume root, installs common startup/config
and the selected engine's SQL wrapper, records the engine, and delegates service
rendering. No container or MySQL service is started here. No recursive chown,
native-data conversion or in-place engine switch is supported.

The normal entrypoint recovers a Galera position and joins; it never creates a
Primary component. Fresh bootstrap needs an explicit volatile authorization and
one-use SQL file under /run. The vendor entrypoint is bypassed because it traces
commands and constructs password arguments. SQL transport forwards MYSQL_PWD by
name only, supports stdin, and never writes a password to a unit or wrapper.

`pxc_container_engine` defaults to podman; environment PXC_CONTAINER_ENGINE or
Ansible inventory/-e selects docker. Keep the same choice for every operation.
Both backends passed fresh deployment, outage recovery, full recovery with
monitoring, crash restart, VM reboot and healthy repeat-deploy checks on fresh
Ubuntu 24.04 VMs. The Podman run also verified post-reboot metrics without
reinstalling or restarting monitoring services. Runtime preparation alongside
Docker was checked separately. Marketplace Docker CE images and VM replacement
with a new IP were not used in these runs.
