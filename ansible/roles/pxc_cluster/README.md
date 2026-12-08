# pxc_cluster

Runs only after all three nodes were classified fresh by `pxc_preflight`:

1. Writes a one-use root initialization statement under `/run` and starts
   `pxc-bootstrap.service` on `pxc-1` with explicit volatile authorization.
2. Requires a one-node Primary/Synced cluster; removes the credential and
   authorization on success or failure. Failed initialization is stopped.
3. Transfers TLS files and joins `pxc-2`, then `pxc-3` through `pxc.service`.
4. Switches `pxc-1` to `pxc.service` with two healthy survivors, then waits for
   three synced members again. Normal startup recovers a position and joins;
   it never bootstraps. Normal startup is enabled at boot by Quadlet for Podman
   or a persistent systemd unit for Docker.

The complete playbook runs shared health and write/read verification afterwards.
Healthy clusters skip this role. Partial initialization and full-cluster outage
require diagnosis; the role never chooses a bootstrap node for existing data.
