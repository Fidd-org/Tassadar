locals {
  # Role tags select the managed peers; they match public and private interfaces.
  # Diagnostics use the private IPv4 addresses supplied by inventory.
  icmp_peer_tags = [
    digitalocean_tag.bastion.name,
    digitalocean_tag.pxc.name,
    digitalocean_tag.flowerca.name,
    digitalocean_tag.monitoring["prometheus"].name,
    digitalocean_tag.monitoring["grafana"].name,
  ]

  # The image uses the VPC-local DNS resolver and package mirror at this address.
  vpc_platform_cidr = "${cidrhost(data.digitalocean_vpc.pxc.ip_range, -2)}/32"

  # Package repositories/CDNs use changing addresses. DNS and NTP destinations
  # use the external ranges until OS resolver/time sources are managed.
  # These are destination ports, not a blanket TCP/UDP egress permission.
  internet_egress_ports = {
    dns_tcp = { protocol = "tcp", port = "53" }
    dns_udp = { protocol = "udp", port = "53" }
    http    = { protocol = "tcp", port = "80" }
    https   = { protocol = "tcp", port = "443" }
    ntp     = { protocol = "udp", port = "123" }
  }
}

resource "digitalocean_firewall" "bastion" {
  name = "${var.name_prefix}-bastion-firewall"
  tags = [digitalocean_tag.bastion.name]

  # Allow ICMP requests from the managed roles for inter-VM diagnostics.
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.icmp_peer_tags
  }

  # Accepted risk: GitHub-hosted runners have changing public source addresses.
  # SSH is key-only; root/password login is disabled and abuse limits are managed.
  # Scope: this SSH ingress block only. Review if the runner/access model changes.
  #trivy:ignore:AVD-DIG-0001
  inbound_rule {
    protocol         = "tcp"
    port_range       = tostring(var.bastion_ssh_port)
    source_addresses = [var.admin_cidr]
  }

  # Reserved for node_exporter; installed separately by Ansible.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9100"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  # ProxyJump reaches the other VMs; existing SQL/UI tunnels stay available.
  outbound_rule {
    protocol   = "tcp"
    port_range = "22"
    destination_tags = [
      digitalocean_tag.pxc.name,
      digitalocean_tag.flowerca.name,
      digitalocean_tag.monitoring["prometheus"].name,
      digitalocean_tag.monitoring["grafana"].name,
    ]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "3306"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "9090"
    destination_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "3000"
    destination_tags = [digitalocean_tag.monitoring["grafana"].name]
  }

  dynamic "outbound_rule" {
    for_each = local.internet_egress_ports
    content {
      protocol              = outbound_rule.value.protocol
      port_range            = outbound_rule.value.port
      destination_addresses = contains(["53", "80"], outbound_rule.value.port) ? concat(local.internet_egress_destinations, [local.vpc_platform_cidr]) : local.internet_egress_destinations
    }
  }

  # Initiate ICMP diagnostics only to the same managed peer roles.
  outbound_rule {
    protocol         = "icmp"
    destination_tags = local.icmp_peer_tags
  }
}

resource "digitalocean_firewall" "flowerca" {
  name = "flowerca-firewall"
  tags = [digitalocean_tag.flowerca.name]

  # Allow ICMP requests from the managed roles for inter-VM diagnostics.
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.icmp_peer_tags
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = [digitalocean_tag.bastion.name]
  }

  # Reserved for node_exporter; installed separately by Ansible.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9100"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  # Reserved for the application's existing MySQL integration.
  outbound_rule {
    protocol         = "tcp"
    port_range       = "3306"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  dynamic "outbound_rule" {
    for_each = local.internet_egress_ports
    content {
      protocol              = outbound_rule.value.protocol
      port_range            = outbound_rule.value.port
      destination_addresses = contains(["53", "80"], outbound_rule.value.port) ? concat(local.internet_egress_destinations, [local.vpc_platform_cidr]) : local.internet_egress_destinations
    }
  }

  # Initiate ICMP diagnostics only to the same managed peer roles.
  outbound_rule {
    protocol         = "icmp"
    destination_tags = local.icmp_peer_tags
  }
}

resource "digitalocean_firewall" "pxc" {
  name = "${var.name_prefix}-nodes-firewall"
  tags = [digitalocean_tag.pxc.name]

  # Allow ICMP requests from the managed roles for inter-VM diagnostics.
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.icmp_peer_tags
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = [digitalocean_tag.bastion.name]
  }

  inbound_rule {
    protocol   = "tcp"
    port_range = "3306"
    source_tags = [
      digitalocean_tag.bastion.name,
      digitalocean_tag.flowerca.name,
    ]
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "4444"
    source_tags = [digitalocean_tag.pxc.name]
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "4567-4568"
    source_tags = [digitalocean_tag.pxc.name]
  }

  inbound_rule {
    protocol    = "udp"
    port_range  = "4567"
    source_tags = [digitalocean_tag.pxc.name]
  }

  # mysqld_exporter connects to MySQL locally; Prometheus only reaches its metrics.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9104"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  # Reserved for node_exporter; installed separately by Ansible.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9100"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  # XtraBackup SST, Galera replication and IST only to PXC peers.
  outbound_rule {
    protocol         = "tcp"
    port_range       = "4444"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "4567-4568"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  outbound_rule {
    protocol         = "udp"
    port_range       = "4567"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  dynamic "outbound_rule" {
    for_each = local.internet_egress_ports
    content {
      protocol              = outbound_rule.value.protocol
      port_range            = outbound_rule.value.port
      destination_addresses = contains(["53", "80"], outbound_rule.value.port) ? concat(local.internet_egress_destinations, [local.vpc_platform_cidr]) : local.internet_egress_destinations
    }
  }

  # Initiate ICMP diagnostics only to the same managed peer roles.
  outbound_rule {
    protocol         = "icmp"
    destination_tags = local.icmp_peer_tags
  }
}

resource "digitalocean_firewall" "prometheus" {
  name = "${var.name_prefix}-prometheus-firewall"
  tags = [digitalocean_tag.monitoring["prometheus"].name]

  # Allow ICMP requests from the managed roles for inter-VM diagnostics.
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.icmp_peer_tags
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = [digitalocean_tag.bastion.name]
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "9090"
    source_tags = [digitalocean_tag.monitoring["grafana"].name, digitalocean_tag.bastion.name]
  }

  # Reserved for node_exporter; installed separately by Ansible.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9100"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  # Host metrics include the bastion and Prometheus itself.
  outbound_rule {
    protocol   = "tcp"
    port_range = "9100"
    destination_tags = [
      digitalocean_tag.bastion.name,
      digitalocean_tag.pxc.name,
      digitalocean_tag.flowerca.name,
      digitalocean_tag.monitoring["prometheus"].name,
      digitalocean_tag.monitoring["grafana"].name,
    ]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "9104"
    destination_tags = [digitalocean_tag.pxc.name]
  }

  dynamic "outbound_rule" {
    for_each = local.internet_egress_ports
    content {
      protocol              = outbound_rule.value.protocol
      port_range            = outbound_rule.value.port
      destination_addresses = contains(["53", "80"], outbound_rule.value.port) ? concat(local.internet_egress_destinations, [local.vpc_platform_cidr]) : local.internet_egress_destinations
    }
  }

  # Initiate ICMP diagnostics only to the same managed peer roles.
  outbound_rule {
    protocol         = "icmp"
    destination_tags = local.icmp_peer_tags
  }
}

resource "digitalocean_firewall" "grafana" {
  name = "${var.name_prefix}-grafana-firewall"
  tags = [digitalocean_tag.monitoring["grafana"].name]

  # Allow ICMP requests from the managed roles for inter-VM diagnostics.
  inbound_rule {
    protocol    = "icmp"
    source_tags = local.icmp_peer_tags
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "22"
    source_tags = [digitalocean_tag.bastion.name]
  }

  inbound_rule {
    protocol    = "tcp"
    port_range  = "3000"
    source_tags = [digitalocean_tag.bastion.name]
  }

  # Reserved for node_exporter; installed separately by Ansible.
  inbound_rule {
    protocol    = "tcp"
    port_range  = "9100"
    source_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  outbound_rule {
    protocol         = "tcp"
    port_range       = "9090"
    destination_tags = [digitalocean_tag.monitoring["prometheus"].name]
  }

  dynamic "outbound_rule" {
    for_each = local.internet_egress_ports
    content {
      protocol              = outbound_rule.value.protocol
      port_range            = outbound_rule.value.port
      destination_addresses = contains(["53", "80"], outbound_rule.value.port) ? concat(local.internet_egress_destinations, [local.vpc_platform_cidr]) : local.internet_egress_destinations
    }
  }

  # Initiate ICMP diagnostics only to the same managed peer roles.
  outbound_rule {
    protocol         = "icmp"
    destination_tags = local.icmp_peer_tags
  }
}
