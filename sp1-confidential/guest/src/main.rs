#![no_main]
sp1_zkvm::entrypoint!(main);

// Public fixture. Each output includes the input so the verifier can check the job.
pub fn main() {
    let n = sp1_zkvm::io::read::<u32>();
    assert!(n <= 1000);
    let (mut a, mut b) = (0u32, 1u32);
    for _ in 0..n {
        (a, b) = (b, (a + b) % 7919);
    }
    sp1_zkvm::io::commit(&(n, a, b));
}
