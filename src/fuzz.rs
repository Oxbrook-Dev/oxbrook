//! Property checks for the fuzz targets in `fuzz/` (I-179).
//!
//! Compiled only under `--cfg fuzzing`, which cargo-fuzz sets, so none of
//! this reaches the wheel. The checks live here rather than in the targets
//! because the parsers are private to their modules. Every check panics on a
//! broken property, which is what the fuzzer reports.

use std::path::{Component, Path};
use std::task::Poll;

use crate::form::{self, FormError, Next, Part, Reading};
use crate::router::{self, ParamKind, ParamValue};

/// Small, so the fuzzer reaches the limit as well as the parts under it.
const MAX_PARTS: usize = 8;

/// The content type the multipart targets use, so the fuzzer spends its time
/// on the body rather than on discovering a boundary.
pub const MULTIPART: &str = "multipart/form-data; boundary=XyZ";

/// `request.form()`: never panics, and never returns more parts than allowed.
pub fn form(content_type: &str, body: &[u8]) {
    match form::parse(Some(content_type), body, MAX_PARTS) {
        Ok(parts) => assert!(parts.len() <= MAX_PARTS, "{} parts", parts.len()),
        Err(FormError::TooManyParts(n)) => assert_eq!(n, MAX_PARTS),
        Err(_) => {}
    }
}

/// One part as both paths can describe it.
#[derive(Debug, PartialEq)]
struct Seen {
    name: String,
    filename: Option<String>,
    content_type: Option<String>,
    data: Vec<u8>,
}

#[derive(Debug, PartialEq)]
enum Outcome {
    Parts(Vec<Seen>),
    TooMany,
    Malformed,
}

/// `BodyStream.parts()` fed the body cut at `cuts`, polled after every chunk,
/// must agree with `request.form()` given it whole: the same parts with the
/// same data, or the same refusal. For a field, the data is compared as text
/// and the content type ignored: the buffered path decodes fields and keeps
/// no content type for them, and the streamed one does neither.
pub fn multipart_stream(body: &[u8], cuts: &[usize]) {
    let whole = match form::parse(Some(MULTIPART), body, MAX_PARTS) {
        Ok(parts) => Outcome::Parts(
            parts
                .into_iter()
                .map(|part| match part {
                    Part::Field { name, value } => Seen {
                        name,
                        filename: None,
                        content_type: None,
                        data: value.into_bytes(),
                    },
                    Part::File {
                        name,
                        filename,
                        content_type,
                        data,
                    } => Seen {
                        name,
                        filename: Some(filename),
                        content_type,
                        data,
                    },
                })
                .collect(),
        ),
        Err(FormError::TooManyParts(_)) => Outcome::TooMany,
        Err(FormError::Malformed(_)) => Outcome::Malformed,
        Err(FormError::Unsupported) => unreachable!("multipart is supported"),
    };

    let mut chunks = split(body, cuts).into_iter();
    let Ok((mut reading, feed)) = Reading::open(Some(MULTIPART), MAX_PARTS) else {
        panic!("the reader refused a content type the buffered parser accepts");
    };
    // Hand over the next chunk, or the end; false once both are gone.
    let mut finished = false;
    let mut more = |finished: &mut bool| -> bool {
        match chunks.next() {
            Some(chunk) => {
                form::feed(&feed, chunk);
                true
            }
            None if !*finished => {
                form::finish(&feed);
                *finished = true;
                true
            }
            None => false,
        }
    };

    let mut parts = Vec::new();
    let streamed = 'parts: loop {
        let (name, filename, content_type) = match reading.next_part() {
            Next::Pending => {
                assert!(
                    more(&mut finished),
                    "next_part pending after the body ended"
                );
                continue;
            }
            Next::End => break Outcome::Parts(parts),
            Next::TooMany(_) => break Outcome::TooMany,
            Next::Malformed(_) => break Outcome::Malformed,
            Next::Part {
                name,
                filename,
                content_type,
                ..
            } => (name, filename, content_type),
        };
        let mut data = Vec::new();
        loop {
            match reading.read() {
                Poll::Pending => {
                    assert!(more(&mut finished), "read pending after the body ended");
                }
                Poll::Ready(None) => break,
                Poll::Ready(Some(Ok(chunk))) => data.extend_from_slice(&chunk),
                Poll::Ready(Some(Err(_))) => break 'parts Outcome::Malformed,
            }
        }
        // A field is text to `request.form()`, which keeps no content type
        // for it; `parts()` reports one if the part sent it.
        let content_type = if filename.is_none() {
            data = String::from_utf8_lossy(&data).into_owned().into_bytes();
            None
        } else {
            content_type
        };
        parts.push(Seen {
            name,
            filename,
            content_type,
            data,
        });
    };

    // The buffered parser reads every part before answering, so a refusal
    // there may follow parts the stream already handed out. What matters is
    // that both refuse, and that whole bodies agree part for part.
    assert_eq!(whole, streamed, "cut at {cuts:?}");
}

fn split<'a>(body: &'a [u8], cuts: &[usize]) -> Vec<&'a [u8]> {
    let mut at: Vec<usize> = cuts.iter().map(|&c| c.min(body.len())).collect();
    at.sort_unstable();
    let mut pieces = Vec::new();
    let mut start = 0;
    for cut in at {
        pieces.push(&body[start..cut]);
        start = cut;
    }
    pieces.push(&body[start..]);
    pieces
}

/// A coerced value that Rust accepted must build in Python (invariant 8):
/// its canonical text must be one Python's constructors accept, and coercing
/// the canonical text again must give the same text.
pub fn coerce(kind: u8, raw: &str) {
    let _ = router::fuzz_decode_path(raw);
    let kind = match kind % 7 {
        0 => ParamKind::Str,
        1 => ParamKind::Int,
        2 => ParamKind::Float,
        3 => ParamKind::Bool,
        4 => ParamKind::Uuid,
        5 => ParamKind::Date,
        _ => ParamKind::DateTime,
    };
    let Some(value) = router::fuzz_coerce(kind, raw) else {
        return;
    };
    match &value {
        ParamValue::Float(v) => assert!(v.is_finite(), "{raw:?} gave {v}"),
        ParamValue::Uuid(v) => {
            assert_eq!(v.len(), 36, "{raw:?} gave {v:?}");
            assert!(v
                .bytes()
                .all(|b| b == b'-' || b.is_ascii_digit() || (b'a'..=b'f').contains(&b)));
        }
        ParamValue::Date(v) => assert!(python_date(v), "{raw:?} gave {v:?}, which Python refuses"),
        ParamValue::DateTime(v) => {
            assert!(
                python_datetime(v),
                "{raw:?} gave {v:?}, which Python refuses"
            )
        }
        _ => {}
    }
    // The canonical text must mean what the client sent, to Python's
    // precision: a datetime's fraction was once dropped here.
    match &value {
        ParamValue::Date(v) => assert_eq!(
            time::Date::parse(raw, &ISO).ok(),
            time::Date::parse(v, &ISO).ok(),
            "{raw:?} became {v:?}"
        ),
        ParamValue::DateTime(v) => {
            assert_eq!(instant(raw), instant(v), "{raw:?} became {v:?}")
        }
        _ => {}
    }
    if let ParamValue::Uuid(v) | ParamValue::Date(v) | ParamValue::DateTime(v) = &value {
        match router::fuzz_coerce(kind, v) {
            Some(
                ParamValue::Uuid(again) | ParamValue::Date(again) | ParamValue::DateTime(again),
            ) => {
                assert_eq!(&again, v, "canonical form of {raw:?} is not stable")
            }
            _ => panic!("the canonical form {v:?} of {raw:?} does not coerce"),
        }
    }
}

const ISO: time::format_description::well_known::Iso8601 =
    time::format_description::well_known::Iso8601::DEFAULT;

/// A datetime's date, time to the microsecond, and offset if it has one.
type Instant = (time::Date, (u8, u8, u8, u32), Option<time::UtcOffset>);

fn instant(v: &str) -> Option<Instant> {
    let (date, at, offset) = match time::OffsetDateTime::parse(v, &ISO) {
        Ok(at) => (at.date(), at.time(), Some(at.offset())),
        Err(_) => {
            let at = time::PrimitiveDateTime::parse(v, &ISO).ok()?;
            (at.date(), at.time(), None)
        }
    };
    let (h, m, s, micros) = at.as_hms_micro();
    Some((date, (h, m, s, micros), offset))
}

fn digits(s: &str) -> Option<u32> {
    (!s.is_empty() && s.bytes().all(|b| b.is_ascii_digit()))
        .then(|| s.parse().ok())
        .flatten()
}

/// What `datetime.date.fromisoformat` accepts in the shape Rust writes:
/// `YYYY-MM-DD`, year 1 to 9999.
fn python_date(v: &str) -> bool {
    let b = v.as_bytes();
    if b.len() != 10 || b[4] != b'-' || b[7] != b'-' {
        return false;
    }
    matches!(
        (digits(&v[0..4]), digits(&v[5..7]), digits(&v[8..10])),
        (Some(1..=9999), Some(1..=12), Some(1..=31))
    )
}

/// What `datetime.datetime.fromisoformat` accepts in the shapes Rust writes:
/// a date, `T`, `HH:MM:SS`, optionally `.ffffff`, and optionally an offset
/// under 24 hours.
fn python_datetime(v: &str) -> bool {
    if v.len() < 19 || !v.is_char_boundary(10) || !v.is_char_boundary(19) {
        return false;
    }
    let (date, rest) = v.split_at(10);
    if !python_date(date) || !rest.starts_with('T') {
        return false;
    }
    let (time, offset) = rest[1..].split_at(8);
    let t = time.as_bytes();
    if t[2] != b':' || t[5] != b':' {
        return false;
    }
    let clock = matches!(
        (
            digits(&time[0..2]),
            digits(&time[3..5]),
            digits(&time[6..8])
        ),
        (Some(0..=23), Some(0..=59), Some(0..=59))
    );
    if !clock {
        return false;
    }
    // Microseconds, when there are any: a dot and six digits.
    let offset = match offset.strip_prefix('.') {
        Some(rest) if rest.len() >= 6 && rest.is_char_boundary(6) => {
            if digits(&rest[..6]).is_none() {
                return false;
            }
            &rest[6..]
        }
        Some(_) => return false,
        None => offset,
    };
    if offset.is_empty() {
        return true;
    }
    let o = offset.as_bytes();
    o.len() == 6
        && (o[0] == b'+' || o[0] == b'-')
        && o[3] == b':'
        && matches!(
            (digits(&offset[1..3]), digits(&offset[4..6])),
            (Some(0..=23), Some(0..=59))
        )
}

/// A static mount's path: whatever `segments` accepts must join under the
/// mount root as plain names only, never a parent, root or prefix.
pub fn static_path(raw: &str, dotfiles: bool) {
    let Some(segments) = crate::files::segments(raw, dotfiles) else {
        return;
    };
    let root = Path::new("/srv/mount");
    let mut joined = root.to_path_buf();
    for segment in &segments {
        assert!(!segment.is_empty(), "{raw:?} gave an empty segment");
        assert!(
            dotfiles || !segment.starts_with('.'),
            "{raw:?} gave {segment:?}"
        );
        joined.push(segment);
    }
    let below = joined
        .strip_prefix(root)
        .unwrap_or_else(|_| panic!("{raw:?} left the mount: {joined:?}"));
    let components: Vec<Component> = below.components().collect();
    assert_eq!(
        components.len(),
        segments.len(),
        "{raw:?} gave {segments:?}, which is not one name per segment"
    );
    assert!(
        components.iter().all(|c| matches!(c, Component::Normal(_))),
        "{raw:?} gave {segments:?}, which joins as {components:?}"
    );
}

/// A satisfiable range lies inside the file; `If-None-Match` never panics.
pub fn range(header: &str, len: u64) {
    if let Ok(Some((start, end))) = crate::files::parse_range(header, len) {
        assert!(
            start <= end && end < len,
            "{header:?} on {len} gave {start}-{end}"
        );
    }
    let _ = crate::files::matches_etag(header, "W/\"1f-2a\"");
}
