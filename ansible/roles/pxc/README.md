# pxc

Prepares a validated fresh node or one recovery target with the selected rootful
Docker or Podman engine, a digest-pinned PXC image, dedicated ext4 storage and
engine-specific systemd units. It does not
start MySQL. See `../../README.md` for the deployment and recovery sequence.

Storage checks and the empty DigitalOcean automount handover are shared with
the earlier installation path. Existing native installations, UID/GID conflicts,
unknown mounts and nonempty data with another owner are rejected. Only an
inspected empty volume root can acquire UID/GID 1001. No recursive chown or
automatic native data conversion is performed.

`native.yml`, `download-release.yml`, the old configuration template and native
package tests are retained during migration, but are not used by normal deploy.
They are not an automatic rollback path for a containerized data directory.
