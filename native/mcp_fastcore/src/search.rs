use grep_matcher::{LineTerminator, Matcher};
use grep_regex::RegexMatcherBuilder;
use grep_searcher::sinks::Lossy;
use grep_searcher::{BinaryDetection, Searcher, SearcherBuilder};
use rayon::prelude::*;
use std::fs::File;
use std::io::{Read, Seek, SeekFrom};
use std::path::Path;
use std::time::{Duration, Instant};

#[cfg(windows)]
fn is_single_link(file: &File) -> bool {
    use std::os::windows::io::AsRawHandle;

    #[repr(C)]
    struct FileTime {
        dw_low_date_time: u32,
        dw_high_date_time: u32,
    }

    #[repr(C)]
    struct ByHandleFileInformation {
        dw_file_attributes: u32,
        ft_creation_time: FileTime,
        ft_last_access_time: FileTime,
        ft_last_write_time: FileTime,
        dw_volume_serial_number: u32,
        n_file_size_high: u32,
        n_file_size_low: u32,
        n_number_of_links: u32,
        n_file_index_high: u32,
        n_file_index_low: u32,
    }

    extern "system" {
        fn GetFileInformationByHandle(
            h_file: *mut core::ffi::c_void,
            lp_file_information: *mut ByHandleFileInformation,
        ) -> i32;
    }

    let mut info = ByHandleFileInformation {
        dw_file_attributes: 0,
        ft_creation_time: FileTime { dw_low_date_time: 0, dw_high_date_time: 0 },
        ft_last_access_time: FileTime { dw_low_date_time: 0, dw_high_date_time: 0 },
        ft_last_write_time: FileTime { dw_low_date_time: 0, dw_high_date_time: 0 },
        dw_volume_serial_number: 0,
        n_file_size_high: 0,
        n_file_size_low: 0,
        n_number_of_links: 0,
        n_file_index_high: 0,
        n_file_index_low: 0,
    };
    let ok = unsafe { GetFileInformationByHandle(file.as_raw_handle() as *mut core::ffi::c_void, &mut info) };
    ok != 0 && info.n_number_of_links == 1
}

#[cfg(unix)]
fn is_single_link(file: &File) -> bool {
    use std::os::unix::fs::MetadataExt;
    file.metadata().map(|m| m.nlink() == 1).unwrap_or(false)
}

#[cfg(not(any(windows, unix)))]
fn is_single_link(_file: &File) -> bool {
    true
}

const CHUNK_SIZE: usize = 64;
const BINARY_PROBE_BYTES: usize = 8_192;
const SNIPPET_BEFORE_CHARS: usize = 80;
const SNIPPET_MAX_CHARS: usize = 360;

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct SearchHit {
    pub path: String,
    pub line: usize,
    pub text: String,
    pub query: Option<String>,
    pub count: Option<usize>,
}

#[derive(Clone, Debug)]
pub struct SearchBatchReport {
    pub matches: Vec<SearchHit>,
    pub visited: usize,
    pub read_bytes: u64,
    pub truncated_reason: Option<String>,
}

struct FileScanOutcome {
    hits: Vec<SearchHit>,
    bytes_read: u64,
    counted: bool,
    hit_deadline: bool,
}

fn build_searcher() -> Searcher {
    SearcherBuilder::new()
        .binary_detection(BinaryDetection::quit(b'\x00'))
        .line_number(true)
        .bom_sniffing(true)
        .line_terminator(LineTerminator::crlf())
        .build()
}

fn build_snippet(line_clean: &str, match_byte_start: usize) -> String {
    let mut clamped = match_byte_start.min(line_clean.len());
    while clamped > 0 && !line_clean.is_char_boundary(clamped) {
        clamped -= 1;
    }
    let char_idx = line_clean[..clamped].chars().count();
    let start_char = char_idx.saturating_sub(SNIPPET_BEFORE_CHARS);
    line_clean
        .chars()
        .skip(start_char)
        .take(SNIPPET_MAX_CHARS)
        .collect()
}

#[allow(clippy::too_many_arguments)]
fn process_matched_line<M: Matcher>(
    line_num: u64,
    line: &str,
    rel_name: &str,
    files_only: bool,
    multi_query: bool,
    eff_per_file: usize,
    per_query_matchers: &[(String, M)],
    deadline: Instant,
    hit_deadline: &mut bool,
    file_hits: &mut Vec<SearchHit>,
    file_first_line: &mut usize,
    file_first_query: &mut Option<String>,
    file_match_count: &mut usize,
) -> Result<bool, std::io::Error> {
    if files_only {
        if (*file_match_count & 255) == 0 && Instant::now() >= deadline {
            *hit_deadline = true;
            return Ok(false);
        }
        if !multi_query {
            if *file_first_line == 0 {
                *file_first_line = line_num as usize;
            }
            *file_match_count += 1;
            return Ok(true);
        }
        let line_clean = line.trim_end_matches(&['\r', '\n'][..]);
        let line_bytes = line_clean.as_bytes();
        for (raw_q, q_matcher) in per_query_matchers {
            if q_matcher.is_match(line_bytes).unwrap_or(false) {
                if *file_first_line == 0 {
                    *file_first_line = line_num as usize;
                    *file_first_query = Some(raw_q.clone());
                }
                *file_match_count += 1;
            }
        }
        return Ok(true);
    }

    if Instant::now() >= deadline {
        *hit_deadline = true;
        return Ok(false);
    }
    let line_clean = line.trim_end_matches(&['\r', '\n'][..]);
    let line_bytes = line_clean.as_bytes();
    for (raw_q, q_matcher) in per_query_matchers {
        if let Ok(Some(m)) = q_matcher.find(line_bytes) {
            let snippet = build_snippet(line_clean, m.start());
            file_hits.push(SearchHit {
                path: rel_name.to_string(),
                line: line_num as usize,
                text: snippet,
                query: if multi_query {
                    Some(raw_q.clone())
                } else {
                    None
                },
                count: None,
            });
            if file_hits.len() >= eff_per_file {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

pub fn search_files_core(
    files: &[(String, String, u64)],
    queries: &[String],
    regex: bool,
    max_matches: usize,
    max_per_file: usize,
    timeout_secs: f64,
    files_only: bool,
) -> Result<SearchBatchReport, String> {
    if queries.is_empty() {
        return Err("queries must be non-empty".to_string());
    }
    let eff_max = max_matches.max(1);
    let eff_per_file = max_per_file.max(1).min(eff_max);
    let multi_query = queries.len() > 1;

    let combined_matcher = RegexMatcherBuilder::new()
        .case_insensitive(true)
        .fixed_strings(!regex)
        .crlf(true)
        .build_many(queries)
        .map_err(|e| format!("Regex compile error: {e}"))?;

    let mut per_query_matchers = Vec::new();
    if !files_only || multi_query {
        per_query_matchers.reserve(queries.len());
        for q in queries {
            let m = RegexMatcherBuilder::new()
                .case_insensitive(true)
                .fixed_strings(!regex)
                .crlf(true)
                .build(q)
                .map_err(|e| format!("Regex compile error for '{q}': {e}"))?;
            per_query_matchers.push((q.clone(), m));
        }
    }

    let deadline = Instant::now() + Duration::from_secs_f64(timeout_secs.clamp(0.05, 120.0));
    let mut matches: Vec<SearchHit> = Vec::new();
    let mut visited: usize = 0;
    let mut read_bytes: u64 = 0;
    let mut truncated_reason: Option<String> = None;

    for chunk in files.chunks(CHUNK_SIZE) {
        if Instant::now() >= deadline {
            truncated_reason = Some("deadline".to_string());
            break;
        }
        let outcomes: Vec<FileScanOutcome> = chunk
            .par_iter()
            .map_init(build_searcher, |searcher, (abs_path, rel_name, st_size)| {
                if Instant::now() >= deadline {
                    return FileScanOutcome {
                        hits: Vec::new(),
                        bytes_read: 0,
                        counted: false,
                        hit_deadline: true,
                    };
                }
                let path = Path::new(abs_path);
                let mut file = match File::open(path) {
                    Ok(f) => f,
                    Err(_) => {
                        return FileScanOutcome {
                            hits: Vec::new(),
                            bytes_read: 0,
                            counted: false,
                            hit_deadline: false,
                        };
                    }
                };
                if !is_single_link(&file) {
                    return FileScanOutcome {
                        hits: Vec::new(),
                        bytes_read: 0,
                        counted: false,
                        hit_deadline: false,
                    };
                }
                let actual_size = file.metadata().map(|m| m.len()).unwrap_or(*st_size);

                // Fast 8 KiB binary probe: reject NUL-containing non-UTF-16 files before matching
                // and count only the probed bytes (matching Workspace._read_raw_for_search parity).
                let mut head = [0u8; BINARY_PROBE_BYTES];
                let probe_len = match file.read(&mut head) {
                    Ok(n) => n,
                    Err(_) => {
                        return FileScanOutcome {
                            hits: Vec::new(),
                            bytes_read: 0,
                            counted: false,
                            hit_deadline: false,
                        };
                    }
                };
                if probe_len == 0 {
                    return FileScanOutcome {
                        hits: Vec::new(),
                        bytes_read: 0,
                        counted: true,
                        hit_deadline: false,
                    };
                }
                let is_utf16_bom = probe_len >= 2
                    && ((head[0] == 0xFF && head[1] == 0xFE)
                        || (head[0] == 0xFE && head[1] == 0xFF));
                if !is_utf16_bom && memchr::memchr(0, &head[..probe_len]).is_some() {
                    return FileScanOutcome {
                        hits: Vec::new(),
                        bytes_read: probe_len as u64,
                        counted: true,
                        hit_deadline: false,
                    };
                }

                let mut file_hits: Vec<SearchHit> = Vec::new();
                let mut file_first_line: usize = 0;
                let mut file_first_query: Option<String> = None;
                let mut file_match_count: usize = 0;
                let mut hit_deadline = false;

                let scan_res = if !is_utf16_bom && (probe_len as u64) >= actual_size {
                    let slice = if probe_len >= 3
                        && head[0] == 0xEF
                        && head[1] == 0xBB
                        && head[2] == 0xBF
                    {
                        &head[3..probe_len]
                    } else {
                        &head[..probe_len]
                    };
                    searcher.search_slice(
                        &combined_matcher,
                        slice,
                        Lossy(|line_num, line| {
                            process_matched_line(
                                line_num,
                                line,
                                rel_name,
                                files_only,
                                multi_query,
                                eff_per_file,
                                &per_query_matchers,
                                deadline,
                                &mut hit_deadline,
                                &mut file_hits,
                                &mut file_first_line,
                                &mut file_first_query,
                                &mut file_match_count,
                            )
                        }),
                    )
                } else {
                    match file.seek(SeekFrom::Start(0)) {
                        Ok(_) => searcher.search_reader(
                            &combined_matcher,
                            file,
                            Lossy(|line_num, line| {
                                process_matched_line(
                                    line_num,
                                    line,
                                    rel_name,
                                    files_only,
                                    multi_query,
                                    eff_per_file,
                                    &per_query_matchers,
                                    deadline,
                                    &mut hit_deadline,
                                    &mut file_hits,
                                    &mut file_first_line,
                                    &mut file_first_query,
                                    &mut file_match_count,
                                )
                            }),
                        ),
                        Err(e) => Err(e),
                    }
                };

                if files_only && file_match_count > 0 {
                    file_hits.push(SearchHit {
                        path: rel_name.clone(),
                        line: file_first_line,
                        text: String::new(),
                        query: file_first_query,
                        count: Some(file_match_count),
                    });
                }

                match scan_res {
                    Ok(()) => FileScanOutcome {
                        hits: file_hits,
                        bytes_read: actual_size,
                        counted: true,
                        hit_deadline,
                    },
                    Err(_) => FileScanOutcome {
                        hits: Vec::new(),
                        bytes_read: 0,
                        counted: false,
                        hit_deadline: false,
                    },
                }
            })
            .collect();

        for outcome in outcomes {
            if outcome.counted {
                visited += 1;
                read_bytes += outcome.bytes_read;
            }
            if !outcome.hits.is_empty() {
                let remaining = eff_max.saturating_sub(matches.len());
                if outcome.hits.len() >= remaining {
                    matches.extend(outcome.hits.into_iter().take(remaining));
                    truncated_reason = Some("max_matches".to_string());
                    break;
                }
                matches.extend(outcome.hits);
            }
            if outcome.hit_deadline {
                truncated_reason = Some("deadline".to_string());
                break;
            }
        }

        if truncated_reason.is_some() {
            break;
        }
    }

    Ok(SearchBatchReport {
        matches,
        visited,
        read_bytes,
        truncated_reason,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;
    use tempfile::TempDir;

    #[test]
    fn test_in_process_search_literal_regex_cyrillic_utf16_crlf_and_binary_probe() {
        let tmp = TempDir::new().unwrap();
        let f1 = tmp.path().join("alpha.cs");
        let f2 = tmp.path().join("cyrillic.txt");
        let f3 = tmp.path().join("utf16.txt");
        let f4 = tmp.path().join("binary.dat");
        let f5 = tmp.path().join("crlf.cs");
        let f6 = tmp.path().join("large_bin.custom");

        fs::write(&f1, "public class AlphaCar\n{\n    int speed = 42;\n    int SpeedMax = 99;\n}\n").unwrap();
        fs::write(&f2, "Привет, Автомастерская!\nВторая строка\n").unwrap();

        // UTF-16 LE with BOM
        let u16_text = "Header\nAlphaSpeed = 7\n";
        let mut u16_bytes = vec![0xFFu8, 0xFEu8];
        for cu in u16_text.encode_utf16() {
            u16_bytes.extend_from_slice(&cu.to_le_bytes());
        }
        fs::write(&f3, &u16_bytes).unwrap();
        // Token BEFORE NUL byte on line 1 must still be rejected as binary
        fs::write(&f4, b"AlphaSpeed\x00binary").unwrap();
        fs::write(&f5, b"// header\r\nint EndToken = 42;\r\n").unwrap();
        let mut big_bin = b"AlphaSpeed\x00".to_vec();
        big_bin.resize(200_000, b'C');
        fs::write(&f6, &big_bin).unwrap();

        let files = vec![
            (f1.to_string_lossy().to_string(), "alpha.cs".to_string(), 80),
            (f2.to_string_lossy().to_string(), "cyrillic.txt".to_string(), 60),
            (f3.to_string_lossy().to_string(), "utf16.txt".to_string(), u16_bytes.len() as u64),
            (f4.to_string_lossy().to_string(), "binary.dat".to_string(), 17),
            (f5.to_string_lossy().to_string(), "crlf.cs".to_string(), 32),
            (f6.to_string_lossy().to_string(), "large_bin.custom".to_string(), 200_000),
        ];

        // 1. Multi-query literal search (ignores both small and large NUL binary files, probes <= 8 KiB)
        let rep = search_files_core(
            &files,
            &["alphaspeed".to_string(), "автомастерская".to_string()],
            false,
            20,
            10,
            5.0,
            false,
        )
        .unwrap();
        assert_eq!(rep.visited, 6);
        assert_eq!(rep.truncated_reason, None);
        assert!(rep.read_bytes < 16_000, "read_bytes={}", rep.read_bytes);
        assert_eq!(rep.matches.len(), 2);
        assert_eq!(rep.matches[0].path, "cyrillic.txt");
        assert_eq!(rep.matches[0].line, 1);
        assert_eq!(rep.matches[0].query.as_deref(), Some("автомастерская"));
        assert_eq!(rep.matches[1].path, "utf16.txt");
        assert_eq!(rep.matches[1].line, 2);
        assert_eq!(rep.matches[1].query.as_deref(), Some("alphaspeed"));

        // 2. Regex search with max_per_file cap
        let rep_rx = search_files_core(
            &files,
            &[r"speed\w*\s*=\s*\d+".to_string()],
            true,
            10,
            1,
            5.0,
            false,
        )
        .unwrap();
        assert_eq!(rep_rx.matches.len(), 2); // 1 from alpha.cs (capped), 1 from utf16.txt
        assert_eq!(rep_rx.matches[0].path, "alpha.cs");
        assert_eq!(rep_rx.matches[0].line, 3);
        assert_eq!(rep_rx.matches[0].query, None);

        // 3. Regex '$' anchor matches CRLF line endings
        let rep_eol = search_files_core(
            &files,
            &[r"EndToken = 42;$".to_string()],
            true,
            10,
            10,
            5.0,
            false,
        )
        .unwrap();
        assert_eq!(rep_eol.matches.len(), 1);
        assert_eq!(rep_eol.matches[0].path, "crlf.cs");
        assert_eq!(rep_eol.matches[0].line, 2);

        // 4. Hard-linked file (nlink > 1) is skipped without counting as visited
        let outside = tmp.path().join("outside_link.cs");
        let linked = tmp.path().join("linked.cs");
        fs::write(&outside, "public class LinkedClass { int x = 1; }\n").unwrap();
        fs::hard_link(&outside, &linked).unwrap();
        let link_files = vec![(linked.to_string_lossy().to_string(), "linked.cs".to_string(), 40)];
        let rep_link = search_files_core(&link_files, &["LinkedClass".to_string()], false, 10, 10, 5.0, false).unwrap();
        assert_eq!(rep_link.visited, 0);
        assert!(rep_link.matches.is_empty());

        // 5. Native files_only counts all matches per file without snippet allocation
        let rep_fo = search_files_core(
            &files,
            &["speed".to_string()],
            false,
            10,
            1, // ignored for counting in files_only mode
            5.0,
            true,
        )
        .unwrap();
        assert_eq!(rep_fo.matches.len(), 2);
        assert_eq!(rep_fo.matches[0].path, "alpha.cs");
        assert_eq!(rep_fo.matches[0].line, 3);
        assert_eq!(rep_fo.matches[0].count, Some(2));
        assert!(rep_fo.matches[0].text.is_empty());
        assert_eq!(rep_fo.matches[1].path, "utf16.txt");
        assert_eq!(rep_fo.matches[1].line, 2);
        assert_eq!(rep_fo.matches[1].count, Some(1));

        // 6. Multi-query files_only counts all matching query hits per file
        let rep_fo_multi = search_files_core(
            &files,
            &["speed".to_string(), "AlphaCar".to_string()],
            false,
            10,
            1,
            5.0,
            true,
        )
        .unwrap();
        assert_eq!(rep_fo_multi.matches.len(), 2);
        assert_eq!(rep_fo_multi.matches[0].path, "alpha.cs");
        assert_eq!(rep_fo_multi.matches[0].line, 1);
        assert_eq!(rep_fo_multi.matches[0].count, Some(3));
        assert_eq!(rep_fo_multi.matches[0].query.as_deref(), Some("AlphaCar"));
    }

    #[test]
    fn test_non_utf8_bytes_do_not_drop_valid_matches() {
        let tmp = TempDir::new().unwrap();
        let mixed = tmp.path().join("cp1251_comment.cs");
        // Contains CP1251/Latin-1 bytes (0xA9 copyright, 0xCF 0xF0 invalid UTF-8) alongside valid ASCII code
        let mut raw = Vec::new();
        raw.extend_from_slice(b"// Copyright \xa9 2026 \xcf\xf0\xe8\xe2\xe5\xf2\n");
        raw.extend_from_slice(b"public class TurboEngine { int Speed = 10; } // \xa9 TurboEngine\n");
        raw.extend_from_slice(b"int SecondHit = TurboEngine;\n");
        fs::write(&mixed, &raw).unwrap();

        let files = vec![(mixed.to_string_lossy().to_string(), "cp1251_comment.cs".to_string(), raw.len() as u64)];
        let rep = search_files_core(&files, &["TurboEngine".to_string()], false, 10, 10, 5.0, false).unwrap();
        assert_eq!(rep.visited, 1);
        assert_eq!(rep.matches.len(), 2);
        assert_eq!(rep.matches[0].line, 2);
        assert_eq!(rep.matches[1].line, 3);
    }
}
