//! A static mount's request path: nothing it accepts may leave the mount.
#![no_main]
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let Some((&flags, rest)) = data.split_first() else {
        return;
    };
    if let Ok(raw) = std::str::from_utf8(rest) {
        _core::fuzz::static_path(raw, flags & 1 == 1);
    }
});
