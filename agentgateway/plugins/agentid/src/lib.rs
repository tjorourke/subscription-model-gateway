//! agentid: resolves the kagent Agent behind an Agent Substrate actor token.
//!
//! For a request whose verified JWT was issued by the configured Substrate
//! issuer, the plugin sends the caller's bearer token to kagent's
//! `kagent.api.v1.AgentIdentityService/ResolveAgentIdentity` (gRPC-Web) and
//! publishes the answer as plugin metadata:
//!
//! | CEL (plugin named `agentid`) | Value                         |
//! | ---------------------------- | ----------------------------- |
//! | `agentid.agent`              | `<namespace>/<name>`          |
//! | `agentid.uid`                | Kubernetes UID of the Agent   |
//! | `agentid.sessionId`          | kagent session of the actor   |
//!
//! kagent derives the agent from the session's actor binding, so the caller
//! cannot choose it. Answers are cached by the SHA-256 of the token until the
//! token expires. A Substrate token that cannot be resolved gets `403` (fail
//! closed). Requests without a JWT from that issuer (API-key callers) are left
//! alone: no lookup, no metadata.
//!
//! Attach it with `order: postAuthentication`, after `jwtAuth` has verified
//! the token, so that authorisation, rate limits and budgets can use the
//! metadata. `jwtAuth` needs `preserveToken: true`, otherwise the token is
//! gone before the plugin runs; the plugin removes `Authorization` itself
//! once the agent is known.

use std::collections::HashMap;
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use agentgateway_sdk::{
	CelValue, Header, HttpPlugin, HttpPluginFactory, HttpRequest, HttpRequestAction, LogLevel,
	RequestContext, ResponseAction, ResponseContext, Result, async_trait, export_plugin, log, sleep,
};
use futures_util::future::{Either, select};
use http::{HeaderValue, Method, Uri, header};
use serde::Deserialize;
use sha2::{Digest, Sha256};

const RPC_PATH: &str = "/kagent.api.v1.AgentIdentityService/ResolveAgentIdentity";
/// One gRPC-Web data frame holding an empty message.
const EMPTY_FRAME: [u8; 5] = [0; 5];
const MAX_REPLY_BYTES: usize = 256 * 1024;

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Config {
	/// Base URL of the kagent controller's gRPC port, e.g. `http://kagent-controller:8083`.
	lookup_url: String,
	/// Only tokens from this issuer are resolved; everything else is ignored.
	issuer: String,
	#[serde(default = "default_timeout_ms")]
	timeout_ms: u64,
	/// Upper bound for one cache entry. The token's `exp` always wins when it is sooner.
	#[serde(default = "default_cache_max_seconds")]
	cache_max_seconds: u64,
	#[serde(default = "default_cache_max_entries")]
	cache_max_entries: usize,
}

fn default_timeout_ms() -> u64 {
	3000
}
fn default_cache_max_seconds() -> u64 {
	3600
}
fn default_cache_max_entries() -> usize {
	4096
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct Identity {
	agent: String,
	uid: String,
	session_id: String,
}

struct Entry {
	identity: Identity,
	expires: u64,
}

struct AgentId {
	lookup: Uri,
	issuer: String,
	timeout: Duration,
	cache_max_seconds: u64,
	cache_max_entries: usize,
	cache: Mutex<HashMap<[u8; 32], Entry>>,
}

impl HttpPluginFactory for AgentId {
	fn new(config: serde_json::Value) -> Result<Self> {
		let config: Config = serde_json::from_value(config)?;
		let base = config.lookup_url.trim_end_matches('/');
		let lookup: Uri = format!("{base}{RPC_PATH}").parse()?;
		if lookup.scheme().is_none() || lookup.authority().is_none() {
			return Err(agentgateway_sdk::Error::msg(
				"lookupUrl must be an absolute http or https URL",
			));
		}
		if config.issuer.is_empty() {
			return Err(agentgateway_sdk::Error::msg("issuer must not be empty"));
		}
		Ok(Self {
			lookup,
			issuer: config.issuer,
			timeout: Duration::from_millis(config.timeout_ms.max(1)),
			cache_max_seconds: config.cache_max_seconds,
			cache_max_entries: config.cache_max_entries.max(1),
			cache: Mutex::new(HashMap::new()),
		})
	}
}

#[async_trait]
impl HttpPlugin for AgentId {
	type ResponseState = ();

	async fn on_request(&self, request: RequestContext) -> Result<HttpRequestAction<()>> {
		// `jwt` only exists once the gateway has verified the token, so an
		// unverified or foreign token never reaches the lookup.
		let issuer = request.property(&["jwt", "iss"])?;
		if issuer.as_deref().and_then(CelValue::as_str) != Some(self.issuer.as_str()) {
			return Ok(HttpRequestAction::default());
		}
		let Some(token) = bearer(&request) else {
			return Ok(deny("no bearer token"));
		};
		let now = unix_now();
		let exp = request
			.property(&["jwt", "exp"])?
			.as_deref()
			.and_then(seconds)
			.unwrap_or(now + 60);
		if exp <= now {
			return Ok(deny("token expired"));
		}
		let key: [u8; 32] = Sha256::digest(token.as_bytes()).into();

		let identity = match self.cached(&key, now) {
			Some(identity) => identity,
			None => match self.resolve(&request, &token).await {
				Ok(identity) => {
					self.store(key, identity.clone(), exp.min(now + self.cache_max_seconds), now);
					identity
				},
				Err(reason) => return Ok(deny(&reason)),
			},
		};
		// jwtAuth runs with preserveToken so that the token is still here to be
		// looked up; it must not travel on to the model provider.
		request.remove_header(header::AUTHORIZATION)?;
		request.set_metadata("agent", identity.agent.as_str())?;
		request.set_metadata("uid", identity.uid.as_str())?;
		request.set_metadata("sessionId", identity.session_id.as_str())?;
		Ok(HttpRequestAction::default())
	}

	async fn on_response(&self, _: (), _: ResponseContext) -> Result<ResponseAction> {
		Ok(ResponseAction::Continue)
	}
}

impl AgentId {
	fn cached(&self, key: &[u8; 32], now: u64) -> Option<Identity> {
		let cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
		cache
			.get(key)
			.filter(|entry| entry.expires > now)
			.map(|entry| entry.identity.clone())
	}

	fn store(&self, key: [u8; 32], identity: Identity, expires: u64, now: u64) {
		let mut cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
		if cache.len() >= self.cache_max_entries {
			cache.retain(|_, entry| entry.expires > now);
			if cache.len() >= self.cache_max_entries {
				cache.clear();
			}
		}
		cache.insert(key, Entry { identity, expires });
	}

	/// Asks kagent which Agent the token belongs to. The error is a short
	/// reason for the gateway log; it never contains the token.
	async fn resolve(
		&self,
		request: &RequestContext,
		token: &str,
	) -> std::result::Result<Identity, String> {
		let mut call = HttpRequest::new(Method::POST, self.lookup.clone());
		call.headers.insert(
			header::CONTENT_TYPE,
			HeaderValue::from_static("application/grpc-web+proto"),
		);
		call
			.headers
			.insert(header::ACCEPT, HeaderValue::from_static("application/grpc-web+proto"));
		call
			.headers
			.insert("x-grpc-web", HeaderValue::from_static("1"));
		let mut authorization = HeaderValue::from_str(&format!("Bearer {token}"))
			.map_err(|_| "token is not a valid header value".to_string())?;
		authorization.set_sensitive(true);
		call.headers.insert(header::AUTHORIZATION, authorization);
		call.body = EMPTY_FRAME.to_vec().into();

		let work = Box::pin(async {
			let response = request
				.http_call(call)
				.map_err(|e| format!("lookup not started: {e}"))?
				.await
				.map_err(|e| format!("lookup failed: {e}"))?;
			if response.status != 200 {
				return Err(format!("lookup returned HTTP {}", response.status));
			}
			// A trailers-only reply carries the gRPC status in the headers.
			if let Some(status) = response.headers.get("grpc-status")
				&& status.as_bytes() != b"0"
			{
				return Err(format!(
					"lookup returned grpc-status {}",
					status.to_str().unwrap_or("?")
				));
			}
			let body = response
				.body
				.collect(MAX_REPLY_BYTES)
				.await
				.map_err(|e| format!("lookup reply unreadable: {e}"))?;
			parse_reply(&body)
		});
		let timer = Box::pin(sleep(self.timeout));
		match select(work, timer).await {
			Either::Left((result, _)) => result,
			Either::Right(_) => Err(format!("lookup timed out after {:?}", self.timeout)),
		}
	}
}

fn bearer(request: &RequestContext) -> Option<String> {
	let value = request.header(&header::AUTHORIZATION)?;
	let value = value.to_str().ok()?;
	let (scheme, token) = value.split_once(' ')?;
	let token = token.trim();
	(scheme.eq_ignore_ascii_case("bearer") && !token.is_empty()).then(|| token.to_string())
}

fn seconds(value: &CelValue) -> Option<u64> {
	if let Some(v) = value.as_int() {
		return u64::try_from(v).ok();
	}
	if let Some(v) = value.as_uint() {
		return Some(v);
	}
	if let Some(v) = value.as_double() {
		return (v.is_finite() && v >= 0.0).then_some(v as u64);
	}
	None
}

fn unix_now() -> u64 {
	SystemTime::now()
		.duration_since(UNIX_EPOCH)
		.map(|d| d.as_secs())
		.unwrap_or(0)
}

fn deny(reason: &str) -> HttpRequestAction<()> {
	log(
		LogLevel::Warn,
		format!("agentid: denied, {reason}"),
	);
	HttpRequestAction::DirectResponse {
		status: 403,
		headers: vec![Header::new(
			header::CONTENT_TYPE,
			HeaderValue::from_static("application/json"),
		)],
		body: br#"{"error":{"message":"agent identity could not be resolved","type":"agent_identity_unresolved","code":403}}"#
			.to_vec()
			.into(),
	}
}

/// Reads a unary gRPC-Web reply: data frames (flag 0) and a trailer frame (flag 0x80).
fn parse_reply(mut body: &[u8]) -> std::result::Result<Identity, String> {
	let mut message: Option<&[u8]> = None;
	while !body.is_empty() {
		if body.len() < 5 {
			return Err("lookup reply has a truncated frame".into());
		}
		let flag = body[0];
		let len = u32::from_be_bytes([body[1], body[2], body[3], body[4]]) as usize;
		let rest = &body[5..];
		if rest.len() < len {
			return Err("lookup reply has a truncated frame".into());
		}
		let (payload, tail) = rest.split_at(len);
		if flag & 0x80 != 0 {
			let trailers = String::from_utf8_lossy(payload);
			for line in trailers.lines() {
				if let Some((name, value)) = line.split_once(':')
					&& name.trim().eq_ignore_ascii_case("grpc-status")
					&& value.trim() != "0"
				{
					return Err(format!("lookup returned grpc-status {}", value.trim()));
				}
			}
		} else if flag & 0x01 != 0 {
			return Err("lookup reply is compressed".into());
		} else if message.is_none() {
			message = Some(payload);
		}
		body = tail;
	}
	let message = message.ok_or("lookup reply has no message")?;
	decode_response(message).ok_or_else(|| "lookup reply is not a valid identity".to_string())
}

/// `ResolveAgentIdentityResponse`: 1 = agent {1 namespace, 2 name, 3 uid}, 2 = session_id.
fn decode_response(message: &[u8]) -> Option<Identity> {
	let mut agent: Option<&[u8]> = None;
	let mut session_id = String::new();
	for field in Fields(message) {
		match field? {
			(1, Some(bytes)) => agent = Some(bytes),
			(2, Some(bytes)) => session_id = std::str::from_utf8(bytes).ok()?.to_string(),
			_ => {},
		}
	}
	let (mut namespace, mut name, mut uid) = ("", "", "");
	for field in Fields(agent?) {
		match field? {
			(1, Some(bytes)) => namespace = std::str::from_utf8(bytes).ok()?,
			(2, Some(bytes)) => name = std::str::from_utf8(bytes).ok()?,
			(3, Some(bytes)) => uid = std::str::from_utf8(bytes).ok()?,
			_ => {},
		}
	}
	// "/" separates namespace and name, so neither part may contain it.
	if namespace.is_empty() || name.is_empty() || namespace.contains('/') || name.contains('/') {
		return None;
	}
	Some(Identity {
		agent: format!("{namespace}/{name}"),
		uid: uid.to_string(),
		session_id,
	})
}

/// Minimal protobuf reader: yields `(field number, Some(bytes))` for
/// length-delimited fields and `(field number, None)` for the others.
/// A malformed message yields one `None` and stops.
struct Fields<'a>(&'a [u8]);

impl<'a> Iterator for Fields<'a> {
	type Item = Option<(u64, Option<&'a [u8]>)>;

	fn next(&mut self) -> Option<Self::Item> {
		if self.0.is_empty() {
			return None;
		}
		let item = self.field();
		if item.is_none() {
			self.0 = &[];
		}
		Some(item)
	}
}

impl<'a> Fields<'a> {
	fn varint(&mut self) -> Option<u64> {
		let mut value = 0u64;
		for i in 0..10 {
			let byte = *self.0.get(i)?;
			value |= u64::from(byte & 0x7f) << (7 * i);
			if byte & 0x80 == 0 {
				self.0 = &self.0[i + 1..];
				return Some(value);
			}
		}
		None
	}

	fn take(&mut self, len: usize) -> Option<&'a [u8]> {
		if self.0.len() < len {
			return None;
		}
		let (head, tail) = self.0.split_at(len);
		self.0 = tail;
		Some(head)
	}

	fn field(&mut self) -> Option<(u64, Option<&'a [u8]>)> {
		let tag = self.varint()?;
		let number = tag >> 3;
		match tag & 7 {
			0 => {
				self.varint()?;
				Some((number, None))
			},
			1 => {
				self.take(8)?;
				Some((number, None))
			},
			2 => {
				let len = usize::try_from(self.varint()?).ok()?;
				Some((number, Some(self.take(len)?)))
			},
			5 => {
				self.take(4)?;
				Some((number, None))
			},
			_ => None,
		}
	}
}

export_plugin!(AgentId, name = "agentid", factory);

#[cfg(test)]
mod tests;
