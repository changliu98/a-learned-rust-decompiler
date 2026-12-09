//! Syntax locations only: no rendering, recovery, macro expansion or assigned IDs.
use serde_json::{json, Value};
use quote::ToTokens;
use syn::spanned::Spanned;
use syn::visit::{self, Visit};

#[derive(Default)]
struct Statements(Vec<Value>);

impl<'ast> Visit<'ast> for Statements {
    fn visit_stmt(&mut self, statement: &'ast syn::Stmt) {
        let span = statement.span().byte_range();
        self.0.push(json!({"start": span.start, "end": span.end}));
        visit::visit_stmt(self, statement);
    }
}

pub fn read(source: &str) -> Value {
    let schema = "rlcrafter.rust-statements.v1";
    match syn::parse_file(source) {
        Ok(file) => {
            let mut statements = Statements::default();
            statements.visit_file(&file);
            json!({"schema": schema, "parse_error": null, "statements": statements.0})
        }
        Err(error) => json!({"schema": schema, "statements": [],
            "parse_error": {"message": error.to_string(),
                "line": error.span().start().line, "column": error.span().start().column + 1}}),
    }
}

pub fn items(source: &str) -> Value {
    let schema = "rlcrafter.rust-items.v1";
    match syn::parse_file(source) {
        Ok(file) => {
            let mut rows = Vec::new();
            for attr in &file.attrs {
                let span = attr.span().byte_range();
                rows.push(json!({"start": span.start, "end": span.end, "kind": "crate_attribute", "name": ""}));
            }
            for item in &file.items {
                let span = item.span().byte_range();
                let (kind, name) = match item {
                    syn::Item::Fn(f) => ("function", f.sig.ident.to_string()),
                    _ => ("item", String::new()),
                };
                rows.push(json!({"start": span.start, "end": span.end, "kind": kind, "name": name}));
            }
            json!({"schema": schema, "parse_error": null, "items": rows})
        }
        Err(error) => json!({"schema": schema, "items": [], "parse_error": error.to_string()}),
    }
}

// A view of syn nodes in one exact source, not a new instruction language.
#[derive(Default)]
struct Ast {
    nodes: Vec<Value>,
    parent: Vec<usize>,
}

impl Ast {
    fn enter(&mut self, span: proc_macro2::Span, category: &str, kind: &str) {
        let bytes = span.byte_range();
        let id = self.nodes.len();
        self.nodes.push(json!({"handle": format!("ast:{id}"), "category": category,
            "kind": kind, "start": bytes.start, "end": bytes.end,
            "parent": self.parent.last().map(|p| format!("ast:{p}"))}));
        self.parent.push(id);
    }
    fn leave(&mut self) { self.parent.pop(); }
}

impl<'ast> Visit<'ast> for Ast {
    fn visit_attribute(&mut self, node: &'ast syn::Attribute) {
        self.enter(node.span(), "Attribute", "Attribute");
        self.leave();
    }
    fn visit_item(&mut self, node: &'ast syn::Item) {
        let kind = match node {
            syn::Item::Fn(_) => "Fn", syn::Item::Impl(_) => "Impl",
            syn::Item::Struct(_) => "Struct", syn::Item::Union(_) => "Union",
            syn::Item::Enum(_) => "Enum", syn::Item::Trait(_) => "Trait",
            syn::Item::Mod(_) => "Mod", syn::Item::Use(_) => "Use",
            syn::Item::Const(_) => "Const", syn::Item::Static(_) => "Static",
            syn::Item::Type(_) => "Type", syn::Item::Macro(_) => "Macro",
            syn::Item::ForeignMod(_) => "ForeignMod", _ => "Other",
        };
        self.enter(node.span(), "Item", kind);
        visit::visit_item(self, node); self.leave();
    }
    fn visit_stmt(&mut self, node: &'ast syn::Stmt) {
        let kind = match node { syn::Stmt::Local(_) => "Local", syn::Stmt::Item(_) => "Item",
            syn::Stmt::Expr(_, _) => "Expr", syn::Stmt::Macro(_) => "Macro" };
        self.enter(node.span(), "Stmt", kind);
        visit::visit_stmt(self, node); self.leave();
    }
    fn visit_expr(&mut self, node: &'ast syn::Expr) {
        let kind = match node {
            syn::Expr::Array(_) => "Array", syn::Expr::Assign(_) => "Assign",
            syn::Expr::Async(_) => "Async", syn::Expr::Await(_) => "Await",
            syn::Expr::Binary(_) => "Binary", syn::Expr::Block(_) => "Block",
            syn::Expr::Break(_) => "Break", syn::Expr::Call(_) => "Call",
            syn::Expr::Cast(_) => "Cast", syn::Expr::Closure(_) => "Closure",
            syn::Expr::Const(_) => "Const", syn::Expr::Continue(_) => "Continue",
            syn::Expr::Field(_) => "Field", syn::Expr::ForLoop(_) => "ForLoop",
            syn::Expr::Group(_) => "Group", syn::Expr::If(_) => "If",
            syn::Expr::Index(_) => "Index", syn::Expr::Infer(_) => "Infer",
            syn::Expr::Let(_) => "Let", syn::Expr::Lit(_) => "Lit",
            syn::Expr::Loop(_) => "Loop", syn::Expr::Macro(_) => "Macro",
            syn::Expr::Match(_) => "Match", syn::Expr::MethodCall(_) => "MethodCall",
            syn::Expr::Paren(_) => "Paren", syn::Expr::Path(_) => "Path",
            syn::Expr::Range(_) => "Range", syn::Expr::RawAddr(_) => "RawAddr",
            syn::Expr::Reference(_) => "Reference", syn::Expr::Repeat(_) => "Repeat",
            syn::Expr::Return(_) => "Return", syn::Expr::Struct(_) => "Struct",
            syn::Expr::Try(_) => "Try", syn::Expr::TryBlock(_) => "TryBlock",
            syn::Expr::Tuple(_) => "Tuple", syn::Expr::Unary(_) => "Unary",
            syn::Expr::Unsafe(_) => "Unsafe", syn::Expr::While(_) => "While",
            syn::Expr::Yield(_) => "Yield", syn::Expr::Verbatim(_) => "Verbatim", _ => "Other",
        };
        self.enter(node.span(), "Expr", kind);
        let row = self.nodes.last_mut().unwrap();
        match node {
            syn::Expr::Binary(expr) => {
                row["operator"] = json!(expr.op.to_token_stream().to_string());
                let span = expr.op.span().byte_range();
                row["operator_span"] = json!([span.start, span.end]);
            }
            syn::Expr::Unary(expr) => row["operator"] = json!(expr.op.to_token_stream().to_string()),
            syn::Expr::MethodCall(expr) => row["method"] = json!(expr.method.to_string()),
            syn::Expr::Field(expr) => row["member"] = json!(expr.member.to_token_stream().to_string()),
            syn::Expr::Path(expr) => row["path"] = json!(expr.path.to_token_stream().to_string()),
            syn::Expr::Lit(expr) => row["literal_kind"] = json!(match &expr.lit {
                syn::Lit::Str(_) => "Str", syn::Lit::ByteStr(_) => "ByteStr",
                syn::Lit::CStr(_) => "CStr", syn::Lit::Byte(_) => "Byte",
                syn::Lit::Char(_) => "Char", syn::Lit::Int(_) => "Int",
                syn::Lit::Float(_) => "Float", syn::Lit::Bool(_) => "Bool", _ => "Other",
            }),
            _ => (),
        }
        visit::visit_expr(self, node); self.leave();
    }
    fn visit_block(&mut self, node: &'ast syn::Block) {
        self.enter(node.span(), "Block", "Block");
        visit::visit_block(self, node); self.leave();
    }
    fn visit_type(&mut self, node: &'ast syn::Type) {
        self.enter(node.span(), "Type", "Type");
        visit::visit_type(self, node); self.leave();
    }
    fn visit_pat(&mut self, node: &'ast syn::Pat) {
        self.enter(node.span(), "Pat", "Pat");
        visit::visit_pat(self, node); self.leave();
    }
}

pub fn ast(source: &str) -> Value {
    let schema = "rlcrafter.rust-asts.v1";
    match syn::parse_file(source) {
        Ok(file) => {
            let mut ast = Ast::default();
            ast.nodes.push(json!({"handle": "ast:0", "category": "File", "kind": "File",
                "start": 0, "end": source.len(), "parent": null}));
            ast.parent.push(0);
            ast.visit_file(&file);
            json!({"schema": schema, "parse_error": null, "nodes": ast.nodes})
        }
        Err(error) => json!({"schema": schema, "nodes": [], "parse_error": error.to_string()}),
    }
}

/// Parse one expression prefix with syn. The remaining token stream is retained
/// only to permit callers to inspect an expression before a semicolon/comma.
/// Offsets refer to the supplied fragment, with no synthetic wrapper.
pub fn expression(source: &str) -> Value {
    use syn::parse::Parser;
    let schema = "rlcrafter.rust-expressions.v1";
    let parser = |input: syn::parse::ParseStream| {
        let expr: syn::Expr = input.parse()?;
        let _remaining: proc_macro2::TokenStream = input.parse()?;
        Ok(expr)
    };
    match parser.parse_str(source) {
        Ok(expr) => {
            let mut ast = Ast::default();
            ast.visit_expr(&expr);
            json!({"schema": schema, "parse_error": null,
                "consumed": expr.span().byte_range().end, "nodes": ast.nodes})
        }
        Err(error) => json!({"schema": schema, "nodes": [], "consumed": 0,
            "parse_error": error.to_string()}),
    }
}

/// Native lexical tokens, including delimiter locations. No macro expansion,
/// operator precedence, type facts or rewriting is supplied here.
pub fn tokens(source: &str) -> Value {
    fn push(rows: &mut Vec<Value>, span: proc_macro2::Span, kind: &str, text: String, joint: bool) {
        let span = span.byte_range();
        rows.push(json!({"kind": kind, "text": text,
            "start": span.start, "end": span.end, "joint": joint}));
    }
    fn walk(stream: proc_macro2::TokenStream, rows: &mut Vec<Value>) {
        use proc_macro2::{Delimiter, Spacing, TokenTree};
        for token in stream {
            match token {
                TokenTree::Group(group) => {
                    let delimiters = match group.delimiter() {
                        Delimiter::Parenthesis => Some(("(", ")")),
                        Delimiter::Brace => Some(("{", "}")),
                        Delimiter::Bracket => Some(("[", "]")),
                        Delimiter::None => None,
                    };
                    if let Some((open, _)) = delimiters {
                        push(rows, group.span_open(), "Open", open.into(), false);
                    }
                    walk(group.stream(), rows);
                    if let Some((_, close)) = delimiters {
                        push(rows, group.span_close(), "Close", close.into(), false);
                    }
                }
                TokenTree::Ident(token) => push(rows, token.span(), "Ident", token.to_string(), false),
                TokenTree::Literal(token) => push(rows, token.span(), "Literal", token.to_string(), false),
                TokenTree::Punct(token) => push(rows, token.span(), "Punct", token.as_char().to_string(), token.spacing() == Spacing::Joint),
            }
        }
    }
    let schema = "rlcrafter.rust-tokens.v1";
    match source.parse::<proc_macro2::TokenStream>() {
        Ok(stream) => {
            let mut rows = Vec::new();
            walk(stream, &mut rows);
            json!({"schema":schema, "parse_error":null, "tokens":rows})
        }
        Err(error) => json!({"schema":schema, "parse_error":error.to_string(), "tokens":[]}),
    }
}
