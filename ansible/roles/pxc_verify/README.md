# pxc_verify

Shared three-node PXC verification used by initial deployment and single-node
recovery. It requires pxc-1, pxc-2, and pxc-3 to be installed and running.

- Reads all nodes' wsrep status and requires size 3, Primary, Synced,
  connected ON, and ready ON.
- Requires one nonzero Galera UUID and matches the original UUID when supplied.
- Creates `tassadar_health.replication_probe` if absent. Checks the table marker,
  InnoDB engine, columns, indexes, absence of triggers and incoming foreign keys
  before any test DML. Stops on an incompatible definition; never converts it.
- Allocates a new UUID and writes one row from each node under this ID.
- Reads from every node, retrying until all three expected rows are present,
  then asserts exact equality of the returned records.

Cleanup attempts to delete only this UUID even if a write or read fails. An
interrupted run can leave rows behind; later checks do not delete them. The old
`percona.example` table is not read, modified or automatically migrated.
