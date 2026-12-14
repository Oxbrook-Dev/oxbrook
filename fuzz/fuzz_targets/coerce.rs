//! Path, query, header and cookie values: coercion, canonical forms, and
//! percent-decoding of path segments.
#![no_main]
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let Some((&kind, rest)) = data.split_first() else {
        return;
    };
    if let Ok(raw) = std::str::from_utf8(rest) {
        _core::fuzz::coerce(kind, raw);
    }
});
