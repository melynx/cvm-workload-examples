# Kernel regression smoke workload

This format-17 workload runs a Python probe on TCP 8080 and an iperf3 server on TCP 5201. Both ports are unauthenticated. Restrict inbound TCP 8080 and 5201 to the test runner in the firewall. Use a test VM and test data. Clients that can reach port 8080 can start benchmarks and replace the persistence test file.

## Build

Use Podman and an Atakit configuration with a provisioned publisher key. The build script passes additional arguments to `atakit workload build`. It writes the archive to `dist/` or to the directory named by `OUTPUT_DIR`.

```sh
./build.sh --signing-key publisher
./build.sh --gpu --signing-key publisher
```

The default manifest declares a 64 GB encrypted disk named `probe`. It binds the disk unlock to the workload using the TPM. The GPU manifest grants GPU access to the probe and allows the `gcp-sev` platform. It uses the driver library supplied by the base image and requires no operator data disk or input file.

## Probe requests

Both manifests support `GET /telemetry`, `GET /storage`, `POST /network`, and `POST /memory`. The CPU manifest also supports `POST /fio`, `POST /persist`, `GET /persist`, and `GET /unmeasured` when the input file is supplied. The GPU manifest adds `POST /cuda` and has no `/data` mount or unmeasured input.

Set `host` to the verified deployment's current address. Run disk and network benchmarks one at a time. Each HTTP request returns JSON. An HTTP error includes the failing probe's error message.

| Request | Result |
| --- | --- |
| `GET /telemetry` | Kernel release, boot ID, kernel taint number, loaded modules, NVIDIA module versions, the `spectre_v2` line (including the Branch History Injection mitigation when the kernel reports it), idle driver, governor, haltpoll support, state names, disable flags, usage counts, sysfs write access and transparent huge page mode. Taint 4096 means an out-of-tree module loaded (bit 12). Bit 13 (8192) indicates an unsigned module. Linux exposes the boot ID at `/proc/sys/kernel/random/boot_id`. A missing sysfs file gives `null`. |
| `POST /network` | Sends 8 MiB with `sendfile()` over TCP loopback, forwards the received bytes with `splice()` from socket to pipe to socket, then checks the length and SHA-256. This checks the transfer at the socket interface. Identifying a particular kernel branch requires separate instrumentation. |
| `GET /unmeasured` | Streams `/atakit-portal/unmeasured-data/payload.bin` in 1 MiB chunks. Requires at least 1 GiB, mode 0444, and a write-open failure with EROFS, EACCES or EPERM. Returns byte length, SHA-256, mode and error name. |
| `POST /persist` | Replaces `/data/persistence.bin` with 256 MiB. Flushes the file, renames it, flushes the directory and verifies the length and hash by reading the file back. |
| `GET /persist` | Streams the existing file and returns length and SHA-256. Use this after reboot. |
| `POST /fio` | Runs five direct-I/O jobs on `/data/fio-test.bin`. Returns bandwidth in MiB/s, IOPS, p99 completion latency in ms, separate p99 sync latency for the durable write, bytes, runtime, job options and errors. |
| `GET /storage` | Lists visible block devices, their backing devices, queue schedulers, software RAID membership and level, device-mapper names and UUIDs, and the mount record for `/data`. |
| `POST /memory` | Four concurrent processes write and verify all bytes of distinct private memory pages. Each process releases and reallocates the mappings across four synchronized rounds. The response includes page counts and mismatches. |
| `POST /cuda` | GPU variant. Copies 512 MiB in each direction using pinned host memory, checks the final 8 MiB readback and reports throughput for each direction. |

The fio suite first writes one full 512 MiB file with 1 MiB blocks and queue depth 16. It then times sequential reads, random reads, random writes and durable writes for 15 seconds each after a 2-second warmup. Random reads and writes each use four jobs with queue depth 32 and separate 128 MiB ranges. Durable writes use one synchronous job, 4 KiB blocks and `fdatasync=1`. The sequential write is a short file-fill measurement. Keep file size, machine type and disk settings fixed when comparing queue modes.

```sh
curl --fail-with-body "http://$host:8080/telemetry"
curl --fail-with-body -X POST "http://$host:8080/network"
iperf3 -c "$host" -t 12 -O 2 -J
iperf3 -c "$host" -t 12 -O 2 -R -J
curl --fail-with-body -X POST "http://$host:8080/fio"
```

## Two-boot checks

Supply `payload.bin` through `atakit cloud deploy --unmeasured-data-root DIRECTORY`. Keep test files outside the build context. For a storage-only run, pass `--no-unmeasured-data`. Select a Hyperdisk Balanced or Local SSD profile through `disks.probe` in the cloud target. Use `--disk-setup probe=create` for a new test disk.

1. Verify the running session using the publisher's signed measurements and workload policy. Record the GCP instance and disk IDs, boot ID, telemetry, source file hash, and both persistence and fio results.
2. On C4, add `encryption_workqueues = "bypass"` to the target's existing `disks.probe` table. Set `thp = "madvise"` in a runtime TOML file. Under `[cpu-idle]`, set `governor = "haltpoll"` and `disabled-states = ["POLL", "C1"]` if those states exist and another state will remain enabled. Pass the file to `atakit cloud configure --runtime-config`. Only the named idle choices are delegated in the manifest.
3. Submit a different `payload.bin` with `atakit cloud unmeasured-data update --unmeasured-data-root DIRECTORY` using the deployment owner key. Confirm the original hash while the update is pending.
4. After reboot, verify the session again. Compare instance and disk IDs, confirm a new boot ID, check the replacement and persistence hashes, and repeat the benchmarks. Sample idle counters twice after settling. Compare differences for disabled and enabled states. Counters can include entries from before the governor applied.
5. For Local SSD, use a reboot that keeps the VM allocated. After reboot, check the same encrypted device, RAID members and persistence hash.
