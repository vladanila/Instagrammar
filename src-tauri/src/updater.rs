//! PyPI version checker and PEP 440-aware version comparison for `instaloader`.

use serde::{Deserialize, Serialize};
use std::time::Duration;

const PYPI_INSTALOADER_URL: &str = "https://pypi.org/pypi/instaloader/json";

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct InstaloaderStatusEvent {
    pub state: String, // "checking" | "updating" | "up_to_date" | "updated" | "offline" | "error"
    pub installed: Option<String>,
    pub latest: Option<String>,
    pub message: String,
}

#[derive(Debug, Deserialize)]
struct PypiResponse {
    info: PypiInfo,
}

#[derive(Debug, Deserialize)]
struct PypiInfo {
    version: String,
}

/// Parse a PEP 440-style version into comparable numeric segments and pre/post-release tag.
///
/// Examples:
/// - "4.16" -> ([4, 16], 4, 0)
/// - "4.17.1" -> ([4, 17, 1], 4, 0)
/// - "4.17rc1" -> ([4, 17], 3, 1)
/// - "4.17.post1" -> ([4, 17], 5, 1)
pub fn parse_version_key(raw: &str) -> (Vec<u64>, u8, u64) {
    let trimmed = raw.trim().trim_start_matches('v');
    let mut main_nums: Vec<u64> = Vec::new();
    let mut pre_rank: u8 = 4; // 0=dev, 1=a, 2=b, 3=rc, 4=final, 5=post
    let mut pre_num: u64 = 0;

    let mut split_idx = trimmed.len();
    for (idx, ch) in trimmed.char_indices() {
        if !ch.is_ascii_digit() && ch != '.' {
            split_idx = idx;
            break;
        }
    }

    let (numeric_part, suffix) = trimmed.split_at(split_idx);
    for seg in numeric_part.split('.').filter(|s| !s.is_empty()) {
        if let Ok(val) = seg.parse::<u64>() {
            main_nums.push(val);
        }
    }
    while main_nums.last() == Some(&0) && main_nums.len() > 1 {
        main_nums.pop();
    }

    let suffix_lower = suffix.to_ascii_lowercase();
    if !suffix_lower.is_empty() {
        if let Some(rest) = suffix_lower.strip_prefix("post") {
            pre_rank = 5;
            pre_num = rest.trim_start_matches('.').parse::<u64>().unwrap_or(0);
        } else if let Some(rest) = suffix_lower.strip_prefix("rc") {
            pre_rank = 3;
            pre_num = rest.trim_start_matches('.').parse::<u64>().unwrap_or(0);
        } else if let Some(rest) = suffix_lower.strip_prefix('b') {
            pre_rank = 2;
            pre_num = rest.trim_start_matches('.').parse::<u64>().unwrap_or(0);
        } else if let Some(rest) = suffix_lower.strip_prefix('a') {
            pre_rank = 1;
            pre_num = rest.trim_start_matches('.').parse::<u64>().unwrap_or(0);
        } else if let Some(rest) = suffix_lower.strip_prefix("dev") {
            pre_rank = 0;
            pre_num = rest.trim_start_matches('.').parse::<u64>().unwrap_or(0);
        }
    }

    (main_nums, pre_rank, pre_num)
}

/// Return true if `latest` is strictly newer than `installed`.
pub fn is_newer_version(installed: &str, latest: &str) -> bool {
    let (mut a_nums, a_pre, a_pnum) = parse_version_key(installed);
    let (mut b_nums, b_pre, b_pnum) = parse_version_key(latest);

    let max_len = a_nums.len().max(b_nums.len());
    a_nums.resize(max_len, 0);
    b_nums.resize(max_len, 0);

    (b_nums, b_pre, b_pnum) > (a_nums, a_pre, a_pnum)
}

/// Query PyPI JSON API for the latest released `instaloader` version.
pub async fn fetch_latest_instaloader_version() -> Result<String, String> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(6))
        .user_agent("Instagrammar-Desktop/1.0")
        .build()
        .map_err(|e| format!("Failed to initialize HTTP client: {e}"))?;

    let resp = client
        .get(PYPI_INSTALOADER_URL)
        .send()
        .await
        .map_err(|e| format!("Could not reach PyPI: {e}"))?;

    if !resp.status().is_success() {
        return Err(format!("PyPI returned HTTP {}", resp.status()));
    }

    let parsed: PypiResponse = resp
        .json()
        .await
        .map_err(|e| format!("Invalid PyPI JSON response: {e}"))?;

    let ver = parsed.info.version.trim().to_string();
    if ver.is_empty() {
        return Err("PyPI returned an empty version string.".to_string());
    }
    Ok(ver)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_version_comparisons() {
        assert!(is_newer_version("4.16", "4.17"));
        assert!(is_newer_version("4.16", "4.16.1"));
        assert!(is_newer_version("4.16.9", "4.17.0"));
        assert!(is_newer_version("4.17.dev1", "4.17a1"));
        assert!(is_newer_version("4.17rc1", "4.17"));
        assert!(is_newer_version("4.17", "4.17.post1"));
        assert!(!is_newer_version("4.16", "4.16"));
        assert!(!is_newer_version("4.16.0", "4.16"));
        assert!(!is_newer_version("4.17", "4.16.9"));
        assert!(!is_newer_version("4.17", "4.17rc1"));
        assert!(!is_newer_version("4.17.post1", "4.17"));
    }
}
