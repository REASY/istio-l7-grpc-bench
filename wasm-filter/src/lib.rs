use proxy_wasm::hostcalls;
use proxy_wasm::traits::{Context, HttpContext, RootContext};
use proxy_wasm::types::{Action, ContextType, LogLevel, MapType};
use serde::Deserialize;
use std::rc::Rc;

proxy_wasm::main! {{
    proxy_wasm::set_root_context(|_| Box::new(Catalog::default()));
}}

// Accept the two HeaderValueOption actions used by the native benchmark profile.
#[derive(Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
enum HeaderAction {
    OverwriteIfExistsOrAdd,
    AppendIfExistsOrAdd,
}

#[derive(Deserialize)]
struct Header {
    key: String,
    value: String,
}

#[derive(Deserialize)]
struct Mutation {
    header: Header,
    append_action: HeaderAction,
}

#[derive(Default, Deserialize)]
struct Rules {
    request: Vec<Mutation>,
    response: Vec<Mutation>,
}

#[derive(Default)]
struct Catalog(Rc<Rules>);

impl Context for Catalog {}

impl RootContext for Catalog {
    fn on_configure(&mut self, _: usize) -> bool {
        let bytes = self.get_plugin_configuration().unwrap_or_default();
        match serde_json::from_slice(&bytes) {
            Ok(rules) => {
                self.0 = Rc::new(rules);
                true
            }
            Err(error) => {
                let _ = hostcalls::log(LogLevel::Error, &format!("Invalid catalog rules: {error}"));
                false
            }
        }
    }

    fn get_type(&self) -> Option<ContextType> {
        Some(ContextType::HttpContext)
    }

    fn create_http_context(&self, _: u32) -> Option<Box<dyn HttpContext>> {
        Some(Box::new(Stream(Rc::clone(&self.0))))
    }
}

struct Stream(Rc<Rules>);

impl Context for Stream {}

fn apply(map: MapType, rules: &[Mutation]) -> Action {
    for rule in rules {
        let Header { key, value } = &rule.header;
        match rule.append_action {
            HeaderAction::OverwriteIfExistsOrAdd => hostcalls::set_map_value(map, key, Some(value)),
            HeaderAction::AppendIfExistsOrAdd => hostcalls::add_map_value(map, key, value),
        }
        .expect("catalog header mutation failed");
    }
    Action::Continue
}

impl HttpContext for Stream {
    fn on_http_request_headers(&mut self, _: usize, _: bool) -> Action {
        apply(MapType::HttpRequestHeaders, &self.0.request)
    }

    fn on_http_response_headers(&mut self, _: usize, _: bool) -> Action {
        apply(MapType::HttpResponseHeaders, &self.0.response)
    }
}
