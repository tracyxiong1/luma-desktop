//! Exact native document-input source, separate from a Shell surface.
use serde_json::Value;

#[derive(Clone, Debug, PartialEq, Eq)]
pub(crate) struct ContentInput {
    pub window: u64,
    pub instance: u64,
    pub pid: i32,
    pub press: u64,
    pub release: u64,
}

impl ContentInput {
    pub(crate) fn public(&self) -> Value {
        serde_json::json!({"window":self.window.to_string(),"instance_generation":self.instance.to_string(),"pid":self.pid,"press":self.press.to_string(),"release":self.release.to_string()})
    }
    pub(crate) fn parse(v: &Value) -> Result<Self, &'static str> {
        if v.as_object().is_none_or(|o| {
            o.len() != 5
                || o.keys().any(|k| {
                    !["window", "instance_generation", "pid", "press", "release"]
                        .contains(&k.as_str())
                })
        }) {
            return Err("invalid_content_source");
        }
        let decimal = crate::launch_intents::decimal;
        let source = Self {
            window: decimal(&v["window"])?,
            instance: decimal(&v["instance_generation"])?,
            pid: v["pid"]
                .as_i64()
                .and_then(|p| i32::try_from(p).ok())
                .filter(|p| *p > 0)
                .ok_or("invalid_content_source")?,
            press: decimal(&v["press"])?,
            release: decimal(&v["release"])?,
        };
        if source.press == source.release {
            return Err("invalid_content_source");
        }
        Ok(source)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    #[test]
    fn exact_source_rejects_coercion_and_relabelling_fields() {
        let v = json!({"window":"1","instance_generation":"2","pid":123,"press":"3","release":"4"});
        assert!(ContentInput::parse(&v).is_ok());
        for (key, value) in [
            ("window", json!(1)),
            ("pid", json!(true)),
            ("release", json!("3")),
            ("instance_generation", json!("0")),
        ] {
            let mut changed = v.clone();
            changed[key] = value;
            assert!(ContentInput::parse(&changed).is_err());
        }
        let mut changed = v;
        changed["desktop_id"] = json!("org.luma.Files.desktop");
        assert!(ContentInput::parse(&changed).is_err());
    }
}
