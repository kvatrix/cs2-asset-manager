//! Loose models reference materials relative to a content root. Supply VRF
//! with a private search path for this export; never write into that root.
use crate::Result;
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};

#[cfg(windows)]
fn steam_root() -> Option<PathBuf> {
    use windows_sys::core::w;
    use windows_sys::Win32::System::Registry::{RegGetValueW, HKEY_CURRENT_USER, RRF_RT_REG_SZ};

    let mut path = [0u16; 1024];
    let mut bytes = std::mem::size_of_val(&path) as u32;
    // SAFETY: both names are nul-terminated; bytes is the capacity of path in bytes.
    let status = unsafe {
        RegGetValueW(
            HKEY_CURRENT_USER,
            w!(r"Software\Valve\Steam"),
            w!("SteamPath"),
            RRF_RT_REG_SZ,
            std::ptr::null_mut(),
            path.as_mut_ptr().cast(),
            &mut bytes,
        )
    };
    if status != 0 {
        return None;
    }
    let end = path.iter().position(|&c| c == 0)?;
    Some(PathBuf::from(String::from_utf16(&path[..end]).ok()?))
}

#[cfg(not(windows))]
fn steam_root() -> Option<PathBuf> {
    None
}

fn game_root(steam: PathBuf) -> Option<PathBuf> {
    let libraries =
        fs::read_to_string(steam.join("steamapps/libraryfolders.vdf")).unwrap_or_default();
    let paths = libraries.lines().filter_map(|line| {
        let value = line.trim().strip_prefix("\"path\"")?.trim();
        Some(PathBuf::from(
            value
                .strip_prefix('"')?
                .strip_suffix('"')?
                .replace("\\\\", "\\"),
        ))
    });
    std::iter::once(steam)
        .chain(paths)
        .filter(|path| path.is_absolute())
        .map(|path| path.join("steamapps/common/Counter-Strike Global Offensive/game"))
        .find(|path| path.join("csgo/pak01_dir.vpk").is_file())
}

pub fn gameinfo(input: &Path, source: &str, stage: &Path) -> Result<PathBuf> {
    let id = input
        .file_stem()
        .and_then(|s| s.to_str())
        .ok_or("Missing agent ID")?;
    if !input.is_absolute()
        || !input.is_file()
        || source != format!("cycles/legacy/{id}/{id}.vmdl_c")
        || !input.ends_with(source)
    {
        return Err("Expected a matching loose legacy agent file".into());
    }
    let root = input.ancestors().nth(4).ok_or("No legacy content root")?;
    let mut paths = vec![root.to_owned()];
    // The local archive includes the character textures. When available, use
    // the game's shaders for accurate packed roughness and occlusion channels.
    if let Some(game) = steam_root().and_then(game_root) {
        paths.extend([game.join("csgo"), game.join("core")]);
    }
    let mut text = String::from(
        "GameInfo\n{\n game Local\n FileSystem\n {\n SteamAppId 730\n SearchPaths\n {\n",
    );
    for path in paths {
        let path = path.to_str().ok_or("Invalid game path")?.replace('\\', "/");
        if path.contains(['"', '\r', '\n']) {
            return Err("Invalid game path".into());
        }
        text.push_str(&format!(" Game \"{path}\"\n"));
    }
    text.push_str(" }\n }\n}\n");
    let file = stage.join("gameinfo.gi");
    fs::write(&file, text)?;
    Ok(file)
}

// VRF can exit successfully after silently dropping, for example, an
// emissive map. Ignore unrelated diagnostics about shaders and physics.
pub fn check_dependencies(stderr: &[u8]) -> Result<()> {
    for line in String::from_utf8_lossy(stderr).lines() {
        if let Some(path) = line
            .strip_prefix("Failed to load \"cycles/legacy/")
            .and_then(|s| s.strip_suffix('"'))
        {
            return Err(format!("Missing legacy agent resource: {path}").into());
        }
    }
    Ok(())
}

pub fn check_material(prim: &Value, materials: &[Value]) -> Result<()> {
    let mat = prim["material"]
        .as_u64()
        .and_then(|i| materials.get(i as usize))
        .ok_or("Unresolved legacy agent material")?;
    if !mat["pbrMetallicRoughness"]["baseColorTexture"]["index"].is_u64()
        || !mat["normalTexture"]["index"].is_u64()
        || !mat["pbrMetallicRoughness"]["metallicRoughnessTexture"]["index"].is_u64()
    {
        return Err(format!("Missing legacy agent textures for {}", mat["name"]).into());
    }
    Ok(())
}
