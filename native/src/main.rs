//! One cold import per process. Blender only sees completely published directories.
mod agent;
mod legacy;
mod update;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
#[cfg(windows)]
use std::os::windows::process::CommandExt;
use std::{
    collections::HashSet,
    env, fs, io,
    path::{Path, PathBuf},
    process::Command,
};

type Result<T> = std::result::Result<T, Box<dyn std::error::Error>>;

struct Scratch(PathBuf);
impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn export(input: &Path, source: &str, kind: &str, out: &Path) -> Result<()> {
    let exe = env::current_exe()?.with_file_name("Source2Viewer-CLI.exe");
    let mut cli = Command::new(exe);
    let stage = out.parent().unwrap();
    cli.current_dir(stage).arg("--input").arg(input);
    if kind == "legacy_agent" {
        cli.arg("--game")
            .arg(legacy::gameinfo(input, source, stage)?);
    } else {
        cli.args(["--vpk_filepath", source]);
    }
    cli.args([
        "--quiet",
        "--gltf_export_format",
        "gltf",
        "--gltf_textures_adapt",
        "--output",
    ])
    .arg(out);
    let meshes = match kind {
        "agent" | "legacy_agent" => "thirdperson_body,thirdperson_default_gloves,defusekit",
        "world_glove" => "worldmodel",
        "sleeve" => "firstperson_sleeves",
        "glove" if source.starts_with("agents/models/ctm_") => "firstperson_default_gloves_arms",
        "glove" => "viewmodel",
        "weapon" | "knife" => {
            cli.arg("--gltf_export_animations");
            ""
        }
        _ => return Err("Unknown model type".into()),
    };
    if !meshes.is_empty() {
        cli.args(["--gltf_mesh_list", meshes]);
    }
    #[cfg(windows)]
    cli.creation_flags(0x08000000);
    let output = cli
        .output()
        .map_err(|e| format!("Source 2 Viewer CLI: {e}"))?;
    if kind == "legacy_agent" {
        legacy::check_dependencies(&output.stderr)?;
    }
    if !output.status.success() || !out.is_file() {
        let err = String::from_utf8_lossy(&output.stderr);
        let detail = err
            .lines()
            .last()
            .unwrap_or("Check the installed CS2 files or use Local");
        return Err(format!("Cannot export {source}: {detail}").into());
    }
    Ok(())
}

// New VRF exports glTF directly in metres. The existing Blender character
// constraints and pose library expect Source inches under a rotated root.
fn source_basis(doc: &mut Value, bin: &mut [u8]) -> Result<()> {
    const INCH: f64 = 0.0254;
    for node in doc["nodes"].as_array_mut().ok_or("Missing nodes")? {
        for key in ["translation", "rotation", "scale"] {
            if let Some(v) = node.get_mut(key).and_then(Value::as_array_mut) {
                v[..3].rotate_right(1);
                if key == "translation" {
                    for x in v {
                        *x = json!(x.as_f64().ok_or("Bad translation")? / INCH);
                    }
                }
            }
        }
        if node.get("mesh").is_none() {
            node["name"] = json!(node["name"].as_str().unwrap_or("").to_ascii_lowercase());
        }
    }
    doc["nodes"][0]["matrix"] = json!([0, 0, INCH, 0, INCH, 0, 0, 0, 0, INCH, 0, 0, 0, 0, 0, 1]);
    let mut indices = HashSet::new();
    for mesh in doc["meshes"].as_array().ok_or("Missing meshes")? {
        for prim in mesh["primitives"].as_array().ok_or("Missing primitives")? {
            for key in ["POSITION", "NORMAL", "TANGENT"] {
                if let Some(index) = prim["attributes"][key].as_u64() {
                    indices.insert((index as usize, key));
                }
            }
        }
    }
    for skin in doc["skins"].as_array().ok_or("Missing skeleton")? {
        indices.insert((
            skin["inverseBindMatrices"]
                .as_u64()
                .ok_or("Missing bind matrices")? as usize,
            "BIND",
        ));
    }
    for (index, key) in indices {
        let a = &doc["accessors"][index];
        let view = &doc["bufferViews"][a["bufferView"].as_u64().ok_or("No buffer view")? as usize];
        if a["componentType"] != 5126 || view["buffer"] != 0 {
            return Err("Unsupported V3 vertex layout".into());
        }
        let width = match key {
            "BIND" => 16,
            "TANGENT" => 4,
            _ => 3,
        };
        let start = (view["byteOffset"].as_u64().unwrap_or(0)
            + a["byteOffset"].as_u64().unwrap_or(0)) as usize;
        let stride = view["byteStride"].as_u64().unwrap_or(4 * width) as usize;
        for i in 0..a["count"].as_u64().ok_or("Missing count")? as usize {
            let pos = start + i * stride;
            let row = bin
                .get_mut(pos..pos + width as usize * 4)
                .ok_or("Short glTF buffer")?;
            let mut x = [0f32; 16];
            for (dst, bytes) in x.iter_mut().zip(row.as_chunks::<4>().0) {
                *dst = f32::from_le_bytes(*bytes);
            }
            let order = [2, 0, 1, 3];
            for (j, bytes) in row.as_chunks_mut::<4>().0.iter_mut().enumerate() {
                let mut n = if width == 16 {
                    x[4 * order[j / 4] + order[j % 4]]
                } else {
                    x[order[j]]
                };
                if key == "POSITION" || (key == "BIND" && (12..15).contains(&j)) {
                    n /= INCH as f32;
                }
                bytes.copy_from_slice(&n.to_le_bytes());
            }
        }
        if key == "POSITION" {
            for bound in ["min", "max"] {
                if let Some(v) = doc["accessors"][index][bound].as_array_mut() {
                    v.rotate_right(1);
                    for x in v {
                        *x = json!(x.as_f64().ok_or("Bad bounds")? / INCH);
                    }
                }
            }
        }
    }
    Ok(())
}

fn single_file(dir: &Path, uri: &Value) -> Result<PathBuf> {
    let name = uri.as_str().ok_or("Missing glTF file")?;
    if Path::new(name).file_name().and_then(|s| s.to_str()) != Some(name) {
        return Err("Expected a flat glTF export".into());
    }
    Ok(dir.join(name))
}

fn run() -> Result<()> {
    let args: Vec<_> = env::args().skip(1).collect();
    if let [op, version, directory] = &args[..] {
        if op == "--update" {
            return update::run(version, Path::new(directory));
        }
    }
    let [input, source, kind, dest, file] = &args[..] else {
        return Err("Expected input, source, kind, cache entry and filename".into());
    };
    let dest = Path::new(dest);
    let root = dest.parent().ok_or("No cache root")?;
    fs::create_dir_all(root)?;
    let stage = root.join(format!(
        ".staging-{}-{}",
        std::process::id(),
        std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos()
    ));
    fs::create_dir(&stage)?;
    let _guard = Scratch(stage.clone());
    let out = single_file(&stage, &json!(file))?;
    export(Path::new(input), source, kind, &out)?;
    let mut doc: Value = serde_json::from_slice(&fs::read(&out)?)?;
    if doc["skins"].as_array().is_none_or(Vec::is_empty)
        || doc["meshes"].as_array().is_none_or(Vec::is_empty)
    {
        return Err(format!("No rigged mesh for {source}").into());
    }
    let buf = single_file(&stage, &doc["buffers"][0]["uri"])?;
    if fs::metadata(&buf)?.len()
        != doc["buffers"][0]["byteLength"]
            .as_u64()
            .ok_or("Missing size")?
    {
        return Err("Incomplete model data".into());
    }
    let is_agent = matches!(kind.as_str(), "agent" | "legacy_agent");
    if is_agent || kind == "world_glove" {
        let mut bytes = fs::read(&buf)?;
        source_basis(&mut doc, &mut bytes)?;
        if is_agent {
            agent::rebind(&mut doc, &mut bytes)?;
        }
        fs::write(&buf, bytes)?;
    }
    doc["nodes"][0]["name"] = json!(source);
    let mats = doc["materials"]
        .as_array()
        .ok_or("Missing materials")?
        .clone();
    for mesh in doc["meshes"].as_array_mut().unwrap() {
        let prims = mesh["primitives"]
            .as_array_mut()
            .ok_or("No model geometry")?;
        // Blender 5.0 may iterate private attributes in a different order
        // across launches and combine scalar channels with four-channel masks.
        // Keep the standard glTF UV/color channels and the single color mask.
        for prim in prims.iter_mut() {
            if kind == "legacy_agent" {
                legacy::check_material(prim, &mats)?;
            }
            prim["attributes"]
                .as_object_mut()
                .ok_or("Missing vertex data")?
                .retain(|key, _| !key.starts_with('_') || key == "_COLOR_1");
        }
        prims.retain(|p| {
            let name = mats[p["material"].as_u64().unwrap_or(0) as usize]["name"]
                .as_str()
                .unwrap_or("");
            name != "sticker_gaps"
        });
        if prims.is_empty() {
            return Err("Missing matching mesh material".into());
        }
    }
    let mut checks = vec![];
    // Independent exports frequently share images. Publish each texture once
    // by content, even across game updates. Never edit a referenced image.
    let pool = root.parent().ok_or("No cache directory")?.join("textures");
    fs::create_dir_all(&pool)?;
    for img in doc["images"].as_array_mut().ok_or("Missing textures")? {
        let f = single_file(&stage, &img["uri"])?;
        let data = fs::read(&f)?;
        if data.is_empty() {
            return Err("Empty texture".into());
        }
        let hash = format!("{:x}", Sha256::digest(&data));
        let name = format!(
            "{}.{}",
            &hash[..32],
            f.extension().and_then(|x| x.to_str()).unwrap_or("png")
        );
        let target = pool.join(&name);
        if !target.is_file() {
            match fs::hard_link(&f, &target) {
                Ok(()) => {}
                Err(e) if e.kind() == io::ErrorKind::AlreadyExists => {}
                Err(_) => {
                    if let Err(e) = fs::rename(&f, &target) {
                        if !target.is_file() {
                            return Err(e.into());
                        }
                    }
                }
            }
        }
        if fs::metadata(&target)?.len() != data.len() as u64 {
            fs::rename(&f, &target)?;
        }
        img["uri"] = json!(format!("../../textures/{name}"));
        checks.push(json!([img["uri"], data.len()]));
    }
    fs::write(&out, serde_json::to_vec(&doc)?)?;
    for entry in fs::read_dir(&stage)? {
        let p = entry?.path();
        if p != out && p != buf && p.is_file() {
            fs::remove_file(p)?;
        }
    }
    for f in [&out, &buf] {
        checks.push(json!([
            f.file_name().unwrap().to_str(),
            fs::metadata(f)?.len()
        ]));
    }
    fs::write(stage.join("ready.json"), serde_json::to_vec(&checks)?)?;
    // Concurrent Blender instances may finish the same job. Reuse a winner.
    if let Err(e) = fs::rename(&stage, dest) {
        if !dest.join("ready.json").is_file() {
            return Err(e.into());
        }
    }
    Ok(())
}

fn main() {
    if let Err(e) = run() {
        eprintln!("{e}");
        std::process::exit(1);
    }
}
