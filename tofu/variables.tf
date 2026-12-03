variable "digitalocean_token" {
  description = "DigitalOcean API token used by the provider."
  type        = string
  sensitive   = true
}

variable "name_prefix" {
  description = "Prefix used for DigitalOcean resource names."
  type        = string
  default     = "pxc"
}

variable "region" {
  description = "DigitalOcean region slug used for all Tassadar resources."
  type        = string
  default     = "fra1"
}

variable "admin_cidr" {
  description = "IPv4 CIDR allowed to connect to the bastion over SSH."
  type        = string
}

variable "project_id" {
  description = "Optional DigitalOcean project ID. Resources stay in the default project when null."
  type        = string
  default     = null
  nullable    = true
}

variable "ssh_public_key_path" {
  description = "Path to the SSH public key installed on the Droplets."
  type        = string
  default     = "~/.ssh/id_ed25519.pub"
}

variable "bastion_ssh_port" {
  description = "Public SSH port for the bastion only; internal nodes use port 22."
  type        = number
  default     = 797
  nullable    = false

  validation {
    condition = (
      var.bastion_ssh_port == floor(var.bastion_ssh_port) &&
      var.bastion_ssh_port >= 1 && var.bastion_ssh_port <= 65535 &&
      !contains([22, 53, 9100], var.bastion_ssh_port)
    )
    error_message = "Use an integer port from 1 to 65535 other than 22, DNS port 53 or the bastion Node Exporter port 9100."
  }
}
