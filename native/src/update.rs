//! Fetch one official V3 release into an empty scratch directory. The running
//! Blender add-on is the only process allowed to activate the staged package.
use crate::Result;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::path::Path;
use std::time::Duration;
use ureq::tls::{RootCerts, TlsConfig, TlsProvider};

const REPO: &str = "kvatrix/cs2-asset-manager";
const MODULE: &str = "CS2_ASSET_MANAGER_FULL_V3";
const MAX_ZIP: u64 = 512 << 20;
const MAX_UNPACK: u64 = 1024 << 20;

fn version(text: &str) -> Option<[u32; 3]> {
    let mut parts = text.split('.');
    let result = [
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
        parts.next()?.parse().ok()?,
    ];
    (result[0] == 3 && parts.next().is_none()).then_some(result)
}

fn newest(releases: &[Value]) -> Option<([u32; 3], &Value)> {
    releases
        .iter()
        .filter(|r| r["draft"] == false)
        .filter_map(|r| {
            let tag = r["tag_name"].as_str()?.strip_prefix('v')?;
            Some((version(tag)?, r))
        })
        .max_by_key(|(v, _)| *v)
}

fn extract(file: File, directory: &Path) -> Result<()> {
    let mut archive = zip::ZipArchive::new(file)?;
    if archive.len() > 10000 {
        return Err("Too many files in update".into());
    }
    fs::create_dir(directory.join(MODULE))?;
    let mut remaining = MAX_UNPACK;
    for i in 0..archive.len() {
        let entry = archive.by_index(i)?;
        let name = entry.name()?;
        let path = entry.enclosed_name().ok_or("Invalid update path")?;
        if !path.starts_with(MODULE)
            || entry.is_symlink()
            || name.contains([':', '\\'])
            || name.split('/').any(|p| {
                p.ends_with(['.', ' '])
                    || p.eq_ignore_ascii_case("addon_prefs.json")
                    || p.eq_ignore_ascii_case("__pycache__")
            })
        {
            return Err("Unexpected file in update".into());
        }
        if entry.is_dir() {
            continue;
        }
        let size = entry.size();
        remaining = remaining.checked_sub(size).ok_or("Update too large")?;
        let dest = directory.join(path);
        fs::create_dir_all(dest.parent().ok_or("Missing directory")?)?;
        let mut out = File::create_new(dest)?;
        if io::copy(&mut entry.take(size + 1), &mut out)? != size {
            return Err("Damaged update file".into());
        }
    }
    for name in [
        "__init__.py",
        "cs2_viewmodel.py",
        "tools/cs2-assets.exe",
        "tools/Source2Viewer-CLI.exe",
        "tools/libSkiaSharp.dll",
        "tools/spirv-cross.dll",
        "vm_motion.dll",
        "vm_fx.dll",
    ] {
        if !directory.join(MODULE).join(name).is_file() {
            return Err(format!("Missing {name} in release ZIP").into());
        }
    }
    Ok(())
}

pub fn run(current: &str, directory: &Path) -> Result<()> {
    let installed = version(current).ok_or("Expected a V3 version")?;
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .user_agent("CS2-Asset-Manager-V3")
        .https_only(true)
        .timeout_connect(Some(Duration::from_secs(15)))
        .timeout_global(Some(Duration::from_secs(300)))
        .tls_config(
            TlsConfig::builder()
                .provider(TlsProvider::NativeTls)
                .root_certs(RootCerts::PlatformVerifier)
                .build(),
        )
        .build()
        .into();
    // /latest would skip prereleases and return the stable V2 branch.
    let url = format!("https://api.github.com/repos/{REPO}/releases?per_page=100");
    let mut response = agent.get(url).call()?;
    let releases: Vec<Value> =
        serde_json::from_reader(response.body_mut().as_reader().take(8 << 20))?;
    let (latest, release) = newest(&releases).ok_or("No published V3 release found")?;
    if latest <= installed {
        println!("{current}");
        return Ok(());
    }
    let [major, minor, patch] = latest;
    let tag = format!("{major}.{minor}.{patch}");
    let filename = format!("CS2_Asset_Manager_{tag}_Windows_x64.zip");
    let asset = release["assets"]
        .as_array()
        .and_then(|assets| {
            assets
                .iter()
                .find(|a| a["name"] == filename && a["state"] == "uploaded")
        })
        .ok_or("Windows x64 ZIP not available yet")?;
    let size = asset["size"]
        .as_u64()
        .filter(|s| (1..=MAX_ZIP).contains(s))
        .ok_or("Unexpected release size")?;
    let digest = asset["digest"]
        .as_str()
        .and_then(|v| v.strip_prefix("sha256:"))
        .filter(|d| d.len() == 64 && d.bytes().all(|c| c.is_ascii_hexdigit()))
        .ok_or("GitHub did not provide a SHA-256 digest")?;
    let url = format!("https://github.com/{REPO}/releases/download/v{tag}/{filename}");
    let mut response = agent.get(url).call()?;
    let mut stream = response.body_mut().as_reader().take(size + 1);
    let path = directory.join(format!("{size}.part"));
    let mut output = File::create_new(&path)?;
    let mut hash = Sha256::new();
    let mut buffer = vec![0; 128 * 1024];
    loop {
        let n = stream.read(&mut buffer)?;
        if n == 0 {
            break;
        }
        hash.update(&buffer[..n]);
        output.write_all(&buffer[..n])?;
    }
    drop(output);
    let file = File::open(path)?;
    if file.metadata()?.len() != size || format!("{:x}", hash.finalize()) != digest {
        return Err("Incomplete download or SHA-256 mismatch".into());
    }
    extract(file, directory)?;
    println!("{tag}");
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn select_numeric_v3_including_prereleases() {
        let releases = [
            json!({"tag_name":"v3.11.0", "draft":true}),
            json!({"tag_name":"v4.0.0", "draft":false}),
            json!({"tag_name":"v2.9.0", "draft":false}),
            json!({"tag_name":"v3.9.2", "draft":false}),
            json!({"tag_name":"v3.10.1", "draft":false,"prerelease":true}),
            json!({"tag_name":"v3.10.2-test", "draft":false}),
        ];
        assert_eq!(newest(&releases).unwrap().0, [3, 10, 1]);
        assert!(newest(&releases[..3]).is_none());
    }
}
