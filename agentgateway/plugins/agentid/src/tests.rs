use agentgateway_sdk::testing::{TestEnvironment, TestRequest};
use futures_executor::block_on;
use http::HeaderValue;
use serde_json::json;

use super::*;

fn plugin() -> AgentId {
	AgentId::new(json!({
		"lookupUrl": "http://kagent.example:8083/",
		"issuer": "https://idp.example"
	}))
	.unwrap()
}

fn field(number: u8, bytes: &[u8]) -> Vec<u8> {
	let mut out = vec![(number << 3) | 2, bytes.len() as u8];
	out.extend_from_slice(bytes);
	out
}

fn message(namespace: &str, name: &str) -> Vec<u8> {
	let mut agent = field(1, namespace.as_bytes());
	agent.extend(field(2, name.as_bytes()));
	agent.extend(field(3, b"uid-1"));
	agent.extend(field(4, &field(1, b"team"))); // a label entry, ignored
	let mut out = field(1, &agent);
	out.extend(field(2, b"session-1"));
	out.extend(field(3, b"rev"));
	out
}

fn frame(flag: u8, payload: &[u8]) -> Vec<u8> {
	let mut out = vec![flag];
	out.extend((payload.len() as u32).to_be_bytes());
	out.extend_from_slice(payload);
	out
}

#[test]
fn lookup_url_is_joined_with_the_rpc_path() {
	assert_eq!(
		plugin().lookup.to_string(),
		"http://kagent.example:8083/kagent.api.v1.AgentIdentityService/ResolveAgentIdentity"
	);
	assert!(AgentId::new(json!({"lookupUrl": "kagent", "issuer": "x"})).is_err());
	assert!(AgentId::new(json!({"lookupUrl": "http://k", "issuer": "x", "code": "1"})).is_err());
}

#[test]
fn reply_is_decoded() {
	let mut body = frame(0, &message("support", "ticket-assistant"));
	body.extend(frame(0x80, b"grpc-status: 0\r\n"));
	assert_eq!(
		parse_reply(&body).unwrap(),
		Identity {
			agent: "support/ticket-assistant".into(),
			uid: "uid-1".into(),
			session_id: "session-1".into(),
		}
	);
}

#[test]
fn bad_replies_are_refused() {
	assert!(parse_reply(&frame(0x80, b"grpc-status: 16\r\ngrpc-message: no\r\n")).is_err());
	let mut late_error = frame(0, &message("a", "b"));
	late_error.extend(frame(0x80, b"grpc-status:7"));
	assert!(parse_reply(&late_error).is_err());
	assert!(parse_reply(&[]).is_err());
	assert!(parse_reply(&[0, 0, 0, 0, 9, 1]).is_err());
	assert!(parse_reply(&frame(1, b"zz")).is_err());
	assert!(parse_reply(&frame(0, &[])).is_err());
	assert!(parse_reply(&frame(0, &message("", "b"))).is_err());
	assert!(parse_reply(&frame(0, &message("a/b", "c"))).is_err());
	assert!(parse_reply(&frame(0, &[0x0a, 0x7f, 1])).is_err());
}

#[test]
fn cache_respects_expiry_and_size() {
	let mut plugin = plugin();
	plugin.cache_max_entries = 2;
	let identity = Identity {
		agent: "a/b".into(),
		uid: String::new(),
		session_id: String::new(),
	};
	plugin.store([1; 32], identity.clone(), 100, 50);
	assert_eq!(plugin.cached(&[1; 32], 99), Some(identity.clone()));
	assert_eq!(plugin.cached(&[1; 32], 100), None);
	assert_eq!(plugin.cached(&[2; 32], 50), None);
	plugin.store([2; 32], identity.clone(), 200, 50);
	plugin.store([3; 32], identity.clone(), 200, 150);
	assert_eq!(plugin.cached(&[1; 32], 60), None);
	assert!(plugin.cached(&[3; 32], 150).is_some());
}

#[test]
fn callers_without_a_substrate_token_are_left_alone() {
	let plugin = plugin();
	let mut env = TestEnvironment::new();
	let request = TestRequest::get("/v1/models").header(
		header::AUTHORIZATION,
		HeaderValue::from_static("Bearer some-api-key"),
	);
	let action = block_on(env.run_request(&plugin, request)).unwrap();
	assert!(matches!(action, HttpRequestAction::Continue { .. }));
	assert!(env.metadata().is_empty());

	env.insert_property(["jwt", "iss"], "https://other.example").unwrap();
	let action = block_on(env.run_request(&plugin, TestRequest::get("/"))).unwrap();
	assert!(matches!(action, HttpRequestAction::Continue { .. }));
	assert!(env.metadata().is_empty());
}

#[test]
fn cached_identity_becomes_metadata_and_failures_are_403() {
	let plugin = plugin();
	let mut env = TestEnvironment::new();
	env.insert_property(["jwt", "iss"], "https://idp.example").unwrap();
	env.insert_property(["jwt", "exp"], unix_now() + 300).unwrap();

	// No bearer token: fail closed.
	let action = block_on(env.run_request(&plugin, TestRequest::get("/"))).unwrap();
	assert!(matches!(action, HttpRequestAction::DirectResponse { status: 403, .. }));

	// The mock host has no HTTP call capability, so an uncached token is a failed lookup.
	let request = || {
		TestRequest::get("/").header(header::AUTHORIZATION, HeaderValue::from_static("Bearer tok"))
	};
	let action = block_on(env.run_request(&plugin, request())).unwrap();
	assert!(matches!(action, HttpRequestAction::DirectResponse { status: 403, .. }));
	assert!(env.metadata().is_empty());

	let key: [u8; 32] = Sha256::digest(b"tok").into();
	let identity = Identity {
		agent: "kagent/one".into(),
		uid: "u".into(),
		session_id: "s".into(),
	};
	plugin.store(key, identity, unix_now() + 300, unix_now());
	let action = block_on(env.run_request(&plugin, request())).unwrap();
	assert!(matches!(action, HttpRequestAction::Continue { .. }));
	assert_eq!(env.metadata()["agent"], json!("kagent/one"));
	assert!(!env.request_headers().contains_key(header::AUTHORIZATION));
	assert_eq!(env.metadata()["uid"], json!("u"));
	assert_eq!(env.metadata()["sessionId"], json!("s"));

	// An expired token is refused even when it is cached.
	env.insert_property(["jwt", "exp"], unix_now() - 1).unwrap();
	let action = block_on(env.run_request(&plugin, request())).unwrap();
	assert!(matches!(action, HttpRequestAction::DirectResponse { status: 403, .. }));
}
