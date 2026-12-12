//! Going live through a platform's own API: YouTube Live, LinkedIn Live, X's Livestream API and
//! Facebook's Live Video API.
//!
//! Pasting a stream key still works for every platform. This is the other way: whoever runs this
//! server registers their own app with the platform, gets API access from it themselves, and enters
//! its client ID and secret on `/admin`. Someone then connects the channel, Page or account once,
//! and a session turned on for that platform creates its own event there when it goes live:
//!
//! * YouTube: a broadcast and a stream, bound, with auto-start and auto-stop. It ends with the session.
//! * LinkedIn: a live event registered for a member or a Page. Once the stream arrives, the post
//!   that puts it in the feed is published, and the event is ended after the session.
//! * X: a stream source, made once and reused. Once the stream arrives the broadcast goes live
//!   (with its announcing post), and it's ended after the session.
//! * Facebook: an unpublished live video on a Page. Once the stream arrives it's set live, which
//!   posts it on the Page, and it's ended after the session. (Instagram has no public API for this.)
//!
//! Client secrets and tokens are sealed like stream keys and never leave: the API shows only the
//! account's name and whether a secret is set.
use axum::{
    extract::{Path, Query, State},
    http::StatusCode,
    response::{IntoResponse, Redirect, Response},
    Extension, Json,
};
use base64::{engine::general_purpose::URL_SAFE_NO_PAD, Engine};
use rand::Rng;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::sync::Arc;

use crate::admin::{record, Actor};
use crate::app::{iso, now, ApiError, ApiResult, AppState};
use crate::broadcast::{seal, unseal};

pub struct Provider {
    pub id: &'static str,
    label: &'static str,
    authorize: &'static str,
    token: &'static str,
    /// X requires PKCE and wants the client's secret as HTTP Basic.
    pkce: bool,
    basic_auth: bool,
    help: &'static str,
}

/// Facebook's Graph API, at a version Meta supports until at least mid-2028.
const GRAPH: &str = "https://graph.facebook.com/v26.0";

pub const PROVIDERS: [Provider; 4] = [
    Provider {
        id: "youtube", label: "YouTube",
        authorize: "https://accounts.google.com/o/oauth2/v2/auth", token: "https://oauth2.googleapis.com/token",
        pkce: false, basic_auth: false,
        help: "A Google Cloud project with the YouTube Data API v3 turned on and an OAuth client of type Web application. The channel must have live streaming enabled.",
    },
    Provider {
        id: "linkedin", label: "LinkedIn",
        authorize: "https://www.linkedin.com/oauth/v2/authorization", token: "https://www.linkedin.com/oauth/v2/accessToken",
        pkce: false, basic_auth: false,
        help: "A LinkedIn app approved for the Live Events API (apply to LinkedIn for it). Connect as a member to go live on your profile, or as a Page admin to go live on a Page.",
    },
    Provider {
        id: "x", label: "X",
        authorize: "https://x.com/i/oauth2/authorize", token: "https://api.x.com/2/oauth2/token",
        pkce: true, basic_auth: true,
        help: "An X app approved for the Livestream API (request it with X's Livestream API access form), with OAuth 2.0 on as a confidential Web App. The account must be allowed to go live.",
    },
    Provider {
        id: "meta", label: "Facebook",
        authorize: "https://www.facebook.com/v26.0/dialog/oauth", token: "https://graph.facebook.com/v26.0/oauth/access_token",
        pkce: false, basic_auth: false,
        help: "A Meta app with Facebook Login and the publish_video, pages_manage_posts, pages_read_engagement and pages_show_list permissions (Advanced Access needs Meta's App Review). Connect as an admin of the Page; Meta only lets Pages at least 60 days old with 100 followers go live. Instagram has no public API for going live, so it stays a stream key from its own app.",
    },
];

const LINKEDIN_REGIONS: [&str; 8] = ["WEST_US", "EAST_US_NORTH", "EAST_US_SOUTH", "CENTRAL_US", "SOUTH_CENTRAL_US", "SOUTH_AMERICA", "NORTH_EUROPE", "WEST_EUROPE"];
const YOUTUBE_PRIVACY: [&str; 3] = ["public", "unlisted", "private"];
/// How long someone has to finish signing in at the platform.
const PENDING_SECONDS: i64 = 600;

pub fn provider(id: &str) -> Option<&'static Provider> {
    PROVIDERS.iter().find(|p| p.id == id)
}

/// The app the deployer registered with the platform, and choices about how to go live there.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct AppSettings {
    client_id: String,
    /// Sealed.
    secret: String,
    /// YouTube: public, unlisted or private.
    privacy: String,
    /// LinkedIn: `member` or `organization`, decided before connecting: the scopes differ.
    target: String,
    /// LinkedIn or Facebook: the Page to go live on, of those the connected admin manages.
    owner: String,
    /// LinkedIn's ingest region, or X's (an AWS-style code such as `us-west-1`).
    region: String,
}

#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct Owner {
    /// LinkedIn's URN, or a Facebook Page's ID.
    urn: String,
    name: String,
    /// Facebook: the Page's own token, which doesn't expire. Sealed.
    token: String,
}

/// A connected account. Tokens are sealed.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct Grant {
    access: String,
    refresh: String,
    expires_at: i64,
    /// Who it is, to show on `/admin`.
    account: String,
    /// LinkedIn: who can own a live event, the member or the Pages they administer. Facebook: the Pages.
    owners: Vec<Owner>,
    /// X: the stream source, made once and reused. Its full address is sealed.
    source_id: String,
    source_url: String,
}

/// A sign-in that was started and not yet finished, keyed by its `state`.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct Pending {
    platform: String,
    verifier: String,
    expires_at: i64,
    actor: String,
}

/// What a session made on a platform, so it can be published and ended.
#[derive(Clone, Debug, Default, Serialize, Deserialize)]
#[serde(default)]
struct Run {
    /// The address streamed to. Sealed.
    url: String,
    /// YouTube's broadcast, LinkedIn's asset URN or X's broadcast.
    event: String,
    stream: String,
    /// Where people watch it.
    link: String,
    published: bool,
}

pub fn redirect_uri(app: &AppState, platform: &str) -> String {
    format!("{}/admin/connect/{platform}", app.config.public_url)
}

/// Tests point every platform at one local server; the path is kept.
fn api(app: &AppState, url: &str) -> String {
    match &app.config.platform_api_base {
        Some(base) => format!("{}/{}", base.trim_end_matches('/'), url.splitn(4, '/').nth(3).unwrap_or("")),
        None => url.to_string(),
    }
}

fn settings(app: &AppState, platform: &str) -> AppSettings {
    app.store.setting(&format!("platform-app:{platform}")).ok().flatten().and_then(|j| serde_json::from_str(&j).ok()).unwrap_or_default()
}

fn grant(app: &AppState, platform: &str) -> Option<Grant> {
    app.store.setting(&format!("platform-grant:{platform}")).ok().flatten().and_then(|j| serde_json::from_str::<Grant>(&j).ok()).filter(|g| !g.access.is_empty())
}

fn save_grant(app: &AppState, platform: &str, g: &Grant) -> ApiResult<()> {
    app.store.save_setting(&format!("platform-grant:{platform}"), &serde_json::to_string(g).unwrap_or_default())?;
    Ok(())
}

/// A connected account is what lets a session go live on the platform without a stream key.
pub fn is_connected(app: &AppState, platform: &str) -> bool {
    grant(app, platform).is_some()
}

pub fn account(app: &AppState, platform: &str) -> Option<String> {
    grant(app, platform).map(|g| g.account)
}

// ---- /admin: the apps and the accounts

fn row(app: &AppState, p: &Provider) -> Value {
    let s = settings(app, p.id);
    let g = grant(app, p.id);
    json!({
        "platform": p.id, "label": p.label, "help": p.help,
        "redirectUri": redirect_uri(app, p.id),
        "clientId": s.client_id, "secretSet": !s.secret.is_empty(),
        "connected": g.is_some(), "account": g.as_ref().map(|g| g.account.clone()),
        "owners": g.as_ref().map(|g| g.owners.iter().map(|o| json!({"urn": o.urn, "name": o.name})).collect::<Vec<_>>()).unwrap_or_default(),
        "privacy": if s.privacy.is_empty() { "public" } else { &s.privacy },
        "target": if s.target.is_empty() { "member" } else { &s.target },
        "owner": s.owner, "region": s.region,
    })
}

pub async fn list(State(app): State<Arc<AppState>>) -> Json<Value> {
    Json(json!({ "platforms": PROVIDERS.iter().map(|p| row(&app, p)).collect::<Vec<_>>() }))
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct AppIn {
    #[serde(default)]
    client_id: String,
    /// Blank keeps the one that's there.
    #[serde(default)]
    client_secret: String,
    #[serde(default)]
    privacy: String,
    #[serde(default)]
    target: String,
    #[serde(default)]
    owner: String,
    #[serde(default)]
    region: String,
}

fn plain(value: &str, max: usize) -> bool {
    value.len() <= max && !value.chars().any(|c| c.is_whitespace() || c.is_control())
}

pub async fn put_app(State(app): State<Arc<AppState>>, Extension(actor): Extension<Actor>, Path(platform): Path<String>, Json(body): Json<AppIn>) -> ApiResult<Json<Value>> {
    let p = provider(&platform).ok_or(ApiError(StatusCode::NOT_FOUND, "not_found"))?;
    let valid = plain(&body.client_id, 200)
        && plain(&body.client_secret, 500)
        && (body.privacy.is_empty() || YOUTUBE_PRIVACY.contains(&body.privacy.as_str()))
        && (body.target.is_empty() || ["member", "organization"].contains(&body.target.as_str()))
        && plain(&body.owner, 200)
        && (body.owner.is_empty()
            || (p.id == "linkedin" && body.owner.starts_with("urn:li:"))
            || (p.id == "meta" && body.owner.chars().all(|c| c.is_ascii_digit())))
        && plain(&body.region, 40)
        && (p.id != "linkedin" || body.region.is_empty() || LINKEDIN_REGIONS.contains(&body.region.as_str()))
        && (p.id != "x" || body.region.chars().all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-'));
    if !valid {
        return Err(ApiError(StatusCode::BAD_REQUEST, "invalid_input"));
    }
    let mut s = settings(&app, p.id);
    let changed_app = s.client_id != body.client_id || !body.client_secret.is_empty();
    let changed_target = p.id == "linkedin" && !body.target.is_empty() && s.target != body.target && !(s.target.is_empty() && body.target == "member");
    s.client_id = body.client_id;
    if !body.client_secret.is_empty() {
        s.secret = seal(&app, &body.client_secret);
    }
    s.privacy = body.privacy;
    s.target = body.target;
    s.owner = body.owner;
    s.region = body.region;
    app.store.save_setting(&format!("platform-app:{}", p.id), &serde_json::to_string(&s).unwrap_or_default())?;
    // A different app or kind of account can't use the old sign-in.
    if changed_app || changed_target {
        app.store.save_setting(&format!("platform-grant:{}", p.id), "{}")?;
    }
    record(&app, Some(&actor), "changed the platform app", p.label);
    Ok(Json(row(&app, p)))
}

fn scopes(platform: &str, s: &AppSettings) -> &'static str {
    match platform {
        "youtube" => "https://www.googleapis.com/auth/youtube",
        "linkedin" if s.target == "organization" => "r_organization_admin w_organization_live r_organization_live",
        "linkedin" => "openid profile w_member_live r_member_live",
        "meta" => "pages_show_list,pages_read_engagement,pages_manage_posts,publish_video",
        _ => "broadcast.read broadcast.write tweet.read users.read offline.access",
    }
}

fn random_text(len: usize) -> String {
    const CHARS: &[u8] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789";
    let mut rng = rand::rng();
    (0..len).map(|_| CHARS[rng.random_range(0..CHARS.len())] as char).collect()
}

fn pending_all(app: &AppState) -> HashMap<String, Pending> {
    let mut all: HashMap<String, Pending> = app.store.setting("platform-oauth").ok().flatten().and_then(|j| serde_json::from_str(&j).ok()).unwrap_or_default();
    all.retain(|_, p| p.expires_at > now());
    all
}

/// Where to send the browser to sign in at the platform.
pub async fn connect(State(app): State<Arc<AppState>>, Extension(actor): Extension<Actor>, Path(platform): Path<String>) -> ApiResult<Json<Value>> {
    let p = provider(&platform).ok_or(ApiError(StatusCode::NOT_FOUND, "not_found"))?;
    let s = settings(&app, p.id);
    if s.client_id.is_empty() || s.secret.is_empty() {
        return Err(ApiError(StatusCode::BAD_REQUEST, "app_not_set"));
    }
    let state = random_text(40);
    let verifier = random_text(64);
    let mut all = pending_all(&app);
    all.insert(state.clone(), Pending { platform: p.id.into(), verifier: verifier.clone(), expires_at: now() + PENDING_SECONDS, actor: actor.account.email.clone() });
    app.store.save_setting("platform-oauth", &serde_json::to_string(&all).unwrap_or_default())?;
    let redirect = redirect_uri(&app, p.id);
    let mut params = vec![("response_type", "code".to_string()), ("client_id", s.client_id.clone()), ("redirect_uri", redirect), ("scope", scopes(p.id, &s).to_string()), ("state", state)];
    if p.id == "youtube" {
        // A refresh token, every time.
        params.push(("access_type", "offline".into()));
        params.push(("prompt", "consent".into()));
    }
    if p.pkce {
        params.push(("code_challenge", URL_SAFE_NO_PAD.encode(Sha256::digest(verifier.as_bytes()))));
        params.push(("code_challenge_method", "S256".into()));
    }
    let url = reqwest::Url::parse_with_params(p.authorize, &params).map_err(|_| ApiError(StatusCode::INTERNAL_SERVER_ERROR, "internal_error"))?;
    Ok(Json(json!({ "url": url.to_string() })))
}

pub async fn disconnect(State(app): State<Arc<AppState>>, Extension(actor): Extension<Actor>, Path(platform): Path<String>) -> ApiResult<Json<Value>> {
    let p = provider(&platform).ok_or(ApiError(StatusCode::NOT_FOUND, "not_found"))?;
    app.store.save_setting(&format!("platform-grant:{}", p.id), "{}")?;
    record(&app, Some(&actor), "disconnected", p.label);
    Ok(Json(row(&app, p)))
}

#[derive(Deserialize)]
pub struct Callback {
    code: Option<String>,
    state: Option<String>,
}

/// The platform sends the browser back here. Not behind the sign-in cookie, which is SameSite=Strict
/// and so isn't sent on the way back: the one-time `state` is what ties it to who started it.
pub async fn callback(State(app): State<Arc<AppState>>, Path(platform): Path<String>, Query(q): Query<Callback>) -> Response {
    let back = |outcome: &str| Redirect::to(&format!("/admin#platforms-{platform}-{outcome}")).into_response();
    if provider(&platform).is_none() {
        return StatusCode::NOT_FOUND.into_response();
    }
    let mut all = pending_all(&app);
    let Some(pending) = q.state.as_deref().and_then(|s| all.remove(s)) else { return back("expired") };
    let _ = app.store.save_setting("platform-oauth", &serde_json::to_string(&all).unwrap_or_default());
    if pending.platform != platform {
        return back("expired");
    }
    let Some(code) = q.code.filter(|c| !c.is_empty() && c.len() <= 2000) else { return back("declined") };
    match finish_sign_in(&app, &platform, &code, &pending.verifier).await {
        Ok(account) => {
            let _ = app.store.audit(now(), &pending.actor, "connected", &format!("{platform}: {account}").chars().take(300).collect::<String>());
            back("connected")
        }
        Err(err) => {
            tracing::warn!(%platform, error = %err, "connecting a platform failed");
            back("failed")
        }
    }
}

#[derive(Deserialize, Default)]
#[serde(default)]
struct TokenOut {
    access_token: String,
    refresh_token: String,
    expires_in: i64,
}

async fn token_request(app: &AppState, platform: &str, form: Vec<(&str, String)>) -> Result<TokenOut, String> {
    let p = provider(platform).ok_or("unknown platform")?;
    let s = settings(app, platform);
    let secret = unseal(app, &s.secret).ok_or("the client secret can't be read")?;
    let mut form = form;
    form.push(("client_id", s.client_id.clone()));
    let mut req = app.http.post(api(app, p.token));
    if p.basic_auth {
        req = req.basic_auth(&s.client_id, Some(&secret));
    } else {
        form.push(("client_secret", secret));
    }
    let res = req.form(&form).send().await.map_err(|e| e.to_string())?;
    let status = res.status();
    if !status.is_success() {
        return Err(format!("token endpoint said {status}"));
    }
    let out: TokenOut = res.json().await.map_err(|e| e.to_string())?;
    if out.access_token.is_empty() {
        return Err("no access token".into());
    }
    Ok(out)
}

async fn finish_sign_in(app: &AppState, platform: &str, code: &str, verifier: &str) -> Result<String, String> {
    let mut form = vec![("grant_type", "authorization_code".to_string()), ("code", code.to_string()), ("redirect_uri", redirect_uri(app, platform))];
    if provider(platform).is_some_and(|p| p.pkce) {
        form.push(("code_verifier", verifier.to_string()));
    }
    let t = token_request(app, platform, form).await?;
    let mut g = Grant {
        access: seal(app, &t.access_token),
        refresh: if t.refresh_token.is_empty() { String::new() } else { seal(app, &t.refresh_token) },
        expires_at: if t.expires_in > 0 { now() + t.expires_in } else { 0 },
        ..Default::default()
    };
    let token = t.access_token;
    match platform {
        "youtube" => {
            let (_, body) = send(app, &token, reqwest::Method::GET, "https://www.googleapis.com/youtube/v3/channels?part=snippet&mine=true", None).await?;
            g.account = body["items"][0]["snippet"]["title"].as_str().ok_or("no YouTube channel on that Google account")?.to_string();
        }
        "linkedin" if settings(app, platform).target == "organization" => {
            let (_, body) = send(app, &token, reqwest::Method::GET, "https://api.linkedin.com/v2/organizationAcls?q=roleAssignee&role=ADMINISTRATOR&state=APPROVED&projection=(elements*(organization,organization~(localizedName)))", None).await?;
            for e in body["elements"].as_array().into_iter().flatten() {
                if let Some(urn) = e["organization"].as_str() {
                    g.owners.push(Owner { urn: urn.into(), name: e["organization~"]["localizedName"].as_str().unwrap_or(urn).into(), ..Default::default() });
                }
            }
            if g.owners.is_empty() {
                return Err("that member doesn't administer any LinkedIn Page".into());
            }
            g.account = g.owners.iter().map(|o| o.name.as_str()).collect::<Vec<_>>().join(", ");
        }
        "linkedin" => {
            let (_, body) = send(app, &token, reqwest::Method::GET, "https://api.linkedin.com/v2/userinfo", None).await?;
            let id = body["sub"].as_str().ok_or("no member ID")?;
            let name = body["name"].as_str().unwrap_or(id).to_string();
            g.owners.push(Owner { urn: format!("urn:li:person:{id}"), name: name.clone(), ..Default::default() });
            g.account = name;
        }
        "meta" => {
            // The sign-in's token lasts an hour or two. Swapped for a long-lived one, the Page tokens it
            // gives don't expire, so there's nothing to refresh.
            let long = token_request(app, platform, vec![("grant_type", "fb_exchange_token".into()), ("fb_exchange_token", token.clone())]).await?;
            g.access = seal(app, &long.access_token);
            g.refresh = String::new();
            g.expires_at = 0;
            let (_, body) = send(app, &long.access_token, reqwest::Method::GET, &format!("{GRAPH}/me/accounts?fields=id,name,access_token,tasks&limit=100"), None).await?;
            for page in body["data"].as_array().into_iter().flatten() {
                let (Some(id), Some(page_token)) = (page["id"].as_str(), page["access_token"].as_str()) else { continue };
                // Someone who can't post on the Page can't go live on it either.
                let tasks = page["tasks"].as_array();
                if tasks.is_some_and(|t| !t.iter().any(|t| t == "CREATE_CONTENT")) || !id.chars().all(|c| c.is_ascii_digit()) {
                    continue;
                }
                g.owners.push(Owner { urn: id.into(), name: page["name"].as_str().unwrap_or(id).chars().take(200).collect(), token: seal(app, page_token) });
            }
            if g.owners.is_empty() {
                return Err("that Facebook account doesn't manage any Page it can post on".into());
            }
            g.account = g.owners.iter().map(|o| o.name.as_str()).collect::<Vec<_>>().join(", ");
        }
        _ => {
            let (_, body) = send(app, &token, reqwest::Method::GET, "https://api.x.com/2/users/me", None).await?;
            g.account = format!("@{}", body["data"]["username"].as_str().ok_or("no X account")?);
        }
    }
    save_grant(app, platform, &g).map_err(|_| "could not save".to_string())?;
    Ok(g.account)
}

/// A current access token, refreshed first if it's about to run out.
async fn access_token(app: &AppState, platform: &str) -> Result<String, String> {
    let mut g = grant(app, platform).ok_or("Connect the account in Live settings, under Platform accounts.")?;
    if platform == "meta" {
        return facebook_page(app).and_then(|p| unseal(app, &p.token)).ok_or_else(|| "The Page's sign-in can't be read. Connect the account again.".to_string());
    }
    if g.expires_at == 0 || g.expires_at > now() + 120 {
        return unseal(app, &g.access).ok_or_else(|| "The sign-in can't be read. Connect the account again.".to_string());
    }
    let Some(refresh) = unseal(app, &g.refresh) else {
        return Err("The sign-in has expired. Connect the account again in Live settings.".into());
    };
    let t = token_request(app, platform, vec![("grant_type", "refresh_token".into()), ("refresh_token", refresh)]).await.map_err(|err| {
        tracing::warn!(%platform, error = %err, "refreshing a platform token failed");
        "The sign-in has expired. Connect the account again in Live settings.".to_string()
    })?;
    g.access = seal(app, &t.access_token);
    if !t.refresh_token.is_empty() {
        g.refresh = seal(app, &t.refresh_token);
    }
    g.expires_at = if t.expires_in > 0 { now() + t.expires_in } else { 0 };
    save_grant(app, platform, &g).map_err(|_| "could not save".to_string())?;
    Ok(t.access_token)
}

/// One API call. Returns the status, and the body as JSON (null when there's none).
async fn send(app: &AppState, token: &str, method: reqwest::Method, url: &str, body: Option<Value>) -> Result<(StatusCode, Value), String> {
    let (status, value, _) = send_full(app, token, method, url, body).await?;
    if !status.is_success() {
        return Err(format!("{url} said {status}"));
    }
    Ok((status, value))
}

async fn send_full(app: &AppState, token: &str, method: reqwest::Method, url: &str, body: Option<Value>) -> Result<(StatusCode, Value, reqwest::header::HeaderMap), String> {
    let mut req = app.http.request(method, api(app, url)).bearer_auth(token).timeout(std::time::Duration::from_secs(20));
    if url.starts_with("https://api.linkedin.com/") {
        req = req.header("X-Restli-Protocol-Version", "2.0.0");
    }
    if let Some(b) = body {
        req = req.json(&b);
    }
    let res = req.send().await.map_err(|e| e.to_string())?;
    let status = StatusCode::from_u16(res.status().as_u16()).unwrap_or(StatusCode::BAD_GATEWAY);
    let headers = res.headers().clone();
    let text = res.text().await.unwrap_or_default();
    Ok((status, serde_json::from_str(&text).unwrap_or(Value::Null), headers))
}

// ---- a session going live

fn run(app: &AppState, room: &str, platform: &str) -> Option<Run> {
    app.store.get_doc(room, "platform-run", platform).ok().flatten().and_then(|j| serde_json::from_str(&j).ok())
}

fn save_run(app: &AppState, room: &str, platform: &str, r: &Run) -> Result<(), String> {
    app.store.put_doc(room, "platform-run", platform, &serde_json::to_string(r).unwrap_or_default()).map_err(|_| "could not save".to_string())
}

/// The address a connected platform streams to, once `prepare` has made its event.
pub fn stream_url(app: &AppState, room: &str, platform: &str) -> Option<String> {
    run(app, room, platform).and_then(|r| unseal(app, &r.url))
}

/// Where people watch it on the platform, once there is somewhere.
pub fn watch_link(app: &AppState, room: &str, platform: &str) -> Option<String> {
    // Only ever an https address, whatever a platform sent back.
    run(app, room, platform).map(|r| r.link).filter(|l| l.starts_with("https://") && reqwest::Url::parse(l).is_ok())
}

fn title(app: &AppState, room: &str) -> String {
    let t = app.store.room(room).ok().flatten().map(|r| r.title).unwrap_or_default();
    let t: String = t.chars().take(100).collect();
    if t.trim().is_empty() { "Live now".into() } else { t }
}

/// Makes the session's event on the platform and keeps where to stream. A message for the crew when it can't.
pub async fn prepare(app: &Arc<AppState>, room: &str, platform: &str) -> Result<(), String> {
    // One already made and not yet used (the platform was turned off and on before going out) is made again:
    // YouTube and LinkedIn events don't come back once they've ended.
    if let Some(old) = run(app, room, platform) {
        app.store.del_doc(room, "platform-run", platform).map_err(|_| "storage unavailable")?;
        end_run(app, room, platform, old, false).await;
    }
    let token = access_token(app, platform).await?;
    let made = match platform {
        "youtube" => prepare_youtube(app, room, &token).await,
        "linkedin" => prepare_linkedin(app, room, &token).await,
        "x" => prepare_x(app, &token).await,
        "meta" => prepare_facebook(app, room, &token).await,
        _ => Err("unknown platform".into()),
    };
    match made {
        Ok(r) => save_run(app, room, platform, &r),
        Err(err) => {
            tracing::warn!(%platform, error = %err, "making the platform's event failed");
            Err(match platform {
                "youtube" => "YouTube didn't create the broadcast. Check that live streaming is enabled on the channel.",
                "linkedin" => "LinkedIn didn't create the live event. Check that the app has Live Events API access.",
                "meta" => "Facebook didn't create the live video. Check that the app has publish_video and the Page permissions, and that the Page can go live (60 days old, 100 followers).",
                _ => "X didn't create a stream source. Check that the app has Livestream API access.",
            }
            .into())
        }
    }
}

async fn prepare_youtube(app: &AppState, room: &str, token: &str) -> Result<Run, String> {
    use reqwest::Method;
    let s = settings(app, "youtube");
    let title = title(app, room);
    let starts = app.store.room(room).ok().flatten().map_or(now(), |r| r.starts_at).max(now());
    let (_, stream) = send(app, token, Method::POST, "https://www.googleapis.com/youtube/v3/liveStreams?part=snippet,cdn,contentDetails",
        Some(json!({ "snippet": { "title": title }, "cdn": { "ingestionType": "rtmp", "resolution": "variable", "frameRate": "variable" }, "contentDetails": { "isReusable": false } }))).await?;
    let stream_id = stream["id"].as_str().ok_or("no stream ID")?.to_string();
    let info = &stream["cdn"]["ingestionInfo"];
    let address = info["rtmpsIngestionAddress"].as_str().filter(|a| !a.is_empty()).or_else(|| info["ingestionAddress"].as_str()).ok_or("no ingestion address")?;
    let name = info["streamName"].as_str().ok_or("no stream name")?;
    let privacy = if s.privacy.is_empty() { "public" } else { s.privacy.as_str() };
    let (_, cast) = send(app, token, Method::POST, "https://www.googleapis.com/youtube/v3/liveBroadcasts?part=snippet,status,contentDetails",
        Some(json!({
            "snippet": { "title": title, "scheduledStartTime": iso(starts) },
            "status": { "privacyStatus": privacy, "selfDeclaredMadeForKids": false },
            "contentDetails": { "enableAutoStart": true, "enableAutoStop": true, "enableDvr": true },
        }))).await?;
    let id = cast["id"].as_str().ok_or("no broadcast ID")?.to_string();
    send(app, token, Method::POST, &format!("https://www.googleapis.com/youtube/v3/liveBroadcasts/bind?part=id,contentDetails&id={id}&streamId={stream_id}"), None).await?;
    Ok(Run { url: seal(app, &format!("{}/{name}", address.trim_end_matches('/'))), link: format!("https://www.youtube.com/watch?v={id}"), event: id, stream: stream_id, published: true })
}

fn linkedin_owner(app: &AppState) -> Result<String, String> {
    let g = grant(app, "linkedin").ok_or("not connected")?;
    let chosen = settings(app, "linkedin").owner;
    g.owners.iter().find(|o| o.urn == chosen).or(g.owners.first()).map(|o| o.urn.clone()).ok_or_else(|| "no owner".into())
}

async fn prepare_linkedin(app: &AppState, _room: &str, token: &str) -> Result<Run, String> {
    let s = settings(app, "linkedin");
    let region = if s.region.is_empty() { "WEST_US" } else { s.region.as_str() };
    let (_, out) = send(app, token, reqwest::Method::POST, "https://api.linkedin.com/v2/liveAssetActions?action=register",
        Some(json!({ "registerLiveEventRequest": { "owner": linkedin_owner(app)?, "recipes": ["urn:li:digitalmediaRecipe:feedshare-live-video"], "region": region } }))).await?;
    let value = &out["value"];
    let asset = value["asset"].as_str().ok_or("no asset")?.to_string();
    let urls = value["ingestUrls"].as_array().cloned().unwrap_or_default();
    let pick = |protocol: &str| urls.iter().find(|u| u["ingestProtocol"] == protocol).and_then(|u| u["url"].as_str()).map(str::to_string);
    let url = pick("RTMPS").or_else(|| pick("RTMP")).ok_or("no ingest URL")?;
    Ok(Run { url: seal(app, &url), event: asset, ..Default::default() })
}

/// The Page chosen at `/admin`, or the first one the connected admin manages.
fn facebook_page(app: &AppState) -> Option<Owner> {
    let g = grant(app, "meta")?;
    let chosen = settings(app, "meta").owner;
    g.owners.iter().find(|o| o.urn == chosen).or(g.owners.first()).cloned()
}

async fn prepare_facebook(app: &AppState, room: &str, token: &str) -> Result<Run, String> {
    let page = facebook_page(app).ok_or("no Page")?;
    let title = title(app, room);
    // Unpublished until the stream arrives, so a stream that never gets there leaves nothing on the Page.
    let (_, out) = send(app, token, reqwest::Method::POST, &format!("{GRAPH}/{}/live_videos", page.urn), Some(json!({ "status": "UNPUBLISHED", "title": title, "description": title }))).await?;
    let id = out["id"].as_str().filter(|id| id.chars().all(|c| c.is_ascii_digit())).ok_or("no live video ID")?.to_string();
    let url = out["secure_stream_url"].as_str().filter(|u| !u.is_empty()).or_else(|| out["stream_url"].as_str()).ok_or("no stream URL")?;
    Ok(Run { url: seal(app, url), event: id, ..Default::default() })
}

async fn prepare_x(app: &AppState, token: &str) -> Result<Run, String> {
    let mut g = grant(app, "x").ok_or("not connected")?;
    let url = match unseal(app, &g.source_url).filter(|_| !g.source_id.is_empty()) {
        Some(url) => url,
        None => {
            let s = settings(app, "x");
            let region = if s.region.is_empty() { "us-west-1" } else { s.region.as_str() };
            let (_, out) = send(app, token, reqwest::Method::POST, "https://api.x.com/2/sources", Some(json!({ "name": "VisionCast", "region": region }))).await?;
            let src = if out["data"].is_object() { &out["data"] } else { &out };
            let id = src["id"].as_str().ok_or("no source ID")?;
            let server = src["rtmps_url"].as_str().or_else(|| src["rtmp_url"].as_str()).ok_or("no source address")?;
            let key = src["stream_key"].as_str().or_else(|| src["rtmp_stream_key"].as_str()).ok_or("no stream key")?;
            let url = format!("{}/{key}", server.trim_end_matches('/'));
            g.source_id = id.to_string();
            g.source_url = seal(app, &url);
            save_grant(app, "x", &g).map_err(|_| "could not save".to_string())?;
            url
        }
    };
    Ok(Run { url: seal(app, &url), ..Default::default() })
}

/// The stream has reached the platform: put it in front of people there.
pub async fn went_live(app: Arc<AppState>, room: String, platform: String) {
    let Some(mut r) = run(&app, &room, &platform).filter(|r| !r.published) else { return };
    // Once only, even when the recorder reports it twice.
    r.published = true;
    let _ = save_run(&app, &room, &platform, &r);
    let outcome = match access_token(&app, &platform).await {
        Err(err) => Err(err),
        Ok(token) => match platform.as_str() {
            "linkedin" => publish_linkedin(&app, &room, &token, &r.event).await,
            "x" => publish_x(&app, &room, &token).await,
            "meta" => publish_facebook(&app, &token, &r.event).await,
            _ => return,
        },
    };
    match outcome {
        Ok((event, link)) => {
            if let Some(mut now) = run(&app, &room, &platform) {
                if !event.is_empty() {
                    now.stream = event;
                }
                now.link = link;
                let _ = save_run(&app, &room, &platform, &now);
            }
            let _ = crate::broadcast::note(&app, &room, &platform, "").await;
        }
        Err(err) => {
            tracing::warn!(%platform, error = %err, "publishing on the platform failed");
            let message = match platform.as_str() {
                "linkedin" => "The stream reached LinkedIn but its post wasn't published. It isn't visible there.",
                "meta" => "The stream reached Facebook but the live video wasn't published. It isn't visible there.",
                _ => "The stream reached X but the broadcast didn't go live there.",
            };
            let _ = crate::broadcast::note(&app, &room, &platform, message).await;
        }
    }
}

fn pause(app: &AppState, seconds: u64) -> tokio::time::Sleep {
    // Tests point at a local stand-in that doesn't need the time.
    let seconds = if app.config.platform_api_base.is_some() { 0 } else { seconds };
    tokio::time::sleep(std::time::Duration::from_secs(seconds))
}

async fn publish_linkedin(app: &AppState, room: &str, token: &str, asset: &str) -> Result<(String, String), String> {
    let id = asset.rsplit(':').next().unwrap_or(asset);
    let mut ready = false;
    for _ in 0..20 {
        let (_, a) = send(app, token, reqwest::Method::GET, &format!("https://api.linkedin.com/v2/assets/{id}"), None).await?;
        if a["recipes"][0]["status"] == "AVAILABLE" {
            ready = true;
            break;
        }
        pause(app, 3).await;
    }
    if !ready {
        return Err("the live asset never became available".into());
    }
    let (status, _, headers) = send_full(app, token, reqwest::Method::POST, "https://api.linkedin.com/v2/ugcPosts", Some(json!({
        "author": linkedin_owner(app)?,
        "lifecycleState": "PUBLISHED",
        "specificContent": { "com.linkedin.ugc.ShareContent": {
            "media": [{ "media": asset, "status": "READY" }],
            "shareCommentary": { "attributes": [], "text": title(app, room) },
            "shareMediaCategory": "LIVE_VIDEO",
        }},
        "visibility": { "com.linkedin.ugc.MemberNetworkVisibility": "PUBLIC" },
    }))).await?;
    if !status.is_success() {
        return Err(format!("ugcPosts said {status}"));
    }
    let post = headers.get("x-restli-id").and_then(|v| v.to_str().ok()).unwrap_or("").to_string();
    let urn = if post.starts_with("urn:") { post.clone() } else { format!("urn:li:ugcPost:{post}") };
    Ok((post.clone(), if post.is_empty() { String::new() } else { format!("https://www.linkedin.com/video/live/{urn}") }))
}

async fn publish_facebook(app: &AppState, token: &str, id: &str) -> Result<(String, String), String> {
    let mut published = false;
    for _ in 0..6 {
        // Facebook may not have seen the stream yet: try again.
        let (status, _, _) = send_full(app, token, reqwest::Method::POST, &format!("{GRAPH}/{id}"), Some(json!({ "status": "LIVE_NOW" }))).await?;
        if status.is_success() {
            published = true;
            break;
        }
        pause(app, 5).await;
    }
    if !published {
        return Err("the live video never went live".into());
    }
    let link = match send(app, token, reqwest::Method::GET, &format!("{GRAPH}/{id}?fields=permalink_url"), None).await {
        Ok((_, v)) => v["permalink_url"].as_str().map(|p| if p.starts_with('/') { format!("https://www.facebook.com{p}") } else { p.to_string() }).unwrap_or_default(),
        Err(_) => String::new(),
    };
    Ok((String::new(), link))
}

async fn publish_x(app: &AppState, room: &str, token: &str) -> Result<(String, String), String> {
    let source = grant(app, "x").map(|g| g.source_id).unwrap_or_default();
    let body = json!({ "source_id": source, "title": title(app, room) });
    for _ in 0..12 {
        let (status, out, _) = send_full(app, token, reqwest::Method::POST, "https://api.x.com/2/broadcasts", Some(body.clone())).await?;
        if status.is_success() {
            let id = out["data"]["id"].as_str().unwrap_or("").to_string();
            let link = out["data"]["share_url"].as_str().unwrap_or("").to_string();
            return Ok((id, link));
        }
        // The source may not have seen the stream yet, or X is briefly unavailable: try again.
        if status != StatusCode::CONFLICT && status != StatusCode::SERVICE_UNAVAILABLE {
            return Err(format!("broadcasts said {status}"));
        }
        pause(app, 5).await;
    }
    Err("the source never took the stream".into())
}

/// The platform stopped being sent to: end its event, so it doesn't sit there live and silent.
pub fn finish(app: Arc<AppState>, room: String, platform: String) -> impl std::future::Future<Output = ()> {
    // Capture and detach this exact run before the caller releases the room's show lock.
    let old = run(&app, &room, &platform);
    let _ = app.store.del_doc(&room, "platform-run", &platform);
    async move {
        if let Some(r) = old {
            end_run(&app, &room, &platform, r, true).await;
        }
    }
}

async fn end_run(app: &AppState, _room: &str, platform: &str, r: Run, wait: bool) {
    let Ok(token) = access_token(app, platform).await else { return };
    let result = match platform {
        // Auto-stop usually got there first; this makes sure.
        "youtube" if !r.event.is_empty() => send(app, &token, reqwest::Method::POST, &format!("https://www.googleapis.com/youtube/v3/liveBroadcasts/transition?broadcastStatus=complete&id={}&part=status", r.event), None).await.map(|_| ()),
        "linkedin" if !r.event.is_empty() => {
            if wait {
                // LinkedIn asks for the end of the stream to have arrived first.
                pause(app, 10).await;
            }
            send(app, &token, reqwest::Method::POST, "https://api.linkedin.com/v2/liveAssetActions?action=end", Some(json!({ "asset": r.event }))).await.map(|_| ())
        }
        // Ended, it stays on the Page as a video. Never published, it's simply removed.
        "meta" if !r.event.is_empty() && r.published => send(app, &token, reqwest::Method::POST, &format!("{GRAPH}/{}?end_live_video=true", r.event), None).await.map(|_| ()),
        "meta" if !r.event.is_empty() => send(app, &token, reqwest::Method::DELETE, &format!("{GRAPH}/{}", r.event), None).await.map(|_| ()),
        "x" if !r.stream.is_empty() => send(app, &token, reqwest::Method::PUT, &format!("https://api.x.com/2/broadcasts/{}/state", r.stream), Some(json!({ "state": "END" }))).await.map(|_| ()),
        _ => Ok(()),
    };
    if let Err(err) = result {
        tracing::info!(%platform, error = %err, "ending the platform's event");
    }
}
