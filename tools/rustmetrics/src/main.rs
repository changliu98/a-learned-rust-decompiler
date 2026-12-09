//! rustmetrics: readability measurements of one Rust source file.
//!
//! Usage: `rustmetrics <file.rs>`, or `rustmetrics -` to read standard input.
//! Prints one JSON document on standard output with the measurements of every
//! function item that has a body (free functions, inherent and trait impl
//! methods, trait default methods, in inline modules too; a function nested
//! in another's body is measured as part of it) and of the whole file.  Lists
//! (`string_literals`, `calls`, `macros`) are in source order with repeats.
//! A text that does not parse is reported in the document
//! (`parse_error`), not by the exit status; the exit status is 2 for a usage
//! error and 1 for an unreadable file.
//!
//! The definitions are rlcrafter's (DESIGN.md 3.10); the scoring that reads
//! them is `rlcrafter/readability_rust.py`, which restates them.
//!
//! - `cyclomatic_complexity`: 1 per function item, plus one per `if` (`if let`
//!   and `else if` included), `while` (`while let` included), `for`, `loop`,
//!   `&&`, `||` and `?`, plus the arms of each `match` beyond the first.
//! - `lines`: lines holding something other than whitespace and comments,
//!   from the signature (outer attributes and doc comments excluded) to the
//!   closing brace.
//! - `variables`: identifiers bound by `let` patterns plus by parameter
//!   patterns (`self` counts one); `for`, closure, `match`-arm, `if let` and
//!   `while let` bindings are not counted.
//! - `operators`: binary operators (arithmetic, comparison, logical,
//!   bitwise), compound assignments, `=`, `as` casts, and unary `-`, `!`,
//!   `*`.  Borrows, ranges, indexing and `?` are not operators here.
//! - `string_literals`: the unescaped value of every `"..."` and `r"..."`
//!   literal, macro arguments included; attributes, doc comments and `extern`
//!   ABI names are not code.  Byte and C strings are not counted.
//! - `calls`: the callee path's last segment for a call (the field name for a
//!   called field, `<expr>` for any other callee) and the method name for a
//!   method call, in source order with repeats.
//! - `macros`: the last path segment of each macro invocation
//!   (`macro_rules!` definitions are not invocations).
//! - `constructs`: counts of `for`, `while`, `loop`, `match`, `if`, `if_let`,
//!   `while_let`, `try` (`?`), `closure`, `let_mut` (mutable bindings made by
//!   `let` patterns), `return`, `break_labeled`, `continue_labeled`, and
//!   `method_call` by method name.
//! - `floor`: `unsafe_blocks`; `unsafe_fns`; `raw_derefs`, a unary `*` inside
//!   an `unsafe` block or `unsafe fn` body applied to a path, a cast, or a
//!   pointer-arithmetic method call (`*p.add(i)`, the floor's indexed access
//!   in DESIGN.md 3.5); `as_casts`; `wrapping_calls`, `checked_calls`,
//!   `overflowing_calls` (method or path calls named `wrapping_*`,
//!   `checked_*`, `overflowing_*`); `transmute_calls`; `clone_calls`;
//!   `labeled_breaks`; `state_machine_arms`, the arms of a `match` that is
//!   the whole body of a `loop`, scrutinizes a plain identifier, and assigns
//!   that identifier (`=` or a compound assignment) somewhere in its arms.
//!
//! Macro arguments are measured when they parse as comma-separated
//! expressions (`println!`, `assert_eq!`, `vec![a, b]`, ...), as
//! `expr; expr` (`vec![x; n]`), or as `matches!(expr, pattern)`; any other
//! macro body contributes only the string literals among its tokens.

use std::collections::BTreeMap;
use std::io::Read;
use std::process::ExitCode;

use proc_macro2::{Span, TokenStream, TokenTree};
use quote::ToTokens;
use serde_json::{json, Map, Value};
use syn::parse::{ParseStream, Parser};
use syn::punctuated::Punctuated;
use syn::spanned::Spanned;
use syn::visit::{self, Visit};
use syn::{
    Abi, Attribute, BinOp, Block, Expr, ExprAssign, ExprBinary, ExprBreak, ExprCall, ExprCast,
    ExprClosure, ExprContinue, ExprForLoop, ExprIf, ExprLoop, ExprMatch, ExprMethodCall,
    ExprReturn, ExprTry, ExprUnary, ExprUnsafe, ExprWhile, FnArg, ForeignItemFn, Ident, ImplItem,
    ImplItemFn, Item, ItemFn, ItemMacro, Lit, LitStr, Local, Macro, Member, Pat, PatIdent,
    Signature, Stmt, Token, TraitItem, TraitItemFn, Type, UnOp, Visibility,
};

const SCHEMA: &str = "rlcrafter.rustmetrics.v1";

// Syntax evidence, separate from the metric definitions and from any claim
// that an original attribute is identifiable in a stripped binary.
struct Attributes<'s> {
    source: &'s str,
    scope: Vec<Value>,
    rows: Vec<Value>,
}

fn span_json(span: Span) -> Value {
    let start = span.start();
    let end = span.end();
    json!({"line": start.line, "column": start.column + 1,
           "end_line": end.line, "end_column": end.column + 1})
}

impl Attributes<'_> {
    fn enter(&mut self, kind: &str, name: Option<String>, span: Span) {
        self.scope
            .push(json!({"kind": kind, "name": name, "span": span_json(span)}));
    }
}

impl<'ast> Visit<'ast> for Attributes<'_> {
    fn visit_attribute(&mut self, attr: &'ast Attribute) {
        self.rows.push(json!({
            "style": if matches!(attr.style, syn::AttrStyle::Inner(_)) { "inner" } else { "outer" },
            "path": attr.path().segments.iter().map(|s| s.ident.to_string()).collect::<Vec<_>>().join("::"),
            "meta": attr.meta.to_token_stream().to_string(),
            "tokens": attr.to_token_stream().to_string(),
            "source": self.source.get(attr.span().byte_range()),
            "span": span_json(attr.span()), "scope": self.scope,
        }));
        // cfg_attr and procedural-macro token trees remain syntax. Expanding
        // or interpreting them belongs to the compiler or to learned analysis.
    }

    fn visit_item(&mut self, item: &'ast Item) {
        let (kind, name) = match item {
            Item::Fn(x) => ("function", Some(x.sig.ident.to_string())),
            Item::Struct(x) => ("struct", Some(x.ident.to_string())),
            Item::Enum(x) => ("enum", Some(x.ident.to_string())),
            Item::Union(x) => ("union", Some(x.ident.to_string())),
            Item::Mod(x) => ("module", Some(x.ident.to_string())),
            Item::Trait(x) => ("trait", Some(x.ident.to_string())),
            Item::Type(x) => ("type", Some(x.ident.to_string())),
            Item::Const(x) => ("const", Some(x.ident.to_string())),
            Item::Static(x) => ("static", Some(x.ident.to_string())),
            Item::Impl(_) => ("impl", None),
            _ => ("item", None),
        };
        self.enter(kind, name, item.span());
        visit::visit_item(self, item);
        self.scope.pop();
    }

    fn visit_impl_item(&mut self, item: &'ast ImplItem) {
        self.enter("impl_item", None, item.span());
        visit::visit_impl_item(self, item);
        self.scope.pop();
    }

    fn visit_trait_item(&mut self, item: &'ast TraitItem) {
        self.enter("trait_item", None, item.span());
        visit::visit_trait_item(self, item);
        self.scope.pop();
    }

    fn visit_field(&mut self, field: &'ast syn::Field) {
        self.enter(
            "field",
            field.ident.as_ref().map(ToString::to_string),
            field.span(),
        );
        visit::visit_field(self, field);
        self.scope.pop();
    }

    fn visit_variant(&mut self, variant: &'ast syn::Variant) {
        self.enter("variant", Some(variant.ident.to_string()), variant.span());
        visit::visit_variant(self, variant);
        self.scope.pop();
    }

    fn visit_local(&mut self, local: &'ast Local) {
        self.enter("local", None, local.span());
        visit::visit_local(self, local);
        self.scope.pop();
    }

    fn visit_expr(&mut self, expr: &'ast Expr) {
        self.enter("expression", None, expr.span());
        visit::visit_expr(self, expr);
        self.scope.pop();
    }

    fn visit_fn_arg(&mut self, arg: &'ast FnArg) {
        self.enter("parameter", None, arg.span());
        visit::visit_fn_arg(self, arg);
        self.scope.pop();
    }

    fn visit_arm(&mut self, arm: &'ast syn::Arm) {
        self.enter("match_arm", None, arm.span());
        visit::visit_arm(self, arm);
        self.scope.pop();
    }

    fn visit_generic_param(&mut self, param: &'ast syn::GenericParam) {
        self.enter("generic_parameter", None, param.span());
        visit::visit_generic_param(self, param);
        self.scope.pop();
    }

    fn visit_foreign_item(&mut self, item: &'ast syn::ForeignItem) {
        self.enter("foreign_item", None, item.span());
        visit::visit_foreign_item(self, item);
        self.scope.pop();
    }
}

const CONSTRUCTS: [&str; 13] = [
    "for",
    "while",
    "loop",
    "match",
    "if",
    "if_let",
    "while_let",
    "try",
    "closure",
    "let_mut",
    "return",
    "break_labeled",
    "continue_labeled",
];

const FLOOR: [&str; 11] = [
    "unsafe_blocks",
    "unsafe_fns",
    "raw_derefs",
    "as_casts",
    "wrapping_calls",
    "checked_calls",
    "overflowing_calls",
    "transmute_calls",
    "clone_calls",
    "labeled_breaks",
    "state_machine_arms",
];

/// Raw-pointer methods whose result a dereference reads through.
const POINTER_METHODS: [&str; 15] = [
    "add",
    "sub",
    "offset",
    "byte_add",
    "byte_sub",
    "byte_offset",
    "wrapping_add",
    "wrapping_sub",
    "wrapping_offset",
    "wrapping_byte_add",
    "wrapping_byte_sub",
    "wrapping_byte_offset",
    "cast",
    "cast_mut",
    "cast_const",
];

#[derive(Default)]
struct Metrics {
    functions: u64,
    decisions: u64,
    variables: u64,
    operators: u64,
    string_literals: Vec<String>,
    calls: Vec<String>,
    macros: Vec<String>,
    constructs: BTreeMap<&'static str, u64>,
    method_calls: BTreeMap<String, u64>,
    floor: BTreeMap<&'static str, u64>,
}

impl Metrics {
    fn construct(&mut self, name: &'static str, count: u64) {
        *self.constructs.entry(name).or_insert(0) += count;
    }

    fn floor(&mut self, name: &'static str, count: u64) {
        *self.floor.entry(name).or_insert(0) += count;
    }

    fn to_json(&self, lines: usize) -> Value {
        let mut constructs = Map::new();
        for name in CONSTRUCTS {
            constructs.insert(
                name.into(),
                json!(self.constructs.get(name).copied().unwrap_or(0)),
            );
        }
        constructs.insert("method_call".into(), json!(self.method_calls));
        let mut floor = Map::new();
        for name in FLOOR {
            floor.insert(
                name.into(),
                json!(self.floor.get(name).copied().unwrap_or(0)),
            );
        }
        json!({
            "cyclomatic_complexity": self.functions.max(1) + self.decisions,
            "lines": lines,
            "variables": self.variables,
            "operators": self.operators,
            "string_literals": self.string_literals,
            "calls": self.calls,
            "macros": self.macros,
            "constructs": constructs,
            "floor": floor,
        })
    }
}

/// Parentheses and invisible groups do not change what an expression is.
fn strip(mut expr: &Expr) -> &Expr {
    loop {
        match expr {
            Expr::Paren(inner) => expr = &inner.expr,
            Expr::Group(inner) => expr = &inner.expr,
            _ => return expr,
        }
    }
}

fn is_compound_assignment(op: &BinOp) -> bool {
    matches!(
        op,
        BinOp::AddAssign(_)
            | BinOp::SubAssign(_)
            | BinOp::MulAssign(_)
            | BinOp::DivAssign(_)
            | BinOp::RemAssign(_)
            | BinOp::BitXorAssign(_)
            | BinOp::BitAndAssign(_)
            | BinOp::BitOrAssign(_)
            | BinOp::ShlAssign(_)
            | BinOp::ShrAssign(_)
    )
}

fn is_identifier(expr: &Expr, name: &Ident) -> bool {
    match strip(expr) {
        Expr::Path(path) => path.qself.is_none() && path.path.get_ident() == Some(name),
        _ => false,
    }
}

/// `*operand` reads through a raw pointer when the operand is a path, a cast
/// or pointer arithmetic; only asked inside an unsafe context.
fn raw_pointer_operand(operand: &Expr) -> bool {
    match strip(operand) {
        Expr::Path(_) | Expr::Cast(_) => true,
        Expr::MethodCall(call) => POINTER_METHODS.contains(&call.method.to_string().as_str()),
        _ => false,
    }
}

/// Identifiers a pattern binds, and how many of them are `mut`.
fn bindings(pat: &Pat) -> (u64, u64) {
    #[derive(Default)]
    struct Bindings {
        bound: u64,
        mutable: u64,
    }
    impl<'ast> Visit<'ast> for Bindings {
        fn visit_pat_ident(&mut self, pat: &'ast PatIdent) {
            self.bound += 1;
            if pat.mutability.is_some() {
                self.mutable += 1;
            }
            visit::visit_pat_ident(self, pat);
        }
        fn visit_expr(&mut self, _: &'ast Expr) {}
        fn visit_type(&mut self, _: &'ast Type) {}
        fn visit_macro(&mut self, _: &'ast Macro) {}
    }
    let mut found = Bindings::default();
    found.visit_pat(pat);
    (found.bound, found.mutable)
}

/// Whether `target` is assigned anywhere under the visited node.
struct AssignmentTo<'a> {
    target: &'a Ident,
    found: bool,
}

impl<'ast> Visit<'ast> for AssignmentTo<'_> {
    fn visit_expr_assign(&mut self, expr: &'ast ExprAssign) {
        if is_identifier(&expr.left, self.target) {
            self.found = true;
        }
        visit::visit_expr_assign(self, expr);
    }
    fn visit_expr_binary(&mut self, expr: &'ast ExprBinary) {
        if is_compound_assignment(&expr.op) && is_identifier(&expr.left, self.target) {
            self.found = true;
        }
        visit::visit_expr_binary(self, expr);
    }
}

/// The arms of the state-machine floor `loop { match st { ... st = k ... } }`,
/// or 0 when the loop is not one.
fn state_machine_arms(body: &Block) -> u64 {
    let [Stmt::Expr(expr, _)] = body.stmts.as_slice() else {
        return 0;
    };
    let Expr::Match(matched) = strip(expr) else {
        return 0;
    };
    let Expr::Path(scrutinee) = strip(&matched.expr) else {
        return 0;
    };
    if scrutinee.qself.is_some() {
        return 0;
    }
    let Some(state) = scrutinee.path.get_ident() else {
        return 0;
    };
    let mut finder = AssignmentTo {
        target: state,
        found: false,
    };
    for arm in &matched.arms {
        finder.visit_arm(arm);
    }
    if finder.found {
        matched.arms.len() as u64
    } else {
        0
    }
}

struct Counter<'m> {
    metrics: &'m mut Metrics,
    unsafe_depth: u32,
}

impl Counter<'_> {
    fn function(&mut self, sig: &Signature, block: &Block) {
        self.metrics.functions += 1;
        if sig.unsafety.is_some() {
            self.metrics.floor("unsafe_fns", 1);
        }
        for input in &sig.inputs {
            match input {
                FnArg::Receiver(_) => self.metrics.variables += 1,
                FnArg::Typed(typed) => self.metrics.variables += bindings(&typed.pat).0,
            }
        }
        // A nested function does not inherit its parent's unsafe context.
        let saved = self.unsafe_depth;
        self.unsafe_depth = u32::from(sig.unsafety.is_some());
        self.visit_block(block);
        self.unsafe_depth = saved;
    }

    fn call(&mut self, name: String) {
        if name == "transmute" {
            self.metrics.floor("transmute_calls", 1);
        } else if name == "clone" {
            self.metrics.floor("clone_calls", 1);
        } else if name.starts_with("wrapping_") {
            self.metrics.floor("wrapping_calls", 1);
        } else if name.starts_with("checked_") {
            self.metrics.floor("checked_calls", 1);
        } else if name.starts_with("overflowing_") {
            self.metrics.floor("overflowing_calls", 1);
        }
        self.metrics.calls.push(name);
    }

    fn macro_arguments(&mut self, name: &str, tokens: &TokenStream) {
        if name == "matches" {
            let parsed = (|input: ParseStream| {
                let scrutinee: Expr = input.parse()?;
                input.parse::<Token![,]>()?;
                let pattern = Pat::parse_multi_with_leading_vert(input)?;
                let guard = if input.peek(Token![if]) {
                    input.parse::<Token![if]>()?;
                    Some(input.parse::<Expr>()?)
                } else {
                    None
                };
                if input.peek(Token![,]) {
                    input.parse::<Token![,]>()?;
                }
                Ok((scrutinee, pattern, guard))
            })
            .parse2(tokens.clone());
            if let Ok((scrutinee, pattern, guard)) = parsed {
                self.visit_expr(&scrutinee);
                self.visit_pat(&pattern);
                if let Some(guard) = &guard {
                    self.visit_expr(guard);
                }
                return;
            }
        }
        if let Ok(arguments) =
            Punctuated::<Expr, Token![,]>::parse_terminated.parse2(tokens.clone())
        {
            for argument in &arguments {
                self.visit_expr(argument);
            }
            return;
        }
        let repeated = (|input: ParseStream| {
            let value: Expr = input.parse()?;
            input.parse::<Token![;]>()?;
            let count: Expr = input.parse()?;
            Ok((value, count))
        })
        .parse2(tokens.clone());
        if let Ok((value, count)) = repeated {
            self.visit_expr(&value);
            self.visit_expr(&count);
            return;
        }
        self.literal_tokens(tokens);
    }

    fn literal_tokens(&mut self, tokens: &TokenStream) {
        for tree in tokens.clone() {
            match tree {
                TokenTree::Literal(literal) => {
                    if let Lit::Str(text) = Lit::new(literal) {
                        self.metrics.string_literals.push(text.value());
                    }
                }
                TokenTree::Group(group) => self.literal_tokens(&group.stream()),
                _ => {}
            }
        }
    }
}

impl<'ast> Visit<'ast> for Counter<'_> {
    // Attributes (doc comments among them) and ABI names are not code.
    fn visit_attribute(&mut self, _: &'ast Attribute) {}
    fn visit_abi(&mut self, _: &'ast Abi) {}

    fn visit_item_fn(&mut self, item: &'ast ItemFn) {
        self.function(&item.sig, &item.block);
    }
    fn visit_impl_item_fn(&mut self, item: &'ast ImplItemFn) {
        self.function(&item.sig, &item.block);
    }
    fn visit_trait_item_fn(&mut self, item: &'ast TraitItemFn) {
        if let Some(block) = &item.default {
            self.function(&item.sig, block);
        }
    }
    fn visit_foreign_item_fn(&mut self, _: &'ast ForeignItemFn) {}
    fn visit_item_macro(&mut self, item: &'ast ItemMacro) {
        // `macro_rules! name { ... }` defines a macro; it invokes nothing.
        if item.ident.is_none() {
            self.visit_macro(&item.mac);
        }
    }

    fn visit_local(&mut self, local: &'ast Local) {
        let (bound, mutable) = bindings(&local.pat);
        self.metrics.variables += bound;
        self.metrics.construct("let_mut", mutable);
        visit::visit_local(self, local);
    }

    fn visit_expr_if(&mut self, expr: &'ast ExprIf) {
        self.metrics.decisions += 1;
        let kind = if matches!(*expr.cond, Expr::Let(_)) {
            "if_let"
        } else {
            "if"
        };
        self.metrics.construct(kind, 1);
        visit::visit_expr_if(self, expr);
    }
    fn visit_expr_while(&mut self, expr: &'ast ExprWhile) {
        self.metrics.decisions += 1;
        let kind = if matches!(*expr.cond, Expr::Let(_)) {
            "while_let"
        } else {
            "while"
        };
        self.metrics.construct(kind, 1);
        visit::visit_expr_while(self, expr);
    }
    fn visit_expr_for_loop(&mut self, expr: &'ast ExprForLoop) {
        self.metrics.decisions += 1;
        self.metrics.construct("for", 1);
        visit::visit_expr_for_loop(self, expr);
    }
    fn visit_expr_loop(&mut self, expr: &'ast ExprLoop) {
        self.metrics.decisions += 1;
        self.metrics.construct("loop", 1);
        let arms = state_machine_arms(&expr.body);
        self.metrics.floor("state_machine_arms", arms);
        visit::visit_expr_loop(self, expr);
    }
    fn visit_expr_match(&mut self, expr: &'ast ExprMatch) {
        self.metrics.decisions += (expr.arms.len() as u64).saturating_sub(1);
        self.metrics.construct("match", 1);
        visit::visit_expr_match(self, expr);
    }
    fn visit_expr_try(&mut self, expr: &'ast ExprTry) {
        self.metrics.decisions += 1;
        self.metrics.construct("try", 1);
        visit::visit_expr_try(self, expr);
    }

    fn visit_expr_binary(&mut self, expr: &'ast ExprBinary) {
        self.metrics.operators += 1;
        if matches!(expr.op, BinOp::And(_) | BinOp::Or(_)) {
            self.metrics.decisions += 1;
        }
        visit::visit_expr_binary(self, expr);
    }
    fn visit_expr_assign(&mut self, expr: &'ast ExprAssign) {
        self.metrics.operators += 1;
        visit::visit_expr_assign(self, expr);
    }
    fn visit_expr_cast(&mut self, expr: &'ast ExprCast) {
        self.metrics.operators += 1;
        self.metrics.floor("as_casts", 1);
        visit::visit_expr_cast(self, expr);
    }
    fn visit_expr_unary(&mut self, expr: &'ast ExprUnary) {
        self.metrics.operators += 1;
        if matches!(expr.op, UnOp::Deref(_))
            && self.unsafe_depth > 0
            && raw_pointer_operand(&expr.expr)
        {
            self.metrics.floor("raw_derefs", 1);
        }
        visit::visit_expr_unary(self, expr);
    }

    fn visit_expr_closure(&mut self, expr: &'ast ExprClosure) {
        self.metrics.construct("closure", 1);
        visit::visit_expr_closure(self, expr);
    }
    fn visit_expr_call(&mut self, expr: &'ast ExprCall) {
        let name = match strip(&expr.func) {
            Expr::Path(path) => match path.path.segments.last() {
                Some(segment) => segment.ident.to_string(),
                None => "<expr>".to_string(),
            },
            Expr::Field(field) => match &field.member {
                Member::Named(ident) => ident.to_string(),
                Member::Unnamed(index) => index.index.to_string(),
            },
            _ => "<expr>".to_string(),
        };
        self.call(name);
        visit::visit_expr_call(self, expr);
    }
    fn visit_expr_method_call(&mut self, expr: &'ast ExprMethodCall) {
        // The receiver first, so that a chain lists its methods in source order.
        self.visit_expr(&expr.receiver);
        let name = expr.method.to_string();
        *self.metrics.method_calls.entry(name.clone()).or_insert(0) += 1;
        self.call(name);
        if let Some(turbofish) = &expr.turbofish {
            self.visit_angle_bracketed_generic_arguments(turbofish);
        }
        for argument in &expr.args {
            self.visit_expr(argument);
        }
    }
    fn visit_expr_return(&mut self, expr: &'ast ExprReturn) {
        self.metrics.construct("return", 1);
        visit::visit_expr_return(self, expr);
    }
    fn visit_expr_break(&mut self, expr: &'ast ExprBreak) {
        if expr.label.is_some() {
            self.metrics.construct("break_labeled", 1);
            self.metrics.floor("labeled_breaks", 1);
        }
        visit::visit_expr_break(self, expr);
    }
    fn visit_expr_continue(&mut self, expr: &'ast ExprContinue) {
        if expr.label.is_some() {
            self.metrics.construct("continue_labeled", 1);
        }
        visit::visit_expr_continue(self, expr);
    }
    fn visit_expr_unsafe(&mut self, expr: &'ast ExprUnsafe) {
        self.metrics.floor("unsafe_blocks", 1);
        self.unsafe_depth += 1;
        visit::visit_expr_unsafe(self, expr);
        self.unsafe_depth -= 1;
    }

    fn visit_lit_str(&mut self, literal: &'ast LitStr) {
        self.metrics.string_literals.push(literal.value());
    }
    fn visit_macro(&mut self, mac: &'ast Macro) {
        let name = match mac.path.segments.last() {
            Some(segment) => segment.ident.to_string(),
            None => String::new(),
        };
        self.metrics.macros.push(name.clone());
        self.macro_arguments(&name, &mac.tokens);
    }
}

/// One function item with a body, where it sits in the file.
struct FunctionItem<'a> {
    name: String,
    qualified_name: String,
    attrs: &'a [Attribute],
    lead: Option<Span>,
    sig: &'a Signature,
    block: &'a Block,
}

fn visibility_span(vis: &Visibility) -> Option<Span> {
    match vis {
        Visibility::Inherited => None,
        other => Some(other.span()),
    }
}

fn type_name(ty: &Type) -> String {
    match ty {
        Type::Path(path) => match path.path.segments.last() {
            Some(segment) => segment.ident.to_string(),
            None => "_".to_string(),
        },
        Type::Reference(reference) => type_name(&reference.elem),
        Type::Paren(inner) => type_name(&inner.elem),
        Type::Group(inner) => type_name(&inner.elem),
        _ => "_".to_string(),
    }
}

fn collect<'a>(items: &'a [Item], prefix: &str, out: &mut Vec<FunctionItem<'a>>) {
    for item in items {
        match item {
            Item::Fn(function) => out.push(FunctionItem {
                name: function.sig.ident.to_string(),
                qualified_name: format!("{prefix}{}", function.sig.ident),
                attrs: &function.attrs,
                lead: visibility_span(&function.vis),
                sig: &function.sig,
                block: &function.block,
            }),
            Item::Impl(block) => {
                let owner = type_name(&block.self_ty);
                for inner in &block.items {
                    if let ImplItem::Fn(function) = inner {
                        let lead = [
                            visibility_span(&function.vis),
                            function.defaultness.as_ref().map(|token| token.span),
                        ]
                        .into_iter()
                        .flatten()
                        .min_by_key(|span| line(*span));
                        out.push(FunctionItem {
                            name: function.sig.ident.to_string(),
                            qualified_name: format!("{prefix}{owner}::{}", function.sig.ident),
                            attrs: &function.attrs,
                            lead,
                            sig: &function.sig,
                            block: &function.block,
                        });
                    }
                }
            }
            Item::Trait(definition) => {
                for inner in &definition.items {
                    if let TraitItem::Fn(function) = inner {
                        if let Some(block) = &function.default {
                            out.push(FunctionItem {
                                name: function.sig.ident.to_string(),
                                qualified_name: format!(
                                    "{prefix}{}::{}",
                                    definition.ident, function.sig.ident
                                ),
                                attrs: &function.attrs,
                                lead: None,
                                sig: &function.sig,
                                block,
                            });
                        }
                    }
                }
            }
            Item::Mod(module) => {
                if let Some((_, inner)) = &module.content {
                    collect(inner, &format!("{prefix}{}::", module.ident), out);
                }
            }
            _ => {}
        }
    }
}

fn line(span: Span) -> usize {
    span.start().line
}

/// Which lines (1-based index) hold something other than whitespace and
/// comments.  Strings, raw strings and char literals are skipped as tokens so
/// that `"//"` is code and `'"'` opens nothing; block comments nest.
fn code_lines(source: &str) -> Vec<bool> {
    let chars: Vec<char> = source.chars().collect();
    let n = chars.len();
    let mut code = vec![false; source.split('\n').count() + 2];
    let identifier = |c: char| c.is_alphanumeric() || c == '_';
    let mut line = 1usize;
    let mut i = 0usize;
    while i < n {
        let c = chars[i];
        if c == '\n' {
            line += 1;
            i += 1;
            continue;
        }
        if c.is_whitespace() {
            i += 1;
            continue;
        }
        if c == '/' && i + 1 < n && chars[i + 1] == '/' {
            while i < n && chars[i] != '\n' {
                i += 1;
            }
            continue;
        }
        if c == '/' && i + 1 < n && chars[i + 1] == '*' {
            let mut depth = 1;
            i += 2;
            while i < n && depth > 0 {
                if chars[i] == '\n' {
                    line += 1;
                    i += 1;
                } else if chars[i] == '/' && i + 1 < n && chars[i + 1] == '*' {
                    depth += 1;
                    i += 2;
                } else if chars[i] == '*' && i + 1 < n && chars[i + 1] == '/' {
                    depth -= 1;
                    i += 2;
                } else {
                    i += 1;
                }
            }
            continue;
        }
        code[line] = true;
        let starts_token = i == 0 || !identifier(chars[i - 1]);
        let raw_prefix = match c {
            'r' => Some(1),
            'b' | 'c' if i + 1 < n && chars[i + 1] == 'r' => Some(2),
            _ => None,
        };
        if let (true, Some(prefix)) = (starts_token, raw_prefix) {
            let mut j = i + prefix;
            let mut hashes = 0;
            while j < n && chars[j] == '#' {
                hashes += 1;
                j += 1;
            }
            if j < n && chars[j] == '"' {
                j += 1;
                while j < n {
                    if chars[j] == '\n' {
                        line += 1;
                        j += 1;
                        continue;
                    }
                    if !chars[j].is_whitespace() {
                        code[line] = true;
                    }
                    if chars[j] == '"'
                        && (0..hashes).all(|k| j + 1 + k < n && chars[j + 1 + k] == '#')
                    {
                        j += 1 + hashes;
                        break;
                    }
                    j += 1;
                }
                i = j;
                continue;
            }
        }
        if c == '"' {
            let mut j = i + 1;
            while j < n {
                match chars[j] {
                    '\\' => {
                        if j + 1 < n && chars[j + 1] == '\n' {
                            line += 1;
                        }
                        j += 2;
                    }
                    '"' => {
                        j += 1;
                        break;
                    }
                    '\n' => {
                        line += 1;
                        j += 1;
                    }
                    other => {
                        if !other.is_whitespace() {
                            code[line] = true;
                        }
                        j += 1;
                    }
                }
            }
            i = j.min(n);
            continue;
        }
        if c == '\'' {
            if i + 1 < n && chars[i + 1] == '\\' {
                let mut j = i + 3;
                while j < n && chars[j] != '\'' && chars[j] != '\n' {
                    j += 1;
                }
                i = (j + 1).min(n);
                continue;
            }
            if i + 2 < n && chars[i + 2] == '\'' {
                i += 3;
                continue;
            }
        }
        i += 1;
    }
    code
}

fn count_lines(code: &[bool], start: usize, end: usize) -> usize {
    (start..=end)
        .filter(|index| code.get(*index).copied().unwrap_or(false))
        .count()
}

fn measure(source: &str, path: &str) -> Value {
    let code = code_lines(source);
    let file = match syn::parse_file(source) {
        Ok(file) => file,
        Err(error) => {
            let at = error.span().start();
            return json!({
                "schema": SCHEMA,
                "path": path,
                "parse_error": {"message": error.to_string(), "line": at.line, "column": at.column + 1},
                "file": null,
                "functions": [],
            });
        }
    };

    let mut items = Vec::new();
    collect(&file.items, "", &mut items);
    let functions: Vec<Value> = items
        .iter()
        .map(|item| {
            let mut metrics = Metrics::default();
            Counter {
                metrics: &mut metrics,
                unsafe_depth: 0,
            }
            .function(item.sig, item.block);
            let start = item
                .lead
                .map(line)
                .unwrap_or(usize::MAX)
                .min(line(item.sig.span()));
            let end = item.block.brace_token.span.close().start().line;
            let item_start = item
                .attrs
                .iter()
                .map(|attr| line(attr.span()))
                .min()
                .unwrap_or(start)
                .min(start);
            json!({
                "name": item.name,
                "qualified_name": item.qualified_name,
                "item_start_line": item_start,
                "start_line": start,
                "end_line": end,
                "metrics": metrics.to_json(count_lines(&code, start, end)),
            })
        })
        .collect();

    let mut whole = Metrics::default();
    Counter {
        metrics: &mut whole,
        unsafe_depth: 0,
    }
    .visit_file(&file);
    let last = source.split('\n').count();
    let mut attributes = Attributes {
        source,
        scope: vec![json!({"kind": "crate", "name": null})],
        rows: Vec::new(),
    };
    attributes.visit_file(&file);
    json!({
        "schema": SCHEMA,
        "path": path,
        "parse_error": null,
        "file": {"start_line": 1, "end_line": last, "metrics": whole.to_json(count_lines(&code, 1, last))},
        "functions": functions,
        "attributes_schema": "rlcrafter.rust-attributes.v1",
        "attributes": attributes.rows,
    })
}

mod cargo_binding;
mod statement_spans;

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if args == ["--statement-spans"] || args == ["--item-spans"] || args == ["--ast-spans"]
        || args == ["--expression-spans"] || args == ["--token-spans"] {
        let mut source = String::new();
        if let Err(error) = std::io::stdin().read_to_string(&mut source) {
            eprintln!("statement spans: cannot read source: {error}");
            return ExitCode::from(1);
        }
        println!("{}", if args == ["--item-spans"] { statement_spans::items(&source) }
                       else if args == ["--ast-spans"] { statement_spans::ast(&source) }
                       else if args == ["--expression-spans"] { statement_spans::expression(&source) }
                       else if args == ["--token-spans"] { statement_spans::tokens(&source) }
                       else { statement_spans::read(&source) });
        return ExitCode::SUCCESS;
    }
    if args == ["--cargo-bind"] {
        let mut input = String::new();
        if let Err(error) = std::io::stdin().read_to_string(&mut input) {
            eprintln!("cargo binding: cannot read request: {error}");
            return ExitCode::from(1);
        }
        println!("{}", cargo_binding::run(&input));
        return ExitCode::SUCCESS;
    }
    if args.len() != 1 || args[0] == "-h" || args[0] == "--help" {
        eprintln!("usage: rustmetrics <file.rs | ->");
        return ExitCode::from(2);
    }
    let path = &args[0];
    let source = if path == "-" {
        let mut text = String::new();
        std::io::stdin().read_to_string(&mut text).map(|_| text)
    } else {
        std::fs::read_to_string(path)
    };
    match source {
        Ok(source) => {
            println!("{}", measure(&source, path));
            ExitCode::SUCCESS
        }
        Err(error) => {
            eprintln!("rustmetrics: cannot read {path}: {error}");
            ExitCode::from(1)
        }
    }
}
