//! Approach C: a persistent test host.
//!
//! The host stays alive across edits. For each `run <path>` request on stdin it copies the freshly built
//! test artifact into a fixed slot (`$TEST_HOST_SLOT/gen.<n>.dylib`), `dlopen()`s it, calls the `main` symbol that
//! rustc's test harness generated (the artifact is a normal `rustc --test` output relinked with
//! `-C link-arg=-dynamiclib`, so `main` is exported), captures stdout/stderr into a file, `dlclose()`s the previous
//! generation and deletes its slot file. Reply: `done code=<exit> load_ms=<..> run_ms=<..> out=<file>`.
//!
//! Only std plus hand-declared libc symbols (`dlopen`, `dlsym`, `dlclose`, `dup`, `dup2`, `open`, `fork`, ...).
//!
//! Limits (see README): libtest calls `process::exit(101)` when a test fails, which would take the host down, so
//! `TEST_HOST_ISOLATE=1` runs each generation in a forked child (the host and its slot stay persistent but code is
//! loaded in the child). On macOS an image with thread-locals is never really unmapped by `dlclose`, so in-process
//! mode leaks address space per generation (not disk); the slot file is deleted regardless.
use std::env;
use std::ffi::{c_char, c_int, c_void, CString};
use std::fs;
use std::io::{self, BufRead, Write};
use std::path::PathBuf;
use std::time::Instant;

#[cfg(target_os = "macos")]
const RTLD_LOCAL_NOW: c_int = 2 | 4;
#[cfg(not(target_os = "macos"))]
const RTLD_LOCAL_NOW: c_int = 2;
#[cfg(target_os = "macos")]
const O_WRONLY_CREAT_TRUNC: c_int = 0x1 | 0x200 | 0x400;
#[cfg(not(target_os = "macos"))]
const O_WRONLY_CREAT_TRUNC: c_int = 0x1 | 0x40 | 0x200;

extern "C" {
    fn dlopen(path: *const c_char, flags: c_int) -> *mut c_void;
    fn dlsym(handle: *mut c_void, name: *const c_char) -> *mut c_void;
    fn dlclose(handle: *mut c_void) -> c_int;
    fn dlerror() -> *const c_char;
    fn dup(fd: c_int) -> c_int;
    fn dup2(from: c_int, to: c_int) -> c_int;
    fn close(fd: c_int) -> c_int;
    fn open(path: *const c_char, flags: c_int, ...) -> c_int;
    fn fork() -> c_int;
    fn waitpid(pid: c_int, status: *mut c_int, options: c_int) -> c_int;
    fn _exit(code: c_int) -> !;
}

type TestMain = unsafe extern "C" fn(c_int, *const *const c_char) -> c_int;

struct Host {
    slot: PathBuf,
    generation: u64,
    prev: Option<(*mut c_void, PathBuf)>,
    argv: Vec<CString>,
    isolate: bool,
}

fn last_error() -> String {
    unsafe {
        let e = dlerror();
        if e.is_null() {
            "unknown dl error".into()
        } else {
            std::ffi::CStr::from_ptr(e).to_string_lossy().into_owned()
        }
    }
}

/// Load `file`, run its `main`, return its exit code. The caller has already redirected stdout/stderr.
unsafe fn load_and_run(file: &std::path::Path, argv: &[CString], keep_handle: bool) -> Result<(c_int, *mut c_void, f64, f64), String> {
    let t0 = Instant::now();
    let c = CString::new(file.to_string_lossy().as_bytes()).map_err(|e| e.to_string())?;
    let handle = dlopen(c.as_ptr(), RTLD_LOCAL_NOW);
    if handle.is_null() {
        return Err(format!("dlopen: {}", last_error()));
    }
    let sym = dlsym(handle, b"main\0".as_ptr().cast());
    if sym.is_null() {
        return Err(format!("dlsym main: {}", last_error()));
    }
    let load_ms = t0.elapsed().as_secs_f64() * 1e3;
    let f: TestMain = std::mem::transmute(sym);
    let ptrs: Vec<*const c_char> = argv.iter().map(|a| a.as_ptr()).chain(std::iter::once(std::ptr::null())).collect();
    let t1 = Instant::now();
    let code = f(argv.len() as c_int, ptrs.as_ptr());
    let run_ms = t1.elapsed().as_secs_f64() * 1e3;
    if !keep_handle {
        dlclose(handle);
        return Ok((code, std::ptr::null_mut(), load_ms, run_ms));
    }
    Ok((code, handle, load_ms, run_ms))
}

impl Host {
    fn run(&mut self, artifact: &str, out_file: &str) -> String {
        self.generation += 1;
        let gen_path = self.slot.join(format!("gen.{}.dylib", self.generation));
        if let Err(e) = fs::copy(artifact, &gen_path) {
            return format!("error copy: {e}");
        }
        let _ = io::stdout().flush();
        let out_c = CString::new(out_file).unwrap();
        let (saved_out, saved_err, fd) = unsafe {
            let fd = open(out_c.as_ptr(), O_WRONLY_CREAT_TRUNC, 0o644 as c_int);
            let so = dup(1);
            let se = dup(2);
            dup2(fd, 1);
            dup2(fd, 2);
            (so, se, fd)
        };
        let result: Result<(c_int, f64, f64), String> = if self.isolate {
            unsafe {
                let pid = fork();
                if pid == 0 {
                    let r = load_and_run(&gen_path, &self.argv, false);
                    let _ = io::stdout().flush();
                    _exit(match r { Ok((code, ..)) => code, Err(_) => 127 });
                }
                let t = Instant::now();
                let mut status: c_int = 0;
                waitpid(pid, &mut status, 0);
                let code = if status & 0x7f == 0 { (status >> 8) & 0xff } else { 128 + (status & 0x7f) };
                Ok((code, 0.0, t.elapsed().as_secs_f64() * 1e3))
            }
        } else {
            unsafe { load_and_run(&gen_path, &self.argv, true) }.map(|(code, handle, l, r)| {
                // Retire the previous generation only after the new one has run (slot semantics: one file alive).
                if let Some((h, p)) = self.prev.take() {
                    unsafe { dlclose(h) };
                    let _ = fs::remove_file(p);
                }
                self.prev = Some((handle, gen_path.clone()));
                (code, l, r)
            })
        };
        unsafe {
            dup2(saved_out, 1);
            dup2(saved_err, 2);
            close(saved_out);
            close(saved_err);
            close(fd);
        }
        if self.isolate {
            let _ = fs::remove_file(&gen_path);
        }
        match result {
            Ok((code, l, r)) => format!("done code={code} load_ms={l:.3} run_ms={r:.3} out={out_file}"),
            Err(e) => {
                let _ = fs::remove_file(&gen_path);
                format!("error {e}")
            }
        }
    }
}

fn main() {
    let slot = PathBuf::from(env::var("TEST_HOST_SLOT").unwrap_or_else(|_| ".test-host-slot".into()));
    fs::create_dir_all(&slot).expect("slot dir");
    // Start from an empty slot: a previous host's generations are stale by definition.
    if let Ok(rd) = fs::read_dir(&slot) {
        for e in rd.flatten() {
            let _ = fs::remove_file(e.path());
        }
    }
    let argv: Vec<CString> = env::args().filter_map(|a| CString::new(a).ok()).collect();
    let mut host = Host { slot, generation: 0, prev: None, argv, isolate: env::var("TEST_HOST_ISOLATE").map_or(false, |v| v == "1") };
    println!("ready pid={} isolate={}", std::process::id(), host.isolate);
    let stdin = io::stdin();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let mut it = line.splitn(3, ' ');
        match (it.next(), it.next(), it.next()) {
            (Some("run"), Some(artifact), Some(out)) => {
                let reply = host.run(artifact, out);
                println!("{reply}");
            }
            (Some("quit"), ..) => break,
            _ => println!("error bad request"),
        }
        let _ = io::stdout().flush();
    }
    if let Some((h, p)) = host.prev.take() {
        unsafe { dlclose(h) };
        let _ = fs::remove_file(p);
    }
}
