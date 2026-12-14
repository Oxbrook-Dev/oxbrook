//! `Range` and `If-None-Match` against a file of some length.
#![no_main]
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    if data.len() < 8 {
        return;
    }
    let (len, rest) = data.split_at(8);
    let len = u64::from_le_bytes(len.try_into().unwrap());
    if let Ok(header) = std::str::from_utf8(rest) {
        _core::fuzz::range(header, len);
    }
});
