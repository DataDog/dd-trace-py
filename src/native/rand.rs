use pyo3::{prelude::*, types::PyModule};
use rand::{
    rngs::{OsRng, SmallRng},
    Rng, SeedableRng, TryRngCore,
};
use std::cell::RefCell;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Once;
use tracing::warn;

// Set once at module init (Release) when a MicroVM or SnapStart environment is detected; every
// read is an Acquire load so the store is visible to threads that did not participate in module
// import.
static SECURE_RANDOM: AtomicBool = AtomicBool::new(false);
static OS_RNG_FAILURE_LOGGED: AtomicBool = AtomicBool::new(false);

// Returns true when running inside a Firecracker/Lambda MicroVM where process memory can be
// cloned from a snapshot, making SmallRng state deterministic across resumed instances.
// AWS Lambda sets AWS_LAMBDA_MICROVM_IMAGE_ARN in all MicroVM-based invocations.
fn is_microvm_environment() -> bool {
    std::env::var("AWS_LAMBDA_MICROVM_IMAGE_ARN")
        .map(|v| !v.is_empty())
        .unwrap_or(false)
}

// Returns true when running in an AWS Lambda SnapStart environment. The runtime is initialized
// once, its memory (including the thread-local SmallRng state) is snapshotted, and the snapshot is
// restored into many execution environments, so they would all generate the same ID sequence.
// AWS Lambda sets AWS_LAMBDA_INITIALIZATION_TYPE=snap-start during the snapshotted initialization.
fn is_snapstart_environment() -> bool {
    std::env::var("AWS_LAMBDA_INITIALIZATION_TYPE")
        .map(|v| v == "snap-start")
        .unwrap_or(false)
}

#[inline]
fn secure_random() -> bool {
    SECURE_RANDOM.load(Ordering::Acquire)
}

// The SmallRng is created on first use, so a thread (or a child process, see
// discard_after_fork) seeds it from the OS only when it needs a value.
struct RngState {
    rng: Option<SmallRng>,
}

impl RngState {
    const fn new() -> Self {
        Self { rng: None }
    }

    fn create_rng() -> SmallRng {
        // Use from_os_rng with OS entropy for fork safety.
        // We get a fresh seed from the OS RNG each time this is called,
        // ensuring child processes get independent RNG state after fork.
        SmallRng::from_os_rng()
    }

    fn rng(&mut self) -> &mut SmallRng {
        self.rng.get_or_insert_with(Self::create_rng)
    }

    fn gen(&mut self) -> u64 {
        self.rng().random()
    }

    fn reseed(&mut self) {
        self.rng = Some(Self::create_rng());
    }
}

thread_local! {
    // const: no lazy initializer and no destructor, so the fork handler can reach it without
    // running any code beyond the thread-local lookup.
    static RNG: RefCell<RngState> = const { RefCell::new(RngState::new()) };
}

// Runs the one-time module initialization (environment read and, on Unix, the pthread_atfork
// registration) exactly once per process, across subinterpreter re-initializations.
static INIT: Once = Once::new();

/// pthread_atfork child handler. Without a new seed, the child would continue the RNG
/// sequence of the parent and generate the same trace and span IDs.
///
/// Only the forking thread exists in the child, and this runs on it, so this thread's RNG is
/// the only one left to reseed. Clearing its state makes the next draw seed a new SmallRng
/// from the OS, like a new thread does. The handler runs between fork() and its return to the
/// caller, so it stays async-signal-safe in practice: no lock (the RNG is thread-local), no
/// Python or GIL call and no syscall, and it allocates nothing itself; it only overwrites the
/// thread-local in place. (The first thread-local access of a thread can make the dynamic
/// loader allocate its TLS block, which glibc and macOS keep fork-safe; CPython also allocates
/// in the child before any Python code runs.)
///
/// The RefCell cannot be borrowed at this point. A borrow lasts only for a call to gen, reseed
/// or fill: pure Rust code that neither forks nor calls into Python, so no Python code (a
/// callback, a Python signal handler) runs on this thread during the borrow and can fork. Other
/// threads have their own RNG, so their borrows don't matter. Only a native signal handler that
/// forks could interrupt a borrow; try_borrow_mut then skips the reseed instead of panicking,
/// which would abort in this extern "C" frame.
#[cfg(unix)]
extern "C" fn discard_after_fork() {
    let _ = RNG.try_with(|rng| {
        if let Ok(mut state) = rng.try_borrow_mut() {
            state.rng = None;
        }
    });
}

/// Reseed the thread-local RNG with fresh entropy from the OS.
///
/// Child processes need not call this after fork: the pthread_atfork handler registered by
/// register_rand already reseeds them.
#[pyfunction]
pub fn seed() {
    RNG.with(|rng| {
        rng.borrow_mut().reseed();
    });
}

/// Generate a random 64-bit unsigned integer.
#[pyfunction]
pub fn rand64bits() -> u64 {
    if secure_random() {
        if let Ok(value) = OsRng.try_next_u64() {
            return value;
        }
        if !OS_RNG_FAILURE_LOGGED.swap(true, Ordering::Relaxed) {
            warn!("OsRng failed in secure random mode; falling back to thread-local SmallRng");
        }
    }
    RNG.with(|rng| rng.borrow_mut().gen())
}

/// Generate a 128-bit trace ID: [32-bit unix seconds][32 zeros][64 random bits]
#[pyfunction]
pub fn generate_128bit_trace_id() -> u128 {
    let timestamp = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs() as u128;
    (timestamp << 96) | (rand64bits() as u128)
}

/// Generate a random (version 4) UUID, in its hyphenated string form.
///
/// This spares the Python uuid module, which imports threading via platform and
/// subprocess. Module cloning unloads them, and importing threading again from a
/// ddtrace background thread hangs Python < 3.13 at exit.
///
/// As RFC 9562 recommends, and like uuid.uuid4 (os.urandom), the random bits
/// come from the OS CSPRNG. from_random_bytes sets the version and variant bits.
#[pyfunction]
pub fn uuid4() -> String {
    let mut bytes = [0u8; 16];
    if OsRng.try_fill_bytes(&mut bytes).is_err() {
        if !OS_RNG_FAILURE_LOGGED.swap(true, Ordering::Relaxed) {
            warn!("OsRng failed generating a UUID; falling back to thread-local SmallRng");
        }
        RNG.with(|rng| rng.borrow_mut().rng().fill(&mut bytes));
    }
    uuid::Builder::from_random_bytes(bytes)
        .into_uuid()
        .hyphenated()
        .to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;
    use std::sync::Mutex;

    // Serialize tests that mutate SECURE_RANDOM so they don't interfere with each other.
    static SECURE_RANDOM_TEST_LOCK: Mutex<()> = Mutex::new(());

    // Run `f` with SECURE_RANDOM set to `enabled`, restoring false even on panic.
    fn with_secure_random<F: FnOnce()>(enabled: bool, f: F) {
        let _guard = SECURE_RANDOM_TEST_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        SECURE_RANDOM.store(enabled, Ordering::Relaxed);
        let result = std::panic::catch_unwind(std::panic::AssertUnwindSafe(f));
        SECURE_RANDOM.store(false, Ordering::Relaxed);
        result.unwrap();
    }

    // Serialize tests that mutate env vars to avoid races between parallel test threads.
    static ENV_TEST_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn test_is_microvm_environment() {
        let _guard = ENV_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        std::env::set_var(
            "AWS_LAMBDA_MICROVM_IMAGE_ARN",
            "arn:aws:lambda:us-east-1::runtime:python3.12",
        );
        assert!(
            is_microvm_environment(),
            "expected is_microvm_environment() == true when ARN is set"
        );

        std::env::set_var("AWS_LAMBDA_MICROVM_IMAGE_ARN", "");
        assert!(
            !is_microvm_environment(),
            "expected is_microvm_environment() == false when ARN is empty"
        );

        std::env::remove_var("AWS_LAMBDA_MICROVM_IMAGE_ARN");
        assert!(
            !is_microvm_environment(),
            "expected is_microvm_environment() == false when ARN is unset"
        );
    }

    #[test]
    fn test_is_snapstart_environment() {
        let _guard = ENV_TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
        std::env::set_var("AWS_LAMBDA_INITIALIZATION_TYPE", "snap-start");
        assert!(
            is_snapstart_environment(),
            "expected is_snapstart_environment() == true when initialization type is snap-start"
        );

        std::env::set_var("AWS_LAMBDA_INITIALIZATION_TYPE", "on-demand");
        assert!(
            !is_snapstart_environment(),
            "expected is_snapstart_environment() == false when initialization type is on-demand"
        );

        std::env::remove_var("AWS_LAMBDA_INITIALIZATION_TYPE");
        assert!(
            !is_snapstart_environment(),
            "expected is_snapstart_environment() == false when initialization type is unset"
        );
    }

    #[test]
    fn test_secure_random_flag_reflects_stored_value() {
        with_secure_random(true, || {
            assert!(
                secure_random(),
                "secure_random() should return true after storing true"
            );
        });
        assert!(
            !secure_random(),
            "secure_random() should return false after restoring false"
        );
    }

    #[test]
    fn test_rand64bits_smallrng_path_produces_varied_64bit_values() {
        with_secure_random(false, || {
            let values: HashSet<u64> = (0..1000).map(|_| rand64bits()).collect();
            assert!(
                values.len() > 990,
                "Expected unique rand64bits values, got {} distinct in 1000",
                values.len()
            );
            assert!(
                values.iter().any(|value| value >> 32 != 0),
                "rand64bits never set bits above 32"
            );
        });
    }

    #[test]
    fn test_rand64bits_osrng_path_produces_varied_64bit_values() {
        with_secure_random(true, || {
            let values: HashSet<u64> = (0..100).map(|_| rand64bits()).collect();
            assert!(
                values.len() > 90,
                "OsRng path in rand64bits produced insufficient diversity: {} distinct in 100",
                values.len()
            );
            assert!(
                values.iter().any(|value| value >> 32 != 0),
                "OsRng path in rand64bits never set bits above 32"
            );
        });
    }

    #[test]
    fn test_seed_does_not_break_rng() {
        // seed() reseeds the thread-local SmallRng; verify it still produces values.
        seed();
        let values: HashSet<u64> = (0..10).map(|_| rand64bits()).collect();
        assert!(!values.is_empty());
    }

    #[cfg(unix)]
    #[test]
    fn test_discard_after_fork_reseeds_on_next_draw() {
        with_secure_random(false, || {
            rand64bits();
            discard_after_fork();
            assert!(RNG.with(|rng| rng.borrow().rng.is_none()));
            let values: HashSet<u64> = (0..10).map(|_| rand64bits()).collect();
            assert_eq!(values.len(), 10);
            assert!(RNG.with(|rng| rng.borrow().rng.is_some()));
        });
    }

    #[cfg(unix)]
    #[test]
    fn test_discard_after_fork_skips_a_borrowed_rng() {
        // seed() always fills this thread's RNG; rand64bits() would skip it while another test has
        // secure mode on, and the assertion below would then fail.
        seed();
        RNG.with(|rng| {
            let _borrow = rng.borrow_mut();
            // Must not panic: a panic in the extern "C" handler aborts the process.
            discard_after_fork();
        });
        assert!(RNG.with(|rng| rng.borrow().rng.is_some()));
    }

    #[test]
    fn test_generate_128bit_trace_id_layout_and_random_payload() {
        let mut lows = HashSet::new();
        for _ in 0..100 {
            let id = generate_128bit_trace_id();
            let timestamp = (id >> 96) as u32;
            let middle = ((id >> 64) & 0xFFFF_FFFF) as u32;
            lows.insert(id as u64);

            assert!(
                timestamp > 1_577_836_800,
                "timestamp {timestamp} is before 2020"
            );
            assert!(
                timestamp < 4_102_444_800,
                "timestamp {timestamp} is after 2100"
            );
            assert_eq!(
                middle, 0,
                "middle 32 bits of trace ID should be zero, got {id:#034x}"
            );
        }

        assert!(
            lows.len() > 90,
            "Low 64 bits of trace IDs are not random enough: {} distinct in 100",
            lows.len()
        );
    }

    #[test]
    fn test_uuid4_is_a_random_version_4_uuid() {
        let mut seen = HashSet::new();
        for _ in 0..100 {
            let value = uuid4();
            let parsed = uuid::Uuid::try_parse(&value).unwrap();
            assert_eq!(parsed.get_version_num(), 4, "{value}");
            assert_eq!(parsed.get_variant(), uuid::Variant::RFC4122, "{value}");
            assert_eq!(value, parsed.hyphenated().to_string());
            seen.insert(value);
        }
        assert_eq!(seen.len(), 100);
    }
}

/// Register the rand module functions, and the fork handler that reseeds the RNG in child
/// processes.
///
/// The fork handler is native, rather than a ddtrace.internal.forksafe hook, so the extension
/// imports no Python module and needs no Python code to be safe. It also covers forks that
/// bypass os.register_at_fork, such as uWSGI's, and runs before every Python after-fork hook,
/// some of which generate IDs.
pub fn register_rand(m: &Bound<'_, PyModule>) -> PyResult<()> {
    // Once: the module can be initialized more than once in a process (subinterpreters), and
    // each initialization must not re-read the environment (std::env::var is not thread-safe
    // against a concurrent setenv) nor register another pthread_atfork handler.
    INIT.call_once(|| {
        // Release store: any thread that subsequently does an Acquire load will see this value,
        // even if it was created before module import.
        SECURE_RANDOM.store(is_microvm_environment() || is_snapstart_environment(), Ordering::Release);

        #[cfg(unix)]
        {
            // SAFETY: discard_after_fork is an extern "C" fn with no arguments, and stays loaded
            // for the life of the process: CPython never unloads an extension module.
            let result = unsafe { libc::pthread_atfork(None, None, Some(discard_after_fork)) };
            if result != 0 {
                warn!("failed to register the RNG fork handler (error {result}): child processes may repeat the IDs of their parent");
            }
        }
    });

    m.add_function(wrap_pyfunction!(seed, m)?)?;
    m.add_function(wrap_pyfunction!(rand64bits, m)?)?;
    m.add_function(wrap_pyfunction!(generate_128bit_trace_id, m)?)?;
    m.add_function(wrap_pyfunction!(uuid4, m)?)?;
    Ok(())
}
