//! Sponsors shown in the lobby and the live room. VisionCast sends the list
//! (`PUT /v1/rooms/{room}/sponsors`) and keeps it current; this service only stores and shows it.
//!
//! Logos and the view beacon load from VisionCast (or the sponsor's own https host), so the session
//! page's CSP allows exactly the origins of that session's sponsors, and nothing else.
use axum::{
    extract::{Path, State},
    http::StatusCode,
    Json,
};
use serde::{Deserialize, Serialize};
use serde_json::json;
use std::sync::Arc;

use crate::app::{ApiError, ApiResult, AppState};

pub const MAX_SPONSORS: usize = 12;
const MAX_NAME: usize = 120;
const MAX_ALT: usize = 200;
const MAX_URL: usize = 1000;
pub const PLACEMENTS: [&str; 2] = ["lobby", "live_room"];
const SIZES: [&str; 3] = ["large", "medium", "small"];

#[derive(Clone, Debug, Default, Deserialize, Serialize, PartialEq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct Sponsor {
    pub name: String,
    #[serde(default)]
    pub logo_url: String,
    #[serde(default)]
    pub logo_dark_url: String,
    #[serde(default)]
    pub alt: String,
    #[serde(default)]
    pub click_url: String,
    #[serde(default)]
    pub impression_url: String,
    #[serde(default)]
    pub size: String,
    #[serde(default)]
    pub placements: Vec<String>,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PutSponsors {
    sponsors: Vec<Sponsor>,
}

/// An https URL with a host, no credentials, no whitespace or quotes; empty is allowed.
pub fn valid_url(value: &str) -> bool {
    if value.is_empty() {
        return true;
    }
    if value.len() > MAX_URL || !value.starts_with("https://") || value.contains(|c: char| c.is_whitespace() || c.is_control() || c == '"' || c == '\'' || c == '<' || c == '>') {
        return false;
    }
    matches!(reqwest::Url::parse(value), Ok(u) if u.host_str().is_some() && u.username().is_empty() && u.password().is_none())
}

/// Checks and tidies the list. Returns the error code for the first problem.
pub fn clean(list: Vec<Sponsor>) -> Result<Vec<Sponsor>, &'static str> {
    if list.len() > MAX_SPONSORS {
        return Err("too_many_sponsors");
    }
    let mut out = Vec::with_capacity(list.len());
    for mut s in list {
        s.name = s.name.chars().filter(|c| !c.is_control()).take(MAX_NAME).collect::<String>().trim().to_string();
        s.alt = s.alt.chars().filter(|c| !c.is_control()).take(MAX_ALT).collect::<String>().trim().to_string();
        if s.name.is_empty() {
            return Err("invalid_sponsor_name");
        }
        if ![&s.logo_url, &s.logo_dark_url, &s.click_url, &s.impression_url].iter().all(|u| valid_url(u)) {
            return Err("invalid_sponsor_url");
        }
        if !SIZES.contains(&s.size.as_str()) {
            s.size = "medium".into();
        }
        s.placements.retain(|p| PLACEMENTS.contains(&p.as_str()));
        s.placements.dedup();
        if s.placements.is_empty() {
            continue;
        }
        out.push(s);
    }
    Ok(out)
}

/// `https://host[:port]` of every logo and beacon, for the page's `img-src`.
pub fn origins(list: &[Sponsor]) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for s in list {
        for url in [&s.logo_url, &s.logo_dark_url, &s.impression_url] {
            if url.is_empty() || !valid_url(url) {
                continue;
            }
            if let Ok(u) = reqwest::Url::parse(url) {
                let origin = u.origin().ascii_serialization();
                if origin.starts_with("https://") && !out.contains(&origin) {
                    out.push(origin);
                }
            }
        }
    }
    out
}

pub async fn put(State(state): State<Arc<AppState>>, Path(room): Path<String>, Json(body): Json<PutSponsors>) -> ApiResult<Json<serde_json::Value>> {
    if state.store.room(&room)?.is_none() {
        return Err(ApiError(StatusCode::NOT_FOUND, "not_found"));
    }
    let list = clean(body.sponsors).map_err(|code| ApiError(StatusCode::BAD_REQUEST, code))?;
    state.store.set_sponsors(&room, &list)?;
    Ok(Json(json!({ "sponsors": list.len() })))
}

pub async fn get(State(state): State<Arc<AppState>>, Path(room): Path<String>) -> ApiResult<Json<serde_json::Value>> {
    if state.store.room(&room)?.is_none() {
        return Err(ApiError(StatusCode::NOT_FOUND, "not_found"));
    }
    Ok(Json(json!({ "sponsors": state.store.sponsors(&room)? })))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sponsor(name: &str, logo: &str) -> Sponsor {
        Sponsor { name: name.into(), logo_url: logo.into(), placements: vec!["lobby".into()], ..Default::default() }
    }

    #[test]
    fn urls_must_be_plain_https() {
        assert!(valid_url(""));
        assert!(valid_url("https://cdn.example.org/logo.png"));
        assert!(!valid_url("http://cdn.example.org/logo.png"));
        assert!(!valid_url("https://user:pw@cdn.example.org/logo.png"));
        assert!(!valid_url("https://cdn.example.org/a b.png"));
        assert!(!valid_url("https://cdn.example.org/\"onerror=x"));
        assert!(!valid_url("javascript:alert(1)"));
    }

    #[test]
    fn clean_drops_other_placements_and_checks_limits() {
        let mut other = sponsor("Page only", "");
        other.placements = vec!["event_page".into()];
        let out = clean(vec![sponsor("Acme", "https://a.example.org/l.png"), other]).unwrap();
        assert_eq!(out.len(), 1);
        assert_eq!(out[0].size, "medium");
        assert_eq!(clean(vec![sponsor("  ", "")]), Err("invalid_sponsor_name"));
        assert_eq!(clean(vec![sponsor("X", "http://a.example.org/l.png")]), Err("invalid_sponsor_url"));
        assert_eq!(clean((0..13).map(|i| sponsor(&format!("S{i}"), "")).collect()), Err("too_many_sponsors"));
    }

    #[test]
    fn origins_are_unique_https_origins() {
        let mut a = sponsor("A", "https://media.example.com/covers/a.png");
        a.impression_url = "https://media.example.com/s/tok/view".into();
        let b = sponsor("B", "https://cdn.example.org:8443/b.png");
        assert_eq!(origins(&[a, b]), vec!["https://media.example.com".to_string(), "https://cdn.example.org:8443".to_string()]);
    }
}
