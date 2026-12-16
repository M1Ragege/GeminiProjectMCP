use ignore::WalkBuilder;
use memchr::memmem;
use rayon::prelude::*;
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::{Instant, UNIX_EPOCH};

pub type GuidBytes = [u8; 16];

const META_PROBE_BYTES: usize = 2048;
const BINARY_PROBE_BYTES: usize = 4096;
const MAX_YAML_FILE_BYTES: u64 = 512 * 1024 * 1024;

const SKIP_DIRS: &[&str] = &[
    ".git",
    ".hg",
    ".svn",
    ".vs",
    ".idea",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "library",
    "temp",
    "obj",
    "logs",
    "usersettings",
    "builds",
    "build",
    "dist",
    "target",
    ".live-test",
    ".mcp_trash",
];

const YAML_EXTENSIONS: &[&str] = &[
    "prefab",
    "unity",
    "asset",
    "mat",
    "controller",
    "overridecontroller",
    "anim",
    "playable",
    "lighting",
    "mask",
    "terrainlayer",
    "guiskin",
    "fontsettings",
    "mixer",
    "rendertexture",
    "preset",
    "spriteatlas",
    "spriteatlasv2",
    "physicmaterial",
    "physicsmaterial2d",
    "flare",
    "cubemap",
    "signal",
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AssetEntry {
    pub guid: GuidBytes,
    pub path: String,
    pub meta_path: String,
    pub kind: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RefHit {
    pub source_path: String,
    pub line: u32,
    pub class_id: i32,
    pub doc_file_id: i64,
    pub ref_file_id: i64,
    pub owner_name: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct RawFileRef {
    pub target_guid: GuidBytes,
    pub line: u32,
    pub class_id: i32,
    pub doc_file_id: i64,
    pub ref_file_id: i64,
    pub owner_name: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct MissingRefHit {
    pub guid: String,
    pub source_path: String,
    pub line: u32,
    pub class_id: i32,
    pub doc_file_id: i64,
    pub ref_file_id: i64,
    pub owner_name: String,
}

#[derive(Clone, Debug)]
pub struct RefreshReport {
    pub indexed_assets: usize,
    pub indexed_yaml_files: usize,
    pub total_refs: usize,
    pub scanned_meta: usize,
    pub scanned_yaml: usize,
    pub removed_files: usize,
    pub duration_ms: f64,
}

pub fn decode_guid(raw: &str) -> Option<GuidBytes> {
    let s = raw.trim();
    let bytes = s.as_bytes();
    if bytes.len() != 32 {
        return None;
    }
    decode_guid_bytes(bytes)
}

#[inline]
pub fn decode_guid_bytes(bytes: &[u8]) -> Option<GuidBytes> {
    if bytes.len() < 32 {
        return None;
    }
    let mut out = [0u8; 16];
    for i in 0..16 {
        let hi = hex_nibble(bytes[i * 2])?;
        let lo = hex_nibble(bytes[i * 2 + 1])?;
        out[i] = (hi << 4) | lo;
    }
    Some(out)
}

#[inline]
fn hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

pub fn encode_guid(guid: &GuidBytes) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(32);
    for &b in guid {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0f) as usize] as char);
    }
    out
}

pub fn is_builtin_unity_guid(guid: &GuidBytes) -> bool {
    // Unity internal/default resources have 8 leading zero bytes (16 leading '0' hex chars),
    // e.g. 0000000000000000e000000000000000 (unity_builtin_extra),
    //      0000000000000000f000000000000000 (unity default resources),
    //      0000000000000000d000000000000000 (unity editor resources),
    //      00000000000000000000000000000000 (null/none).
    guid[..8] == [0u8; 8]
}

pub fn builtin_guid_label(guid: &GuidBytes) -> Option<&'static str> {
    if !is_builtin_unity_guid(guid) {
        return None;
    }
    match guid[8] {
        0x00 => Some("unity_null_guid"),
        0xd0 => Some("Library/unity editor resources"),
        0xe0 => Some("Resources/unity_builtin_extra"),
        0xf0 => Some("Library/unity default resources"),
        _ => Some("unity_builtin_resource"),
    }
}

fn classify_asset_kind(asset_path: &str, is_folder: bool) -> &'static str {
    if is_folder {
        return "folder";
    }
    let ext = Path::new(asset_path)
        .extension()
        .and_then(|e| e.to_str())
        .map(|s| s.to_ascii_lowercase());
    match ext.as_deref() {
        Some("cs") | Some("asmdef") | Some("asmref") => "script",
        Some("prefab") => "prefab",
        Some("unity") => "scene",
        Some("mat") => "material",
        Some("shader") | Some("shadergraph") | Some("shadersubgraph") | Some("hlsl")
        | Some("cginc") | Some("compute") => "shader",
        Some("png") | Some("jpg") | Some("jpeg") | Some("tga") | Some("psd") | Some("webp")
        | Some("exr") | Some("hdr") | Some("bmp") | Some("gif") | Some("tif") | Some("tiff") => {
            "texture"
        }
        Some("fbx") | Some("obj") | Some("glb") | Some("gltf") | Some("blend") | Some("dae") => {
            "model"
        }
        Some("anim") | Some("controller") | Some("overridecontroller") | Some("mask")
        | Some("playable") => "animation",
        Some("wav") | Some("mp3") | Some("ogg") | Some("aiff") | Some("flac") | Some("mixer") => {
            "audio"
        }
        Some("ttf") | Some("otf") | Some("fontsettings") => "font",
        Some("asset") | Some("lighting") | Some("rendertexture") | Some("preset")
        | Some("spriteatlas") | Some("spriteatlasv2") | Some("terrainlayer") => "asset",
        _ => "other",
    }
}

fn is_yaml_asset_path(path: &Path) -> bool {
    let ext = match path.extension().and_then(|e| e.to_str()) {
        Some(e) => e,
        None => return false,
    };
    YAML_EXTENSIONS.iter().any(|known| ext.eq_ignore_ascii_case(known))
}

fn normalize_rel_path(path: &Path, root: &Path) -> Option<String> {
    let rel = path.strip_prefix(root).ok()?;
    let s = rel.to_string_lossy().replace('\\', "/");
    let trimmed = s.trim_start_matches("./").trim_matches('/');
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed.to_string())
    }
}

fn normalize_query_path(raw: &str) -> String {
    let mut s = raw.trim().replace('\\', "/");
    while let Some(rest) = s.strip_prefix("./") {
        s = rest.to_string();
    }
    s = s.trim_matches('/').to_string();
    if let Some(stripped) = s.strip_suffix(".meta") {
        stripped.to_string()
    } else {
        s
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct FileStamp {
    modified: u64,
    size: u64,
    changed: u64,
    inode: u64,
}

fn file_stamp(meta: &fs::Metadata) -> FileStamp {
    let modified = meta.modified().ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| d.as_nanos() as u64)
        .unwrap_or(0);
    #[cfg(unix)]
    let (changed, inode) = {
        use std::os::unix::fs::MetadataExt;
        (meta.ctime().wrapping_mul(1_000_000_000).wrapping_add(meta.ctime_nsec()) as u64, meta.ino())
    };
    #[cfg(not(unix))]
    let (changed, inode) = (
        meta.created().ok()
            .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
            .map(|d| d.as_nanos() as u64)
            .unwrap_or(0),
        0,
    );
    FileStamp { modified, size: meta.len(), changed, inode }
}

fn parse_meta_bytes(buf: &[u8]) -> Option<(GuidBytes, bool)> {
    let finder = memmem::Finder::new(b"guid:");
    let mut pos = 0;
    let mut found_guid: Option<GuidBytes> = None;
    while let Some(rel) = finder.find(&buf[pos..]) {
        let idx = pos + rel;
        let line_start = idx == 0 || buf[idx - 1] == b'\n' || buf[idx - 1] == b'\r';
        if line_start {
            let mut v = idx + 5;
            while v < buf.len() && (buf[v] == b' ' || buf[v] == b'\t') {
                v += 1;
            }
            if v + 32 <= buf.len() {
                if let Some(g) = decode_guid_bytes(&buf[v..v + 32]) {
                    let after_ok = v + 32 == buf.len()
                        || matches!(buf[v + 32], b'\r' | b'\n' | b' ' | b'\t');
                    if after_ok {
                        found_guid = Some(g);
                        break;
                    }
                }
            }
        }
        pos = idx + 5;
    }
    let guid = found_guid?;
    let is_folder = memmem::find(buf, b"folderAsset: yes").is_some();
    Some((guid, is_folder))
}

fn read_meta_file(path: &Path) -> Option<(GuidBytes, bool)> {
    let mut file = File::open(path).ok()?;
    let mut buf = [0u8; META_PROBE_BYTES];
    let n = file.read(&mut buf).ok()?;
    parse_meta_bytes(&buf[..n])
}

#[inline]
fn parse_signed_i64(bytes: &[u8]) -> Option<i64> {
    let mut i = 0;
    while i < bytes.len() && (bytes[i] == b' ' || bytes[i] == b'\t') {
        i += 1;
    }
    if i >= bytes.len() {
        return None;
    }
    let neg = if bytes[i] == b'-' {
        i += 1;
        true
    } else {
        false
    };
    let start = i;
    let mut val: i64 = 0;
    while i < bytes.len() && bytes[i].is_ascii_digit() {
        val = val
            .checked_mul(10)?
            .checked_add((bytes[i] - b'0') as i64)?;
        i += 1;
    }
    if i == start {
        return None;
    }
    Some(if neg { -val } else { val })
}

fn extract_inline_file_id(line: &[u8]) -> i64 {
    if let Some(pos) = memmem::find(line, b"fileID:") {
        if let Some(id) = parse_signed_i64(&line[pos + 7..]) {
            return id;
        }
    }
    0
}

fn extract_m_name_value(trimmed: &[u8]) -> Option<String> {
    let rest = trimmed.strip_prefix(b"m_Name:")?;
    let s = std::str::from_utf8(rest).ok()?.trim();
    if s.is_empty() {
        return None;
    }
    let unquoted = if (s.starts_with('"') && s.ends_with('"') && s.len() >= 2)
        || (s.starts_with('\'') && s.ends_with('\'') && s.len() >= 2)
    {
        &s[1..s.len() - 1]
    } else {
        s
    };
    if unquoted.is_empty() {
        None
    } else {
        Some(unquoted.to_string())
    }
}

fn parse_doc_header(line: &[u8]) -> Option<(i32, i64)> {
    // Format: --- !u!<class_id> &<file_id>[ stripped]
    let rest = line.strip_prefix(b"--- !u!")?;
    let mut i = 0;
    while i < rest.len() && rest[i].is_ascii_digit() {
        i += 1;
    }
    if i == 0 {
        return None;
    }
    let class_id = std::str::from_utf8(&rest[..i]).ok()?.parse::<i32>().ok()?;
    let amp = memchr::memchr(b'&', &rest[i..])?;
    let file_id = parse_signed_i64(&rest[i + amp + 1..])?;
    Some((class_id, file_id))
}

struct PendingRef {
    target_guid: GuidBytes,
    line: u32,
    class_id: i32,
    doc_file_id: i64,
    ref_file_id: i64,
    doc_name: String,
    owner_go_id: i64,
}

pub fn scan_unity_yaml_bytes(data: &[u8]) -> Vec<RawFileRef> {
    if data.is_empty() {
        return Vec::new();
    }
    let probe_len = data.len().min(BINARY_PROBE_BYTES);
    if memchr::memchr(0, &data[..probe_len]).is_some() {
        return Vec::new();
    }

    let guid_finder = memmem::Finder::new(b"guid:");
    let mut go_names: HashMap<i64, String> = HashMap::new();
    let mut pending: Vec<PendingRef> = Vec::new();

    let mut cur_class_id: i32 = 0;
    let mut cur_doc_file_id: i64 = 0;
    let mut cur_doc_name = String::new();
    let mut cur_owner_go_id: i64 = 0;

    let mut line_no: u32 = 0;
    let mut start = 0usize;
    let len = data.len();

    while start < len {
        line_no += 1;
        let nl = memchr::memchr(b'\n', &data[start..])
            .map(|off| start + off)
            .unwrap_or(len);
        let mut line = &data[start..nl];
        if line.ends_with(b"\r") {
            line = &line[..line.len() - 1];
        }
        start = if nl < len { nl + 1 } else { len };

        if line.starts_with(b"--- !u!") {
            if let Some((cid, fid)) = parse_doc_header(line) {
                cur_class_id = cid;
                cur_doc_file_id = fid;
                cur_doc_name.clear();
                cur_owner_go_id = 0;
            }
            continue;
        }

        // Trim leading spaces/tabs
        let mut t = 0;
        while t < line.len() && (line[t] == b' ' || line[t] == b'\t') {
            t += 1;
        }
        let trimmed = &line[t..];
        if trimmed.is_empty() {
            continue;
        }

        if trimmed.starts_with(b"m_Name:") {
            if let Some(name) = extract_m_name_value(trimmed) {
                if cur_class_id == 1 && cur_doc_file_id != 0 {
                    go_names.insert(cur_doc_file_id, name.clone());
                }
                if cur_doc_name.is_empty() {
                    cur_doc_name = name;
                }
            }
            continue;
        }

        if trimmed.starts_with(b"m_GameObject:") {
            let gid = extract_inline_file_id(trimmed);
            if gid != 0 {
                cur_owner_go_id = gid;
            }
            continue;
        }

        if let Some(first_rel) = guid_finder.find(trimmed) {
            let mut search_pos = first_rel;
            let ref_file_id = extract_inline_file_id(trimmed);
            loop {
                let mut v = search_pos + 5;
                while v < trimmed.len() && (trimmed[v] == b' ' || trimmed[v] == b'\t') {
                    v += 1;
                }
                if v + 32 <= trimmed.len() {
                    if let Some(g) = decode_guid_bytes(&trimmed[v..v + 32]) {
                        let boundary_ok = v + 32 == trimmed.len()
                            || matches!(
                                trimmed[v + 32],
                                b',' | b'}' | b' ' | b'\t' | b'\r' | b'\n'
                            );
                        if boundary_ok {
                            pending.push(PendingRef {
                                target_guid: g,
                                line: line_no,
                                class_id: cur_class_id,
                                doc_file_id: cur_doc_file_id,
                                ref_file_id,
                                doc_name: cur_doc_name.clone(),
                                owner_go_id: cur_owner_go_id,
                            });
                        }
                    }
                }
                let next_from = search_pos + 5;
                if next_from >= trimmed.len() {
                    break;
                }
                match guid_finder.find(&trimmed[next_from..]) {
                    Some(off) => search_pos = next_from + off,
                    None => break,
                }
            }
        }
    }

    pending
        .into_iter()
        .map(|p| {
            let owner_name = if p.owner_go_id != 0 {
                go_names
                    .get(&p.owner_go_id)
                    .cloned()
                    .unwrap_or(p.doc_name)
            } else {
                p.doc_name
            };
            RawFileRef {
                target_guid: p.target_guid,
                line: p.line,
                class_id: p.class_id,
                doc_file_id: p.doc_file_id,
                ref_file_id: p.ref_file_id,
                owner_name,
            }
        })
        .collect()
}

fn scan_yaml_file(path: &Path) -> Vec<RawFileRef> {
    let meta = match fs::metadata(path) {
        Ok(m) => m,
        Err(_) => return Vec::new(),
    };
    if meta.len() == 0 || meta.len() > MAX_YAML_FILE_BYTES {
        return Vec::new();
    }
    let data = match fs::read(path) {
        Ok(d) => d,
        Err(_) => return Vec::new(),
    };
    scan_unity_yaml_bytes(&data)
}

pub struct UnityIndexCore {
    root: PathBuf,
    guid_to_asset: HashMap<GuidBytes, AssetEntry>,
    path_to_guid: HashMap<String, GuidBytes>,
    path_lower_to_guid: HashMap<String, GuidBytes>,
    meta_stamps: HashMap<String, (FileStamp, Option<GuidBytes>)>,
    yaml_stamps: HashMap<String, FileStamp>,
    file_refs: HashMap<String, Vec<RawFileRef>>,
    reverse_refs: HashMap<GuidBytes, Vec<RefHit>>,
    total_refs: usize,
}

impl UnityIndexCore {
    pub fn new(root: PathBuf) -> Self {
        Self {
            root,
            guid_to_asset: HashMap::new(),
            path_to_guid: HashMap::new(),
            path_lower_to_guid: HashMap::new(),
            meta_stamps: HashMap::new(),
            yaml_stamps: HashMap::new(),
            file_refs: HashMap::new(),
            reverse_refs: HashMap::new(),
            total_refs: 0,
        }
    }

    pub fn root_str(&self) -> String {
        self.root.to_string_lossy().to_string()
    }

    fn scan_roots(&self) -> Vec<PathBuf> {
        let assets = self.root.join("Assets");
        if assets.is_dir() {
            let mut roots = vec![assets];
            let packages = self.root.join("Packages");
            if packages.is_dir() {
                roots.push(packages);
            }
            roots
        } else {
            vec![self.root.clone()]
        }
    }

    pub fn refresh(&mut self) -> RefreshReport {
        let t0 = Instant::now();
        let scan_roots = self.scan_roots();

        let mut seen_meta = HashSet::with_capacity(self.meta_stamps.len());
        let mut seen_yaml = HashSet::with_capacity(self.yaml_stamps.len());
        let mut changed_meta: Vec<(String, PathBuf, FileStamp)> = Vec::new();
        let mut changed_yaml: Vec<(String, PathBuf, FileStamp)> = Vec::new();

        for sroot in &scan_roots {
            let mut builder = WalkBuilder::new(sroot);
            builder
                .hidden(false)
                .ignore(false)
                .git_ignore(false)
                .git_global(false)
                .git_exclude(false)
                .parents(false)
                .filter_entry(|entry| {
                    if entry.depth() == 0 {
                        return true;
                    }
                    if entry.file_type().map(|ft| ft.is_dir()).unwrap_or(false) {
                        if let Some(name) = entry.file_name().to_str() {
                            let low = name.to_ascii_lowercase();
                            if SKIP_DIRS.contains(&low.as_str()) {
                                return false;
                            }
                        }
                    }
                    true
                });

            for entry in builder.build().flatten() {
                if !entry.file_type().map(|ft| ft.is_file()).unwrap_or(false) {
                    continue;
                }
                let path = entry.path();
                // Reject unrelated assets before allocating the relative path.
                let is_meta = entry.file_name().to_string_lossy().ends_with(".meta");
                if !is_meta && !is_yaml_asset_path(path) {
                    continue;
                }
                let rel = match normalize_rel_path(path, &self.root) {
                    Some(r) => r,
                    None => continue,
                };
                let meta = match entry.metadata() {
                    Ok(m) => m,
                    Err(_) => continue,
                };
                let stamp = file_stamp(&meta);
                if is_meta {
                    if self.meta_stamps.get(&rel).map(|pair| pair.0) != Some(stamp) {
                        changed_meta.push((rel.clone(), path.to_path_buf(), stamp));
                    }
                    seen_meta.insert(rel);
                } else {
                    if self.yaml_stamps.get(&rel) != Some(&stamp) {
                        changed_yaml.push((rel.clone(), path.to_path_buf(), stamp));
                    }
                    seen_yaml.insert(rel);
                }
            }
        }

        let mut removed_files = 0usize;

        // A new path is always in changed_*; equal counts with no changes
        // therefore prove we saw every old path. No timestamp/TTL shortcut.
        if !changed_meta.is_empty() || seen_meta.len() != self.meta_stamps.len() {
            let stale_meta: Vec<_> = self.meta_stamps.keys()
                .filter(|k| !seen_meta.contains(*k)).cloned().collect();
            for rel in stale_meta {
                removed_files += 1;
                if let Some((_, Some(old_guid))) = self.meta_stamps.remove(&rel) {
                    self.release_meta_guid(&rel, &old_guid);
                }
            }
        }

        let mut dirty_sources = HashSet::new();
        let mut dropped_guids = HashSet::new();
        if !changed_yaml.is_empty() || seen_yaml.len() != self.yaml_stamps.len() {
            let stale_yaml: Vec<_> = self.yaml_stamps.keys()
                .filter(|k| !seen_yaml.contains(*k)).cloned().collect();
            for rel in stale_yaml {
                removed_files += 1;
                self.yaml_stamps.remove(&rel);
                if let Some(old) = self.file_refs.remove(&rel) {
                    self.total_refs -= old.len();
                    dropped_guids.extend(old.iter().map(|r| r.target_guid));
                    dirty_sources.insert(rel);
                }
            }
        }

        // Parallel parse of changed .meta files
        let scanned_meta = changed_meta.len();
        let parsed_meta: Vec<(String, FileStamp, Option<(GuidBytes, bool)>)> = changed_meta
            .into_par_iter()
            .map(|(rel, abs, stamp)| {
                let parsed = read_meta_file(&abs);
                (rel, stamp, parsed)
            })
            .collect();

        for (meta_rel, stamp, parsed) in parsed_meta {
            if let Some((old_stamp, Some(prev_guid))) = self.meta_stamps.get(&meta_rel).copied() {
                if parsed.map(|pair| pair.0) != Some(prev_guid) {
                    self.meta_stamps.insert(meta_rel.clone(), (old_stamp, None));
                    self.release_meta_guid(&meta_rel, &prev_guid);
                }
            }
            if let Some((guid, is_folder)) = parsed {
                let asset_path = meta_rel
                    .strip_suffix(".meta")
                    .unwrap_or(&meta_rel)
                    .to_string();
                let kind = classify_asset_kind(&asset_path, is_folder).to_string();
                let entry = AssetEntry {
                    guid,
                    path: asset_path.clone(),
                    meta_path: meta_rel.clone(),
                    kind,
                };
                self.path_to_guid.insert(asset_path.clone(), guid);
                self.path_lower_to_guid
                    .insert(asset_path.to_lowercase(), guid);
                self.guid_to_asset.insert(guid, entry);
                self.meta_stamps
                    .insert(meta_rel, (stamp, Some(guid)));
            } else {
                self.meta_stamps.insert(meta_rel, (stamp, None));
            }
        }

        // Parallel scan of changed YAML files
        let scanned_yaml = changed_yaml.len();
        if scanned_yaml > 0 {
            let parsed_yaml: Vec<(String, FileStamp, Vec<RawFileRef>)> = changed_yaml
                .into_par_iter()
                .map(|(rel, abs, stamp)| {
                    let refs = scan_yaml_file(&abs);
                    (rel, stamp, refs)
                })
                .collect();

            for (yaml_rel, stamp, refs) in parsed_yaml {
                self.yaml_stamps.insert(yaml_rel.clone(), stamp);
                if self.file_refs.get(&yaml_rel) == Some(&refs) {
                    continue;
                }
                if let Some(old) = self.file_refs.insert(yaml_rel.clone(), refs) {
                    self.total_refs -= old.len();
                    dropped_guids.extend(old.iter().map(|r| r.target_guid));
                }
                dirty_sources.insert(yaml_rel);
            }
        }

        if !dirty_sources.is_empty() {
            self.patch_reverse_refs(dirty_sources, dropped_guids);
        }

        RefreshReport {
            indexed_assets: self.guid_to_asset.len(),
            indexed_yaml_files: self.yaml_stamps.len(),
            total_refs: self.total_refs,
            scanned_meta,
            scanned_yaml,
            removed_files,
            duration_ms: t0.elapsed().as_secs_f64() * 1000.0,
        }
    }

    fn release_meta_guid(&mut self, meta_rel: &str, old_guid: &GuidBytes) {
        let asset_path = meta_rel.strip_suffix(".meta").unwrap_or(meta_rel);
        if self.path_to_guid.get(asset_path) == Some(old_guid) {
            self.path_to_guid.remove(asset_path);
        }
        let asset_low = asset_path.to_lowercase();
        if self.path_lower_to_guid.get(&asset_low) == Some(old_guid) {
            self.path_lower_to_guid.remove(&asset_low);
        }
        let owned = self
            .guid_to_asset
            .get(old_guid)
            .map(|e| e.meta_path == meta_rel)
            .unwrap_or(false);
        if !owned {
            return;
        }
        self.guid_to_asset.remove(old_guid);
        // Promote any surviving duplicate .meta file sharing old_guid so references stay resolved.
        let survivor = self
            .meta_stamps
            .iter()
            .find(|(k, (_, g))| g.as_ref() == Some(old_guid) && k.as_str() != meta_rel)
            .map(|(k, _)| k.clone());
        if let Some(surv_meta) = survivor {
            let surv_abs = self.root.join(&surv_meta);
            let is_folder = read_meta_file(&surv_abs).map(|(_, f)| f).unwrap_or(false);
            let surv_asset = surv_meta
                .strip_suffix(".meta")
                .unwrap_or(&surv_meta)
                .to_string();
            let kind = classify_asset_kind(&surv_asset, is_folder).to_string();
            self.path_to_guid.insert(surv_asset.clone(), *old_guid);
            self.path_lower_to_guid
                .insert(surv_asset.to_lowercase(), *old_guid);
            self.guid_to_asset.insert(
                *old_guid,
                AssetEntry {
                    guid: *old_guid,
                    path: surv_asset,
                    meta_path: surv_meta,
                    kind,
                },
            );
        }
    }

    fn patch_reverse_refs(
        &mut self,
        dirty: HashSet<String>,
        dropped: HashSet<GuidBytes>,
    ) {
        // Retain posting lists for unrelated assets, including their order.
        for guid in dropped {
            if let Some(hits) = self.reverse_refs.get_mut(&guid) {
                hits.retain(|hit| !dirty.contains(&hit.source_path));
                if hits.is_empty() {
                    self.reverse_refs.remove(&guid);
                }
            }
        }
        let mut paths: Vec<String> = dirty.into_iter().collect();
        paths.sort_unstable();
        let mut reorder = HashSet::new();
        for source_path in paths {
            if let Some(refs) = self.file_refs.get(&source_path) {
                self.total_refs += refs.len();
                for r in refs {
                    let hits = self.reverse_refs.entry(r.target_guid).or_default();
                    if let Some(last) = hits.last() {
                        if last.source_path.as_str() > source_path.as_str() {
                            reorder.insert(r.target_guid);
                        }
                    }
                    hits.push(RefHit {
                        source_path: source_path.clone(),
                        line: r.line,
                        class_id: r.class_id,
                        doc_file_id: r.doc_file_id,
                        ref_file_id: r.ref_file_id,
                        owner_name: r.owner_name.clone(),
                    });
                }
            }
        }
        for guid in reorder {
            if let Some(hits) = self.reverse_refs.get_mut(&guid) {
                // Stable sort preserves original line order in each file.
                hits.sort_by(|a, b| a.source_path.cmp(&b.source_path));
            }
        }
    }

    pub fn resolve_guid(&self, raw_guid: &str) -> Option<(Option<AssetEntry>, Option<&'static str>, GuidBytes)> {
        let g = decode_guid(raw_guid)?;
        if let Some(entry) = self.guid_to_asset.get(&g) {
            return Some((Some(entry.clone()), None, g));
        }
        if let Some(label) = builtin_guid_label(&g) {
            return Some((None, Some(label), g));
        }
        Some((None, None, g))
    }

    pub fn resolve_guids(
        &self,
        raw_guids: &[String],
    ) -> Vec<(String, Option<(Option<AssetEntry>, Option<&'static str>, GuidBytes)>)> {
        let mut seen: HashSet<String> = HashSet::with_capacity(raw_guids.len());
        let mut out = Vec::with_capacity(raw_guids.len());
        for raw in raw_guids {
            let key = raw.trim();
            if key.is_empty() || !seen.insert(key.to_string()) {
                continue;
            }
            let res = self.resolve_guid(key);
            out.push((key.to_string(), res));
        }
        out
    }

    pub fn lookup_target(&self, path_or_guid: &str) -> Option<(GuidBytes, Option<AssetEntry>)> {
        if let Some(g) = decode_guid(path_or_guid) {
            let entry = self.guid_to_asset.get(&g).cloned();
            return Some((g, entry));
        }
        let norm = normalize_query_path(path_or_guid);
        if let Some(&g) = self.path_to_guid.get(&norm) {
            return Some((g, self.guid_to_asset.get(&g).cloned()));
        }
        let low = norm.to_lowercase();
        if let Some(&g) = self.path_lower_to_guid.get(&low) {
            return Some((g, self.guid_to_asset.get(&g).cloned()));
        }
        // Suffix match if unique (e.g. "PlayerController.cs" -> "Assets/Scripts/PlayerController.cs")
        let suffix = format!("/{}", low);
        let mut matched: Option<GuidBytes> = None;
        for (p_low, &g) in &self.path_lower_to_guid {
            if p_low.ends_with(&suffix) {
                if matched.is_some() {
                    return None; // ambiguous
                }
                matched = Some(g);
            }
        }
        matched.map(|g| (g, self.guid_to_asset.get(&g).cloned()))
    }

    pub fn find_refs(
        &self,
        guid: &GuidBytes,
        path_prefix: &str,
        max_results: usize,
    ) -> (usize, bool, Vec<RefHit>) {
        let norm_prefix = normalize_query_path(path_prefix).to_lowercase();
        let all = match self.reverse_refs.get(guid) {
            Some(v) => v,
            None => return (0, false, Vec::new()),
        };
        if norm_prefix.is_empty() {
            let count = all.len().min(max_results);
            return (all.len(), count < all.len(), all[..count].to_vec());
        }
        let prefix_slash = format!("{}/", norm_prefix);
        let mut total = 0usize;
        let mut out = Vec::new();
        for hit in all {
            let src_low = hit.source_path.to_lowercase();
            if src_low != norm_prefix && !src_low.starts_with(prefix_slash.as_str()) {
                continue;
            }
            total += 1;
            if out.len() < max_results {
                out.push(hit.clone());
            }
        }
        let truncated = total > out.len();
        (total, truncated, out)
    }

    pub fn missing_refs(
        &self,
        path_prefix: &str,
        max_results: usize,
    ) -> (usize, bool, usize, Vec<MissingRefHit>) {
        let norm_prefix = normalize_query_path(path_prefix).to_lowercase();
        let mut total = 0usize;
        let prefix_slash = format!("{}/", norm_prefix);
        let mut unique_guids: HashSet<GuidBytes> = HashSet::new();
        let mut out = Vec::new();

        let mut sorted_files: Vec<&String> = self.file_refs.keys().collect();
        sorted_files.sort();

        for source_path in sorted_files {
            if !norm_prefix.is_empty() {
                let src_low = source_path.to_lowercase();
                if src_low != norm_prefix && !src_low.starts_with(prefix_slash.as_str()) {
                    continue;
                }
            }
            if let Some(refs) = self.file_refs.get(source_path) {
                for r in refs {
                    if is_builtin_unity_guid(&r.target_guid) {
                        continue;
                    }
                    if self.guid_to_asset.contains_key(&r.target_guid) {
                        continue;
                    }
                    total += 1;
                    unique_guids.insert(r.target_guid);
                    if out.len() < max_results {
                        out.push(MissingRefHit {
                            guid: encode_guid(&r.target_guid),
                            source_path: source_path.clone(),
                            line: r.line,
                            class_id: r.class_id,
                            doc_file_id: r.doc_file_id,
                            ref_file_id: r.ref_file_id,
                            owner_name: r.owner_name.clone(),
                        });
                    }
                }
            }
        }
        let truncated = total > out.len();
        (total, truncated, unique_guids.len(), out)
    }

    pub fn stats(&self) -> (usize, usize, usize) {
        (
            self.guid_to_asset.len(),
            self.yaml_stamps.len(),
            self.total_refs,
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use tempfile::TempDir;

    #[test]
    fn test_incremental_reverse_order_totals_and_removal() {
        let tmp = TempDir::new().unwrap();
        let assets = tmp.path().join("Assets");
        fs::create_dir_all(&assets).unwrap();
        let guid = "abcdef0123456789abcdef0123456789";
        let id = decode_guid(guid).unwrap();
        let item = format!("  item: {{guid: {guid}}}\n");
        let mut idx = UnityIndexCore::new(tmp.path().to_path_buf());
        fs::write(assets.join("Z.prefab"), item.repeat(2)).unwrap();
        assert_eq!(idx.refresh().total_refs, 2);
        fs::write(assets.join("A.unity"), item.repeat(3)).unwrap();
        assert_eq!(idx.refresh().total_refs, 5);
        let (total, truncated, rows) = idx.find_refs(&id, "", 2);
        assert_eq!((total, truncated), (5, true));
        assert_eq!((rows[0].source_path.as_str(), rows[0].line), ("Assets/A.unity", 1));
        assert_eq!(rows[1].line, 2);
        fs::write(assets.join("A.unity"), &item).unwrap();
        assert_eq!(idx.refresh().total_refs, 3);
        let (total, truncated, rows) = idx.find_refs(&id, "Assets/Z.prefab", 3);
        assert_eq!((total, truncated, rows.len()), (2, false, 2));
        fs::remove_file(assets.join("Z.prefab")).unwrap();
        assert_eq!(idx.refresh().total_refs, 1);
        fs::remove_file(assets.join("A.unity")).unwrap();
        assert_eq!(idx.refresh().total_refs, 0);
        assert!(!idx.reverse_refs.contains_key(&id));
    }

    #[test]
    fn test_guid_roundtrip_and_builtin() {
        let hex = "a1b2c3d4e5f60718293a4b5c6d7e8f90";
        let g = decode_guid(hex).unwrap();
        assert_eq!(encode_guid(&g), hex);
        assert!(!is_builtin_unity_guid(&g));

        let builtin = decode_guid("0000000000000000e000000000000000").unwrap();
        assert!(is_builtin_unity_guid(&builtin));
        assert_eq!(
            builtin_guid_label(&builtin),
            Some("Resources/unity_builtin_extra")
        );
    }

    #[test]
    fn test_yaml_scan_resolves_gameobject_owner_and_missing_refs() {
        let tmp = TempDir::new().unwrap();
        let assets = tmp.path().join("Assets");
        fs::create_dir_all(assets.join("Scripts")).unwrap();
        fs::create_dir_all(assets.join("Prefabs")).unwrap();

        let script_guid = "11111111222222223333333344444444";
        let missing_guid = "deadbeefdeadbeefdeadbeefdeadbeef";
        fs::write(
            assets.join("Scripts/CarController.cs"),
            "public class CarController {}",
        )
        .unwrap();
        fs::write(
            assets.join("Scripts/CarController.cs.meta"),
            format!("fileFormatVersion: 2\nguid: {}\n", script_guid),
        )
        .unwrap();
        fs::write(
            assets.join("Prefabs/PlayerCar.prefab"),
            format!(
                "%YAML 1.1\n\
                 --- !u!1 &100001\n\
                 GameObject:\n\
                   m_Name: PlayerCarRoot\n\
                 --- !u!114 &100002\n\
                 MonoBehaviour:\n\
                   m_GameObject: {{fileID: 100001}}\n\
                   m_Script: {{fileID: 11500000, guid: {}, type: 3}}\n\
                   m_ExtraMat: {{fileID: 2100000, guid: {}, type: 2}}\n\
                   m_DefaultShader: {{fileID: 46, guid: 0000000000000000f000000000000000, type: 0}}\n",
                script_guid, missing_guid
            ),
        )
        .unwrap();

        let mut idx = UnityIndexCore::new(tmp.path().to_path_buf());
        let rep = idx.refresh();
        assert_eq!(rep.indexed_assets, 1);
        assert_eq!(rep.indexed_yaml_files, 1);
        assert_eq!(rep.total_refs, 3);

        let (g, target) = idx.lookup_target("Assets/Scripts/CarController.cs").unwrap();
        assert_eq!(encode_guid(&g), script_guid);
        assert_eq!(target.unwrap().kind, "script");

        let (total, trunc, hits) = idx.find_refs(&g, "", 50);
        assert_eq!(total, 1);
        assert!(!trunc);
        assert_eq!(hits[0].source_path, "Assets/Prefabs/PlayerCar.prefab");
        assert_eq!(hits[0].owner_name, "PlayerCarRoot");
        assert_eq!(hits[0].class_id, 114);

        let (m_total, m_trunc, m_uniq, missing) = idx.missing_refs("Assets/Prefabs", 50);
        assert_eq!(m_total, 1);
        assert!(!m_trunc);
        assert_eq!(m_uniq, 1);
        assert_eq!(missing[0].guid, missing_guid);
        assert_eq!(missing[0].owner_name, "PlayerCarRoot");

        // Batch resolve_guids deduplicates, skips blanks, and resolves assets, builtins, missing, and invalid
        let batch = idx.resolve_guids(&[
            script_guid.to_string(),
            "0000000000000000e000000000000000".to_string(),
            missing_guid.to_string(),
            script_guid.to_string(),
            "   ".to_string(),
            "bad-guid".to_string(),
        ]);
        assert_eq!(batch.len(), 4);
        assert_eq!(batch[0].0, script_guid);
        assert!(matches!(batch[0].1, Some((Some(_), None, _))));
        assert!(matches!(batch[1].1, Some((None, Some(_), _))));
        assert!(matches!(batch[2].1, Some((None, None, _))));
        assert!(batch[3].1.is_none());

        // Second refresh without edits scans 0 files
        let rep2 = idx.refresh();
        assert_eq!(rep2.scanned_meta, 0);
        assert_eq!(rep2.scanned_yaml, 0);
    }

    #[test]
    fn test_duplicate_guid_deletion_and_cyrillic_paths() {
        let tmp = TempDir::new().unwrap();
        let assets = tmp.path().join("Assets");
        fs::create_dir_all(assets.join("Машины")).unwrap();
        fs::create_dir_all(assets.join("Копии")).unwrap();

        let shared_guid = "22222222333333334444444455555555";
        let live_meta = assets.join("Машины/Авто.cs.meta");
        let dup_meta = assets.join("Копии/АвтоДубль.cs.meta");
        fs::write(assets.join("Машины/Авто.cs"), "public class Auto {}").unwrap();
        fs::write(&live_meta, format!("fileFormatVersion: 2\nguid: {}\n", shared_guid)).unwrap();
        fs::write(assets.join("Копии/АвтоДубль.cs"), "public class AutoDup {}").unwrap();
        fs::write(&dup_meta, format!("fileFormatVersion: 2\nguid: {}\n", shared_guid)).unwrap();
        fs::write(
            assets.join("Машины/Гараж.prefab"),
            format!(
                "%YAML 1.1\n--- !u!114 &1\nMonoBehaviour:\n  m_Script: {{fileID: 11500000, guid: {}, type: 3}}\n",
                shared_guid
            ),
        )
        .unwrap();

        let mut idx = UnityIndexCore::new(tmp.path().to_path_buf());
        idx.refresh();

        // Case-insensitive Cyrillic path lookup and prefix filter
        let (g, _) = idx.lookup_target("assets/машины/авто.cs").unwrap();
        assert_eq!(encode_guid(&g), shared_guid);
        let (total, _, _) = idx.find_refs(&g, "assets/машины", 20);
        assert_eq!(total, 1);

        // Deleting the duplicate .meta keeps the surviving asset resolved (no false missing_refs)
        fs::remove_file(&dup_meta).unwrap();
        idx.refresh();
        let resolved = idx.resolve_guid(shared_guid).unwrap();
        assert!(resolved.0.is_some());
        assert_eq!(resolved.0.unwrap().path, "Assets/Машины/Авто.cs");
        let (m_total, _, _, _) = idx.missing_refs("assets/машины", 20);
        assert_eq!(m_total, 0);
    }
}
