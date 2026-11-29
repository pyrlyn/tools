//! rustc-slim: a prototype `build.rustc-wrapper` (standard library only).
//!
//! Cargo runs `rustc-slim <rustc> <rustc args...>`. For a real compile (one with
//! `--crate-name` and `--out-dir`) the wrapper:
//!
//! 1. snapshots the unit's `--out-dir`,
//! 2. optionally (`RUSTC_SLIM_REUSE=1`) replays a cached output when the hash of the
//!    inputs (args, sources listed in the previous dep-info, direct `--extern` files,
//!    `CARGO_*` env and dep-info `env-dep` vars, rustc binary) matches an earlier compile,
//! 3. otherwise runs rustc, teeing stderr so Cargo still sees JSON artifact messages in order,
//! 4. after a successful compile atomically removes the stale `*.rcgu.o` files of the same
//!    unit (`RUSTC_SLIM_CLEAN=0` disables this), and optionally stores the outputs.
//!
//! Everything else (`rustc -vV`, `--print ...`, no `--out-dir`) is passed through untouched.
//!
//! Environment:
//! - `RUSTC_SLIM_CLEAN`   `0` disables stale-object removal (default on)
//! - `RUSTC_SLIM_REUSE`   `1` enables the content-hash output cache
//! - `RUSTC_SLIM_CACHE`   cache directory (required for reuse)
//! - `RUSTC_SLIM_KEEP`    entries kept per unit (default 4)
//! - `RUSTC_SLIM_LOG`     file that receives one tab-separated line per action
//! - `RUSTC_SLIM_INNER_WRAPPER` another wrapper to run between us and rustc (for example sccache)

use std::collections::hash_map::DefaultHasher;
use std::collections::HashSet;
use std::env;
use std::ffi::OsString;
use std::fs::{self, OpenOptions};
use std::hash::Hasher;
use std::io::{self, BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{exit, Command, Stdio};
use std::time::{Instant, SystemTime, UNIX_EPOCH};

/// The parts of a rustc command line the wrapper cares about.
#[derive(Debug, Default, PartialEq)]
struct Invocation {
    crate_name: String,
    out_dir: PathBuf,
    extra_filename: String,
    incremental: Option<PathBuf>,
    emit: Vec<String>,
    input: Option<String>,
    externs: Vec<PathBuf>,
    passthrough: bool,
}

/// Returns `None` when the command line must be passed through untouched.
fn parse_args(args: &[String]) -> Option<Invocation> {
    let mut inv = Invocation::default();
    let mut crate_name = None;
    let mut out_dir = None;
    let mut i = 0;
    while i < args.len() {
        let a = args[i].as_str();
        let next = |i: &mut usize| -> Option<String> {
            *i += 1;
            args.get(*i).cloned()
        };
        match a {
            "--crate-name" => crate_name = next(&mut i),
            "--out-dir" => out_dir = next(&mut i),
            "--emit" => {
                if let Some(v) = next(&mut i) {
                    inv.emit.extend(v.split(',').map(str::to_owned));
                }
            }
            "-C" | "--codegen" => {
                if let Some(v) = next(&mut i) {
                    apply_codegen(&mut inv, &v);
                }
            }
            "--extern" => {
                if let Some(v) = next(&mut i) {
                    push_extern(&mut inv, &v);
                }
            }
            "--print" | "-V" | "--version" | "-vV" | "--help" | "-h" => return None,
            _ => {
                if let Some(v) = a.strip_prefix("--crate-name=") {
                    crate_name = Some(v.to_owned());
                } else if let Some(v) = a.strip_prefix("--out-dir=") {
                    out_dir = Some(v.to_owned());
                } else if let Some(v) = a.strip_prefix("--emit=") {
                    inv.emit.extend(v.split(',').map(str::to_owned));
                } else if let Some(v) = a.strip_prefix("--extern=") {
                    push_extern(&mut inv, v);
                } else if a.starts_with("--print=") {
                    return None;
                } else if let Some(v) = a.strip_prefix("-C") {
                    if !v.is_empty() {
                        apply_codegen(&mut inv, v);
                    }
                } else if a.ends_with(".rs") && !a.starts_with('-') && inv.input.is_none() {
                    inv.input = Some(a.to_owned());
                }
            }
        }
        i += 1;
    }
    inv.crate_name = crate_name?;
    inv.out_dir = PathBuf::from(out_dir?);
    Some(inv)
}

fn apply_codegen(inv: &mut Invocation, kv: &str) {
    if let Some(v) = kv.strip_prefix("extra-filename=") {
        inv.extra_filename = v.to_owned();
    } else if let Some(v) = kv.strip_prefix("incremental=") {
        inv.incremental = Some(PathBuf::from(v));
    }
}

fn push_extern(inv: &mut Invocation, v: &str) {
    if let Some((_, path)) = v.split_once('=') {
        inv.externs.push(PathBuf::from(path));
    }
}

/// Objects that rustc leaves in `--out-dir` for one unit: `<crate>-<extra>.<cgu>.<session>.rcgu.o`.
/// Final executables get no `-C extra-filename`; their objects are `<crate>.<cgu>.<session>.rcgu.o`
/// (the out-dir is per unit in layout v2, and `<crate>-<hash>...` names of other units never start
/// with `<crate>.`).
fn is_unit_object(name: &str, crate_name: &str, extra: &str) -> bool {
    if !name.ends_with(".rcgu.o") {
        return false;
    }
    if extra.is_empty() {
        !crate_name.is_empty() && name.starts_with(&format!("{crate_name}."))
    } else {
        name.contains(extra)
    }
}

/// Pure selection of stale objects. `before` is the out-dir listing taken before rustc ran,
/// `after` the listing afterwards (name, mtime). A pre-existing object is stale when it was
/// not rewritten by this compile, and only if this compile produced at least one new object
/// (otherwise we cannot tell that the link used a fresh set).
fn stale_objects(
    before: &[(String, SystemTime)],
    after: &[(String, SystemTime)],
    start: SystemTime,
    crate_name: &str,
    extra: &str,
) -> Vec<String> {
    let before_names: HashSet<&str> = before.iter().map(|(n, _)| n.as_str()).collect();
    let produced_new = after
        .iter()
        .any(|(n, _)| is_unit_object(n, crate_name, extra) && !before_names.contains(n.as_str()));
    if !produced_new {
        return Vec::new();
    }
    after
        .iter()
        .filter(|(n, m)| {
            is_unit_object(n, crate_name, extra) && before_names.contains(n.as_str()) && *m < start
        })
        .map(|(n, _)| n.clone())
        .collect()
}

fn list_dir(dir: &Path) -> Vec<(String, SystemTime)> {
    let mut out = Vec::new();
    if let Ok(rd) = fs::read_dir(dir) {
        for e in rd.flatten() {
            if let (Ok(md), Some(name)) = (e.metadata(), e.file_name().to_str().map(str::to_owned))
            {
                if md.is_file() {
                    out.push((name, md.modified().unwrap_or(UNIX_EPOCH)));
                }
            }
        }
    }
    out
}

/// 128-bit content hash from two SipHash-1-3 streams (std `DefaultHasher::new()` uses fixed keys).
struct Hash128 {
    a: DefaultHasher,
    b: DefaultHasher,
}

impl Hash128 {
    fn new() -> Self {
        let mut a = DefaultHasher::new();
        a.write(b"rustc-slim/a");
        let mut b = DefaultHasher::new();
        b.write(b"rustc-slim/b");
        Hash128 { a, b }
    }
    fn field(&mut self, bytes: &[u8]) {
        let len = (bytes.len() as u64).to_le_bytes();
        self.a.write(&len);
        self.b.write(&len);
        self.a.write(bytes);
        self.b.write(bytes);
    }
    fn hex(&self) -> String {
        format!("{:016x}{:016x}", self.a.finish(), self.b.finish())
    }
}

/// Sources and env-dep names from a rustc dep-info (`.d`) file.
fn parse_dep_info(text: &str) -> (Vec<String>, Vec<String>) {
    let mut sources = Vec::new();
    let mut envs = Vec::new();
    let mut seen_rule = false;
    for line in text.lines() {
        if let Some(rest) = line.strip_prefix("# env-dep:") {
            let name = rest.split('=').next().unwrap_or(rest);
            envs.push(name.to_owned());
            continue;
        }
        if line.starts_with('#') || line.trim().is_empty() || seen_rule {
            continue;
        }
        seen_rule = true;
        let Some((_, deps)) = line.split_once(": ") else {
            continue;
        };
        let mut cur = String::new();
        let mut chars = deps.chars().peekable();
        while let Some(c) = chars.next() {
            match c {
                '\\' if chars.peek() == Some(&' ') => {
                    cur.push(' ');
                    chars.next();
                }
                ' ' => {
                    if !cur.is_empty() {
                        sources.push(std::mem::take(&mut cur));
                    }
                }
                _ => cur.push(c),
            }
        }
        if !cur.is_empty() {
            sources.push(cur);
        }
    }
    (sources, envs)
}

fn dep_info_path(inv: &Invocation) -> PathBuf {
    inv.out_dir
        .join(format!("{}{}.d", inv.crate_name, inv.extra_filename))
}

fn is_immutable_dependency(inv: &Invocation) -> bool {
    inv.input.as_deref().is_none_or(|p| {
        p.contains("/.cargo/registry/") || p.contains("/.cargo/git/") || p.contains("/rustc/")
    })
}

/// Cache key from everything the compile reads that we can see; `None` if anything is unreadable.
fn compute_key(rustc: &str, args: &[String], inv: &Invocation, prior_d: &str) -> Option<String> {
    let (sources, envs) = parse_dep_info(prior_d);
    if sources.is_empty() {
        return None;
    }
    let mut h = Hash128::new();
    h.field(rustc.as_bytes());
    let md = fs::metadata(rustc).ok()?;
    h.field(&md.len().to_le_bytes());
    let secs = md
        .modified()
        .ok()?
        .duration_since(UNIX_EPOCH)
        .ok()?
        .as_secs();
    h.field(&secs.to_le_bytes());
    for a in args {
        h.field(a.as_bytes());
    }
    h.field(env::current_dir().ok()?.to_string_lossy().as_bytes());
    let mut cargo_env: Vec<(String, String)> = env::vars()
        .filter(|(k, _)| k.starts_with("CARGO") && k != "CARGO_MAKEFLAGS")
        .collect();
    cargo_env.sort();
    for (k, v) in cargo_env {
        h.field(k.as_bytes());
        h.field(v.as_bytes());
    }
    for name in envs {
        h.field(name.as_bytes());
        h.field(env::var(&name).unwrap_or_default().as_bytes());
    }
    for s in &sources {
        h.field(s.as_bytes());
        h.field(&fs::read(s).ok()?);
    }
    for e in &inv.externs {
        h.field(e.to_string_lossy().as_bytes());
        h.field(&fs::read(e).ok()?);
    }
    Some(h.hex())
}

fn unit_id(inv: &Invocation) -> String {
    let mut h = Hash128::new();
    h.field(inv.out_dir.to_string_lossy().as_bytes());
    h.field(inv.crate_name.as_bytes());
    h.field(inv.extra_filename.as_bytes());
    h.hex()
}

fn log(msg: &str) {
    if let Some(path) = env::var_os("RUSTC_SLIM_LOG") {
        if let Ok(mut f) = OpenOptions::new().create(true).append(true).open(path) {
            let ms = SystemTime::now()
                .duration_since(UNIX_EPOCH)
                .map_or(0, |d| d.as_millis());
            let _ = writeln!(f, "{ms}\t{msg}");
        }
    }
}

/// Atomic file write: copy to a temp name in the destination directory, then rename.
fn copy_atomic(src: &Path, dst: &Path) -> io::Result<()> {
    let tmp = dst.with_extension(format!("slim-tmp-{}", std::process::id()));
    fs::copy(src, &tmp)?;
    fs::rename(&tmp, dst).inspect_err(|_| {
        let _ = fs::remove_file(&tmp);
    })
}

fn try_restore(cache_entry: &Path, inv: &Invocation) -> bool {
    let Ok(rd) = fs::read_dir(cache_entry) else {
        return false;
    };
    let stderr_log = cache_entry.join("stderr.log");
    let Ok(stderr_bytes) = fs::read(&stderr_log) else {
        return false;
    };
    let mut n = 0;
    for e in rd.flatten() {
        let name = e.file_name();
        if name == "stderr.log" {
            continue;
        }
        if copy_atomic(&e.path(), &inv.out_dir.join(&name)).is_err() {
            return false;
        }
        n += 1;
    }
    if n == 0 {
        return false;
    }
    let _ = io::stderr().write_all(&stderr_bytes);
    log(&format!(
        "{}{}\treuse-hit\tfiles={n}",
        inv.crate_name, inv.extra_filename
    ));
    true
}

fn store(cache_unit: &Path, key: &str, inv: &Invocation, stderr: &[u8]) {
    let tmp = cache_unit.join(format!("{key}.tmp-{}", std::process::id()));
    let fin = cache_unit.join(key);
    if fin.exists() || fs::create_dir_all(&tmp).is_err() {
        return;
    }
    let mut n = 0;
    // Store every output of the unit (not only files rewritten by this compile: rustc may keep
    // an unchanged rlib in place), otherwise a later restore could leave a stale sibling behind.
    for (name, _) in list_dir(&inv.out_dir) {
        if name.ends_with(".rcgu.o") || !name.contains(&inv.extra_filename) {
            continue;
        }
        if fs::copy(inv.out_dir.join(&name), tmp.join(&name)).is_ok() {
            n += 1;
        }
    }
    if n == 0
        || fs::write(tmp.join("stderr.log"), stderr).is_err()
        || fs::rename(&tmp, &fin).is_err()
    {
        let _ = fs::remove_dir_all(&tmp);
        return;
    }
    log(&format!(
        "{}{}\treuse-store\tfiles={n}",
        inv.crate_name, inv.extra_filename
    ));
    let keep: usize = env::var("RUSTC_SLIM_KEEP")
        .ok()
        .and_then(|v| v.parse().ok())
        .unwrap_or(4);
    if let Ok(rd) = fs::read_dir(cache_unit) {
        let mut entries: Vec<(SystemTime, PathBuf)> = rd
            .flatten()
            .filter(|e| !e.file_name().to_string_lossy().contains(".tmp-"))
            .filter_map(|e| Some((e.metadata().ok()?.modified().ok()?, e.path())))
            .collect();
        entries.sort_by_key(|e| std::cmp::Reverse(e.0));
        for (_, p) in entries.into_iter().skip(keep) {
            let _ = fs::remove_dir_all(p);
        }
    }
}

fn run_rustc(cmd: &mut Command, record: bool) -> (i32, Vec<u8>) {
    let mut child = match cmd.stderr(Stdio::piped()).spawn() {
        Ok(c) => c,
        Err(e) => {
            eprintln!("rustc-slim: cannot run rustc: {e}");
            exit(127);
        }
    };
    let mut recorded = Vec::new();
    if let Some(err) = child.stderr.take() {
        let mut reader = BufReader::new(err);
        let mut line = Vec::new();
        let stderr = io::stderr();
        loop {
            line.clear();
            match reader.read_until(b'\n', &mut line) {
                Ok(0) | Err(_) => break,
                Ok(_) => {
                    let mut lock = stderr.lock();
                    let _ = lock.write_all(&line);
                    let _ = lock.flush();
                    if record {
                        recorded.extend_from_slice(&line);
                    }
                }
            }
        }
    }
    let code = child.wait().ok().and_then(|s| s.code()).unwrap_or(101);
    (code, recorded)
}

fn build_command(inner: &Option<OsString>, rustc: &OsString, rest: &[OsString]) -> Command {
    let mut cmd = match inner {
        Some(w) => {
            let mut c = Command::new(w);
            c.arg(rustc);
            c
        }
        None => Command::new(rustc),
    };
    cmd.args(rest);
    cmd
}

fn main() {
    let argv: Vec<OsString> = env::args_os().skip(1).collect();
    let Some(rustc) = argv.first().cloned() else {
        eprintln!("usage: rustc-slim <rustc> [args...]  (use as build.rustc-wrapper)");
        exit(2);
    };
    let rest = &argv[1..];
    let inner = env::var_os("RUSTC_SLIM_INNER_WRAPPER").filter(|v| !v.is_empty());
    let utf8: Option<Vec<String>> = rest.iter().map(|a| a.to_str().map(str::to_owned)).collect();
    let parsed = utf8.as_ref().and_then(|a| parse_args(a));
    let (Some(args), Some(inv)) = (utf8.as_ref(), parsed) else {
        let (code, _) = run_rustc(&mut build_command(&inner, &rustc, rest), false);
        exit(code);
    };

    let clean = env::var("RUSTC_SLIM_CLEAN").map_or(true, |v| v != "0");
    let cache_root = env::var_os("RUSTC_SLIM_CACHE").map(PathBuf::from);
    let reuse = env::var("RUSTC_SLIM_REUSE").is_ok_and(|v| v == "1")
        && cache_root.is_some()
        && !is_immutable_dependency(&inv);
    let tag = format!("{}{}", inv.crate_name, inv.extra_filename);
    let start = SystemTime::now();
    let t0 = Instant::now();
    let before = list_dir(&inv.out_dir);

    let rustc_str = rustc.to_string_lossy().into_owned();
    let prior_d = fs::read_to_string(dep_info_path(&inv)).ok();
    let cache_unit = cache_root.as_ref().map(|r| r.join(unit_id(&inv)));
    let pre_key = if reuse {
        prior_d
            .as_deref()
            .and_then(|d| compute_key(&rustc_str, args, &inv, d))
    } else {
        None
    };
    if let (Some(key), Some(cu)) = (&pre_key, &cache_unit) {
        if try_restore(&cu.join(key), &inv) {
            exit(0);
        }
    }

    let (code, recorded) = run_rustc(&mut build_command(&inner, &rustc, rest), reuse);
    if code != 0 {
        exit(code);
    }
    log(&format!("{tag}\tcompile\tms={}", t0.elapsed().as_millis()));

    if clean {
        let after = list_dir(&inv.out_dir);
        let stale = stale_objects(&before, &after, start, &inv.crate_name, &inv.extra_filename);
        let (mut n, mut bytes) = (0u64, 0u64);
        for name in &stale {
            let p = inv.out_dir.join(name);
            bytes += fs::metadata(&p).map_or(0, |m| m.len());
            if fs::remove_file(&p).is_ok() {
                n += 1;
            }
        }
        if n > 0 {
            log(&format!("{tag}\tclean\tremoved={n} bytes={bytes}"));
        }
    }

    if let (true, Some(cu)) = (reuse, &cache_unit) {
        // Key from the inputs as they were before the compile when we had a prior dep-info;
        // for a first compile derive it from the fresh dep-info, but only if no source changed
        // while rustc was running.
        let new_d = fs::read_to_string(dep_info_path(&inv)).ok();
        let key = match (&pre_key, &new_d) {
            (Some(k), Some(nd))
                if prior_d.as_deref().map(parse_dep_info) == Some(parse_dep_info(nd)) =>
            {
                Some(k.clone())
            }
            (None, Some(nd)) if prior_d.is_none() => {
                let (srcs, _) = parse_dep_info(nd);
                let quiet = srcs.iter().all(|s| {
                    fs::metadata(s)
                        .and_then(|m| m.modified())
                        .is_ok_and(|m| m < start)
                });
                if quiet {
                    compute_key(&rustc_str, args, &inv, nd)
                } else {
                    None
                }
            }
            _ => None,
        };
        if let Some(key) = key {
            let _ = fs::create_dir_all(cu);
            store(cu, &key, &inv, &recorded);
        }
    }
    exit(0);
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn s(v: &[&str]) -> Vec<String> {
        v.iter().map(|x| x.to_string()).collect()
    }

    #[test]
    fn parses_real_cargo_test_invocation() {
        let a = s(&[
            "--crate-name",
            "manytests",
            "--edition=2021",
            "src/lib.rs",
            "--emit=dep-info,link",
            "--test",
            "-C",
            "metadata=db54",
            "-C",
            "extra-filename=-548a",
            "--out-dir",
            "/t/out",
            "-C",
            "incremental=/t/incremental",
            "--extern",
            "dep=/t/libdep-1.rlib",
        ]);
        let inv = parse_args(&a).unwrap();
        assert_eq!(inv.crate_name, "manytests");
        assert_eq!(inv.extra_filename, "-548a");
        assert_eq!(inv.out_dir, PathBuf::from("/t/out"));
        assert_eq!(inv.incremental, Some(PathBuf::from("/t/incremental")));
        assert_eq!(inv.emit, s(&["dep-info", "link"]));
        assert_eq!(inv.input.as_deref(), Some("src/lib.rs"));
        assert_eq!(inv.externs, vec![PathBuf::from("/t/libdep-1.rlib")]);
    }

    #[test]
    fn passes_through_queries() {
        assert!(parse_args(&s(&["-vV"])).is_none());
        assert!(parse_args(&s(&["--print=cfg", "--crate-name", "x", "--out-dir", "/o"])).is_none());
        assert!(parse_args(&s(&["--crate-name", "x"])).is_none());
    }

    #[test]
    fn accepts_joined_forms() {
        let inv = parse_args(&s(&[
            "--crate-name=a",
            "--out-dir=/o",
            "-Cextra-filename=-1",
            "-Cincremental=/i",
        ]))
        .unwrap();
        assert_eq!(
            (inv.crate_name.as_str(), inv.extra_filename.as_str()),
            ("a", "-1")
        );
        assert_eq!(inv.incremental, Some(PathBuf::from("/i")));
    }

    #[test]
    fn stale_selection_keeps_new_and_rewritten() {
        let t0 = UNIX_EPOCH + Duration::from_secs(1000);
        let old = UNIX_EPOCH + Duration::from_secs(10);
        let new = UNIX_EPOCH + Duration::from_secs(2000);
        let extra = "-abc";
        let before = vec![
            ("m-abc.a.s1.rcgu.o".into(), old),
            ("m-abc.b.s1.rcgu.o".into(), old),
            ("m-abc.c.s1.rcgu.o".into(), old),
            ("other-zzz.a.s1.rcgu.o".into(), old),
        ];
        let after = vec![
            ("m-abc.a.s1.rcgu.o".into(), old),
            ("m-abc.b.s1.rcgu.o".into(), new), // rewritten in place: keep
            ("m-abc.c.s1.rcgu.o".into(), old),
            ("other-zzz.a.s1.rcgu.o".into(), old), // other unit: never touched
            ("m-abc.a.s2.rcgu.o".into(), new),
        ];
        let mut stale = stale_objects(&before, &after, t0, "m", extra);
        stale.sort();
        assert_eq!(stale, vec!["m-abc.a.s1.rcgu.o", "m-abc.c.s1.rcgu.o"]);
    }

    #[test]
    fn executables_without_extra_filename() {
        let t0 = UNIX_EPOCH + Duration::from_secs(1000);
        let old = UNIX_EPOCH + Duration::from_secs(10);
        let new = UNIX_EPOCH + Duration::from_secs(2000);
        let before = vec![
            ("app.a.s1.rcgu.o".to_string(), old),
            ("app-1234.a.s1.rcgu.o".to_string(), old), // another unit with an extra-filename
        ];
        let after = vec![
            ("app.a.s1.rcgu.o".to_string(), old),
            ("app-1234.a.s1.rcgu.o".to_string(), old),
            ("app.a.s2.rcgu.o".to_string(), new),
        ];
        assert_eq!(
            stale_objects(&before, &after, t0, "app", ""),
            vec!["app.a.s1.rcgu.o"]
        );
    }

    #[test]
    fn nothing_deleted_when_compile_produced_no_new_objects() {
        let t0 = UNIX_EPOCH + Duration::from_secs(1000);
        let old = UNIX_EPOCH + Duration::from_secs(10);
        let files = vec![("m-abc.a.s1.rcgu.o".to_string(), old)];
        assert!(stale_objects(&files, &files, t0, "m", "-abc").is_empty());
        assert!(stale_objects(&files, &files, t0, "m", "").is_empty());
    }

    #[test]
    fn dep_info_parsing() {
        let d =
            "/o/m-1: src/lib.rs src/a\\ b.rs\n\nsrc/lib.rs:\nsrc/a\\ b.rs:\n# env-dep:FOO=bar\n";
        let (src, env) = parse_dep_info(d);
        assert_eq!(src, vec!["src/lib.rs", "src/a b.rs"]);
        assert_eq!(env, vec!["FOO"]);
    }
}
