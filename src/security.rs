//! Allowed hosts, the HTTPS redirect and security headers (D-086).
//!
//! All three run here, on a tokio thread, around routing, for the same reason
//! CORS does: the responses Rust answers itself — a 404, a 413, a shed 503,
//! a static file — must carry the headers too, and a request for a host the
//! app does not serve must be refused before it costs a worker anything.
//!
//! Python decides every value (`oxbrook.Security`); this side only applies
//! them, so a policy reads the same in one place.

use hyper::header::{HeaderName, HeaderValue, HOST, LOCATION};
use hyper::{HeaderMap, Request, Response, StatusCode};

use crate::server::{full, Out};

/// (allowed hosts, https redirect, headers to add, HSTS value).
/// Hosts are lowercase; a leading `.` means any subdomain. Empty is any host.
pub type SecurityTuple = (Vec<String>, bool, Vec<(String, String)>, Option<String>);

pub struct Security {
    /// Exact hosts and `.suffix` patterns; None when any host is served.
    hosts: Option<Vec<String>>,
    redirect: bool,
    headers: Vec<(HeaderName, HeaderValue)>,
    /// Sent only on a response to a request that arrived over HTTPS: browsers
    /// ignore it over plain HTTP, where a network attacker could strip it.
    hsts: Option<HeaderValue>,
}

impl Security {
    pub fn build((hosts, redirect, headers, hsts): SecurityTuple) -> Result<Self, String> {
        let headers = headers
            .into_iter()
            .map(|(name, value)| {
                let n = HeaderName::from_bytes(name.as_bytes())
                    .map_err(|_| format!("bad security header name {name:?}"))?;
                let v = HeaderValue::from_str(&value)
                    .map_err(|_| format!("bad value for security header {name:?}"))?;
                Ok((n, v))
            })
            .collect::<Result<_, String>>()?;
        let hsts = hsts
            .map(|v| HeaderValue::from_str(&v).map_err(|_| format!("bad HSTS value {v:?}")))
            .transpose()?;
        Ok(Self {
            hosts: (!hosts.is_empty()).then_some(hosts),
            redirect,
            headers,
            hsts,
        })
    }

    /// Whether the request names a host this app serves. HTTP/2 carries it in
    /// the `:authority`, HTTP/1.1 in `Host`; a request with neither is refused
    /// when a list is set, since it names nothing that could be checked.
    pub fn host_allowed<B>(&self, req: &Request<B>) -> bool {
        let Some(hosts) = &self.hosts else {
            return true;
        };
        let Some(host) = request_host(req) else {
            return false;
        };
        let host = host.to_ascii_lowercase();
        hosts.iter().any(|allowed| {
            if let Some(suffix) = allowed.strip_prefix('.') {
                // `.example.com` is a subdomain: `a.example.com`, never
                // `example.com` itself and never `badexample.com`.
                host.len() > suffix.len() + 1
                    && host.ends_with(suffix)
                    && host.as_bytes()[host.len() - suffix.len() - 1] == b'.'
            } else {
                host == *allowed
            }
        })
    }

    /// The redirect to send instead of handling, for a plain-HTTP request when
    /// the app asked for HTTPS. 308 keeps the method and body, so a POST is
    /// not turned into a GET on the way.
    pub fn redirect<B>(&self, req: &Request<B>, secure: bool) -> Option<Response<Out>> {
        if !self.redirect || secure {
            return None;
        }
        // The host was already checked against the list, which `Security`
        // requires for a redirect: otherwise a forged `Host` would choose
        // where the client is sent. Its port is dropped: the HTTPS side is
        // the default port, whatever plain-HTTP port this request reached.
        let host = request_host(req)?;
        let target = req.uri().path_and_query().map_or("/", |p| p.as_str());
        let location = HeaderValue::from_str(&format!("https://{host}{target}")).ok()?;
        let mut response = Response::builder()
            .status(StatusCode::PERMANENT_REDIRECT)
            .body(full(bytes::Bytes::new()))
            .unwrap();
        response.headers_mut().insert(LOCATION, location);
        Some(response)
    }

    /// Add the headers a response does not already have. A handler that set
    /// its own — a looser `Content-Security-Policy` for a docs page, say —
    /// keeps it.
    pub fn decorate(&self, secure: bool, headers: &mut HeaderMap) {
        for (name, value) in &self.headers {
            if !headers.contains_key(name) {
                headers.insert(name.clone(), value.clone());
            }
        }
        if secure {
            if let Some(hsts) = &self.hsts {
                let name = hyper::header::STRICT_TRANSPORT_SECURITY;
                if !headers.contains_key(&name) {
                    headers.insert(name, hsts.clone());
                }
            }
        }
    }
}

/// The host a request names, without its port.
fn request_host<B>(req: &Request<B>) -> Option<&str> {
    let authority = match req.uri().authority() {
        Some(a) => a.as_str(),
        None => req.headers().get(HOST)?.to_str().ok()?,
    };
    // Userinfo has no place in a Host header; a request carrying it is
    // refused rather than having the part after `@` believed.
    if authority.contains('@') || authority.is_empty() {
        return None;
    }
    if let Some(rest) = authority.strip_prefix('[') {
        // An IPv6 literal: `[::1]` or `[::1]:8000`, brackets kept.
        let end = rest.find(']')?;
        let after = &rest[end + 1..];
        if !(after.is_empty() || after.starts_with(':')) {
            return None;
        }
        return Some(&authority[..end + 2]);
    }
    let host = authority.rsplit_once(':').map_or(authority, |(h, _)| h);
    (!host.is_empty()).then_some(host)
}
