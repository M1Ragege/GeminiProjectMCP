use std::cell::RefCell;
use std::collections::HashSet;
use tree_sitter::{Node, Parser};

thread_local! {
    static CS_PARSER: RefCell<Option<Parser>> = RefCell::new(None);
}

fn with_csharp_parser<F, R>(f: F) -> Result<R, String>
where
    F: FnOnce(&mut Parser) -> R,
{
    CS_PARSER.with(|cell| {
        let mut opt = cell.borrow_mut();
        if opt.is_none() {
            let mut parser = Parser::new();
            let lang: tree_sitter::Language = tree_sitter_c_sharp::LANGUAGE.into();
            parser
                .set_language(&lang)
                .map_err(|e| format!("Failed to load tree-sitter-c-sharp language: {e}"))?;
            *opt = Some(parser);
        }
        let parser = opt.as_mut().expect("parser initialized");
        Ok(f(parser))
    })
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CsSyntaxError {
    pub line: usize,
    pub offset: usize,
    pub error: String,
    pub text: String,
}

#[derive(Clone, Debug)]
pub struct CsSyntaxCheckResult {
    pub ok: bool,
    pub lines: usize,
    pub errors: Vec<CsSyntaxError>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct CsOutlineSymbol {
    pub name: String,
    pub qualified: String,
    pub kind: String,
    pub parent: Option<String>,
    pub line: usize,
    pub end_line: usize,
    pub attr_line: Option<usize>,
    pub signature: String,
}

#[derive(Clone, Debug)]
pub struct CsOutlineResult {
    pub total_lines: usize,
    pub symbols: Vec<CsOutlineSymbol>,
    pub syntax_error: Option<String>,
}

fn count_lines(text: &str) -> usize {
    if text.is_empty() {
        return 0;
    }
    let n = text.bytes().filter(|&b| b == b'\n').count();
    if text.ends_with('\n') {
        n
    } else {
        n + 1
    }
}

fn compact_whitespace(text: &str, limit: usize) -> String {
    let mut out = String::with_capacity(text.len().min(limit + 8));
    let mut prev_ws = true;
    for ch in text.chars() {
        if ch.is_whitespace() {
            if !prev_ws {
                out.push(' ');
                prev_ws = true;
            }
        } else {
            out.push(ch);
            prev_ws = false;
        }
    }
    let trimmed = out.trim();
    let char_count = trimmed.chars().count();
    if char_count <= limit {
        return trimmed.to_string();
    }
    let mut truncated: String = trimmed.chars().take(limit.saturating_sub(1)).collect();
    while truncated.ends_with(' ') {
        truncated.pop();
    }
    truncated.push('…');
    truncated
}

fn byte_col_to_char_offset(orig_lines: &[&str], row: usize, byte_col: usize) -> usize {
    let Some(line) = orig_lines.get(row) else {
        return byte_col + 1;
    };
    let bytes = line.as_bytes();
    let clamped = byte_col.min(bytes.len());
    let prefix = String::from_utf8_lossy(&bytes[..clamped]);
    prefix.chars().count() + 1
}

fn parse_preproc_keyword(line: &str) -> Option<&str> {
    let trimmed = line.trim_start_matches(&[' ', '\t'][..]);
    let rest = trimmed.strip_prefix('#')?;
    let kw_start = rest.trim_start_matches(&[' ', '\t'][..]);
    let kw_len = kw_start
        .bytes()
        .take_while(|b| b.is_ascii_alphanumeric() || *b == b'_')
        .count();
    if kw_len == 0 {
        None
    } else {
        Some(&kw_start[..kw_len])
    }
}

fn split_lines_keepends(text: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let bytes = text.as_bytes();
    let mut start = 0usize;
    let mut i = 0usize;
    while i < bytes.len() {
        if bytes[i] == b'\n' {
            out.push(&text[start..=i]);
            start = i + 1;
        } else if bytes[i] == b'\r' {
            if i + 1 < bytes.len() && bytes[i + 1] == b'\n' {
                out.push(&text[start..=i + 1]);
                start = i + 2;
                i += 1;
            } else {
                out.push(&text[start..=i]);
                start = i + 1;
            }
        }
        i += 1;
    }
    if start < bytes.len() {
        out.push(&text[start..]);
    }
    out
}

fn has_conditional_preproc(text: &str) -> bool {
    for line in text.lines() {
        if let Some(kw) = parse_preproc_keyword(line) {
            if matches!(kw, "if" | "elif" | "else") {
                return true;
            }
        }
    }
    false
}

fn extract_preprocessor_branch_views(text: &str, max_views: usize) -> Vec<String> {
    let lines = split_lines_keepends(text);
    if lines.is_empty() {
        return vec![text.to_string()];
    }

    let mut branch_counts: Vec<usize> = Vec::new();
    let mut count_stack: Vec<usize> = Vec::new();
    for ln in &lines {
        if let Some(kw) = parse_preproc_keyword(ln) {
            match kw {
                "if" => count_stack.push(1),
                "elif" | "else" => {
                    if let Some(top) = count_stack.last_mut() {
                        *top += 1;
                    }
                }
                "endif" => {
                    if let Some(c) = count_stack.pop() {
                        branch_counts.push(c);
                    }
                }
                _ => {}
            }
        }
    }
    branch_counts.extend(count_stack);
    let max_branches = branch_counts.into_iter().max().unwrap_or(1);
    let num_views = max_views.min(max_branches.max(2));

    let mut views: Vec<String> = Vec::new();
    let mut seen: HashSet<String> = HashSet::new();
    for target in 0..num_views {
        let mut out = String::with_capacity(text.len());
        let mut stack: Vec<(usize, bool)> = Vec::new();
        for ln in &lines {
            let eol = if ln.ends_with("\r\n") {
                "\r\n"
            } else if ln.ends_with('\n') {
                "\n"
            } else if ln.ends_with('\r') {
                "\r"
            } else {
                ""
            };
            if let Some(kw) = parse_preproc_keyword(ln) {
                match kw {
                    "if" => stack.push((0, target == 0)),
                    "elif" => {
                        if let Some(top) = stack.last_mut() {
                            top.0 += 1;
                            top.1 = top.0 == target;
                        }
                    }
                    "else" => {
                        if let Some(top) = stack.last_mut() {
                            top.0 += 1;
                            top.1 = target >= top.0;
                        }
                    }
                    "endif" => {
                        stack.pop();
                    }
                    _ => {}
                }
                out.push_str(eol);
                continue;
            }
            if stack.iter().all(|(_, active)| *active) {
                out.push_str(ln);
            } else {
                out.push_str(eol);
            }
        }
        if seen.insert(out.clone()) {
            views.push(out);
        }
    }
    views
}

fn collect_ts_syntax_errors(
    root: Node<'_>,
    source_bytes: &[u8],
    orig_lines: &[&str],
    max_errors: usize,
) -> Vec<CsSyntaxError> {
    let mut errors: Vec<CsSyntaxError> = Vec::new();
    let mut seen: HashSet<(usize, usize, String)> = HashSet::new();
    let mut stack: Vec<Node<'_>> = vec![root];

    while let Some(node) = stack.pop() {
        if errors.len() >= max_errors {
            break;
        }
        let is_missing = node.is_missing();
        let kind = node.kind();

        if is_missing {
            let pt = node.start_position();
            let line_no = pt.row + 1;
            let offset = byte_col_to_char_offset(orig_lines, pt.row, pt.column);
            let expected = if kind.is_empty() { "token" } else { kind };
            let is_punct =
                expected.len() <= 4 || !expected.chars().all(|c| c.is_alphanumeric() || c == '_');
            let msg = if is_punct {
                format!("Syntax error: missing '{expected}'.")
            } else {
                format!("Syntax error: missing {expected}.")
            };
            if seen.insert((line_no, offset, msg.clone())) {
                let text = orig_lines
                    .get(pt.row)
                    .copied()
                    .unwrap_or("")
                    .trim_end_matches(&['\r', '\n'][..])
                    .to_string();
                errors.push(CsSyntaxError {
                    line: line_no,
                    offset,
                    error: msg,
                    text,
                });
            }
            continue;
        }

        if kind == "ERROR" {
            let mut cursor = node.walk();
            let children: Vec<Node<'_>> = node.children(&mut cursor).collect();
            let has_nested_err = children
                .iter()
                .any(|ch| ch.is_missing() || ch.kind() == "ERROR");
            if has_nested_err {
                for ch in children.into_iter().rev() {
                    if ch.has_error() || ch.is_missing() || ch.kind() == "ERROR" {
                        stack.push(ch);
                    }
                }
                continue;
            }
            let pt = node.start_position();
            let line_no = pt.row + 1;
            let offset = byte_col_to_char_offset(orig_lines, pt.row, pt.column);
            let sb = node.start_byte().min(source_bytes.len());
            let eb = node.end_byte().min(source_bytes.len()).min(sb + 80);
            let raw_snip = String::from_utf8_lossy(&source_bytes[sb..eb]);
            let snip = compact_whitespace(&raw_snip, 60);
            let msg = if snip.is_empty() {
                "Syntax error.".to_string()
            } else {
                format!("Syntax error near '{snip}'.")
            };
            if seen.insert((line_no, offset, msg.clone())) {
                let text = orig_lines
                    .get(pt.row)
                    .copied()
                    .unwrap_or("")
                    .trim_end_matches(&['\r', '\n'][..])
                    .to_string();
                errors.push(CsSyntaxError {
                    line: line_no,
                    offset,
                    error: msg,
                    text,
                });
            }
            continue;
        }

        if node.has_error() {
            let mut cursor = node.walk();
            let children: Vec<Node<'_>> = node.children(&mut cursor).collect();
            for ch in children.into_iter().rev() {
                if ch.has_error() || ch.is_missing() || ch.kind() == "ERROR" {
                    stack.push(ch);
                }
            }
        }
    }

    errors.sort_by_key(|e| (e.line, e.offset));
    errors.truncate(max_errors);
    errors
}

pub fn check_csharp_syntax_core(text: &str) -> Result<CsSyntaxCheckResult, String> {
    let lines = count_lines(text);
    let orig_lines: Vec<&str> = text.lines().collect();
    let source_bytes = text.as_bytes();

    with_csharp_parser(|parser| {
        let Some(tree) = parser.parse(source_bytes, None) else {
            return CsSyntaxCheckResult {
                ok: false,
                lines,
                errors: vec![CsSyntaxError {
                    line: 1,
                    offset: 1,
                    error: "C# parser failed to produce CST.".to_string(),
                    text: orig_lines.first().copied().unwrap_or("").to_string(),
                }],
            };
        };
        let root = tree.root_node();
        if !root.has_error() {
            return CsSyntaxCheckResult {
                ok: true,
                lines,
                errors: Vec::new(),
            };
        }

        let mut errs: Vec<CsSyntaxError> = Vec::new();
        if has_conditional_preproc(text) {
            let views = extract_preprocessor_branch_views(text, 4);
            let mut all_ok = true;
            for view in &views {
                let vb = view.as_bytes();
                if let Some(vtree) = parser.parse(vb, None) {
                    let vroot = vtree.root_node();
                    if vroot.has_error() {
                        all_ok = false;
                        errs = collect_ts_syntax_errors(vroot, vb, &orig_lines, 10);
                        if !errs.is_empty() {
                            break;
                        }
                    }
                }
            }
            if all_ok {
                return CsSyntaxCheckResult {
                    ok: true,
                    lines,
                    errors: Vec::new(),
                };
            }
        } else {
            errs = collect_ts_syntax_errors(root, source_bytes, &orig_lines, 10);
        }

        if errs.is_empty() {
            errs.push(CsSyntaxError {
                line: 1,
                offset: 1,
                error: "C# syntax error.".to_string(),
                text: orig_lines.first().copied().unwrap_or("").to_string(),
            });
        }
        CsSyntaxCheckResult {
            ok: false,
            lines,
            errors: errs,
        }
    })
}

fn node_text<'a>(node: Node<'_>, source_bytes: &'a [u8]) -> &'a str {
    let sb = node.start_byte().min(source_bytes.len());
    let eb = node.end_byte().min(source_bytes.len());
    std::str::from_utf8(&source_bytes[sb..eb]).unwrap_or("")
}

fn child_name(node: Node<'_>, source_bytes: &[u8]) -> Option<String> {
    if let Some(named) = node.child_by_field_name("name") {
        let t = node_text(named, source_bytes).trim();
        if !t.is_empty() {
            return Some(t.to_string());
        }
    }
    let mut cursor = node.walk();
    for ch in node.children(&mut cursor) {
        if matches!(ch.kind(), "identifier" | "qualified_name" | "generic_name") {
            let t = node_text(ch, source_bytes).trim();
            if !t.is_empty() {
                return Some(t.to_string());
            }
        }
    }
    None
}

fn decl_lines_span(node: Node<'_>) -> (usize, usize, usize) {
    let end_ln = node.end_position().row + 1;
    let attr_ln = node.start_position().row + 1;
    let mut decl_ln = attr_ln;
    let mut cursor = node.walk();
    for ch in node.children(&mut cursor) {
        if ch.kind() != "attribute_list" {
            decl_ln = ch.start_position().row + 1;
            break;
        }
    }
    (attr_ln, decl_ln, end_ln)
}

fn build_signature(orig_lines: &[&str], attr_ln: usize, decl_ln: usize, raw_end_ln: usize) -> String {
    let total_lines = orig_lines.len();
    let mut has_serialize = false;
    if attr_ln < decl_ln {
        for al in attr_ln..decl_ln {
            if al >= 1 && al <= total_lines && orig_lines[al - 1].contains("SerializeField") {
                has_serialize = true;
                break;
            }
        }
    }
    let span_end = raw_end_ln.min(decl_ln + 2).min(total_lines);
    let mut parts: Vec<String> = Vec::new();
    for ln in decl_ln..=span_end {
        if ln < 1 || ln > total_lines {
            continue;
        }
        let mut t = orig_lines[ln - 1].trim();
        if let Some(cm) = t.find("//") {
            if cm > 0 && !t[..cm].contains('"') {
                t = t[..cm].trim_end();
            }
        }
        if !t.is_empty() {
            parts.push(t.to_string());
        }
        if t.contains('{') || t.contains(';') || t.contains("=>") {
            break;
        }
    }
    let mut joined = parts.join(" ");
    let trimmed = joined.trim_end();
    if let Some(stripped) = trimmed.strip_suffix('{').or_else(|| trimmed.strip_suffix(';')) {
        joined = stripped.trim_end().to_string();
    }
    if has_serialize && !joined.contains("[SerializeField]") {
        joined = format!("[SerializeField] {joined}");
    }
    compact_whitespace(&joined, 140)
}

fn extract_var_names(decl_node: Node<'_>, source_bytes: &[u8]) -> Vec<String> {
    let mut names = Vec::new();
    let mut cursor = decl_node.walk();
    for ch in decl_node.children(&mut cursor) {
        match ch.kind() {
            "variable_declaration" => {
                let mut sub_cursor = ch.walk();
                for sub in ch.children(&mut sub_cursor) {
                    if sub.kind() == "variable_declarator" {
                        if let Some(vname) = child_name(sub, source_bytes) {
                            names.push(vname);
                        }
                    }
                }
            }
            "variable_declarator" => {
                if let Some(vname) = child_name(ch, source_bytes) {
                    names.push(vname);
                }
            }
            _ => {}
        }
    }
    names
}

fn type_kind_for_node(kind: &str) -> Option<&'static str> {
    match kind {
        "class_declaration" => Some("class"),
        "struct_declaration" => Some("struct"),
        "interface_declaration" => Some("interface"),
        "enum_declaration" => Some("enum"),
        "record_declaration" | "record_struct_declaration" => Some("record"),
        _ => None,
    }
}

fn walk_outline_container(
    container: Node<'_>,
    parent_q: Option<&str>,
    source_bytes: &[u8],
    orig_lines: &[&str],
    total_lines: usize,
    include_fields: bool,
    symbols: &mut Vec<CsOutlineSymbol>,
) {
    let mut active_parent: Option<String> = parent_q.map(|s| s.to_string());
    let mut cursor = container.walk();

    let push_sym = |symbols: &mut Vec<CsOutlineSymbol>,
                    name: String,
                    kind: &str,
                    parent_opt: Option<&str>,
                    attr_ln: usize,
                    decl_ln: usize,
                    end_ln: usize|
     -> String {
        let qual = match parent_opt {
            Some(pq) => format!("{pq}.{name}"),
            None => name.clone(),
        };
        let sig = build_signature(orig_lines, attr_ln, decl_ln, end_ln);
        symbols.push(CsOutlineSymbol {
            name,
            qualified: qual.clone(),
            kind: kind.to_string(),
            parent: parent_opt.map(|s| s.to_string()),
            line: decl_ln,
            end_line: end_ln,
            attr_line: if attr_ln < decl_ln { Some(attr_ln) } else { None },
            signature: sig,
        });
        qual
    };

    for child in container.children(&mut cursor) {
        let ctype = child.kind();
        if matches!(
            ctype,
            "preproc_if" | "preproc_elif" | "preproc_else" | "preproc_region" | "declaration_list"
        ) {
            walk_outline_container(
                child,
                active_parent.as_deref(),
                source_bytes,
                orig_lines,
                total_lines,
                include_fields,
                symbols,
            );
            continue;
        }

        if ctype == "namespace_declaration" {
            if let Some(ns_name) = child_name(child, source_bytes) {
                let (attr_ln, decl_ln, end_ln) = decl_lines_span(child);
                let ns_qual = push_sym(
                    symbols,
                    ns_name,
                    "namespace",
                    active_parent.as_deref(),
                    attr_ln,
                    decl_ln,
                    end_ln,
                );
                let body = child.child_by_field_name("body").or_else(|| {
                    let mut bc = child.walk();
                    child
                        .children(&mut bc)
                        .find(|sub| sub.kind() == "declaration_list")
                });
                if let Some(b) = body {
                    walk_outline_container(
                        b,
                        Some(&ns_qual),
                        source_bytes,
                        orig_lines,
                        total_lines,
                        include_fields,
                        symbols,
                    );
                }
            }
            continue;
        }

        if ctype == "file_scoped_namespace_declaration" {
            if let Some(ns_name) = child_name(child, source_bytes) {
                let (attr_ln, decl_ln, end_ln) = decl_lines_span(child);
                let ns_qual = push_sym(
                    symbols,
                    ns_name,
                    "namespace",
                    active_parent.as_deref(),
                    attr_ln,
                    decl_ln,
                    end_ln.max(total_lines),
                );
                active_parent = Some(ns_qual);
                walk_outline_container(
                    child,
                    active_parent.as_deref(),
                    source_bytes,
                    orig_lines,
                    total_lines,
                    include_fields,
                    symbols,
                );
            }
            continue;
        }

        if let Some(tkind) = type_kind_for_node(ctype) {
            if let Some(tname) = child_name(child, source_bytes) {
                let (attr_ln, decl_ln, end_ln) = decl_lines_span(child);
                let tqual = push_sym(
                    symbols,
                    tname,
                    tkind,
                    active_parent.as_deref(),
                    attr_ln,
                    decl_ln,
                    end_ln,
                );
                let body = child.child_by_field_name("body").or_else(|| {
                    let mut bc = child.walk();
                    child
                        .children(&mut bc)
                        .find(|sub| sub.kind() == "declaration_list")
                });
                if let Some(b) = body {
                    walk_outline_container(
                        b,
                        Some(&tqual),
                        source_bytes,
                        orig_lines,
                        total_lines,
                        include_fields,
                        symbols,
                    );
                }
            }
            continue;
        }

        match ctype {
            "method_declaration" => {
                if let Some(mname) = child_name(child, source_bytes) {
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(symbols, mname, "method", active_parent.as_deref(), a, d, e);
                }
            }
            "constructor_declaration" => {
                if let Some(cname) = child_name(child, source_bytes) {
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(
                        symbols,
                        cname,
                        "constructor",
                        active_parent.as_deref(),
                        a,
                        d,
                        e,
                    );
                }
            }
            "destructor_declaration" => {
                if let Some(mut dname) = child_name(child, source_bytes) {
                    if !dname.starts_with('~') {
                        dname = format!("~{dname}");
                    }
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(
                        symbols,
                        dname,
                        "destructor",
                        active_parent.as_deref(),
                        a,
                        d,
                        e,
                    );
                }
            }
            "operator_declaration" | "conversion_operator_declaration" => {
                let op_txt = child
                    .child_by_field_name("operator")
                    .map(|n| node_text(n, source_bytes).trim())
                    .filter(|s| !s.is_empty())
                    .unwrap_or("operator");
                let (a, d, e) = decl_lines_span(child);
                push_sym(
                    symbols,
                    format!("operator {op_txt}"),
                    "operator",
                    active_parent.as_deref(),
                    a,
                    d,
                    e,
                );
            }
            "delegate_declaration" => {
                if let Some(dname) = child_name(child, source_bytes) {
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(
                        symbols,
                        dname,
                        "delegate",
                        active_parent.as_deref(),
                        a,
                        d,
                        e,
                    );
                }
            }
            "property_declaration" => {
                if let Some(pname) = child_name(child, source_bytes) {
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(
                        symbols,
                        pname,
                        "property",
                        active_parent.as_deref(),
                        a,
                        d,
                        e,
                    );
                }
            }
            "indexer_declaration" => {
                let (a, d, e) = decl_lines_span(child);
                push_sym(
                    symbols,
                    "this[]".to_string(),
                    "indexer",
                    active_parent.as_deref(),
                    a,
                    d,
                    e,
                );
            }
            "event_declaration" => {
                if let Some(ename) = child_name(child, source_bytes) {
                    let (a, d, e) = decl_lines_span(child);
                    push_sym(symbols, ename, "event", active_parent.as_deref(), a, d, e);
                }
            }
            "event_field_declaration" => {
                let (a, d, e) = decl_lines_span(child);
                for ename in extract_var_names(child, source_bytes) {
                    push_sym(symbols, ename, "event", active_parent.as_deref(), a, d, e);
                }
            }
            "field_declaration" => {
                if !include_fields {
                    continue;
                }
                let mut mc = child.walk();
                let is_const = child
                    .children(&mut mc)
                    .any(|sub| sub.kind() == "modifier" && node_text(sub, source_bytes).trim() == "const");
                let fkind = if is_const { "constant" } else { "field" };
                let (a, d, e) = decl_lines_span(child);
                for fname in extract_var_names(child, source_bytes) {
                    push_sym(symbols, fname, fkind, active_parent.as_deref(), a, d, e);
                }
            }
            _ => {}
        }
    }
}

pub fn extract_csharp_outline_core(
    text: &str,
    include_fields: bool,
) -> Result<Option<CsOutlineResult>, String> {
    let orig_lines: Vec<&str> = text.lines().collect();
    let total_lines = orig_lines.len();
    let source_bytes = text.as_bytes();

    with_csharp_parser(|parser| {
        let Some(tree) = parser.parse(source_bytes, None) else {
            return None;
        };
        let root = tree.root_node();
        let mut symbols: Vec<CsOutlineSymbol> = Vec::new();
        walk_outline_container(
            root,
            None,
            source_bytes,
            &orig_lines,
            total_lines,
            include_fields,
            &mut symbols,
        );

        let has_err = root.has_error();
        if has_err && symbols.is_empty() && !text.trim().is_empty() {
            return None;
        }
        let syntax_error = if has_err {
            let errs = collect_ts_syntax_errors(root, source_bytes, &orig_lines, 1);
            errs.first().map(|e| format!("line {}: {}", e.line, e.error))
        } else {
            None
        };
        Some(CsOutlineResult {
            total_lines,
            symbols,
            syntax_error,
        })
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_csharp_syntax_missing_semicolon_cyrillic_and_preproc() {
        let bad = "public class Ру\n{\n    string текст = \"привет\"\n}\n";
        let res = check_csharp_syntax_core(bad).unwrap();
        assert!(!res.ok);
        assert_eq!(res.errors[0].line, 3);
        assert_eq!(res.errors[0].offset, "    string текст = \"привет\"".chars().count() + 1);

        let preproc = "\
public class PlatformView
{
#if UNITY_EDITOR
    public int Mode() { return 1; }
#elif UNITY_WEBGL
    public int Mode() { return 2; }
#else
    public int Mode() { return 3; }
#endif
}
";
        let ok_res = check_csharp_syntax_core(preproc).unwrap();
        assert!(ok_res.ok, "{:?}", ok_res.errors);
    }

    #[test]
    fn test_csharp_outline_extraction() {
        let src = "\
namespace Game.Core;
public class CarEngine
{
    private const float MaxRpm = 8000f;
    [SerializeField]
    private float torque = 120f;
    public float Rpm => torque * 10f;
    public event System.Action OnRev;
    public void Rev() { }
}
";
        let out = extract_csharp_outline_core(src, true).unwrap().unwrap();
        let names: Vec<(&str, &str)> = out
            .symbols
            .iter()
            .map(|s| (s.qualified.as_str(), s.kind.as_str()))
            .collect();
        assert!(names.contains(&("Game.Core", "namespace")));
        assert!(names.contains(&("Game.Core.CarEngine", "class")));
        assert!(names.contains(&("Game.Core.CarEngine.MaxRpm", "constant")));
        assert!(names.contains(&("Game.Core.CarEngine.torque", "field")));
        assert!(names.contains(&("Game.Core.CarEngine.Rpm", "property")));
        assert!(names.contains(&("Game.Core.CarEngine.OnRev", "event")));
        assert!(names.contains(&("Game.Core.CarEngine.Rev", "method")));
        let torque = out
            .symbols
            .iter()
            .find(|s| s.name == "torque")
            .unwrap();
        assert_eq!(torque.attr_line, Some(5));
        assert!(torque.signature.contains("[SerializeField]"));

        let no_fields = extract_csharp_outline_core(src, false).unwrap().unwrap();
        assert!(!no_fields.symbols.iter().any(|s| s.kind == "field" || s.kind == "constant"));
    }
}
