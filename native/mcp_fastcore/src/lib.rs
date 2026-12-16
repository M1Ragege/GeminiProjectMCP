#[cfg(feature = "csharp-ast")]
mod csharp_ast;
mod search;
mod unity_index;

use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList};
use std::path::PathBuf;
use std::sync::Mutex;

#[cfg(feature = "csharp-ast")]
use crate::csharp_ast::{check_csharp_syntax_core, extract_csharp_outline_core};
use crate::search::search_files_core;
use crate::unity_index::{
    encode_guid, AssetEntry, GuidBytes, MissingRefHit, RefHit, RefreshReport, UnityIndexCore,
};

fn asset_entry_to_py<'py>(py: Python<'py>, entry: &AssetEntry) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("guid", encode_guid(&entry.guid))?;
    d.set_item("path", &entry.path)?;
    d.set_item("meta_path", &entry.meta_path)?;
    d.set_item("kind", &entry.kind)?;
    d.set_item("builtin", false)?;
    Ok(d)
}

fn ref_hit_to_py<'py>(py: Python<'py>, hit: &RefHit) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("source_path", &hit.source_path)?;
    d.set_item("line", hit.line)?;
    d.set_item("class_id", hit.class_id)?;
    d.set_item("doc_file_id", hit.doc_file_id)?;
    d.set_item("ref_file_id", hit.ref_file_id)?;
    d.set_item("owner_name", &hit.owner_name)?;
    Ok(d)
}

fn missing_hit_to_py<'py>(py: Python<'py>, hit: &MissingRefHit) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("guid", &hit.guid)?;
    d.set_item("source_path", &hit.source_path)?;
    d.set_item("line", hit.line)?;
    d.set_item("class_id", hit.class_id)?;
    d.set_item("doc_file_id", hit.doc_file_id)?;
    d.set_item("ref_file_id", hit.ref_file_id)?;
    d.set_item("owner_name", &hit.owner_name)?;
    Ok(d)
}

fn report_to_py<'py>(py: Python<'py>, rep: &RefreshReport) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    d.set_item("backend", "rust")?;
    d.set_item("indexed_assets", rep.indexed_assets)?;
    d.set_item("indexed_yaml_files", rep.indexed_yaml_files)?;
    d.set_item("total_refs", rep.total_refs)?;
    d.set_item("scanned_meta", rep.scanned_meta)?;
    d.set_item("scanned_yaml", rep.scanned_yaml)?;
    d.set_item("removed_files", rep.removed_files)?;
    d.set_item("duration_ms", (rep.duration_ms * 100.0).round() / 100.0)?;
    Ok(d)
}

fn resolved_guid_to_py<'py>(
    py: Python<'py>,
    raw_key: &str,
    resolved: &Option<(Option<AssetEntry>, Option<&'static str>, GuidBytes)>,
) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("backend", "rust")?;
    match resolved {
        None => {
            out.set_item("found", false)?;
            out.set_item("valid_guid", false)?;
            out.set_item("guid", raw_key.trim())?;
        }
        Some((Some(entry), _, _)) => {
            out.set_item("found", true)?;
            out.set_item("valid_guid", true)?;
            out.set_item("guid", encode_guid(&entry.guid))?;
            out.set_item("path", &entry.path)?;
            out.set_item("meta_path", &entry.meta_path)?;
            out.set_item("kind", &entry.kind)?;
            out.set_item("builtin", false)?;
        }
        Some((None, Some(label), g)) => {
            out.set_item("found", true)?;
            out.set_item("valid_guid", true)?;
            out.set_item("guid", encode_guid(g))?;
            out.set_item("path", *label)?;
            out.set_item("meta_path", py.None())?;
            out.set_item("kind", "builtin")?;
            out.set_item("builtin", true)?;
        }
        Some((None, None, g)) => {
            out.set_item("found", false)?;
            out.set_item("valid_guid", true)?;
            out.set_item("guid", encode_guid(g))?;
            out.set_item("path", py.None())?;
            out.set_item("meta_path", py.None())?;
            out.set_item("kind", py.None())?;
            out.set_item("builtin", false)?;
        }
    }
    Ok(out)
}

#[pyclass(module = "_mcp_fastcore")]
pub struct UnityIndex {
    inner: Mutex<UnityIndexCore>,
}

#[pymethods]
impl UnityIndex {
    #[new]
    fn new(root: String) -> PyResult<Self> {
        let path = PathBuf::from(root);
        if !path.is_dir() {
            return Err(pyo3::exceptions::PyFileNotFoundError::new_err(format!(
                "Unity project root does not exist: {}",
                path.display()
            )));
        }
        Ok(Self {
            inner: Mutex::new(UnityIndexCore::new(path)),
        })
    }

    fn refresh<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let rep = py.allow_threads(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            guard.refresh()
        });
        report_to_py(py, &rep)
    }

    #[pyo3(signature = (guid, auto_refresh=true))]
    fn resolve_guid<'py>(
        &self,
        py: Python<'py>,
        guid: &str,
        auto_refresh: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let guid_owned = guid.to_string();
        let resolved = py.allow_threads(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if auto_refresh {
                guard.refresh();
            }
            guard.resolve_guid(&guid_owned)
        });
        resolved_guid_to_py(py, guid, &resolved)
    }

    #[pyo3(signature = (guids, auto_refresh=true))]
    fn resolve_guids<'py>(
        &self,
        py: Python<'py>,
        guids: Vec<String>,
        auto_refresh: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let resolved_list = py.allow_threads(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if auto_refresh {
                guard.refresh();
            }
            guard.resolve_guids(&guids)
        });
        let results = PyDict::new(py);
        let mut found_count = 0usize;
        let mut missing_count = 0usize;
        for (key, item) in &resolved_list {
            let is_found = matches!(item, Some((Some(_), _, _)) | Some((None, Some(_), _)));
            if is_found {
                found_count += 1;
            } else {
                missing_count += 1;
            }
            let d = resolved_guid_to_py(py, key, item)?;
            results.set_item(key, d)?;
        }
        let out = PyDict::new(py);
        out.set_item("backend", "rust")?;
        out.set_item("total", resolved_list.len())?;
        out.set_item("found", found_count)?;
        out.set_item("missing", missing_count)?;
        out.set_item("results", results)?;
        Ok(out)
    }

    #[pyo3(signature = (path_or_guid, path_prefix="", max_results=100, auto_refresh=true))]
    fn find_refs<'py>(
        &self,
        py: Python<'py>,
        path_or_guid: &str,
        path_prefix: &str,
        max_results: usize,
        auto_refresh: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let q = path_or_guid.to_string();
        let pref = path_prefix.to_string();
        let cap = max_results.clamp(1, 5000);
        let result = py.allow_threads(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if auto_refresh {
                guard.refresh();
            }
            let target = guard.lookup_target(&q);
            match target {
                Some((g, entry)) => {
                    let (total, truncated, hits) = guard.find_refs(&g, &pref, cap);
                    Some((g, entry, total, truncated, hits))
                }
                None => None,
            }
        });
        let out = PyDict::new(py);
        out.set_item("backend", "rust")?;
        out.set_item("query", path_or_guid)?;
        match result {
            None => {
                out.set_item("found", false)?;
                out.set_item("target", py.None())?;
                out.set_item("total_refs", 0usize)?;
                out.set_item("truncated", false)?;
                out.set_item("refs", PyList::empty(py))?;
            }
            Some((g, entry_opt, total, truncated, hits)) => {
                out.set_item("found", true)?;
                let target_dict = match entry_opt {
                    Some(ref entry) => asset_entry_to_py(py, entry)?,
                    None => {
                        let d = PyDict::new(py);
                        d.set_item("guid", encode_guid(&g))?;
                        d.set_item("path", py.None())?;
                        d.set_item("meta_path", py.None())?;
                        d.set_item("kind", py.None())?;
                        d.set_item("builtin", false)?;
                        d
                    }
                };
                out.set_item("target", target_dict)?;
                out.set_item("total_refs", total)?;
                out.set_item("truncated", truncated)?;
                let list = PyList::empty(py);
                for h in &hits {
                    list.append(ref_hit_to_py(py, h)?)?;
                }
                out.set_item("refs", list)?;
            }
        }
        Ok(out)
    }

    #[pyo3(signature = (path_prefix="", max_results=200, auto_refresh=true))]
    fn missing_refs<'py>(
        &self,
        py: Python<'py>,
        path_prefix: &str,
        max_results: usize,
        auto_refresh: bool,
    ) -> PyResult<Bound<'py, PyDict>> {
        let pref = path_prefix.to_string();
        let cap = max_results.clamp(1, 5000);
        let (total, truncated, unique_guids, hits) = py.allow_threads(|| {
            let mut guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            if auto_refresh {
                guard.refresh();
            }
            guard.missing_refs(&pref, cap)
        });
        let out = PyDict::new(py);
        out.set_item("backend", "rust")?;
        out.set_item("path_prefix", path_prefix)?;
        out.set_item("total_missing", total)?;
        out.set_item("unique_missing_guids", unique_guids)?;
        out.set_item("truncated", truncated)?;
        let list = PyList::empty(py);
        for h in &hits {
            list.append(missing_hit_to_py(py, h)?)?;
        }
        out.set_item("missing", list)?;
        Ok(out)
    }

    fn stats<'py>(&self, py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
        let (root_str, assets, yaml_files, total_refs) = py.allow_threads(|| {
            let guard = self.inner.lock().unwrap_or_else(|e| e.into_inner());
            let (a, y, r) = guard.stats();
            (guard.root_str(), a, y, r)
        });
        let out = PyDict::new(py);
        out.set_item("backend", "rust")?;
        out.set_item("root", root_str)?;
        out.set_item("indexed_assets", assets)?;
        out.set_item("indexed_yaml_files", yaml_files)?;
        out.set_item("total_refs", total_refs)?;
        Ok(out)
    }
}

#[pyfunction]
#[pyo3(signature = (files, queries, regex=false, max_matches=50, max_per_file=50, timeout_secs=15.0, files_only=false))]
fn search_files<'py>(
    py: Python<'py>,
    files: Vec<(String, String, u64)>,
    queries: Vec<String>,
    regex: bool,
    max_matches: usize,
    max_per_file: usize,
    timeout_secs: f64,
    files_only: bool,
) -> PyResult<Bound<'py, PyDict>> {
    let report = py
        .allow_threads(|| {
            search_files_core(
                &files,
                &queries,
                regex,
                max_matches,
                max_per_file,
                timeout_secs,
                files_only,
            )
        })
        .map_err(pyo3::exceptions::PyValueError::new_err)?;

    let out = PyDict::new(py);
    out.set_item("backend", "rust")?;
    out.set_item("visited", report.visited)?;
    out.set_item("read_bytes", report.read_bytes)?;
    out.set_item("truncated_reason", report.truncated_reason)?;
    if files_only {
        out.set_item("files_only", true)?;
    }

    let list = PyList::empty(py);
    for hit in &report.matches {
        let d = PyDict::new(py);
        d.set_item("path", &hit.path)?;
        d.set_item("line", hit.line)?;
        if let Some(c) = hit.count {
            d.set_item("count", c)?;
        } else if !files_only {
            d.set_item("text", &hit.text)?;
        }
        if let Some(ref q) = hit.query {
            d.set_item("query", q)?;
        }
        list.append(d)?;
    }
    out.set_item("matches", list)?;
    Ok(out)
}

#[cfg(feature = "csharp-ast")]
#[pyfunction]
fn check_csharp_syntax<'py>(
    py: Python<'py>,
    text: &str,
    path: &str,
) -> PyResult<Bound<'py, PyDict>> {
    let text_owned = text.to_string();
    let res = py
        .allow_threads(|| check_csharp_syntax_core(&text_owned))
        .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;

    let out = PyDict::new(py);
    out.set_item("path", path)?;
    out.set_item("ok", res.ok)?;
    out.set_item("language", "csharp")?;
    out.set_item("parser", "rust-tree-sitter")?;
    out.set_item("lines", res.lines)?;
    if !res.ok && !res.errors.is_empty() {
        let first = &res.errors[0];
        out.set_item("error", &first.error)?;
        out.set_item("line", first.line)?;
        out.set_item("offset", first.offset)?;
        out.set_item("text", &first.text)?;
        let errs = PyList::empty(py);
        for e in &res.errors {
            let d = PyDict::new(py);
            d.set_item("line", e.line)?;
            d.set_item("offset", e.offset)?;
            d.set_item("error", &e.error)?;
            d.set_item("text", &e.text)?;
            errs.append(d)?;
        }
        out.set_item("errors", errs)?;
    }
    Ok(out)
}

#[cfg(feature = "csharp-ast")]
#[pyfunction]
#[pyo3(signature = (text, path, include_fields=true))]
fn extract_csharp_outline<'py>(
    py: Python<'py>,
    text: &str,
    path: &str,
    include_fields: bool,
) -> PyResult<Option<Bound<'py, PyDict>>> {
    let text_owned = text.to_string();
    let opt = py
        .allow_threads(|| extract_csharp_outline_core(&text_owned, include_fields))
        .map_err(pyo3::exceptions::PyRuntimeError::new_err)?;

    let Some(res) = opt else {
        return Ok(None);
    };

    let out = PyDict::new(py);
    out.set_item("path", path)?;
    out.set_item("language", "csharp")?;
    out.set_item("parser", "rust-tree-sitter")?;
    out.set_item("total_lines", res.total_lines)?;
    if let Some(ref serr) = res.syntax_error {
        out.set_item("syntax_error", serr)?;
    }
    let syms = PyList::empty(py);
    for sym in &res.symbols {
        let d = PyDict::new(py);
        d.set_item("name", &sym.name)?;
        d.set_item("qualified", &sym.qualified)?;
        d.set_item("kind", &sym.kind)?;
        if let Some(ref p) = sym.parent {
            d.set_item("parent", p)?;
        }
        d.set_item("line", sym.line)?;
        d.set_item("end_line", sym.end_line)?;
        if let Some(al) = sym.attr_line {
            d.set_item("attr_line", al)?;
        }
        d.set_item("signature", &sym.signature)?;
        syms.append(d)?;
    }
    out.set_item("symbols", syms)?;
    Ok(Some(out))
}

#[pyfunction]
fn backend_info<'py>(py: Python<'py>) -> PyResult<Bound<'py, PyDict>> {
    let out = PyDict::new(py);
    out.set_item("backend", "rust")?;
    out.set_item("version", env!("CARGO_PKG_VERSION"))?;
    #[cfg(feature = "csharp-ast")]
    let caps = PyList::new(
        py,
        ["search", "search_files_only", "csharp_ast", "unity_index", "unity_resolve_guids"],
    )?;
    #[cfg(not(feature = "csharp-ast"))]
    let caps = PyList::new(
        py,
        ["search", "search_files_only", "unity_index", "unity_resolve_guids"],
    )?;
    out.set_item("capabilities", caps)?;
    Ok(out)
}

#[pymodule]
fn _mcp_fastcore(m: &Bound<'_, PyModule>) -> PyResult<()> {
    m.add("__version__", env!("CARGO_PKG_VERSION"))?;
    m.add_class::<UnityIndex>()?;
    m.add_function(wrap_pyfunction!(search_files, m)?)?;
    #[cfg(feature = "csharp-ast")]
    {
        m.add_function(wrap_pyfunction!(check_csharp_syntax, m)?)?;
        m.add_function(wrap_pyfunction!(extract_csharp_outline, m)?)?;
    }
    m.add_function(wrap_pyfunction!(backend_info, m)?)?;
    Ok(())
}
