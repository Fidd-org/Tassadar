resource "digitalocean_vpc" "pxc" {
  name        = "${var.name_prefix}-network"
  region      = var.region
  description = "Private network managed with the Tassadar infrastructure."
}
