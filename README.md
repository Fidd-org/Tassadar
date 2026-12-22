# Tassadar

DigitalOcean infrastructure managed with OpenTofu and Ansible.
GitHub Actions manages infrastructure with monitoring and deploys PXC separately.


## What is included

- Seven VMs: bastion, three PXC nodes, FlowerCA, Prometheus and Grafana.
- A separate data volume for each PXC node.
- Private VPC networking and Cloud Firewalls.
- Node Exporter on every VM, Prometheus and a provisioned Grafana dashboard.
- Remote OpenTofu state in DigitalOcean Spaces.

Ansible connects to private VM addresses through the bastion. Inventory is
generated from state automatically. Grafana, Prometheus and exporters use
private addresses; access the UI through an SSH tunnel.

Before deploying in a new region, initialize its default VPC in DigitalOcean.
The default VPC is retained outside workload state.

Egress also permits TCP/UDP 53 and TCP 80 to the exact VPC-local DNS and
Ubuntu mirror address, calculated from the default VPC CIDR.

Standard Droplets retain public networking alongside the VPC interface. Cloud
Firewalls restrict SSH on internal VMs to the bastion. FlowerCA has no public
HTTPS ingress until its application is deployed. The bastion is an SSH proxy,
not an internet gateway.
Outbound TCP/UDP is limited to these connections:

| Source | Destination | Destination ports |
| --- | --- | --- |
| All VMs | Internet | TCP 80/443 (packages/downloads), TCP/UDP 53 (DNS), UDP 123 (NTP) |
| Bastion | Other VMs | TCP 22; PXC 3306, Prometheus 9090 and Grafana 3000 for tunnels |
| PXC | PXC peers | TCP 4444, 4567–4568; UDP 4567 |
| Prometheus | All VMs / PXC | TCP 9100 / TCP 9104 |
| Grafana | Prometheus | TCP 9090 |
| FlowerCA | PXC | TCP 3306, reserved for the application |

Internal destinations use role tags; services connect over private addresses.
ICMP requests are allowed only between the five managed role tags. These tags
match both public and private interfaces; the connectivity check explicitly binds
each ping to `tassadar_private_ip` and checks the other six private VM addresses
(42 directed checks across seven VMs). No public-address fallback is used.
Outbound ICMP also selects only those tags; initiating ICMP to arbitrary external
addresses is not permitted by these rules. External network-error/MTU behavior
still needs a live test; a clean source scan does not verify packet delivery.
Replies to allowed connections do not need broad outbound port ranges. Common
TCP/UDP rules exclude RFC1918, loopback, link-local/metadata, CGNAT, multicast and
IPv6 local ranges; internal access uses the explicit role rules. ICMP selects
managed peer tags in both directions. External destinations on the listed
ports are still broad: this is not a trusted repository, DNS/NTP server or domain
allowlist. Standard Droplets use DigitalOcean's public DNS resolvers; a custom
private resolver needs an explicit rule. No NAT/proxy is provisioned.

Cloud-init creates an `ansible` SSH account on new VMs and disables direct root,
password and keyboard-interactive SSH login. Service playbooks use sudo through
`become: true`. The account has passwordless administrative sudo, so protect its
SSH key as a root credential. No additional GitHub Secret is needed.
The bastion uses SSH port `797` by default; internal VMs use `22`. Override only
its port through `INFRA_BASTION_SSH_PORT` in GitHub or `bastion_ssh_port` locally.
Inventory reads the port from state for both direct access and ProxyJump.
The bastion limits unauthenticated SSH with `LoginGraceTime 30`, `MaxAuthTries 3`
and `MaxStartups 20:30:60`. This reduces resource exposure and bot noise; changing
the port does not provide DDoS protection. Ansible installs Fail2ban only on the
bastion: 5 recognized SSH failure events in 10 minutes trigger a 15-minute ban on
its configured SSH port. A separate jail bans after one authentication-exhaustion
event (`MaxAuthTries 3`), covering multiple rejected keys in one connection.
Failure events are log messages, not a count of all keys offered by a client.
Bastion SSH uses `LogLevel VERBOSE` to include available key-failure events. Fail2ban reads the systemd journal and uses nftables; valid
public-key logins are not failures. Internal nodes do not get Fail2ban.

PXC supports rootful Podman (default, systemd/Quadlet) or Docker (systemd);
mysqld runs as UID 1001. Set the repository variable `PXC_CONTAINER_ENGINE` to
`podman` or `docker` before the first deployment; keep it unchanged for that cluster.
The PXC 8.0.46-38.1 image is pinned by digest, and data stays on dedicated volumes. Its deploy operation initializes three new nodes or verifies an
already healthy cluster without bootstrapping it again. A partial cluster or
existing inactive data stops deployment for diagnosis/recovery. A fresh deploy
can also test single-node recovery when test_recovery is enabled. MySQL Exporter, manual recovery and the FlowerCA
application remain separate steps.
Existing native MySQL installations are rejected; automatic in-place conversion
is not supported. Switching engines on an installed node is rejected.
Both Docker and Podman/Quadlet passed fresh three-node deployment, recovery,
crash restart, VM reboot and healthy repeat-deploy checks on Ubuntu 24.04 VMs.
Podman runtime preparation alongside Docker was checked separately.

## Configuration

Before running the workflow:

1. Register your automation SSH public key in DigitalOcean.
2. Ensure the existing Spaces backend is available. Its bucket, endpoint and
   state path are configured in [tofu/backend.tf](tofu/backend.tf).
3. Push the workflow to the repository's default branch.
4. Open **Settings → Secrets and variables → Actions** and add the following.

### Secrets

| Name | Value |
| --- | --- |
| `DIGITALOCEAN_TOKEN` | DigitalOcean API token |
| `SPACES_ACCESS_KEY_ID` | Spaces access key |
| `SPACES_SECRET_ACCESS_KEY` | Spaces secret key |
| `ANSIBLE_SSH_PRIVATE_KEY` | Full automation private key, including BEGIN/END lines |
| `GRAFANA_ADMIN_PASSWORD` | Current Grafana admin password, at least 20 characters |
| `PXC_ROOT_PASSWORD` | Current MySQL root password, at least 20 characters |
| `MYSQL_EXPORTER_PASSWORD` | Separate stable exporter password, 24–128 alphanumeric characters; needed for monitor and recover |

The private SSH key must match `INFRA_SSH_PUBLIC_KEY` and have no passphrase.
Enter values without surrounding quotes. Passwords must have no line breaks
or leading/trailing whitespace. Keep them stable between runs; changing a
Secret does not reset an existing Grafana/MySQL password. PXC passwords must
also contain no single quotes (`'`) or backslashes (`\`): initialization uses a
protected one-use SQL file under `/run`, removed after bootstrap.

### Variables

| Name | Value |
| --- | --- |
| `INFRA_SSH_PUBLIC_KEY` | Full single-line public key registered in DigitalOcean |
| `INFRA_REGION` | Optional; defaults to `fra1` |
| `INFRA_PROJECT_ID` | Optional existing project UUID; empty uses the default project |
| `INFRA_BASTION_SSH_PORT` | Optional bastion SSH port; defaults to `797`, integer 1–65535 except `22`, DNS port `53` and exporter port `9100` |
| `INFRA_ADMIN_CIDR` | Optional SSH source CIDR; defaults to `0.0.0.0/0` with key-only login |

CI accepts SSH server keys on first connection in each run (`accept-new`).
No manual IP addresses or `ANSIBLE_KNOWN_HOSTS` Secret are required.

## Automatic code checks

`Validate code` runs on pull requests, pushes to `master`, and as a required
reusable workflow before infrastructure `apply`. Apply uses the same commit
and starts only after all eight validation jobs succeed. Plan, check and destroy
remain available without this gate.

The Ansible job parses YAML, checks playbook syntax and tests deployment guards
against local fixtures. It loads the production defaults for Docker and Podman
on a simulated Ubuntu platform. The legacy native package installer is outside
the container deployment path.

A parallel job checks SSH key matching, file permissions, bastion routing and
inventory generation using temporary keys and simulated OpenTofu outputs.
Inventory requires exactly `pxc-1`, `pxc-2` and `pxc-3`. The job also tests
[shared PXC decision rules](ansible/pxc_diagnostics.py) against simulated node
states. Cloud recovery still requires manual node selection.

OpenTofu validation checks formatting, configuration and plan safety.
ShellCheck analyzes shell scripts; Actionlint checks workflows and inline shell;
Zizmor checks workflow security offline. Gitleaks scans committed history for
secrets; Trivy checks public Terraform configuration. Each has a separate job.
Zizmor's standard (`regular`) findings block validation; additional `auditor`
findings are printed for review. The run Summary groups findings by rule, with
counts, affected files and links to lines; full diagnostics remain in the step
log. Errors while running either pass or building the report still fail
the job. Existing Secrets-without-Environment warnings in deployment workflows
remain open; a green validation does not mean those access protections are configured.
It uses no production secrets, state backend, cloud plan/apply or SSH connections.
These are source checks; they do not verify deployment or recovery on real VMs.

Gitleaks requires a full checkout and scans history reachable from `HEAD`, including
secrets deleted by later commits. Any finding fails the check. Public logs and
Summary contain only rule, file, line and commit metadata; secret values and source
snippets are withheld. The scan detects leaks after push; it does not revoke tokens.

Trivy uses the checks embedded in its pinned binary, an isolated source snapshot
and synthetic inputs matching the default public bastion CIDR. Local tfvars,
state, credentials and downloaded checks are not used. HIGH/CRITICAL findings
fail; lower severities remain visible. Parser warnings and absent DigitalOcean
check results also fail. Provider-level PASS results may include absent resource
types; this is not proof that every resource is covered. The existing Spaces bucket,
Ansible runtime and installed VM packages are outside this scan.

The current Trivy scan reports **0 blocking findings** in the synthetic source
snapshot. Public bastion SSH has one documented inline exception immediately
above that ingress block: hosted runner IPs change, while SSH requires keys,
disables root/password login and has abuse limits. This accepts the public SSH
exposure; it does not eliminate the risk. Other public ingress blocks still fail.
Review the exception when the runner/access model changes. The scanner
groups dynamic rules by source location; this count is not a count of individual
allowed connections. Broad external HTTP(S)/DNS/NTP
ranges remain a policy limitation even when this scanner does not flag them.
ICMP has no exclusions; both directions are restricted to managed role tags.
These checks do not verify deployed packet filtering or external MTU handling.

To repeat locally with OpenTofu and the pinned Ansible runtime installed:

```bash
bash .github/scripts/validate-opentofu.sh
bash .github/scripts/validate-ansible.sh
python3 .github/tests/test_controller.py
python3 -m unittest discover -s ansible/tests -p 'test_pxc_diagnostics.py' -v
```

Analyzer versions, official release URLs and SHA256 values are pinned together
in [.github/analysis-tools.json](.github/analysis-tools.json). Updates are reviewed
as ordinary PRs: update version, URL, archive member and SHA256 together using
the official release, then run the checks. The installer verifies the archive
before running its executable.
For local analysis on Linux x86_64, use an owned temporary directory:

```bash
export RUNNER_TEMP="$(mktemp -d)"
for tool in shellcheck actionlint zizmor gitleaks trivy; do
  bash .github/scripts/install-analysis-tool.sh "$tool"
done
for tool in shellcheck actionlint zizmor; do
  bash .github/scripts/validate-analysis.sh "$tool"
done
bash .github/scripts/validate-secrets.sh
bash .github/scripts/validate-iac-security.sh
```

## Deploy from GitHub

Open **Actions → Manage infrastructure → Run workflow** on the default branch.

| Operation | Result |
| --- | --- |
| `plan` | Preview infrastructure changes without applying them |
| `apply` | Apply a fresh plan; optionally run Ansible and monitoring (enabled by default) |
| `check` | Check SSH/Python and private ICMP between all seven existing VMs |
| `destroy-plan` | Preview full infrastructure deletion without applying it |
| `destroy` | Apply a fresh destroy plan and verify the remote state is empty |

Start with `plan`, review its output, then run `apply`. Before creating VMs,
both check the planned sizes against DigitalOcean region availability and show
available alternatives with the same CPU/RAM and their prices. An unavailable
size fails before apply. This check cannot reserve capacity or prevent it from
changing between the check and VM creation. Both reject deletion,
replacement or removal from state of PXC data volumes. Existing PXC VMs and
data attachments must remain unchanged: only initial create and no-op are
accepted, including resources renamed with a moved block. VM updates,
replacements and disk reattachments require separate single-node maintenance;
there is no ordinary-apply override. An automated VM maintenance workflow is
not implemented yet. Full deletion is only
available through the explicit destroy operations; this guard does not cover
manual OpenTofu commands outside the workflow.
Plan needs no private SSH key or service passwords; check needs no service
passwords or DigitalOcean token. Both destroy operations use the DigitalOcean
token, Spaces credentials and public-key Variable; no private SSH key or
service passwords are needed.

For resources only, uncheck **deploy_monitoring** when running apply. This
skips all Ansible commands, SSH key preparation, Fail2ban installation and
monitoring/password checks.
Run Ansible yourself afterwards; a successful resources-only apply does not
verify SSH, the database or monitoring. The `check` operation still runs Ansible
regardless of this checkbox.

By default, apply protects the bastion before checking the other VMs. An internal
VM connectivity failure does not skip the preceding Fail2ban installation.
Bastion provisioning/protection failures and a resources-only apply can still
leave it without Fail2ban; cloud-init's key-only SSH policy remains separate.

By default, apply runs this sequence:

`OpenTofu → inventory → bastion Fail2ban → SSH/Python + private ICMP check → Node Exporter → Prometheus → Grafana → verification`

Check the run's **Summary** for each stage. Connectivity succeeds only after
all seven hosts pass SSH/Python/security checks and all 42 private ICMP probes.
With monitoring enabled, apply succeeds after host metrics
and the Grafana datasource/dashboard are verified. It does not install PXC
or require `PXC_ROOT_PASSWORD`. A failed or canceled deploy does not roll back
changes or delete resources automatically.

## Deploy or verify PXC

After infrastructure apply, open **Actions → Manage PXC → Run workflow**:

| Operation | Result |
| --- | --- |
| `deploy` | Install/bootstrap three new nodes and verify replication; optionally test recovery. An existing healthy cluster is only verified |
| `verify` | Check Galera health, cluster identity and cross-node writes/reads |

Both initialize the existing S3 backend, read named state outputs, generate
inventory and connect through the bastion. They never run infrastructure
plan/apply/destroy. Required settings: Spaces credentials, `ANSIBLE_SSH_PRIVATE_KEY`,
`INFRA_SSH_PUBLIC_KEY` and `PXC_ROOT_PASSWORD`; no DigitalOcean API token or
Grafana password. Missing/empty state fails before remote service operations.
Verify checks the marked `tassadar_health.replication_probe` table and writes,
reads and removes only records for its own run ID. It never resets an existing table.
For a fresh deploy, optionally enable **test_recovery** (off by default).
After installation and replication checks, this selects a random PXC node,
stops its MySQL service, checks writes through the other two nodes, recovers
the selected node and verifies records on all three. The choice and result
appear in the log and Summary. This checkbox allows a MySQL stop and possible
SST; the manual recovery checkboxes are not required. A failed test fails the
deploy. With the checkbox off, only health and replication are checked.
A repeated deploy of an already healthy cluster skips the outage test even
when test_recovery is enabled.

For later recovery checks, use Manage PXC / test-recovery; to recover one
unavailable node, use recover. Select recovery_node and acknowledge allow_sst;
test-recovery also requires allow_node_stop. Recover restores Node Exporter and
MySQL Exporter, refreshes Prometheus targets from the new inventory and verifies
the PXC dashboard. It also needs MYSQL_EXPORTER_PASSWORD and
GRAFANA_ADMIN_PASSWORD; monitoring VMs must be reachable.

Manage PXC has a 180-minute job limit. Before starting recovery or its outage
test, it requires at least 75 minutes of remaining recovery budget. If a slow
deploy leaves less, the test fails before stopping MySQL. Cancellation and
runner failure can still interrupt recovery; inspect the cluster before retrying.

## Delete from GitHub

Run `destroy-plan` and review its output. Then run `destroy` with
`destroy_confirmation` set to `DESTROY`. Destroy creates a fresh plan in its
own run; it does not reuse the earlier preview. Operations use the same
concurrency group across both workflows, so infrastructure changes, PXC
operations and destroy cannot run together.

Full destroy deletes the VMs, PXC data volumes and monitoring data.
The regional default VPC and existing Spaces bucket are retained.
A failed or canceled
destroy can leave partial deletion. On failure, the workflow makes one retry
with a fresh destroy plan; a second failure remains an error. Check the Summary
for attempts and the final state verification.

## Local commands

Local use requires OpenTofu, Ansible and OpenSSH.
Copy [tofu/secrets.auto.tfvars.example](tofu/secrets.auto.tfvars.example) to
`tofu/secrets.auto.tfvars`, fill in the values, and use `project_id = null`
for the default project. Supply Spaces credentials through
`AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` or a configured `AWS_PROFILE`.
Keep credentials and generated files out of Git.

Local deletion is also available:

```bash
cd tofu
tofu init
tofu plan -destroy
tofu destroy
```

## Detailed instructions

- [Inventory, PXC deployment, verification and recovery](ansible/README.md)
- [Monitoring playbooks and Grafana/Prometheus access through SSH tunnels](ansible/monitoring.md)
