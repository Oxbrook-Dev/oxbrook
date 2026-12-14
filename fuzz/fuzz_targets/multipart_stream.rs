//! `BodyStream.parts()`: the same multipart body fed in pieces must parse
//! exactly as it does whole.
#![no_main]
use libfuzzer_sys::fuzz_target;

fuzz_target!(|data: &[u8]| {
    // The first byte is how many cuts, the next ones where; the rest is the body.
    let Some((&count, rest)) = data.split_first() else {
        return;
    };
    let count = (count % 8) as usize;
    if rest.len() < count {
        return;
    }
    let (cuts, body) = rest.split_at(count);
    let cuts: Vec<usize> = cuts.iter().map(|&c| c as usize).collect();
    _core::fuzz::multipart_stream(body, &cuts);
});
