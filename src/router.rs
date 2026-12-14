//! Routing and parameter coercion.
//!
//! One `matchit` radix tree per HTTP method. A miss in the request's own method
//! is checked against the others so a wrong method returns 405 with an `Allow`
//! header rather than a misleading 404.
//!
//! Path and query parameters are both coerced here, on the tokio thread, which
//! means `/users/abc` for an `int` parameter or a missing required query
//! parameter is rejected without ever waking a Python worker.

use std::borrow::Cow;
use std::collections::HashMap;

use hyper::HeaderMap;
use matchit::Router as Matcher;
use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use time::format_description::well_known::Iso8601;
use time::macros::format_description;

const ISO: Iso8601 = Iso8601::DEFAULT;
/// Output shapes Python's own `fromisoformat` always accepts.
const ISO_DATE: &[time::format_description::BorrowedFormatItem<'_>] =
    format_description!("[year]-[month]-[day]");
const ISO_NAIVE: &[time::format_description::BorrowedFormatItem<'_>] =
    format_description!("[year]-[month]-[day]T[hour]:[minute]:[second]");
const ISO_OFFSET: &[time::format_description::BorrowedFormatItem<'_>] = format_description!(
    "[year]-[month]-[day]T[hour]:[minute]:[second][offset_hour sign:mandatory]:[offset_minute]"
);
/// The same with microseconds, Python's precision: written only when there
/// are some, so a whole second reads as it always has.
const ISO_NAIVE_MICROS: &[time::format_description::BorrowedFormatItem<'_>] =
    format_description!("[year]-[month]-[day]T[hour]:[minute]:[second].[subsecond digits:6]");
const ISO_OFFSET_MICROS: &[time::format_description::BorrowedFormatItem<'_>] = format_description!(
    "[year]-[month]-[day]T[hour]:[minute]:[second].[subsecond digits:6][offset_hour sign:mandatory]:[offset_minute]"
);

/// Years `datetime.date` can hold. The `time` crate parses year 0, which
/// Python refuses.
fn python_year(year: i32) -> bool {
    (1..=9999).contains(&year)
}

/// A datetime in a form `datetime.fromisoformat` accepts and that means the
/// same instant, or None if Python cannot hold it: a year outside 1-9999, or
/// an offset of 24 hours or more, which `time` allows up to 25:59.
fn canonical_datetime(raw: &str) -> Option<String> {
    let (date, time, offset) = match time::OffsetDateTime::parse(raw, &ISO) {
        Ok(at) => (at.date(), at.time(), Some(at.offset())),
        // Only when there is no offset at all; one Python cannot hold is
        // refused above, never read as naive.
        Err(_) => {
            let at = time::PrimitiveDateTime::parse(raw, &ISO).ok()?;
            (at.date(), at.time(), None)
        }
    };
    if !python_year(date.year()) || offset.is_some_and(|o| o.whole_hours().abs() >= 24) {
        return None;
    }
    let micros = time.microsecond() != 0;
    let naive = time::PrimitiveDateTime::new(date, time);
    match offset {
        Some(offset) => naive
            .assume_offset(offset)
            .format(if micros {
                ISO_OFFSET_MICROS
            } else {
                ISO_OFFSET
            })
            .ok(),
        None => naive
            .format(if micros { ISO_NAIVE_MICROS } else { ISO_NAIVE })
            .ok(),
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum ParamKind {
    Str,
    Int,
    Float,
    Bool,
    /// Validated here, built into a Python object on the worker thread. The
    /// alternative, handing Python a string and letting its constructor fail,
    /// would turn a malformed id into a 500 instead of a 422.
    Uuid,
    Date,
    DateTime,
}

impl ParamKind {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "str" => Some(Self::Str),
            "int" => Some(Self::Int),
            "float" => Some(Self::Float),
            "bool" => Some(Self::Bool),
            "uuid" => Some(Self::Uuid),
            "date" => Some(Self::Date),
            "datetime" => Some(Self::DateTime),
            _ => None,
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::Str => "string",
            Self::Int => "integer",
            Self::Float => "number",
            Self::Bool => "boolean",
            Self::Uuid => "UUID",
            Self::Date => "date in YYYY-MM-DD form",
            Self::DateTime => "ISO 8601 datetime",
        }
    }
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Source {
    Path,
    Query,
    Header,
    Cookie,
}

impl Source {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "path" => Some(Self::Path),
            "query" => Some(Self::Query),
            "header" => Some(Self::Header),
            "cookie" => Some(Self::Cookie),
            _ => None,
        }
    }

    fn label(self) -> &'static str {
        match self {
            Self::Path => "path",
            Self::Query => "query",
            Self::Header => "header",
            Self::Cookie => "cookie",
        }
    }
}

/// What to do when a query parameter is absent.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Presence {
    /// Absent is an error.
    Required,
    /// Leave it out of the kwargs so the handler's own default applies.
    Omit,
    /// Pass None explicitly, for an optional annotation with no default.
    Null,
}

impl Presence {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "required" => Some(Self::Required),
            "omit" => Some(Self::Omit),
            "null" => Some(Self::Null),
            _ => None,
        }
    }
}

/// A coerced parameter, still plain Rust data. It becomes a Python object only
/// on the worker thread.
pub enum ParamValue {
    Str(String),
    Int(i64),
    Float(f64),
    Bool(bool),
    /// Validated here; the worker turns it into `uuid.UUID`.
    Uuid(String),
    /// Validated here; the worker turns it into `datetime.date`.
    Date(String),
    /// Validated here; the worker turns it into `datetime.datetime`.
    DateTime(String),
    /// A repeated query parameter.
    List(Vec<ParamValue>),
    /// Set the key to None.
    Null,
    /// Do not set the key at all.
    Omit,
}

pub struct ParamSpec {
    /// The handler's argument.
    pub name: String,
    /// What the request calls it: the same as `name` for a path or query
    /// parameter, a lowercased header name, or a cookie's name. Errors are
    /// located by it, since it is what the client sent.
    key: String,
    kind: ParamKind,
    source: Source,
    presence: Presence,
    /// Collect every occurrence rather than the first, for `list[T]`.
    repeated: bool,
    /// The only values accepted, for `Literal[...]` and `Enum` parameters, as
    /// the canonical text of each: compared after coercion, so `03` is `3`.
    choices: Option<Vec<String>>,
    /// `ge`, `le`, `max_length`, `pattern` and the rest, checked after
    /// coercion. Python allows each only on the kinds it applies to.
    bounds: Option<Bounds>,
}

/// (ge, gt, le, lt, min_length, max_length, pattern) from the Python side.
pub type BoundsTuple = (
    Option<f64>,
    Option<f64>,
    Option<f64>,
    Option<f64>,
    Option<usize>,
    Option<usize>,
    Option<String>,
);

pub struct Bounds {
    ge: Option<f64>,
    gt: Option<f64>,
    le: Option<f64>,
    lt: Option<f64>,
    min_length: Option<usize>,
    max_length: Option<usize>,
    /// The source, for the error message, and the compiled form.
    pattern: Option<(String, regex::Regex)>,
}

impl Bounds {
    fn build(spec: &BoundsTuple) -> Result<Self, String> {
        let (ge, gt, le, lt, min_length, max_length, pattern) = spec.clone();
        let pattern = match pattern {
            Some(source) => {
                let compiled = regex::Regex::new(&source)
                    .map_err(|e| format!("pattern {source:?} does not compile: {e}"))?;
                Some((source, compiled))
            }
            None => None,
        };
        Ok(Self {
            ge,
            gt,
            le,
            lt,
            min_length,
            max_length,
            pattern,
        })
    }

    /// The first bound `value` breaks, as (pydantic's error type, message).
    fn check(&self, value: &ParamValue) -> Option<(&'static str, String)> {
        match value {
            ParamValue::Int(v) => self.check_number(*v as f64),
            ParamValue::Float(v) => self.check_number(*v),
            ParamValue::Str(v) => self.check_text(v),
            _ => None,
        }
    }

    fn check_number(&self, v: f64) -> Option<(&'static str, String)> {
        if let Some(b) = self.ge.filter(|b| v < *b) {
            return Some((
                "greater_than_equal",
                format!("Input should be greater than or equal to {}", number(b)),
            ));
        }
        if let Some(b) = self.gt.filter(|b| v <= *b) {
            return Some((
                "greater_than",
                format!("Input should be greater than {}", number(b)),
            ));
        }
        if let Some(b) = self.le.filter(|b| v > *b) {
            return Some((
                "less_than_equal",
                format!("Input should be less than or equal to {}", number(b)),
            ));
        }
        if let Some(b) = self.lt.filter(|b| v >= *b) {
            return Some((
                "less_than",
                format!("Input should be less than {}", number(b)),
            ));
        }
        None
    }

    fn check_text(&self, v: &str) -> Option<(&'static str, String)> {
        // Characters, as pydantic counts them, not bytes.
        let length = v.chars().count();
        if let Some(n) = self.min_length.filter(|n| length < *n) {
            let s = if n == 1 { "" } else { "s" };
            return Some((
                "string_too_short",
                format!("String should have at least {n} character{s}"),
            ));
        }
        if let Some(n) = self.max_length.filter(|n| length > *n) {
            let s = if n == 1 { "" } else { "s" };
            return Some((
                "string_too_long",
                format!("String should have at most {n} character{s}"),
            ));
        }
        if let Some((source, compiled)) = &self.pattern {
            // Unanchored, as pydantic matches: `^` and `$` anchor when written.
            if !compiled.is_match(v) {
                return Some((
                    "string_pattern_mismatch",
                    format!("String should match pattern '{source}'"),
                ));
            }
        }
        None
    }
}

/// A bound as pydantic prints it: `1`, not `1.0`, for a whole number.
fn number(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e15 {
        format!("{}", v as i64)
    } else {
        format!("{v}")
    }
}

pub struct RouteSpec {
    pub params: Vec<ParamSpec>,
    /// Skip query-string parsing entirely for routes that declare none.
    has_query: bool,
    /// The same for the `Cookie` header, the one header that needs parsing.
    has_cookies: bool,
    /// Handled by the upgrade path rather than the ordinary reply path.
    pub websocket: bool,
    /// Has an authorizer that must approve the upgrade first.
    pub gated: bool,
    /// Takes its body as a `BodyStream` rather than collected up front.
    pub streaming: bool,
    /// Handed to its worker before a body is read, which the handler reads
    /// when it is ready to: after authentication, so a caller who is refused
    /// never makes the server take in what they sent.
    pub deferred: bool,
    /// A static mount, answered in Rust from `State::mounts[i]`.
    pub mount: Option<usize>,
    /// The handler is cancelled if its client leaves before it answers.
    pub cancellable: bool,
    /// The socket route on the same path, for a mounted ASGI app's GET: a
    /// request that asks to upgrade is handed to it instead. Mounted apps
    /// serve HTTP and WebSockets on one path, which one route per method in
    /// the tree cannot express.
    pub socket: Option<usize>,
}

/// A parameter that was missing or would not coerce. Rendered as problem
/// details whose `errors` entries have the shape pydantic uses for body
/// errors, so a client sees one error format for every 422.
pub struct ParamError {
    source: &'static str,
    name: String,
    error_type: &'static str,
    msg: String,
    input: Option<String>,
}

impl ParamError {
    pub fn to_json(&self) -> Vec<u8> {
        // Members in pydantic's order, written one by one because `json!`
        // sorts them: the entry should read like a body error's.
        let mut entry = Vec::with_capacity(96);
        entry.extend_from_slice(br#"[{"type":"#);
        let _ = serde_json::to_writer(&mut entry, self.error_type);
        entry.extend_from_slice(br#","loc":"#);
        let _ = serde_json::to_writer(&mut entry, &[self.source, self.name.as_str()]);
        entry.extend_from_slice(br#","msg":"#);
        let _ = serde_json::to_writer(&mut entry, &self.msg);
        if let Some(input) = &self.input {
            entry.extend_from_slice(br#","input":"#);
            let _ = serde_json::to_writer(&mut entry, input);
        }
        entry.extend_from_slice(b"}]");
        crate::problem::body(hyper::StatusCode::UNPROCESSABLE_ENTITY, None, Some(&entry))
    }
}

/// Why a request could not be routed.
pub enum RouteError {
    NotFound,
    /// Path exists under other methods; carries the `Allow` header value.
    MethodNotAllowed(String),
    /// A parameter that would not coerce, on the route at this index.
    BadParam(usize, ParamError),
}

pub struct Matched {
    pub route: usize,
    pub params: Vec<ParamValue>,
    /// For a static mount, the path after the prefix, still percent-encoded.
    /// None when the request named the prefix itself.
    pub file: Option<String>,
}

/// (name, type, source, presence, repeated, choices, bounds, key) from the
/// Python side.
pub type SpecTuple = (
    String,
    String,
    String,
    String,
    bool,
    Option<Vec<String>>,
    Option<BoundsTuple>,
    String,
);

/// (method, path, params, websocket, gated, body, cancellable), where `body`
/// is "collect", "stream" or "defer".
pub type RouteTuple = (String, String, Vec<SpecTuple>, bool, bool, String, bool);

pub struct Router {
    by_method: HashMap<String, Matcher<usize>>,
    specs: Vec<RouteSpec>,
    methods: Vec<String>,
}

impl Router {
    /// `mounts` holds each static mount's patterns, as (pattern, captures the
    /// file). Mounts sit in the same tree as routes, so a mount and a route
    /// that cannot coexist are refused the same way two routes are, and a
    /// POST under a mount gets the same 405.
    pub fn build(routes: &[RouteTuple], mounts: &[Vec<(String, bool)>]) -> Result<Self, String> {
        let mut by_method: HashMap<String, Matcher<usize>> = HashMap::new();
        let mut specs = Vec::with_capacity(routes.len());
        let mut gets: HashMap<&str, usize> = HashMap::new();
        let mut sockets: Vec<(&str, usize)> = Vec::new();

        for (index, (method, path, params, websocket, gated, body, cancellable)) in
            routes.iter().enumerate()
        {
            let (streaming, deferred) = match body.as_str() {
                "collect" => (false, false),
                "stream" => (true, false),
                "defer" => (false, true),
                other => return Err(format!("unknown body mode {other:?} for {path:?}")),
            };
            let mut spec = RouteSpec {
                params: Vec::new(),
                has_query: false,
                has_cookies: false,
                websocket: *websocket,
                gated: *gated,
                streaming,
                deferred,
                cancellable: *cancellable,
                mount: None,
                socket: None,
            };
            for (name, kind, source, presence, repeated, choices, bounds, key) in params {
                let kind = ParamKind::parse(kind)
                    .ok_or_else(|| format!("unsupported parameter type {kind:?} for {name:?}"))?;
                let source = Source::parse(source)
                    .ok_or_else(|| format!("unknown parameter source {source:?}"))?;
                let presence = Presence::parse(presence)
                    .ok_or_else(|| format!("unknown parameter presence {presence:?}"))?;
                spec.has_query |= source == Source::Query;
                spec.has_cookies |= source == Source::Cookie;
                spec.params.push(ParamSpec {
                    name: name.clone(),
                    key: if source == Source::Header {
                        key.to_ascii_lowercase()
                    } else {
                        key.clone()
                    },
                    kind,
                    source,
                    presence,
                    repeated: *repeated,
                    choices: choices.clone(),
                    bounds: bounds
                        .as_ref()
                        .map(Bounds::build)
                        .transpose()
                        .map_err(|e| format!("{name:?} on {path}: {e}"))?,
                });
            }
            specs.push(spec);

            // Not in the tree: reached through the GET on the same path.
            if method == "WEBSOCKET" {
                sockets.push((path.as_str(), index));
                continue;
            }
            by_method
                .entry(method.to_ascii_uppercase())
                .or_default()
                .insert(path.as_str(), index)
                .map_err(|e| format!("cannot register {method} {path}: {e}"))?;
            if method.eq_ignore_ascii_case("GET") {
                gets.insert(path.as_str(), index);
            }
        }
        for (path, socket) in sockets {
            let get = gets
                .get(path)
                .ok_or_else(|| format!("socket route {path} has no GET route to share"))?;
            specs[*get].socket = Some(socket);
        }

        for (mount, patterns) in mounts.iter().enumerate() {
            for (pattern, _captures) in patterns {
                let index = specs.len();
                specs.push(RouteSpec {
                    params: Vec::new(),
                    has_query: false,
                    has_cookies: false,
                    websocket: false,
                    gated: false,
                    streaming: false,
                    deferred: false,
                    cancellable: false,
                    mount: Some(mount),
                    socket: None,
                });
                by_method
                    .entry("GET".to_owned())
                    .or_default()
                    .insert(pattern.as_str(), index)
                    .map_err(|e| format!("cannot mount static files at {pattern}: {e}"))?;
            }
        }

        let methods = by_method.keys().cloned().collect();
        Ok(Self {
            by_method,
            specs,
            methods,
        })
    }

    pub fn spec(&self, route: usize) -> &RouteSpec {
        &self.specs[route]
    }

    pub fn find(
        &self,
        method: &str,
        path: &str,
        query: Option<&str>,
        headers: &HeaderMap,
    ) -> Result<Matched, RouteError> {
        let Some(matcher) = self.by_method.get(method) else {
            return Err(self.other_methods(method, path));
        };
        let Ok(found) = matcher.at(path) else {
            return Err(self.other_methods(method, path));
        };

        let route = *found.value;
        let spec = &self.specs[route];

        if spec.mount.is_some() {
            // A path ending in `/` with nothing after the prefix is the mount's
            // own directory: an empty file path, which serves its index. Only
            // the bare prefix, with no slash, has no file and is redirected.
            let file = match found.params.get("file") {
                Some(file) => Some(file.to_owned()),
                None if path.ends_with('/') => Some(String::new()),
                None => None,
            };
            return Ok(Matched {
                route,
                params: Vec::new(),
                file,
            });
        }

        // Parsed once per request, and only when the route declares query
        // parameters, so routes without them pay nothing.
        let pairs: Vec<(String, String)> = if spec.has_query {
            form_urlencoded::parse(query.unwrap_or("").as_bytes())
                .map(|(k, v)| (k.into_owned(), v.into_owned()))
                .collect()
        } else {
            Vec::new()
        };
        let cookies: Vec<(&str, &str)> = if spec.has_cookies {
            cookie_pairs(headers).collect()
        } else {
            Vec::new()
        };

        let mut params = Vec::with_capacity(spec.params.len());
        for param in &spec.params {
            if param.repeated {
                // Every occurrence, in the order the client sent them.
                let mut items = Vec::new();
                if param.source == Source::Header {
                    // One item per occurrence of the header. A comma inside
                    // one is left alone: whether it separates values is the
                    // header's own grammar, which a list[str] does not know.
                    for value in headers.get_all(param.key.as_str()) {
                        let value = String::from_utf8_lossy(value.as_bytes());
                        items.push(
                            coerce(&value, param).map_err(|e| RouteError::BadParam(route, e))?,
                        );
                    }
                } else {
                    for (key, value) in &pairs {
                        if key == &param.key {
                            items.push(
                                coerce(value, param).map_err(|e| RouteError::BadParam(route, e))?,
                            );
                        }
                    }
                }
                params.push(match (items.is_empty(), param.presence) {
                    (true, Presence::Required) => {
                        return Err(RouteError::BadParam(
                            route,
                            ParamError {
                                source: param.source.label(),
                                name: param.key.clone(),
                                error_type: "missing",
                                msg: "Field required".to_owned(),
                                input: None,
                            },
                        ))
                    }
                    (true, Presence::Omit) => ParamValue::Omit,
                    (true, Presence::Null) => ParamValue::Null,
                    _ => ParamValue::List(items),
                });
                continue;
            }

            let decoded;
            let raw = match param.source {
                Source::Path => {
                    decoded = found.params.get(&param.key).map(decode_path);
                    decoded.as_deref()
                }
                // First wins on a repeated key unless the handler asked for a
                // list, which is what `repeated` above handles.
                Source::Query => pairs
                    .iter()
                    .find(|(k, _)| k == &param.key)
                    .map(|(_, v)| v.as_str()),
                // Read as Latin-1 would mangle and as UTF-8 would refuse: a
                // value that is not UTF-8 is coerced from its lossy text, so
                // a str parameter still gets something and a typed one a 422.
                Source::Header => {
                    decoded = headers
                        .get(param.key.as_str())
                        .map(|v| String::from_utf8_lossy(v.as_bytes()));
                    decoded.as_deref()
                }
                // The first of a repeated name, which a browser sends for the
                // cookie with the most specific path.
                Source::Cookie => cookies
                    .iter()
                    .find(|(k, _)| *k == param.key)
                    .map(|(_, v)| *v),
            };

            let value = match raw {
                Some(raw) => coerce(raw, param).map_err(|e| RouteError::BadParam(route, e))?,
                None => match param.presence {
                    Presence::Omit => ParamValue::Omit,
                    Presence::Null => ParamValue::Null,
                    Presence::Required => {
                        return Err(RouteError::BadParam(
                            route,
                            ParamError {
                                source: param.source.label(),
                                name: param.key.clone(),
                                error_type: "missing",
                                msg: "Field required".to_owned(),
                                input: None,
                            },
                        ))
                    }
                },
            };
            params.push(value);
        }

        Ok(Matched {
            route,
            params,
            file: None,
        })
    }

    /// Distinguishes "no such path" from "wrong method for this path".
    fn other_methods(&self, method: &str, path: &str) -> RouteError {
        let mut allowed: Vec<&str> = self
            .methods
            .iter()
            .filter(|m| *m != method)
            .filter(|m| self.by_method[*m].at(path).is_ok())
            .map(String::as_str)
            .collect();

        if allowed.is_empty() {
            return RouteError::NotFound;
        }
        allowed.sort_unstable();
        RouteError::MethodNotAllowed(allowed.join(", "))
    }
}

/// Every `name=value` pair in the request's `Cookie` headers, in the order
/// sent. A pair with no `=` is malformed and skipped rather than given an
/// invented name or value; a header that is not visible ASCII is skipped too,
/// as RFC 6265 allows nothing else in one.
pub(crate) fn cookie_pairs(headers: &HeaderMap) -> impl Iterator<Item = (&str, &str)> {
    headers
        .get_all(hyper::header::COOKIE)
        .iter()
        .filter_map(|header| header.to_str().ok())
        .flat_map(|raw| raw.split(';'))
        .filter_map(|pair| pair.split_once('='))
        .map(|(name, value)| (name.trim(), value.trim()))
        .filter(|(name, _)| !name.is_empty())
}

/// Percent-decode one path segment.
///
/// Query values have always been decoded, by `form_urlencoded`; path
/// parameters were not, so the same framework handed a handler `a%20b` from a
/// path and `a b` from a query. Decoded here, lossily on invalid UTF-8,
/// matching what the query side already does.
///
/// `+` is deliberately left alone. It means a space in a query string and a
/// literal plus everywhere else in a URL.
///
/// Routing has already happened against the raw path when this runs, so a
/// `%2F` that decodes to a slash cannot change which route was chosen. A
/// catch-all is decoded the same way, which means `%2E%2E` arrives as `..`;
/// a handler that turns one into a filesystem path has to sanitise it, as it
/// would with the unencoded form that was always possible.
fn decode_path(raw: &str) -> Cow<'_, str> {
    // No escape, no work: the overwhelmingly common case allocates nothing.
    if !raw.contains('%') {
        return Cow::Borrowed(raw);
    }
    percent_encoding::percent_decode_str(raw).decode_utf8_lossy()
}

fn coerce(raw: &str, param: &ParamSpec) -> Result<ParamValue, ParamError> {
    let value = coerce_kind(raw, param)?;
    if let Some((error_type, msg)) = param.bounds.as_ref().and_then(|b| b.check(&value)) {
        return Err(ParamError {
            source: param.source.label(),
            name: param.key.clone(),
            error_type,
            msg,
            input: Some(raw.to_owned()),
        });
    }
    let Some(choices) = &param.choices else {
        return Ok(value);
    };
    let canonical = match &value {
        ParamValue::Str(v) => Cow::Borrowed(v.as_str()),
        ParamValue::Int(v) => Cow::Owned(v.to_string()),
        // Python allows choices on str and int parameters only.
        _ => return Ok(value),
    };
    if choices.iter().any(|c| c == canonical.as_ref()) {
        return Ok(value);
    }
    Err(ParamError {
        source: param.source.label(),
        name: param.key.clone(),
        error_type: "literal_error",
        msg: format!("Input should be {}", one_of(choices)),
        input: Some(raw.to_owned()),
    })
}

/// `'a', 'b' or 'c'`, as pydantic words a literal error.
fn one_of(choices: &[String]) -> String {
    let quoted: Vec<String> = choices.iter().map(|c| format!("'{c}'")).collect();
    match quoted.split_last() {
        Some((last, [])) => last.clone(),
        Some((last, rest)) => format!("{} or {last}", rest.join(", ")),
        None => String::new(),
    }
}

/// Coerce one value the way a path or query parameter is, for a tool call's
/// argument, so an agent's arguments pass the same checks as a URL's: `kind`
/// and `choices` as the route spec gives them. Returns the Python value, or
/// for a UUID, date or datetime its canonical text, which the caller builds
/// the object from. Raises `ValueError` with the message a 422 would carry.
#[pyfunction]
#[pyo3(signature = (kind, choices, raw, bounds=None))]
pub fn coerce_param(
    py: Python<'_>,
    kind: &str,
    choices: Option<Vec<String>>,
    raw: &str,
    bounds: Option<BoundsTuple>,
) -> PyResult<Py<PyAny>> {
    let kind = ParamKind::parse(kind)
        .ok_or_else(|| PyValueError::new_err(format!("unsupported parameter type {kind:?}")))?;
    let spec = ParamSpec {
        name: String::new(),
        key: String::new(),
        kind,
        source: Source::Query,
        presence: Presence::Required,
        repeated: false,
        choices,
        bounds: bounds
            .as_ref()
            .map(Bounds::build)
            .transpose()
            .map_err(PyValueError::new_err)?,
    };
    let value = coerce(raw, &spec).map_err(|e| PyValueError::new_err(e.msg))?;
    Ok(match value {
        ParamValue::Str(v)
        | ParamValue::Uuid(v)
        | ParamValue::Date(v)
        | ParamValue::DateTime(v) => v.into_pyobject(py)?.into_any().unbind(),
        ParamValue::Int(v) => v.into_pyobject(py)?.into_any().unbind(),
        ParamValue::Float(v) => v.into_pyobject(py)?.into_any().unbind(),
        ParamValue::Bool(v) => v.into_pyobject(py)?.to_owned().into_any().unbind(),
        _ => py.None(),
    })
}

/// Why `pattern` would not compile in the engine that runs it, or None: asked
/// at registration, so a bad pattern fails at the decorator, not at startup.
#[pyfunction]
pub fn pattern_error(pattern: &str) -> Option<String> {
    regex::Regex::new(pattern).err().map(|e| e.to_string())
}

/// `coerce` as a path parameter of `kind` with no bounds or choices, for the
/// fuzz targets: the value, or None where a client would get a 422.
#[cfg(fuzzing)]
pub(crate) fn fuzz_coerce(kind: ParamKind, raw: &str) -> Option<ParamValue> {
    let spec = ParamSpec {
        name: String::new(),
        key: String::new(),
        kind,
        source: Source::Path,
        presence: Presence::Required,
        repeated: false,
        choices: None,
        bounds: None,
    };
    coerce(raw, &spec).ok()
}

#[cfg(fuzzing)]
pub(crate) fn fuzz_decode_path(raw: &str) -> Cow<'_, str> {
    decode_path(raw)
}

fn coerce_kind(raw: &str, param: &ParamSpec) -> Result<ParamValue, ParamError> {
    let bad = || ParamError {
        source: param.source.label(),
        name: param.key.clone(),
        error_type: match param.source {
            Source::Path => "path_param_parsing",
            Source::Query => "query_param_parsing",
            Source::Header => "header_param_parsing",
            Source::Cookie => "cookie_param_parsing",
        },
        msg: format!("Input should be a valid {}", param.kind.label()),
        input: Some(raw.to_owned()),
    };
    match param.kind {
        ParamKind::Str => Ok(ParamValue::Str(raw.to_owned())),
        ParamKind::Int => raw.parse().map(ParamValue::Int).map_err(|_| bad()),
        ParamKind::Float => raw
            .parse::<f64>()
            .ok()
            .filter(|v| v.is_finite())
            .map(ParamValue::Float)
            .ok_or_else(bad),
        ParamKind::Bool => match raw {
            "true" | "True" | "1" | "yes" | "on" => Ok(ParamValue::Bool(true)),
            "false" | "False" | "0" | "no" | "off" => Ok(ParamValue::Bool(false)),
            _ => Err(bad()),
        },
        // Canonicalised, not passed through. Rust accepts forms Python's
        // constructors might not, and a value that parsed here must never
        // raise there: that would be a 500 for input already judged valid.
        ParamKind::Uuid => uuid::Uuid::try_parse(raw)
            .map(|parsed| ParamValue::Uuid(parsed.hyphenated().to_string()))
            .map_err(|_| bad()),
        // Parsed properly rather than shape-checked, so 2026-02-30 is rejected
        // here instead of raising inside a handler, and so is a year Python
        // cannot hold: accepted here, year 0 raised building the argument.
        ParamKind::Date => time::Date::parse(raw, &ISO)
            .ok()
            .filter(|date| python_year(date.year()))
            .and_then(|date| date.format(&ISO_DATE).ok())
            .map(ParamValue::Date)
            .ok_or_else(bad),
        ParamKind::DateTime => canonical_datetime(raw)
            .map(ParamValue::DateTime)
            .ok_or_else(bad),
    }
}
