//! `request.form()`: urlencoded and multipart bodies, buffered.
#![no_main]
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    let Some((&mode, rest)) = data.split_first() else {
        return;
    };
    match mode % 3 {
        0 => _core::fuzz::form("application/x-www-form-urlencoded", rest),
        1 => _core::fuzz::form(_core::fuzz::MULTIPART, rest),
        // Anything as the content type: its first line, then the body.
        _ => {
            let cut = rest.iter().position(|&b| b == b'\n').unwrap_or(rest.len());
            if let Ok(content_type) = std::str::from_utf8(&rest[..cut]) {
                _core::fuzz::form(content_type, rest.get(cut + 1..).unwrap_or(&[]));
            }
        }
    }
});
