# Baby service upgrade

The parent workload starts the test automatically and serves a read-only dashboard on port 3200. Version 1 of the baby runs a SQLite service on the parent’s loopback interface. Its database lives at `/data/records.sqlite3` on the instance-scoped `service-data` disk. The parent has its own report directory on that disk and communicates with the database exclusively over HTTP.

## Run the workload

Use a Portal build that supports `POST /baby-container/replace`, enables writable baby containers, and specifies `rootfs-encryption = "tpm-integrity"`. The workload manifest requests TPM encryption for the data disk and binds unlocking to the parent workload measurement. Both baby image archives are included in the measured parent package. Replacing the baby leaves that measurement unchanged.

With Podman, Atakit and a configured workload signing key, build the package from this directory:

```sh
./build.sh --no-store
```

Deploy with a new VM name and a fresh disk. Supply your cloud target, base image and its usual trust settings:

```sh
atakit cloud deploy ./baby-service-upgrade-v0.1.0.atawl \
  --target "$TARGET" --image "$BASE_IMAGE" --name "$VM_NAME" \
  --disk-setup service-data=create
```

Open `http://VM_IP:3200/` to watch. The page refreshes during the test and displays the record history when it finishes. For automation:

```sh
./check.py "http://$VM_IP:3200" --output ./dist/report
```

The checker exits with 0 on success, 1 on failure or 2 on timeout. It saves the dashboard and its JSON evidence together. Open `dist/report/index.html` after cleanup to see the same final view. You can also read `GET /result.json` directly.

## What the parent verifies

1. Upload version 1 and create the baby instance `ledger` in slot `database`.
2. Write a unique record through the service and confirm SQLite committed revision 1.
3. Send the version 2 archive to `/baby-container/replace?slot=database&instance_id=ledger`. Verify the image ID, container ID and writable root generation changed, and the instance ID and user ID allocation stayed the same.
4. Ask version 2 to read the original ID, value and revision. Compare the database device number and inode across replacement. Version 2 opens an existing database and cannot create a missing one.
5. Update the same row through version 2. Stop and start the baby using Portal. Verify the new service process reads revision 2 from the same file.

The report persists in `/reports/upgrade.json`. On parent restart the dashboard displays the saved result. An interrupted test reports its last completed step. For another independent run, use a fresh deployment and disk.
