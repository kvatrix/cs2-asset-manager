//! Adapt modern world skeletons to the bind frames used by Complete IK and
//! the animation retargeter. Mesh vertices are already in Source model space.
use crate::Result;
use glam::{Mat4, Quat, Vec3};
use serde_json::{json, Value};
use std::collections::BTreeMap;

const BIND: &str = include_str!("../../CS2_ASSET_MANAGER_FULL_V3/agent_bind.json");

// Missing control joints affect Blender's TEMPERANCE axes even when no
// vertices are weighted to them. Keep the existing JOINTS_n indices intact.
const HELPERS: &[(&str, &str)] = &[
    ("chesthier_offset", "spine_2"),
    ("weaponhier_jnt", "chesthier_offset"),
    ("weaponhier_r_iktarget", "weaponhier_jnt"),
    ("weaponhier_l_iktarget", "weaponhier_r_iktarget"),
    ("pectaim_l", "spine_2"),
    ("pectaim_r", "spine_2"),
    ("pecttrans_l", "pectaim_l"),
    ("pecttrans_r", "pectaim_r"),
    ("pect_l_ptbase", "spine_2"),
    ("pect_r_ptbase", "spine_2"),
    ("pect_l_aimup", "spine_3"),
    ("pect_r_aimup", "spine_3"),
    ("pect_l_aimat", "arm_upper_l"),
    ("pect_r_aimat", "arm_upper_r"),
    ("weapon_hand_l", "hand_l"),
    ("weapon_hand_r", "hand_r"),
    ("leg_l_offset", "root_motion"),
    ("leg_r_offset", "root_motion"),
    ("leg_l_iktarget", "leg_l_offset"),
    ("leg_r_iktarget", "leg_r_offset"),
];

pub fn rebind(doc: &mut Value, bin: &mut Vec<u8>) -> Result<()> {
    let bind: BTreeMap<String, [f32; 7]> = serde_json::from_str(BIND)?;
    let nodes = doc["nodes"].as_array().ok_or("Missing nodes")?;
    let mut ids = BTreeMap::new();
    let mut parent = vec![0; nodes.len()];
    for (i, node) in nodes.iter().enumerate() {
        if let Some(children) = node["children"].as_array() {
            for child in children {
                let id = child.as_u64().ok_or("Bad child")? as usize;
                *parent.get_mut(id).ok_or("Bad child index")? = i;
            }
        }
        if i != 0 && node.get("mesh").is_none() {
            ids.insert(node["name"].as_str().ok_or("Unnamed joint")?.to_owned(), i);
        }
    }
    // Root_CTRL copies world scale as well as rotation. The pelvis must be
    // its sibling, otherwise every descendant inherits the 1/0.0254 factor.
    let pelvis = *ids.get("pelvis").ok_or("Missing agent pelvis")?;
    let root = *ids.get("root_motion").ok_or("Missing motion root")?;
    parent[pelvis] = 0;
    parent[root] = 0;
    if let Some(&pivot) = ids.get("wpnpivot") {
        parent[pivot] = 0;
    }

    // Preserve the model-specific bind frames of pouches, straps, etc.
    // VRF writes a flat MAT4 accessor for each skin in the same model space.
    let mut world = vec![Mat4::IDENTITY; nodes.len()];
    for skin in doc["skins"].as_array().ok_or("Missing agent skins")? {
        let index = skin["inverseBindMatrices"].as_u64().ok_or("No bind data")? as usize;
        let a = &doc["accessors"][index];
        let view = &doc["bufferViews"][a["bufferView"].as_u64().ok_or("No bind view")? as usize];
        let start = (view["byteOffset"].as_u64().unwrap_or(0)
            + a["byteOffset"].as_u64().unwrap_or(0)) as usize;
        let stride = view["byteStride"].as_u64().unwrap_or(64) as usize;
        for (i, id) in skin["joints"]
            .as_array()
            .ok_or("No joints")?
            .iter()
            .enumerate()
        {
            let pos = start + i * stride;
            let data = bin.get(pos..pos + 64).ok_or("Short bind buffer")?;
            let cols = std::array::from_fn(|k| f32::from_le_bytes(data.as_chunks::<4>().0[k]));
            let joint = id.as_u64().ok_or("Bad joint")? as usize;
            *world.get_mut(joint).ok_or("Invalid joint")? = Mat4::from_cols_array(&cols).inverse();
        }
    }
    let mut joints = Vec::new();
    let nodes = doc["nodes"].as_array_mut().unwrap();
    for &(name, anchor) in HELPERS {
        if !ids.contains_key(name) {
            let id = nodes.len();
            ids.insert(name.to_owned(), id);
            parent.push(*ids.get(anchor).ok_or("Missing helper parent")?);
            nodes.push(json!({"name":name}));
            world.push(Mat4::IDENTITY);
            joints.push(id);
        }
    }
    let legacy_axes = Mat4::from_quat(Quat::from_xyzw(0.5, 0.5, 0.5, 0.5));
    for (name, &id) in &ids {
        // The shared animation bind is based on Phoenix. Eye centres and
        // accessory anchors must stay on the selected agent's own mesh.
        if name.starts_with("eyeball_") || name.starts_with("jiggle_") || !bind.contains_key(name) {
            world[id] *= legacy_axes;
        } else if let Some(&[x, y, z, i, j, k, w]) = bind.get(name) {
            world[id] = Mat4::from_rotation_translation(
                Quat::from_xyzw(i, j, k, w).normalize(),
                Vec3::new(x, y, z),
            );
        }
    }
    let mut children = vec![Vec::new(); nodes.len()];
    for (id, node) in nodes.iter_mut().enumerate().skip(1) {
        if node.get("mesh").is_some() {
            continue;
        }
        let p = parent[id];
        children[p].push(id);
        let local = world[p].inverse() * world[id];
        if !local.is_finite() {
            return Err("Singular agent bind matrix".into());
        }
        let (_, r, t) = local.to_scale_rotation_translation();
        *node = json!({"name":node["name"], "rotation":r.normalize().to_array(), "translation":t.to_array()});
    }
    for (node, list) in nodes.iter_mut().zip(children) {
        if !list.is_empty() {
            node["children"] = json!(list);
        }
    }
    // Use the very same frames for skinning and the rest pose. Append new
    // buffers rather than shifting any vertex, index or morph target data.
    for s in 0..doc["skins"].as_array().unwrap().len() {
        let skin = &mut doc["skins"][s];
        skin.as_object_mut().unwrap().remove("skeleton");
        let bones = skin["joints"].as_array_mut().unwrap();
        bones.extend(joints.iter().map(|id| json!(id)));
        let count = bones.len();
        bin.resize(bin.len().next_multiple_of(4), 0);
        let offset = bin.len();
        for id in bones {
            for f in world[id.as_u64().unwrap() as usize]
                .inverse()
                .to_cols_array()
            {
                bin.extend_from_slice(&f.to_le_bytes());
            }
        }
        let views = doc["bufferViews"].as_array_mut().unwrap();
        let view = views.len();
        views.push(json!({"buffer":0, "byteOffset":offset, "byteLength":count*64}));
        let accessors = doc["accessors"].as_array_mut().unwrap();
        let index = accessors.len();
        accessors.push(json!({"bufferView":view,"type":"MAT4","componentType":5126,"count":count}));
        doc["skins"][s]["inverseBindMatrices"] = json!(index);
    }
    doc["buffers"][0]["byteLength"] = json!(bin.len());
    Ok(())
}
