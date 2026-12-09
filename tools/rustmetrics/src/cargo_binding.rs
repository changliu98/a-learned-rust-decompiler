//! Syntax-only name binding for the contextual Cargo oracle. rustc checks calls.
//! Candidate bytes are never rewritten; only the trusted caller is generated.
use proc_macro2::{Ident, Span};
use quote::quote;
use serde_json::{json, Value};
use syn::{spanned::Spanned, FnArg, ImplItem, Item, TraitItem};

fn scope(items: &[Item], start: usize, end: usize, found: &mut Vec<&'static str>) {
    let within = |sig: &syn::Signature, block: &syn::Block| {
        sig.fn_token.span.byte_range().start >= start && block.span().byte_range().end <= end
    };
    for item in items {
        match item {
            Item::Fn(f) if within(&f.sig, &f.block) => found.push("module"),
            Item::Impl(i) => {
                for member in &i.items {
                    if let ImplItem::Fn(f) = member {
                        if within(&f.sig, &f.block) {
                            found.push(if i.trait_.is_some() { "trait_impl" } else { "inherent_impl" });
                        }
                    }
                }
            }
            Item::Trait(i) => {
                for member in &i.items {
                    if let TraitItem::Fn(f) = member {
                        if let Some(block) = &f.default {
                            if within(&f.sig, block) { found.push("trait_default"); }
                        }
                    }
                }
            }
            Item::Mod(m) => {
                if let Some((_, items)) = &m.content { scope(items, start, end, found); }
            }
            _ => {}
        }
    }
}

fn bind(input: &Value) -> Result<Value, (String, String)> {
    let refuse = |cause: &str, reason: String| (cause.to_owned(), reason);
    let field = |name: &str| input[name].as_str().ok_or_else(|| refuse("harness", format!("missing {name}")));
    let source = field("source")?;
    let original = field("original")?;
    let candidate = field("candidate")?;
    let symbol = field("symbol")?;
    let start = input["start"].as_u64().ok_or_else(|| refuse("harness", "missing start".into()))? as usize;
    let end = input["end"].as_u64().ok_or_else(|| refuse("harness", "missing end".into()))? as usize;
    if source.get(start..end) != Some(original) {
        return Err(refuse("harness", "prepared source span is not the original item".into()));
    }
    let file = syn::parse_file(source).map_err(|e| refuse("harness", format!("native source cannot be parsed: {e}")))?;
    let mut places = Vec::new();
    scope(&file.items, start, end, &mut places);
    if places.len() != 1 {
        return Err(refuse("harness", format!("source span identifies {} function contexts", places.len())));
    }
    let mut target: syn::ImplItemFn = syn::parse_str(original)
        .map_err(|e| refuse("harness", format!("prepared function item cannot be parsed: {e}")))?;
    let emitted = syn::parse_file(candidate)
        .map_err(|e| refuse("context", format!("candidate Rust item cannot be parsed: {e}")))?;
    if !emitted.attrs.is_empty() {
        return Err(refuse("context", "crate attributes cannot alter the shared Cargo test context".into()));
    }
    let functions: Vec<_> = emitted.items.iter().filter_map(|i| match i {
        Item::Fn(f) if f.sig.ident == symbol => Some(f), _ => None,
    }).collect();
    if functions.len() != 1 {
        return Err(refuse("missing_definition", format!("expected one emitted function named {symbol}, found {}", functions.len())));
    }
    let function = functions[0];
    let body_offset = function.block.brace_token.span.open().byte_range().start;
    if target.sig.ident == symbol {
        return Ok(json!({"mode": "same_name", "scope": places[0], "replacement": candidate,
                         "candidate_body_offset": body_offset,
                         "wrapper": "", "candidate_unchanged": true}));
    }
    if emitted.items.iter().any(|i| matches!(i, Item::Fn(f) if f.sig.ident == target.sig.ident)) {
        return Err(refuse("context", "candidate also defines the trusted caller's original name".into()));
    }
    // Trait implementations cannot acquire a new associated method. A free
    // candidate can still be called as a local item without changing the trait.
    // Receiver-bearing candidates require a separately validated trait adapter.
    let nested = places[0] == "trait_impl";
    if nested && function.sig.receiver().is_some() {
        return Err(refuse("context", "renamed receiver method in a trait impl has no supported name adapter; emit a free function accepting the receiver explicitly, or the original trait item name".into()));
    }
    if target.sig.variadic.is_some() || function.sig.variadic.is_some() {
        return Err(refuse("context", "variadic forwarding is not supported by the Cargo name adapter".into()));
    }
    let mut arguments = Vec::new();
    for (index, input) in target.sig.inputs.iter_mut().enumerate() {
        match input {
            FnArg::Receiver(_) => arguments.push(quote!(self)),
            FnArg::Typed(arg) => {
                let name = Ident::new(&format!("__rlcrafter_arg_{index}"), Span::call_site());
                arg.pat = Box::new(syn::parse_quote!(#name));
                arguments.push(quote!(#name));
            }
        }
    }
    let name = &function.sig.ident;
    let mut call = if places[0] == "module" || nested {
        quote!(#name(#(#arguments),*))
    } else {
        quote!(Self::#name(#(#arguments),*))
    };
    if function.sig.unsafety.is_some() { call = quote!(unsafe { #call }); }
    if target.sig.asyncness.is_some() { call = quote!((#call).await); }
    let attrs = &target.attrs;
    let vis = &target.vis;
    let defaultness = &target.defaultness;
    let sig = &target.sig;
    let header = quote!(#(#attrs)* #vis #defaultness #sig).to_string();
    let wrapper = format!("{header} {{\n{}\n{call}\n}}", if nested { candidate } else { "" });
    let replacement = if nested { wrapper.clone() } else { format!("{candidate}\n{wrapper}") };
    Ok(json!({"mode": if nested {"direct_local_call"} else {"direct_sibling_call"},
              "scope": places[0], "replacement": replacement, "wrapper": wrapper,
              "candidate_body_offset": body_offset,
              "candidate_unchanged": true}))
}

// Locate insertion positions using syntax, never string searches for braces.
fn insertion_scopes(items: &[Item], start: usize, end: usize, module: usize,
                    result: &mut Option<(usize, Option<usize>)>) {
    for item in items {
        let span = item.span().byte_range();
        if span.start > start || span.end < end { continue; }
        match item {
            Item::Mod(m) => if let Some((brace, children)) = &m.content {
                insertion_scopes(children, start, end, brace.span.close().byte_range().start, result);
            },
            Item::Impl(i) => *result = Some((module, Some(i.brace_token.span.close().byte_range().start))),
            Item::Fn(_) | Item::Trait(_) => *result = Some((module, None)),
            _ => {},
        }
    }
}

fn bind_scoped(input: &Value) -> Result<Value, (String, String)> {
    if input.get("items").is_none() { return bind(input); }
    let fail = |message: &str| ("context".into(), message.to_owned());
    let candidate = input["candidate"].as_str().ok_or_else(|| fail("missing candidate"))?;
    let source = input["source"].as_str().ok_or_else(|| fail("missing source"))?;
    let rows = input["items"].as_array().ok_or_else(|| fail("items must be an array"))?;
    let mut target = None;
    let mut target_start = 0;
    let mut helpers = Vec::new();
    for row in rows {
        let start = row["start"].as_u64().ok_or_else(|| fail("invalid item start"))? as usize;
        let end = row["end"].as_u64().ok_or_else(|| fail("invalid item end"))? as usize;
        let text = candidate.get(start..end).ok_or_else(|| fail("item span outside candidate"))?;
        let scope = row["scope"].as_str().ok_or_else(|| fail("invalid item scope"))?;
        if scope == "target" {
            if target.replace(text).is_some() { return Err(fail("multiple target items")); }
            target_start = start;
        } else { helpers.push((scope, text)); }
    }
    let mut request = input.clone();
    request["candidate"] = json!(target.ok_or_else(|| fail("missing target item"))?);
    let mut answer = bind(&request)?;
    answer["candidate_body_offset"] = json!(target_start + answer["candidate_body_offset"].as_u64().unwrap() as usize);
    let start = input["start"].as_u64().unwrap() as usize;
    let end = input["end"].as_u64().unwrap() as usize;
    let file = syn::parse_file(source).map_err(|_| fail("cannot parse original source"))?;
    let mut positions = None;
    insertion_scopes(&file.items, start, end, source.len(), &mut positions);
    let (module, implementation) = positions.ok_or_else(|| fail("cannot locate insertion scope"))?;
    let mut edits = vec![json!({"start": start, "end": end, "text": answer["replacement"]})];
    let mut crate_items = String::new();
    let mut crate_attributes = String::new();
    for (scope, text) in helpers {
        match scope {
            "module" => edits.push(json!({"start": module, "end": module, "text": format!("\n{text}\n")})),
            "impl" => {
                let at = implementation.ok_or_else(|| fail("impl item requires an enclosing impl"))?;
                edits.push(json!({"start": at, "end": at, "text": format!("\n{text}\n")}));
            }
            "crate" => { crate_items.push_str(text); crate_items.push('\n'); },
            "crate_attribute" => { crate_attributes.push_str(text); crate_attributes.push('\n'); },
            _ => return Err(fail("unknown item placement")),
        }
    }
    answer["source_edits"] = json!(edits);
    answer["crate_items"] = json!(crate_items);
    answer["crate_attributes"] = json!(crate_attributes);
    answer["placement_protocol"] = json!("rlcrafter.rust-items.v1");
    Ok(answer)
}

pub fn run(text: &str) -> Value {
    let result = serde_json::from_str(text)
        .map_err(|e| ("harness".to_owned(), format!("invalid binding request: {e}")))
        .and_then(|input| bind_scoped(&input));
    match result {
        Ok(mut result) => {
            result["schema"] = json!("rlcrafter.cargo-name-binding.v1");
            result["ok"] = json!(true);
            result
        }
        Err((cause, reason)) => json!({"schema": "rlcrafter.cargo-name-binding.v1", "ok": false,
                                     "cause": cause, "reason": reason}),
    }
}
