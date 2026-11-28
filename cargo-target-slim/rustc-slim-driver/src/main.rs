//! Approach B: a custom rustc driver that gives codegen units stable, overwrite-in-place object names.
//!
//! Why: with incremental compilation rustc builds `OutputFilenames` with a random `invocation_temp`
//! token (`rustc_interface::util::build_output_filenames`), so every session emits
//! `<crate>-<hash>.<cgu>.<TOKEN>.rcgu.o`. Cargo (stable 1.100, layout v2) keeps the unit's `out/`
//! directory, so the previous session's objects are never overwritten and pile up.
//!
//! How: `OutputFilenames` is fed into the query system (`feed.output_filenames`) before any callback,
//! so it cannot be replaced through `override_queries`. In `after_expansion` (before codegen starts) this
//! driver rebuilds the value with `OutputFilenames::new(.., invocation_temp = None, ..)` from its own
//! public accessors and overwrites the existing allocation in place. The result is
//! `<crate>-<hash>.<cgu>.rcgu.o`: the same slot in every session; `rustc_fs_util::link_or_copy` removes an
//! existing destination before hard-linking, so a rewritten CGU replaces the old object.
//!
//! Invocation: `RUSTC_WRAPPER=rustc-slim-driver` (cargo passes the real rustc path as argv[1]); anything that
//! is not a real compile (`-vV`, `--print`, no input) is exec'd unchanged.
//!
//! Needs nightly + `rustup component add rustc-dev llvm-tools` because it links rustc's internal crates.
//! The `unsafe` in-place overwrite relies on the private layout staying the same type, which holds by
//! construction (same type, same allocation), but it is not a supported API.
#![feature(rustc_private)]

extern crate rustc_driver;
extern crate rustc_interface;
extern crate rustc_middle;
extern crate rustc_session;

use std::env;
use std::fs::OpenOptions;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::process::{exit, Command, ExitCode};
use std::sync::Arc;

use rustc_driver::{Callbacks, Compilation};
use rustc_interface::interface;
use rustc_middle::ty::TyCtxt;
use rustc_session::config::OutputFilenames;

struct SlimCallbacks;

impl Callbacks for SlimCallbacks {
    fn after_expansion<'tcx>(&mut self, _compiler: &interface::Compiler, tcx: TyCtxt<'tcx>) -> Compilation {
        if env::var("RUSTC_SLIM_DRIVER_KEEP_TEMP").is_ok() {
            return Compilation::Continue;
        }
        let sess = tcx.sess;
        let current: &Arc<OutputFilenames> = tcx.output_filenames(());
        // Recover the private fields through the public accessors.
        let iface = current.interface_path(); // <out_dir>/lib<crate_stem>.rs
        let out_dir = iface.parent().map(Path::to_path_buf).unwrap_or_default();
        let crate_stem = iface
            .file_name()
            .and_then(|n| n.to_str())
            .and_then(|n| n.strip_prefix("lib"))
            .and_then(|n| n.strip_suffix(".rs"))
            .unwrap_or_default()
            .to_string();
        let filestem = current
            .with_extension("x")
            .file_name()
            .and_then(|n| n.to_str())
            .and_then(|n| n.strip_suffix(".x"))
            .unwrap_or_default()
            .to_string();
        if crate_stem.is_empty() || filestem.is_empty() {
            return Compilation::Continue;
        }
        let fresh = OutputFilenames::new(
            out_dir,
            crate_stem,
            filestem,
            current.single_output_file.clone(),
            sess.io.temps_dir.clone(),
            None, // <- the whole point: no per-invocation token
            sess.opts.unstable_opts.split_dwarf_out_dir.clone(),
            String::new(), // extra-filename is already part of both stems
            current.outputs.clone(),
        );
        // Sanity: only the CGU temp names may change.
        debug_assert_eq!(fresh.with_extension("o"), current.with_extension("o"));
        // SAFETY: same type, same allocation; nothing has read the temp names yet (codegen starts after this hook)
        // and the field is `#[stable_hash(ignore)]`, so no query key depends on it.
        unsafe {
            let slot = Arc::as_ptr(current) as *mut OutputFilenames;
            let old = std::ptr::replace(slot, fresh);
            drop(old);
        }
        if let Ok(path) = env::var("RUSTC_SLIM_DRIVER_LOG") {
            if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
                let _ = writeln!(f, "{}\tdriver\tstable-temp-names", sess.opts.crate_name.clone().unwrap_or_default());
            }
        }
        Compilation::Continue
    }
}

fn sysroot_of(rustc: &str) -> Option<String> {
    let out = Command::new(rustc).arg("--print").arg("sysroot").output().ok()?;
    out.status.success().then(|| String::from_utf8_lossy(&out.stdout).trim().to_string())
}

fn passthrough(rustc: &str, rest: &[String]) -> ! {
    match Command::new(rustc).args(rest).status() {
        Ok(s) => exit(s.code().unwrap_or(1)),
        Err(e) => {
            eprintln!("rustc-slim-driver: cannot run {rustc}: {e}");
            exit(1)
        }
    }
}

fn main() -> ExitCode {
    let argv: Vec<String> = env::args().skip(1).collect();
    let Some(rustc) = argv.first().cloned() else {
        eprintln!("usage: set RUSTC_WRAPPER=rustc-slim-driver (cargo passes the real rustc as argv[1])");
        return ExitCode::from(2);
    };
    let rest: Vec<String> = argv[1..].to_vec();
    let is_compile = rest.iter().any(|a| a == "--crate-name") && !rest.iter().any(|a| a == "-vV" || a.starts_with("--print"));
    if !is_compile {
        passthrough(&rustc, &rest);
    }
    if let Some(inner) = env::var_os("RUSTC_SLIM_DRIVER_COUNT") {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(PathBuf::from(inner)) {
            let name = rest.iter().position(|a| a == "--crate-name").and_then(|i| rest.get(i + 1)).cloned().unwrap_or_default();
            let _ = writeln!(f, "{name}\tcompile\tdriver");
        }
    }
    let Some(sysroot) = sysroot_of(&rustc) else {
        passthrough(&rustc, &rest);
    };
    let mut args: Vec<String> = Vec::with_capacity(rest.len() + 3);
    args.push(rustc);
    args.extend(rest);
    if !args.iter().any(|a| a == "--sysroot") {
        args.push("--sysroot".into());
        args.push(sysroot);
    }
    rustc_driver::catch_with_exit_code(|| {
        rustc_driver::install_ice_hook(rustc_driver::DEFAULT_BUG_REPORT_URL, |_| ());
        rustc_driver::compiler_entrypoint(&args, &mut SlimCallbacks);
    })
}
