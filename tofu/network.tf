# A regional default VPC is platform setup: DigitalOcean cannot delete it.
# Retain the network created during the first ams3 deployment outside workload state.
removed {
  from = digitalocean_vpc.pxc
  lifecycle {
    destroy = false
  }
}

data "digitalocean_vpc" "pxc" {
  region = var.region
}
