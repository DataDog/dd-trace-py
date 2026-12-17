use crate::boundary::{detach_unless_finalizing, panic_error};
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyModule};
use std::collections::HashMap;
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::panic::{self, AssertUnwindSafe};
use std::path::PathBuf;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::time::{Duration, Instant};

const MAX_POLL_INTERVAL: Duration = Duration::from_millis(20);
const TERMINATION_GRACE: Duration = Duration::from_secs(1);

fn returncode(status: ExitStatus) -> i32 {
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return -signal;
        }
    }
    status.code().unwrap_or(-1)
}

#[cfg(target_os = "linux")]
fn memfd() -> io::Result<File> {
    use std::os::fd::FromRawFd;
    // The raw syscall, not the libc wrapper, which glibc only has since 2.27.
    // SAFETY: the name is NUL-terminated, and the flags are valid.
    let fd = unsafe {
        libc::syscall(
            libc::SYS_memfd_create,
            c"ddtrace-command".as_ptr(),
            libc::MFD_CLOEXEC,
        )
    };
    if fd < 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: the descriptor was just created and nothing else owns it.
    Ok(unsafe { File::from_raw_fd(fd as i32) })
}

fn scratch_file() -> io::Result<File> {
    #[cfg(target_os = "linux")]
    if let Ok(file) = memfd() {
        return Ok(file);
    }
    tempfile::tempfile()
        .map_err(|e| io::Error::other(format!("cannot create the command's output file: {e}")))
}

fn read_back(mut file: File) -> io::Result<Vec<u8>> {
    let mut data = Vec::new();
    file.seek(SeekFrom::Start(0))?;
    file.read_to_end(&mut data)?;
    Ok(data)
}

struct Running {
    child: Child,
    stdout: File,
    stderr: File,
}

fn spawn(
    args: &[OsString],
    cwd: Option<&PathBuf>,
    input: Option<&[u8]>,
    env: &HashMap<OsString, OsString>,
) -> io::Result<Running> {
    let (program, rest) = args
        .split_first()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "empty command"))?;
    let stdin = match input {
        Some(input) => {
            let mut file = scratch_file()?;
            file.write_all(input)?;
            file.seek(SeekFrom::Start(0))?;
            Stdio::from(file)
        }
        None => Stdio::null(),
    };
    let stdout = scratch_file()?;
    let stderr = scratch_file()?;
    let mut command = Command::new(program);
    command
        .args(rest)
        .envs(env)
        .stdin(stdin)
        .stdout(stdout.try_clone()?)
        .stderr(stderr.try_clone()?);
    if let Some(cwd) = cwd {
        command.current_dir(cwd);
    }
    Ok(Running {
        child: command.spawn()?,
        stdout,
        stderr,
    })
}

fn wait_until(child: &mut Child, deadline: Instant) -> io::Result<Option<ExitStatus>> {
    let mut interval = Duration::from_millis(1);
    loop {
        let status = match child.try_wait() {
            #[cfg(unix)]
            Err(e) if e.raw_os_error() == Some(libc::ECHILD) => {
                use std::os::unix::process::ExitStatusExt;
                Some(ExitStatus::from_raw(0))
            }
            result => result?,
        };
        if let Some(status) = status {
            return Ok(Some(status));
        }
        let now = Instant::now();
        if now >= deadline {
            return Ok(None);
        }
        std::thread::sleep(interval.min(deadline - now));
        interval = (interval * 2).min(MAX_POLL_INTERVAL);
    }
}

fn terminate(child: &mut Child) {
    #[cfg(unix)]
    {
        // SAFETY: the child is not reaped yet, so its id cannot have been reused.
        unsafe {
            libc::kill(child.id() as libc::pid_t, libc::SIGTERM);
        }
        if let Ok(Some(_)) = wait_until(child, Instant::now() + TERMINATION_GRACE) {
            return;
        }
    }
    let _ = child.kill();
    let _ = wait_until(child, Instant::now() + TERMINATION_GRACE);
}

fn wait(child: &mut Child, timeout: Duration) -> io::Result<ExitStatus> {
    match wait_until(child, Instant::now() + timeout)? {
        Some(status) => Ok(status),
        None => {
            terminate(child);
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!("command timed out after {}s", timeout.as_secs_f64()),
            ))
        }
    }
}

fn finish(mut running: Running, timeout: Duration) -> io::Result<(i32, Vec<u8>, Vec<u8>)> {
    let status = wait(&mut running.child, timeout)?;
    Ok((
        returncode(status),
        read_back(running.stdout)?,
        read_back(running.stderr)?,
    ))
}

#[pyfunction]
#[pyo3(signature = (args, *, timeout, cwd=None, input=None, env=None))]
fn run_command<'py>(
    py: Python<'py>,
    args: Vec<OsString>,
    timeout: f64,
    cwd: Option<PathBuf>,
    input: Option<Vec<u8>>,
    env: Option<HashMap<OsString, OsString>>,
) -> PyResult<(i32, Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    let timeout = Duration::try_from_secs_f64(timeout)
        .map_err(|e| PyValueError::new_err(format!("invalid timeout: {e}")))?;
    // Spawned with the GIL held, so that Python code cannot change the environment while it is read.
    let running = panic::catch_unwind(AssertUnwindSafe(|| {
        spawn(
            &args,
            cwd.as_ref(),
            input.as_deref(),
            &env.unwrap_or_default(),
        )
    }))
    .map_err(|payload| panic_error(payload, "command"))??;
    let work = move || panic::catch_unwind(AssertUnwindSafe(|| finish(running, timeout)));
    let (code, stdout, stderr) =
        detach_unless_finalizing(py, work).map_err(|payload| panic_error(payload, "command"))??;
    Ok((code, PyBytes::new(py, &stdout), PyBytes::new(py, &stderr)))
}

pub fn register_command(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(run_command, m)?)?;
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::ffi::OsStr;

    const TIMEOUT: Duration = Duration::from_secs(30);

    fn run(
        args: &[OsString],
        input: Option<&[u8]>,
        env: &HashMap<OsString, OsString>,
        timeout: Duration,
    ) -> io::Result<(i32, Vec<u8>, Vec<u8>)> {
        finish(spawn(args, None, input, env)?, timeout)
    }

    fn sh(script: &str, input: Option<&[u8]>, env: &[(&str, &str)]) -> (i32, Vec<u8>, Vec<u8>) {
        let args = ["sh", "-c", script].map(OsString::from);
        let env = env
            .iter()
            .map(|(k, v)| (OsString::from(k), OsString::from(v)))
            .collect();
        run(&args, input, &env, TIMEOUT).unwrap()
    }

    #[test]
    fn captures_output_and_exit_code() {
        assert_eq!(
            sh("printf out; printf err >&2; exit 3", None, &[]),
            (3, b"out".to_vec(), b"err".to_vec())
        );
    }

    #[test]
    fn stdin_is_empty_without_input() {
        assert_eq!(sh("wc -c", None, &[]).1.trim_ascii(), b"0");
    }

    #[test]
    fn passes_large_input_and_output() {
        let input = vec![b'x'; 1 << 20];
        let (_, stdout, _) = sh("cat; head -c 1048576 /dev/zero >&2", Some(&input), &[]);
        assert_eq!(stdout, input);
    }

    #[test]
    fn adds_env_on_top_of_inherited_environment() {
        let (_, stdout, _) = sh(
            "printf %s:%s \"$DD_TEST_RUN_COMMAND\" \"$PATH\"",
            None,
            &[("DD_TEST_RUN_COMMAND", "1")],
        );
        let path = std::env::var("PATH").unwrap();
        assert_eq!(stdout, format!("1:{path}").into_bytes());
    }

    #[test]
    fn reports_signals_as_negative_codes() {
        assert_eq!(sh("kill -9 $$", None, &[]).0, -9);
    }

    #[test]
    fn missing_program_is_not_found() {
        let args = [OsString::from("/nonexistent/program")];
        let error = run(&args, None, &HashMap::new(), TIMEOUT).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
    }

    fn timed_out(script: &str, script_args: &[&OsStr]) -> Duration {
        let mut args = ["sh", "-c", script, "sh"].map(OsString::from).to_vec();
        args.extend(script_args.iter().map(|arg| arg.to_os_string()));
        let start = Instant::now();
        let error = run(&args, None, &HashMap::new(), Duration::from_millis(200)).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        start.elapsed()
    }

    #[test]
    fn timeout_lets_the_command_clean_up() {
        let marker = tempfile::NamedTempFile::new().unwrap().into_temp_path();
        std::fs::remove_file(&marker).unwrap();
        let script = "trap 'touch \"$1\"; exit 1' TERM; while :; do sleep 0.05; done";

        assert!(timed_out(script, &[marker.as_os_str()]) < TERMINATION_GRACE);
        assert!(marker.exists());
    }

    #[test]
    fn timeout_kills_a_command_that_ignores_termination() {
        let elapsed = timed_out("trap '' TERM; while :; do sleep 0.05; done", &[]);

        assert!(elapsed >= TERMINATION_GRACE);
        assert!(elapsed < 2 * TERMINATION_GRACE + Duration::from_secs(1));
    }
}
