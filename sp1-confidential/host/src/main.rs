use anyhow::{bail, ensure, Context, Result};
use bincode::Options;
use sp1_sdk::{
    Elf, HashableKey, ProveRequest, Prover, ProverClient, ProvingKey, SP1Proof,
    SP1ProofWithPublicValues, SP1Stdin,
};
use std::{env, fs, path::Path};

const GUEST: &[u8] = include_bytes!(env!("FIB_ELF"));
const RSP: &[u8] = include_bytes!(concat!(env!("RSP_DIR"), "/rsp-client"));
const LIVE: &[u8] = include_bytes!(concat!(env!("RSP_DIR"), "/rsp-live"));
const MAX_PROOF: u64 = 64 << 20;

fn expected(n: u32) -> Vec<u8> {
    let (mut a, mut b) = (0u32, 1u32);
    for _ in 0..n {
        (a, b) = (b, (a + b) % 7919);
    }
    [n, a, b].into_iter().flat_map(u32::to_le_bytes).collect()
}

#[tokio::main]
async fn main() -> Result<()> {
    let args: Vec<_> = env::args().collect();
    ensure!(args.len() == 4, "usage: sp1-fib cpu|cuda|verify N PROOF or cuda-live WITNESS PROOF or verify-live HASH PROOF");
    let path = Path::new(&args[3]);
    if args[1] == "cuda-live" {
        let input = fs::read(&args[2])?;
        ensure!(
            !input.is_empty() && input.len() <= 64 << 20,
            "invalid witness size"
        );
        let mut stdin = SP1Stdin::new();
        stdin.write_vec(input);
        let proof = cuda(stdin, LIVE, true)?;
        fs::write(path, bincode::serialize(&proof)?)?;
        return Ok(());
    }
    let live = args[1] == "verify-live";
    let n: u32 = if live { 0 } else { args[2].parse()? };
    let block = match n {
        0..=1000 => None,
        21740136 => Some((
            include_bytes!(concat!(env!("RSP_DIR"), "/21740136.bin")).as_slice(),
            include_bytes!(concat!(env!("RSP_DIR"), "/21740136.header")).as_slice(),
        )),
        21000000 => Some((
            include_bytes!(concat!(env!("RSP_DIR"), "/21000000.bin")).as_slice(),
            include_bytes!(concat!(env!("RSP_DIR"), "/21000000.header")).as_slice(),
        )),
        _ => bail!("input out of range"),
    };
    let guest = if live {
        LIVE
    } else if block.is_some() {
        RSP
    } else {
        GUEST
    };
    let elf = Elf::Static(guest);
    let mut stdin = SP1Stdin::new();
    if let Some((witness, _)) = block {
        stdin.write_vec(witness.to_vec());
    } else {
        stdin.write(&n);
    }
    let proof = match args[1].as_str() {
        "cuda" => cuda(stdin, guest, block.is_some())?,
        "cpu" => {
            let cpu = ProverClient::builder().cpu().build().await;
            let pk = cpu.setup(elf).await?;
            if block.is_some() {
                cpu.prove(&pk, stdin).compressed().await?
            } else {
                cpu.prove(&pk, stdin).core().await?
            }
        }
        "verify" | "verify-live" => {
            ensure!(path.metadata()?.len() <= MAX_PROOF, "oversized proof");
            let proof: SP1ProofWithPublicValues = bincode::DefaultOptions::new()
                .with_fixint_encoding()
                .with_limit(MAX_PROOF)
                .reject_trailing_bytes()
                .deserialize(&fs::read(path)?)
                .context("invalid proof encoding")?;
            ensure!(
                matches!(
                    (&proof.proof, block.is_some() || live),
                    (SP1Proof::Core(_), false) | (SP1Proof::Compressed(_), true)
                ) && proof.tee_proof.is_none(),
                "unexpected proof type"
            );
            let cpu = ProverClient::builder().cpu().build().await;
            let pk = cpu.setup(elf).await?;
            cpu.verify(&proof, pk.verifying_key(), None)?;
            if live {
                // Upstream CommittedHeader contains one bincode-compatible Alloy header.
                let raw: alloy_consensus::serde_bincode_compat::Header<'_> =
                    bincode::DefaultOptions::new()
                        .with_fixint_encoding()
                        .with_limit(4096)
                        .reject_trailing_bytes()
                        .deserialize(proof.public_values.as_slice())?;
                let header: alloy_consensus::Header = raw.into();
                let hash = header.hash_slow().to_string();
                ensure!(hash == args[2], "unexpected Ethereum block hash");
                println!(
                    "Verified SP1 compressed proof with key {}",
                    pk.verifying_key().bytes32()
                );
                println!("Verified block {} header ({hash})", header.number);
                return Ok(());
            }
            if let Some((_, header)) = block {
                println!(
                    "Verified SP1 compressed proof with key {}",
                    pk.verifying_key().bytes32()
                );
                ensure!(
                    proof.public_values.as_slice() == header,
                    "unexpected Ethereum header"
                );
                println!("Verified block {n} header ({} bytes)", header.len());
                return Ok(());
            }
            ensure!(
                proof.public_values.as_slice() == expected(n),
                "unexpected public values"
            );
            println!(
                "Verified SP1 core proof for n={n}, public values {:?}",
                proof
                    .public_values
                    .as_slice()
                    .chunks_exact(4)
                    .map(|v| u32::from_le_bytes(v.try_into().unwrap()))
                    .collect::<Vec<_>>()
            );
            return Ok(());
        }
        _ => bail!("expected cpu, cuda or verify"),
    };
    proof.save(path)?;
    Ok(())
}

// The 6.2.2 SDK gives the GPU server about one second to open its
// socket. Use its public request types and wait for a cold GPU instead.
fn cuda(stdin: SP1Stdin, guest: &[u8], compressed: bool) -> Result<SP1ProofWithPublicValues> {
    use sp1_cuda::api::{Request, Response};
    use sp1_prover_types::network_base_types::ProofMode;
    use std::io::{Read, Write};
    use std::os::unix::net::UnixStream;
    use std::time::{Duration, Instant};

    fn exchange(socket: &mut UnixStream, request: Request) -> Result<Response> {
        let payload = bincode::serialize(&request)?;
        socket.write_all(&u32::try_from(payload.len())?.to_le_bytes())?;
        socket.write_all(&payload)?;
        let mut size = [0; 4];
        socket.read_exact(&mut size)?;
        let len = u32::from_le_bytes(size) as usize;
        ensure!(len <= MAX_PROOF as usize, "oversized CUDA server response");
        let mut response = vec![0u8; len];
        socket.read_exact(&mut response)?;
        match bincode::deserialize(&response)? {
            Response::ProverError(e) | Response::InternalError(e) => bail!("CUDA server: {e}"),
            response => Ok(response),
        }
    }

    let start = Instant::now();
    let mut child = std::process::Command::new("/opt/sp1/.sp1/bin/sp1-gpu-server")
        .env("CUDA_VISIBLE_DEVICES", "0")
        .spawn()
        .context("start GPU server")?;
    let result = (|| {
        let mut socket = loop {
            if let Some(status) = child.try_wait()? {
                bail!("GPU server exited during startup: {status}");
            }
            if let Ok(socket) = UnixStream::connect(sp1_cuda::client::socket_path(0)) {
                break socket;
            }
            ensure!(start.elapsed().as_secs() < 90, "GPU server startup timeout");
            std::thread::sleep(Duration::from_millis(100));
        };
        eprintln!("CUDA server ready after {:?}", start.elapsed());
        let setup = Request::Setup {
            elf: guest.to_vec(),
            machine: sp1_sdk::RiscvAir::<sp1_primitives::SP1Field>::machine().into(),
        };
        let Response::Setup { id, .. } = exchange(&mut socket, setup).context("CUDA setup")? else {
            bail!("unexpected setup response");
        };
        let request = Request::ProveWithMode {
            mode: if compressed {
                ProofMode::Compressed
            } else {
                ProofMode::Core
            },
            key: id,
            stdin,
            proof_nonce: sp1_sdk::SP1Context::default().proof_nonce,
        };
        let Response::Proof { proof } = exchange(&mut socket, request).context("CUDA proving")?
        else {
            bail!("unexpected prover response");
        };
        Ok(proof.into())
    })();
    let _ = child.kill();
    let _ = child.wait();
    result
}
