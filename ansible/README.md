# Ansible playbooks

- [connectivity/](playbooks/connectivity/) generates inventory and checks SSH and private ICMP connectivity.
- [security/](playbooks/security/) installs and verifies Fail2ban on the bastion only.
- [monitoring/](playbooks/monitoring/) installs and verifies Node Exporter, Prometheus and Grafana.
- [pxc/](playbooks/pxc/) deploys and verifies PXC and contains the recovery playbooks.

## Controller inventory

Before deployment, verification, or recovery, initialize the OpenTofu backend
and run from `ansible/`:

```bash
ansible-playbook -i localhost, playbooks/connectivity/prepare-inventory.yml \
  -e inventory_ssh_private_key_path="$HOME/.ssh/id_tassadar" \
  -e inventory_known_hosts_path="$HOME/.ssh/known_hosts"
```

The local-only playbook reads selected outputs from state and creates
`inventory.yml` and `.generated/ssh_config` for this controller. It does not
run plan/apply. Supply a private key with mode 0600 (or stricter) and verified
known_hosts entries for `[bastion-public-ip]:797` (or its configured port) and
all managed private IPs on port 22.
SSH checks host keys on both hops and keeps private keys on the controller.

Both hops use the `ansible` account created by OpenTofu cloud-init. Remote service
playbooks escalate with `become: true`; direct root SSH is disabled. The current
account has `NOPASSWD:ALL` sudo for provisioning, not a restricted command list.
Temporary modules and SSH control sockets use the current user's `~/.ansible/`
directories rather than shared fixed paths in `/tmp`.

Existing root-only VMs are not migrated by generating a new inventory. Changing
Droplet user data requires VM replacement; review the infrastructure plan and
preserve the PXC data volumes. Do not bypass this by enabling root SSH fallback.

The local default is inventory_host_key_checking=yes with pinned keys.
CI explicitly sets inventory_host_key_checking=accept-new and uses a fresh,
empty controller file; SSH learns the first key automatically. Changed keys
are rejected while that file exists. Trust does not persist across runners.
There is no ANSIBLE_KNOWN_HOSTS GitHub Secret. For the same local policy,
supply -e inventory_host_key_checking=accept-new and an existing writable
known_hosts file; its entries remain usable between local runs.
Only yes and accept-new are allowed; unchecked no/off modes are rejected.

Required outputs are `bastion_public_ip`, `bastion_private_ip`, `bastion_ssh_port`,
`pxc_private_ips`, `flowerca_private_ip`, and `monitoring_private_ips`. Apply the monitoring
infrastructure before regenerating inventory from an older state. The
monitoring map must contain exactly `prometheus-1` and `grafana-1`; verified
host keys are required for both private IPs. The resulting groups are
`prometheus` and `grafana` under `monitoring`. Both use the same
ProxyJump configuration as PXC. Node Exporter, Prometheus and Grafana playbooks are
covered in [monitoring.md](monitoring.md).

The bastion's port is read from state, never guessed or inherited from a runner
Variable. Missing/invalid port outputs stop preparation; apply current infrastructure
first. Both `tassadar-bastion` and its public IP use that port; internal addresses
use port 22. For a direct login with the generated configuration:

```bash
ssh -F .generated/ssh_config tassadar-bastion
```

Bastion cloud-init sets its SSH port and key-only policy, limits unauthenticated
connections, resets Ubuntu 24.04 `ssh.socket` listeners, validates `sshd`, reloads
systemd and restarts the socket and service. Connectivity checks the real server
port, effective policy/limits and absence of a TCP listener on 22 on the bastion.
Each generated host also has `tassadar_private_ip` from the state outputs;
the bastion keeps its public `ansible_host` for SSH and a separate private address
for ICMP and metrics.
Changing cloud-init/port can replace the bastion VM; inspect the plan. This is
fresh-VM configuration, not an in-place migration of an existing bastion.

Run this before each Ansible operation on a fresh GitHub runner, and again
after a Droplet replacement and verification of the replacement's host key.
An empty or invalid state cannot supply inventory. See the root
[configuration instructions](../README.md#configuration) for backend credentials.
After switching from the formerly hard-coded AWS profile, select a local
profile with `AWS_PROFILE=tassadar-spaces` and run `tofu init -reconfigure`;
CI can instead use standard AWS environment credentials.

The former Terraform-generated `inventory.ini` is no longer selected by
default. On the next approved apply, a `removed` block forgets the old
`local_file.ansible_inventory` state entry without deleting the old local file.
The default inventory is now `inventory.yml`.

# Connectivity check

After preparing the complete inventory, run:

```bash
ansible-playbook playbooks/connectivity/check-connectivity.yml
```

It requires all seven expected hosts and role groups, waits for SSH/Python
(up to 300 seconds per host), then verifies Ansible ping, the `ansible` login,
noninteractive sudo and the key-only SSH/root-login policy on every VM, including
`Match` rules for `ansible` and `root` at the actual connection addresses.
The `icmp_diagnostics` role then requires valid, distinct private IPv4 addresses
and checks every other VM from each host using `/usr/bin/ping` (`iputils-ping`,
part of the standard Ubuntu minimal packages). It sends one IPv4 echo request
per direction with a 2-second response timeout, a 3-second deadline and bounded
retries on failure. Each command binds its private source address with `-I`;
targets also come only from private inventory addresses. Seven VMs produce 42
directed probes; missing/public/duplicate addresses and failed probes stop the
check before success is recorded. Ansible's own ping only tests SSH/Python.

The firewall accepts ICMP from the managed role tags, which match public and
private interfaces. Outbound ICMP uses the same peer tags; the probes verify only
private-address paths. Initiating ICMP to arbitrary external addresses is not
permitted by these rules. External network-error/MTU handling and real
DigitalOcean packet filtering still need a live check after apply.

Empty/partial inventory, partial host selection, unavailable SSH, missing Python
or invalid sudo/SSH policy fail the check. No services or packages are installed.
GitHub Actions exposes the same check operation with controller-only temporary
keys and inventory; the current CI version is pinned in requirements.txt.
Infrastructure apply runs the same check before mandatory monitoring deployment.
Manage PXC instead checks SSH/Python only on the three PXC nodes through the
bastion; it does not require the monitoring VMs to be reachable.
A separate check run is optional diagnostics. The local-only
check-monitoring-credentials.yml reuses Grafana password validation before
cloud changes. See [monitoring deployment](monitoring.md#github-deployment).
Local fixtures validate inventory/Ansible behaviour, not real SSH reachability.

# PXC from GitHub

Run Manage infrastructure / apply first for resources and monitoring, then
Manage PXC / deploy for the database. Manage PXC / verify checks an existing
cluster, including test writes to `tassadar_health.replication_probe`. Deploy always includes
verification. With test_recovery enabled (off by default), a successful fresh
deploy also randomly selects one of the three nodes and runs pxc-test-recovery.yml:
it stops MySQL, checks writes through both survivors, recovers the node and
verifies the test records on all three nodes. A failed test fails the deploy.
A repeated deploy classified as healthy skips the outage test, even if enabled.
Both operations run tofu init for the existing S3 backend and prepare-inventory.yml
from named outputs, then connect through the bastion. They never run infrastructure
plan/apply/destroy, nor install/reconfigure monitoring. Spaces credentials, SSH
identity/public-key Variable and PXC_ROOT_PASSWORD are required; DigitalOcean
API and Grafana credentials are not passed. Empty/missing outputs fail before
remote actions. Both workflows share concurrency group tassadar-production.
Manage PXC also provides manual recover and test-recovery operations for an explicitly selected node.

# playbooks/pxc/pxc.yml

This playbook installs and configures a three-node Percona XtraDB Cluster. It
expects the inventory group `pxc` to contain exactly `pxc-1`, `pxc-2`, and
`pxc-3`.

The complete playbook validates inputs, probes all nodes, installs/bootstrap
only for three empty new volumes, then runs shared health/replication checks.
A healthy existing cluster skips installation and bootstrap. Mixed, stopped,
wrong-password or ambiguous states fail before package/service changes.

`pxc_preflight` checks the expected ext4 block devices and mount identity.
Unmounted clean filesystems are inspected through temporary `ro,noload`
mounts, then unmounted before their temporary directories are removed.
Existing data and nonempty `lost+found` are never classified as fresh.
Partial or full-cluster recovery is a separate operation.


## Role `pxc`

The preparation role uses rootful Podman or Docker on Ubuntu 24.04 amd64. Set
`pxc_container_engine: podman` (default) or `docker` in inventory/group variables,
or use `-e pxc_container_engine=docker` for local commands. For GitHub Actions,
set the repository variable `PXC_CONTAINER_ENGINE` once for all PXC operations.
Use the same selection for deploy, verify, monitoring and recovery.

`pxc_container` shares image checks, startup scripts, configuration and SQL
transport. `pxc_podman` installs Podman/runc and renders Quadlet definitions;
`pxc_docker` uses an existing `/usr/bin/docker` installation (including a Docker
VM image), or installs Ubuntu's `docker.io` if absent, and renders ordinary
systemd units. Existing Docker packages and daemon settings are not replaced.
Docker 24+ must use the local rootful daemon without UID remapping. Neither
backend adds users to the Docker group or exposes a Docker TCP API.

Preparation pulls the same pinned PXC 8.0.46-38.1 image, checks metadata and
runtime probes, prepares the dedicated ext4 volume, and leaves MySQL stopped.
`playbooks/pxc/pxc-container-prepare.yml` performs only the runtime/image checks,
without mounting data or creating PXC services. The image digest and version
are in `pxc_config/defaults/main.yml`.

The selected engine is recorded in `/etc/tassadar/pxc/container-engine`.
Conflicting engine definitions, an invalid marker, or an attempted engine switch
stop deployment/recovery before changing services. Existing Podman Quadlets are
recognized even without this marker. This option is for new deployments and
same-engine VM recovery; it does not migrate an installed database between engines.
Podman's `pxc_podman_runtime: runc` selects the OCI runtime, not Docker vs Podman.
The database runs as UID/GID 1001 with a read-only container root filesystem,
no capabilities and `no-new-privileges`. Host networking retains the existing
Galera firewall rules; MySQL binds loopback and the node's private address.

Data remains at `/var/lib/mysql` on the DigitalOcean volume. Only an inspected
empty volume root can be assigned UID/GID 1001; existing data is never recursively
chowned. Native MySQL binaries or conflicting UID/GID accounts stop preparation.
There is no automatic conversion of native data. A host-side pre-start guard
requires the expected block device, whole writable mount and UID/GID 1001.

Configuration is `/etc/tassadar/pxc/my.cnf`. `pxc.service` joins/restarts;
`pxc-bootstrap.service` is reserved for explicit fresh-cluster initialization.
Normal startup uses a durable authorization marker and recovers the Galera
position. Bootstrap requires a separate volatile marker and an empty datadir;
it is never enabled at boot and never automatically restarted.

The vendor entrypoint is bypassed because it enables shell tracing and builds
password arguments. The one-use initialization SQL file lives under `/run`,
mode 0400 for UID 1001, and is removed after bootstrap (also on failure).
Neither container definition contains a password. The host SQL wrapper
`/usr/local/bin/tassadar-pxc-mysql` forwards `MYSQL_PWD` by environment name
and runs the image's client with stdin support. MySQL Exporter continues to
use the shared `/run/mysqld/mysqld.sock` on the host.

DigitalOcean may initially mount an empty volume at `/mnt/pxc_N_data`.
Preflight inspects that known location without changing it. Only after all
three nodes qualify as fresh does installation recheck emptiness and disable
that volume's provider mount unit, then mount it at `/var/lib/mysql` through
fstab. Unknown mounts, existing data or competing fstab entries stop deployment.
The provider unit is retained disabled; the volume is not reformatted.

No database data is copied to or stored in the container image. Configuration
uses the cluster name and `gcomm://` addresses generated from the private
`ansible_host` values of all three PXC hosts.

## Role `pxc_cluster`

The cluster role orchestrates the nodes in a strict order:

1. Starts `pxc-bootstrap.service` only on `pxc-1`.
2. Waits until `pxc-1` reports a one-node `Primary` cluster in the `Synced`
   state with `wsrep_connected=ON` and `wsrep_ready=ON`.
3. Reads the default PXC TLS files from `pxc-1` and copies them to each joining
   node.
4. Starts regular `pxc.service` on `pxc-2` and verifies a healthy two-node cluster.
5. Starts regular `pxc.service` on `pxc-3` and verifies a healthy three-node
   cluster.
6. Switches `pxc-1` to its normal join/restart service while both survivors are healthy.
The final play uses the shared `pxc_verify` role to check health, a common
cluster UUID, and write/read replication across all three nodes.

The orchestration tasks use `run_once` with `delegate_to`. Ansible still opens
each SSH connection from the local control machine through the bastion; the PXC
nodes do not connect to each other over SSH.

## Variables

Shared defaults are defined in `roles/pxc_config/defaults/main.yml` and loaded
explicitly by each PXC playbook. Inventory/group_vars/host_vars and extra-vars
can override them; play-level vars_files no longer overwrite node settings.
Cluster variables include:

- `pxc_container_engine` selects `podman` or `docker` before initial deployment;
- `pxc_container_image` and `pxc_container_expected_version` select the reviewed container image;
- `pxc_cluster_name` sets the wsrep cluster name;
- `pxc_provider` points to the Galera provider library;
- `pxc_sst_method` selects the state snapshot transfer method;
- `pxc_mysql_datadir` points to the MySQL data directory;
- `pxc_data_device` and `pxc_data_filesystem` control the dedicated
  data-disk mount;
- `pxc_tls_files` and `pxc_tls_private_files` describe the TLS files copied
  from the bootstrap node;
- `pxc_cluster_address` is generated from all PXC private IP addresses;
- `pxc_root_password` resolves the protected runtime password or local override.

CI sets `PXC_ROOT_PASSWORD` only for credential validation, deployment and
verification, with `pxc_require_runtime_password=true`. This requires at
least 20 characters and never generates a fallback password file. It is not
passed in argv or stored in inventory/state. No password reset is performed.

PXC passwords must not contain single quotes or backslashes, which the
one-use SQL initializer does not escape. Validation fails before
cloud changes in CI and before initialization or recovery.

Local runs accept `PXC_ROOT_PASSWORD` or `pxc_root_password_override` from
protected Ansible variables. Without either, the existing local password file
is reused/generated; overrides do not evaluate that lookup. Local passwords
retain the existing 12-character minimum. Credentials must have no CR/LF or
leading/trailing whitespace. Playbooks explicitly load shared PXC variables
even when inventory is outside the repository.


## Tags and verification

Use the complete playbook for deployment. For a healthy running cluster:

```bash
ansible-playbook playbooks/pxc/pxc.yml --tags verify
# Or:
ansible-playbook playbooks/pxc/pxc-verify.yml
```

Partial `install`/`cluster` runs, `--skip-tags`, `--limit` and
`--check` are rejected by deployment preflight. They could bypass the
classification or verification needed for safe deployment. The standalone
verification playbook checks credentials/host selection and shared SQL checks.

The verifier checks the marker and structure of `tassadar_health.replication_probe`
before writing and removes only its own run's records.
It does not test database recovery or automatically restart an unhealthy cluster.
After an interrupted initial install/bootstrap, inspect the state before choosing
a recovery procedure; this version does not auto-resume a partial bootstrap.

## Recover one PXC node

Use the dedicated recovery playbook only when exactly one PXC node is down and
the other two nodes form a healthy two-node Primary component. The complete
playbook also restores monitoring after the join: Node Exporter on the target,
MySQL Exporter on PXC, refreshed host/MySQL targets in Prometheus and the current
PXC dashboard. Supply PXC_ROOT_PASSWORD, MYSQL_EXPORTER_PASSWORD and
GRAFANA_ADMIN_PASSWORD, and include the monitoring hosts in inventory.
Inventory/credential format checks run on the controller before recovery changes;
failed input validation stops subsequent plays.

```bash
ansible-playbook playbooks/pxc/pxc-recover-node.yml \
  -e pxc_recovery_node=pxc-3 \
  -e pxc_recovery_allow_sst=true
```

Optionally select either healthy survivor as the TLS source:

```bash
ansible-playbook playbooks/pxc/pxc-recover-node.yml \
  -e pxc_recovery_node=pxc-3 \
  -e pxc_recovery_donor=pxc-2 \
  -e pxc_recovery_allow_sst=true
```

The explicit SST acknowledgement is required because a joining node may need
a full State Snapshot Transfer, which replaces its local MySQL data. The role
uses IST automatically when Galera can obtain all missing writes from a
survivor's cache.

The recovery node must already be reachable over SSH. If the Droplet itself is
lost, use OpenTofu first to replace that Droplet, reattach its data volume, and
regenerate `inventory.yml`. Do not use this playbook for a full-cluster outage;
that procedure must select a safe bootstrap node from Galera recovery state.

Ordinary infrastructure plan/apply rejects changes to existing PXC VMs and
attachments. The direct commands below are manual maintenance and bypass that
workflow guard; an automated replacement workflow is not implemented yet.
Proceed only when both survivors are Primary and Synced. Replace one node,
complete recovery and monitoring verification, then consider another node.

For this single-node maintenance, inspect the replacement plan before applying it:

```bash
cd ../tofu
tofu plan -replace='digitalocean_droplet.pxc["pxc-3"]'
tofu apply -replace='digitalocean_droplet.pxc["pxc-3"]'
```

The plan must replace the selected Droplet and its attachment without replacing
the corresponding `digitalocean_volume.pxc_data` resource. After apply,
verify the replacement host key, return to `ansible/`, prepare inventory,
and run the recovery playbook with the same node name.

Project-level run commands, connectivity checks, and basic MySQL commands are
documented in the root `README.md`.

## Recovery verification

Recovery checks TCP port 4567 on both survivors from the target node before
preparing it, and runs the shared `pxc_verify` health and write/read checks after
joining. The TCP check does not cover reverse traffic, UDP, or the SST/IST ports;
those transfers are validated by the real synchronization step. Shared
verification isolates its writes in `tassadar_health.replication_probe` by run UUID.
The complete recovery playbook then verifies monitoring with targets regenerated
from inventory; it does not finish successfully if exporter/Prometheus/dashboard
verification fails. The pxc_recover_node role alone remains responsible for DB
recovery, as used by the outage test on an already installed cluster.

## Test a node outage and recovery

On an already installed, healthy, dedicated test cluster, run from `ansible/`:

```bash
ansible-playbook playbooks/pxc/pxc-test-recovery.yml \
  -e pxc_recovery_node=pxc-3 \
  -e pxc_test_allow_node_stop=true \
  -e pxc_recovery_allow_sst=true
```

This test deliberately stops MySQL on the selected node. It requires explicit
acknowledgement before any database writes or service changes. It:

1. verifies the original three-node cluster;
2. writes a unique baseline record from the selected node and verifies it on
   both survivors;
3. stops both possible MySQL services on that node;
4. waits for a healthy two-node component, writes one record on each survivor,
   and verifies both writes while the selected node is still down;
5. invokes the production recovery role's preflight and orchestration;
6. verifies the baseline and outage records on every node, including the
   recovered node.

The test creates its own `percona.recovery_probe`, separate from `tassadar_health.replication_probe`, so
recovery's ordinary replication check cannot erase the outage evidence. Records
are isolated by a random run ID. Final verification attempts to delete only
that run's records, including when the final read check fails. Earlier failures
can leave those test records in place for diagnosis.

An `always` block attempts recovery even if the outage write/read check fails.
If recovery itself fails its safety or connectivity checks, fix that problem
and run `pxc-recover-node.yml` manually; the test cannot guarantee restoration
through a network failure. Do not interrupt the test while the node is down.
Run one such test at a time.

The test reuses the production recovery role on an already prepared node; it
does not exercise the recovery playbook's package installation or disk mount
step. It simulates MySQL unavailability with a controlled service stop, not a
hard crash, network partition, or Droplet loss. It does not force IST or SST;
coverage of both transfer paths requires separate real-cluster runs.

## Automation

Deployment and recovery automatically run the shared `pxc_verify` health and
replication checks. No separate local test command is required.

Manage PXC / deploy runs `pxc-test-recovery.yml` after a successful fresh
deployment only when **test_recovery** is enabled (off by default). This checkbox
authorizes the test on one randomly selected PXC node, including a MySQL stop
and possible SST. The selected node is recorded before the test in the workflow
log and Summary, including when the test fails. The manual recovery checkboxes
are not needed for this fresh-deployment test. Repeat deploys of a healthy
cluster skip it even when enabled. The workflow Summary reports the requested
option and test outcome separately from installation; an unchecked test is
skipped and does not affect deploy success.
If the fresh-deployment test fails, inspect the cluster and rerun test-recovery
explicitly: a later deploy of a healthy cluster does not repeat the outage test.

The workflow job limit is 180 minutes. It records a deadline at job startup,
with five minutes reserved for final reporting, and checks for at least 75
minutes remaining before either recovery invocation. An exhausted budget fails
before this operation stops MySQL. This avoids consuming recovery time in a
slow deploy; cancellation or runner failure still requires manual inspection.

Running `playbooks/pxc/pxc.yml` directly does not trigger the outage test.
The standalone test and its acknowledgement flags remain available for later
checks on a dedicated test cluster.

Automatic validation runs `tests/pxc-container.yml`: positive/negative cases
exercise the production classifier, both inspection formats, engine-switch
guards and pinned-image checks with synthetic results. It does not
exercise block devices, SSH or the container engine. Negative cases such as missing
replica rows, Non-Primary status, and unreachable Galera ports are enforced by
the Ansible tasks but are not covered by separate automated regression tests.

## Recovery from GitHub Actions

In **Manage PXC**, choose **recover** to rejoin one unavailable member, or
**test-recovery** to stop MySQL on one node and test writes during its outage.
Select **recovery_node** and acknowledge **allow_sst**. The test also requires
**allow_node_stop** and is intended for a dedicated test cluster.

The test first verifies all three nodes, writes a baseline, stops the selected
MySQL service, writes through both survivors and runs the recovery role.
It then requires all three nodes to read the baseline and outage records.
The role checks that both survivors are ready, synced members of the same
two-node Primary component before it changes the target.

## Retained native package-security regression

From `ansible/`, with the pinned Ansible version installed:

```bash
sudo "$(command -v ansible-playbook)" -i localhost, tests/pxc-release.yml
```

The retired native installer and these tests are retained during migration;
the normal deploy path does not invoke them. This uses local root privileges to test ownership checks on isolated temporary
text files. It installs no packages, connects to no cloud hosts, and removes its
fixtures afterwards. Cases cover a valid download, unchanged repeat, corrupt
cache repair, an installation path outside the cache, checksum mismatch,
attacker-owned files and package/cache symlinks or writable directories. Negative
cases must fail at the expected guard with the expected reason; an unrelated
download error must fail the test instead of counting as checksum protection.

## Bastion SSH protection

After preparing inventory, run `ansible-playbook playbooks/security/bastion.yml`.
The default GitHub infrastructure apply runs it before checking connectivity to
all VMs and before monitoring. This play waits only for the bastion and its
cloud-init; an unreachable internal VM does not prevent this preceding protection
step. A resources-only apply skips it, as it skips all Ansible.
The role refuses installation on another host, uses the bastion port from
inventory, requires the current bastion `LogLevel VERBOSE` logging policy and
installs `fail2ban`, `python3-systemd` (journal reader) and `nftables`.
Configuration is tested before service start/reload; runtime thresholds, action
port and journal backend are verified. Reload does not request unbanning.

The standard SSH jail recognizes failed public-key log events too: 5 recognized
events within 600 seconds trigger a 900-second ban. OpenSSH may omit individual
key failures for invalid users; events are not a count of all offered keys.
The `sshd-maxauth` jail therefore also bans on one `maximum authentication
attempts exceeded` event (`MaxAuthTries 3`). Both bans affect only the configured
SSH TCP port and use independent nftables sets.
The explicit ignore list contains only loopback; `ignoreself` also exempts the
bastion itself. The VPC and changing runner IPs are not allowlisted.
Internal nodes rely on private SSH access, firewall tags and key authentication.
Fail2ban supplements these controls and does not provide volumetric DDoS protection.

On the bastion, inspect or remove a mistaken ban with:

```bash
sudo fail2ban-client status sshd
sudo fail2ban-client status sshd-maxauth
sudo fail2ban-client get sshd banip
sudo fail2ban-client get sshd-maxauth banip
sudo fail2ban-client get sshd action nftables-tassadar-sshd port
sudo fail2ban-client get sshd-maxauth action nftables-tassadar-sshd-maxauth port
sudo fail2ban-client set sshd unbanip <address>
sudo fail2ban-client set sshd-maxauth unbanip <address>
```

If the current source address is blocked, use another authorized connection or
the provider console. Correct the SSH key before retrying automation repeatedly.

## Offline Debian / rootless Podman

Для прямого подключения через inventory и PKCS#11 ssh-agent, без OpenTofu,
интернета на нодах и bastion: [краткая инструкция](offline/README.md).
Это отдельный rootless сценарий для трёх Debian 13 amd64 нод; существующие
cloud playbooks сохраняют свой rootful режим.
