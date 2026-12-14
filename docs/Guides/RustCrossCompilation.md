---
title: Rust Cross-Compilation (LOP -> z/OS)
description: Cross-compile Rust crates for s390x-ibm-zos on a Linux on Power host and link on z/OS, using the zopen build framework.
---

# Rust Cross-Compilation (LOP → z/OS)

The zopen build framework supports cross-compiling Rust code for z/OS
(`s390x-ibm-zos`) on a **LoP (Linux on Power)** host using IBM's cross
`rustc`, with the final link performed on z/OS by the z/OS binder. This
makes Rust builds roughly 4x faster than compiling natively on z/OS, and
enables crates that need a working cargo (cargo does not run on z/OS).

The mechanism lives in two new tools and requires **no changes to
`zopen-build`**: ports opt in entirely through their `buildenv`.

## How it works

```
z/OS (zopen build)                LoP (Linux on Power)
──────────────────                ────────────────────
zopen_init hook
  build Rust file manifest
  tar.gz + transfer ────────────> IBM cross rustc + cargo
                                  build --target s390x-ibm-zos
                                  (GOFF objects; z/OS-native ZL
                                   archive for staticlib crates)
  retrieve (base64-safe) <───────
  verify GOFF / ZL magic
  (mixed mode: port's make links
   the prebuilt archive on z/OS)
```

- Rust source only travels to LoP — zopen dependency syslibs stay on
  z/OS because linking happens there.
- Staticlib crates produce a **ZL-format** (z/OS-native) archive that
  the z/OS binder links directly.
- All transfers are wrapped in tar.gz and base64: the z/OS `scp` stack
  text-converts raw binary files and corrupts them.

## Modes

`RUST_CROSS_MODE` is set in the port's `buildenv`:

| Mode | Meaning |
|------|---------|
| `mixed` | Rust components of a C/C++ project (e.g. git's `gitcore` crate) are cross-compiled on LoP; the C build and final link happen in the normal zopen build on z/OS. |
| `pure` | The whole project is Rust; the framework provides a final-link helper (`lop_pure_link`). |
| `off` / unset | Nothing happens — plain native build. Ports without Rust are unaffected. |
| `auto` | Detect: `Cargo.toml` + C build machinery → `mixed`; `Cargo.toml` only → `pure`; no `Cargo.toml` → `off`. |

## Configuration (buildenv contract)

Shared variables (all overridable; defaults in `zopen-lop-lib`):

| Variable | Purpose | Default |
|---|---|---|
| `LOP_HOST` | `[user@]host` of the LoP build machine | **no default — must be set in the buildenv** |
| `LOP_SSH` / `LOP_SCP` | ssh/scp commands (rsa-sha2 host key algos) | `/bin/ssh ...` |
| `LOP_RUSTC`, `LOP_CARGO` | IBM cross toolchain paths on LoP | **no default — must be set in the buildenv** |
| `RUST_TARGET` | target triple | `s390x-ibm-zos` |
| `LOP_WORK_DIR` | LoP scratch dir (PID-suffixed) | `/tmp/zopen_rust_cross_$$` |
| `RUST_CROSS_PROFILE` | cargo profile | `release` |
| `RUST_CROSS_FAIL_FAST` | `1` abort on remote failure; `0` warn + continue without Rust | `0` mixed, `1` pure |
| `RUST_CROSS_KEEP_WORKDIR` | keep LoP scratch dir on failure | `1` |

Per-port variables:

| Variable | Purpose |
|---|---|
| `RUST_CROSS_MODE` | `mixed` / `pure` / `off` / `auto` |
| `RUST_PREBUILT` | where the prebuilt Rust archive is placed, e.g. `target/release/libgitcore.a` |
| `RUST_CARGO_FEATURES` | extra cargo args (`--features=...`, `-p crate --lib`, ...) |
| `RUST_MANIFEST` | explicit transfer manifest (default: auto-generated — Cargo.toml/lock, build.rs, `*.rs`, `*.toml`, README/LICENSE) |
| `RUST_LINK_LIBS` | (pure) extra z/OS libs at final link |
| `RUST_CROSS_VERIFY_ONLY` | `1` for library crates: the build itself is the validation |

## Writing a mixed-mode port (reference: gitport)

```bash
source .../zopen-lop-lib
export RUST_CROSS_MODE="mixed"
RUST_PREBUILT="target/release/lib<crate>.a"

zopen_init() {
  ...                                             # port init
  if [ "${RUST_CROSS_MODE:-off}" != "off" ] && [ -f Cargo.toml ] \
     && [ ! -f "$RUST_PREBUILT" ]; then
    zopen_rust_cross_compile_on_lop || {
      [ "${RUST_CROSS_FAIL_FAST:-0}" = "1" ] && exit 1
      echo "[WARN] continuing without Rust"
    }
  fi
}

zopen_build_all() {
  # link the prebuilt archive (project-specific)
  make ... "$@" || return 4
}
```

Delete `$RUST_PREBUILT` to force a rebuild on LoP.

## Writing a pure-mode port (reference: qrmiport)

```bash
source .../zopen-lop-lib
export RUST_CROSS_MODE="pure"
RUST_PREBUILT="target/s390x-ibm-zos/release/lib<crate>.a"
export ZOPEN_BOOTSTRAP="skip" ZOPEN_CONFIGURE="skip"
export ZOPEN_MAKE="zopen_build_all" ZOPEN_INSTALL="zopen_install_all"

zopen_init() { zopen_rust_cross_compile_on_lop || exit 1; }   # FAIL_FAST=1 default
zopen_build_all() { [ -f "$RUST_PREBUILT" ]; }
zopen_install_all() { cp "$RUST_PREBUILT" "$ZOPEN_INSTALL_DIR/lib/"; }
```

Library-only crates (rlib, no staticlib) set `RUST_CROSS_VERIFY_ONLY=1`
and install the crate source instead of an archive — see the
`rustlibc`/`mio`/`tokio` ports.

## Vendoring patched dependency crates

If a dependency crate needs a z/OS patch that is not upstream (today:
`libc`, `socket2`, `mio`, `tokio`, `zeroize`, `getrandom` — see the
corresponding zopen ports), stage them in `zopen_init`:

```bash
mkdir -p vendor/libc
(cd "$RUSTLIBC_HOME/share/rust-zos/libc" && tar cf - .) \
  | (cd vendor/libc && tar xf -)
echo "libc=vendor/libc" > rust-zos-vendor.txt
```

The framework generates a `[patch.crates-io]` config on LoP from
`rust-zos-vendor.txt` automatically.

## z/OS specifics handled by the framework

- **EBCDIC corruption**: z/OS `scp` converts incoming binaries; all
  transfers use tar.gz + base64.
- **File tagging**: files extracted under the zopen build environment
  get text tags; the framework applies `chtag -b` where needed (the
  z/OS binder refuses text-tagged archives).
- **ZL archives**: IBM's cross rustc emits z/OS-native `ZL` static
  libraries; detected via magic and shipped as-is for the binder.
- **No cargo on z/OS**: cargo never runs on z/OS; only rustc runs on
  LoP.
- **POSIX sh**: all framework functions avoid `local` and other
  bashisms (`zopen-build` runs under `/bin/sh`).
- **Inline asm**: the cross rustc cannot emit inline asm for z/OS
  (HLASM dependency); crates using it need patches (e.g. zeroize).

## Prerequisites

- A LoP host (ppc64le Linux) with:
  - IBM's cross `rustc` for `s390x-ibm-zos` (set `LOP_RUSTC` to its path)
  - a working cargo (any recent version; the framework falls back to
    `~/.cargo/bin/cargo` if the toolchain-bundled cargo is broken)
  - `base64`, GNU tar, `xxd`
- Passwordless `/bin/ssh` from the z/OS build machine to the LoP host
  (rsa-sha2-512/256 host key algorithms)
- Network reachability z/OS → LoP

## Limitations / known gaps

- The public cross toolchain has no z/OS-capable `libc` crate; patched
  crate ports (see `rustlibcport` and friends) fill this gap until the
  patches are upstreamed.
- TLS provider crates with C code (`ring`, `aws-lc-sys`) do not build:
  z/OS clang lacks `__int128`.
- Concurrent builds use PID-suffixed LoP work dirs.

## Reference implementations

- Mixed mode: `gitport` (git's `gitcore` crate)
- Pure mode: `qrmiport`
- Library/verify-only + vendoring: `rustlibcport`, `zeroizeport`,
  `getrandomport`, `socket2port`, `mioport`, `tokioport`
