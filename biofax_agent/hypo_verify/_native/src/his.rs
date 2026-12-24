//! RFC 8785 JCS canonicalization and domain-separated BLAKE3 sealing.

use serde_json::Value;

pub fn canonical_jcs(value: &Value) -> String {
    match value {
        Value::Null => "null".into(),
        Value::Bool(b) => if *b { "true" } else { "false" }.into(),
        Value::Number(n) => n.to_string(),
        Value::String(s) => serde_json::to_string(s).unwrap_or_default(),
        Value::Array(arr) => {
            let parts: Vec<String> = arr.iter().map(canonical_jcs).collect();
            format!("[{}]", parts.join(","))
        }
        Value::Object(map) => {
            let mut keys: Vec<&String> = map.keys().collect();
            keys.sort_by(|a, b| {
                let au: Vec<u16> = a.encode_utf16().collect();
                let bu: Vec<u16> = b.encode_utf16().collect();
                au.cmp(&bu)
            });
            let parts: Vec<String> = keys
                .into_iter()
                .map(|k| format!("{}:{}", serde_json::to_string(k).unwrap(), canonical_jcs(&map[k])))
                .collect();
            format!("{{{}}}", parts.join(","))
        }
    }
}

pub fn seal_tagged_jcs(tag: u8, value: &Value) -> String {
    let jcs = canonical_jcs(value);
    let mut hasher = blake3::Hasher::new();
    hasher.update(&[tag]);
    hasher.update(jcs.as_bytes());
    hasher.finalize().to_hex().to_string()
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn jcs_is_key_order_invariant() {
        let a = json!({"b": 1, "a": 2});
        let b = json!({"a": 2, "b": 1});
        assert_eq!(seal_tagged_jcs(0x01, &a), seal_tagged_jcs(0x01, &b));
    }
}
