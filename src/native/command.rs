use crate::boundary::{detach_unless_finalizing, panic_error};
use pyo3::prelude::*;
use pyo3::types::{PyBytes, PyModule};
use std::collections::HashMap;
use std::io::{self, Write};
use std::panic::{self, AssertUnwindSafe};
use std::path::PathBuf;
use std::process::{Child, Command, ExitStatus, Output, Stdio};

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

fn spawn(
    args: &[String],
    cwd: Option<&PathBuf>,
    piped_stdin: bool,
    env: &HashMap<String, String>,
) -> io::Result<Child> {
    let (program, rest) = args
        .split_first()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "empty command"))?;
    let mut command = Command::new(program);
    command
        .args(rest)
        .envs(env)
        .stdin(if piped_stdin {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Some(cwd) = cwd {
        command.current_dir(cwd);
    }
    command.spawn()
}

fn communicate(mut child: Child, input: Option<&[u8]>) -> io::Result<Output> {
    let (Some(mut stdin), Some(input)) = (child.stdin.take(), input) else {
        return child.wait_with_output();
    };
    std::thread::scope(|scope| {
        let writer = scope.spawn(move || match stdin.write_all(input) {
            Err(e) if e.kind() == io::ErrorKind::BrokenPipe => Ok(()),
            result => result,
        });
        let output = child.wait_with_output();
        let written = writer
            .join()
            .unwrap_or_else(|payload| panic::resume_unwind(payload));
        written.and(output)
    })
}

#[pyfunction]
#[pyo3(signature = (args, cwd=None, input=None, env=None))]
fn run_command<'py>(
    py: Python<'py>,
    args: Vec<String>,
    cwd: Option<PathBuf>,
    input: Option<Vec<u8>>,
    env: Option<HashMap<String, String>>,
) -> PyResult<(i32, Bound<'py, PyBytes>, Bound<'py, PyBytes>)> {
    // Spawned with the GIL held, so that Python code cannot change the environment while it is read.
    let child = panic::catch_unwind(AssertUnwindSafe(|| {
        spawn(
            &args,
            cwd.as_ref(),
            input.is_some(),
            &env.unwrap_or_default(),
        )
    }))
    .map_err(|payload| panic_error(payload, "command"))??;
    let work =
        move || panic::catch_unwind(AssertUnwindSafe(|| communicate(child, input.as_deref())));
    let output =
        detach_unless_finalizing(py, work).map_err(|payload| panic_error(payload, "command"))??;
    Ok((
        returncode(output.status),
        PyBytes::new(py, &output.stdout),
        PyBytes::new(py, &output.stderr),
    ))
}

pub fn register_command(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add_function(wrap_pyfunction!(run_command, m)?)?;
    Ok(())
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    fn run(
        args: &[String],
        input: Option<&[u8]>,
        env: &HashMap<String, String>,
    ) -> io::Result<Output> {
        communicate(spawn(args, None, input.is_some(), env)?, input)
    }

    fn sh(script: &str, input: Option<&[u8]>, env: &[(&str, &str)]) -> Output {
        let args = ["sh", "-c", script].map(String::from);
        let env = env
            .iter()
            .map(|(k, v)| (k.to_string(), v.to_string()))
            .collect();
        run(&args, input, &env).unwrap()
    }

    #[test]
    fn captures_output_and_exit_code() {
        let output = sh("printf out; printf err >&2; exit 3", None, &[]);
        assert_eq!(output.stdout, b"out");
        assert_eq!(output.stderr, b"err");
        assert_eq!(returncode(output.status), 3);
    }

    #[test]
    fn stdin_is_empty_without_input() {
        assert_eq!(sh("wc -c", None, &[]).stdout.trim_ascii(), b"0");
    }

    #[test]
    fn writes_large_input_while_reading_output() {
        let input = vec![b'x'; 1 << 20];
        let output = sh("cat", Some(&input), &[]);
        assert_eq!(output.stdout, input);
    }

    #[test]
    fn child_exiting_before_reading_input_is_not_an_error() {
        let input = vec![b'x'; 1 << 20];
        assert_eq!(returncode(sh("exit 0", Some(&input), &[]).status), 0);
    }

    #[test]
    fn adds_env_on_top_of_inherited_environment() {
        let output = sh(
            "printf %s:%s \"$DD_TEST_RUN_COMMAND\" \"$PATH\"",
            None,
            &[("DD_TEST_RUN_COMMAND", "1")],
        );
        let path = std::env::var("PATH").unwrap();
        assert_eq!(output.stdout, format!("1:{path}").into_bytes());
    }

    #[test]
    fn reports_signals_as_negative_codes() {
        assert_eq!(returncode(sh("kill -9 $$", None, &[]).status), -9);
    }

    #[test]
    fn missing_program_is_not_found() {
        let args = ["/nonexistent/program".to_string()];
        let error = run(&args, None, &HashMap::new()).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
    }
}
