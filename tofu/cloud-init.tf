locals {
  # No private keys or service credentials belong in cloud-init or OpenTofu state.
  automation_cloud_init_config = {
    ssh_pwauth   = false
    disable_root = true
    users = [{
      name                = "ansible"
      shell               = "/bin/bash"
      lock_passwd         = true
      sudo                = ["ALL=(ALL) NOPASSWD:ALL"]
      ssh_authorized_keys = [trimspace(file(pathexpand(var.ssh_public_key_path)))]
    }]
    write_files = [{
      path        = "/etc/ssh/sshd_config.d/00-tassadar.conf"
      owner       = "root:root"
      permissions = "0644"
      content     = <<-EOT
        PermitRootLogin no
        PasswordAuthentication no
        KbdInteractiveAuthentication no
        PubkeyAuthentication yes
        AuthenticationMethods publickey
        UseDNS no
      EOT
    }]
    # /run is transient; prepare sshd before validation or socket activation.
    bootcmd = [["/usr/bin/install", "-d", "-o", "root", "-g", "root", "-m", "0755", "/run/sshd"]]
    runcmd = [
      ["/bin/sh", "-ec", "/usr/sbin/sshd -t; systemctl restart ssh.service"],
    ]
  }

  automation_cloud_init = "#cloud-config\n${yamlencode(local.automation_cloud_init_config)}"

  bastion_cloud_init = "#cloud-config\n${yamlencode(merge(local.automation_cloud_init_config, {
    write_files = concat(local.automation_cloud_init_config.write_files, [{
      path        = "/etc/ssh/sshd_config.d/01-tassadar-bastion.conf"
      owner       = "root:root"
      permissions = "0644"
      content     = <<-EOT
        Port ${var.bastion_ssh_port}
        LogLevel VERBOSE
        LoginGraceTime 30
        MaxAuthTries 3
        MaxStartups 20:30:60
      EOT
    }])
    runcmd = [[
      "/bin/sh", "-ec",
      "/usr/sbin/sshd -t; systemctl disable --now ssh.socket; systemctl enable ssh.service; systemctl restart ssh.service",
    ]]
  }))}"
}
