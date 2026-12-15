//! Deterministic, stylized animation geometry for the Blender shot editor.
//! Each element is a tapered bipyramid with start and end shape-key positions.
use std::f32::consts::TAU;

type V = [f32; 3];
fn add(a: V, b: V) -> V {
    std::array::from_fn(|i| a[i] + b[i])
}
fn mul(a: V, k: f32) -> V {
    a.map(|v| v * k)
}
fn cross([x, y, z]: V, [a, b, c]: V) -> V {
    [y * c - z * b, z * a - x * c, x * b - y * a]
}
fn unit(v: V) -> V {
    mul(
        v,
        v.iter()
            .map(|x| x * x)
            .sum::<f32>()
            .sqrt()
            .max(1e-8)
            .recip(),
    )
}

struct Rng(u32);
impl Rng {
    fn next(&mut self) -> f32 {
        self.0 = self.0.wrapping_mul(1664525).wrapping_add(1013904223);
        (self.0 >> 8) as f32 / 16777216.
    }
    fn direction(&mut self, bias: f32) -> V {
        let a = TAU * self.next();
        unit([a.cos(), a.sin(), self.next() * 1.8 - 0.8 + bias])
    }
}

#[repr(C)]
pub struct Element {
    start: [V; 6],
    end: [V; 6],
    material: u32,
}

fn shape(center: V, axis: V, back: f32, front: f32, width: f32) -> [V; 6] {
    let ref_axis = if axis[2].abs() > 0.9 {
        [1., 0., 0.]
    } else {
        [0., 0., 1.]
    };
    let u = mul(unit(cross(axis, ref_axis)), width);
    let v = cross(axis, u);
    [
        mul(axis, -back),
        mul(axis, front),
        u,
        v,
        mul(u, -1.),
        mul(v, -1.),
    ]
    .map(|p| add(center, p))
}

fn geometry(kind: u32, seed: u32) -> Vec<Element> {
    let mut rng = Rng(seed.wrapping_mul(2654435761));
    let mut out = Vec::new();
    let mut fixed = |start, material| {
        out.push(Element {
            start,
            end: start,
            material,
        })
    };
    match kind {
        0 => {
            // Local Y follows the artist's guide. Use a white core, amber
            // petals, a translucent outer layer and a few separate flecks.
            let y = [0., 1., 0.];
            fixed(shape([0., 0.022, 0.], y, 0.034, 0.11, 0.027), 0);
            for i in 0..46 {
                let angle = (i as f32 + rng.next() * 0.72) * TAU / 9.;
                let dir = unit([angle.cos(), 0.25 + rng.next() * 1.55, angle.sin()]);
                let size = rng.next();
                if i < 9 {
                    fixed(
                        shape(
                            mul(dir, 0.019),
                            dir,
                            0.023,
                            0.034 + size * 0.066,
                            0.007 + size * 0.006,
                        ),
                        1,
                    );
                    fixed(
                        shape(mul(dir, 0.014), dir, 0.015, 0.028 + size * 0.032, 0.006),
                        0,
                    );
                } else if i < 29 {
                    let center = mul(dir, 0.025 + rng.next() * 0.032);
                    let mut petal = shape(
                        center,
                        dir,
                        0.036,
                        0.025 + size * 0.042,
                        0.009 + size * 0.018,
                    );
                    for point in &mut petal {
                        *point = add(*point, mul(rng.direction(0.), 0.009));
                    }
                    fixed(petal, 2);
                } else {
                    fixed(
                        shape(
                            mul(dir, 0.044 + size * 0.085),
                            dir,
                            0.004,
                            0.002 + size * 0.009,
                            0.0009,
                        ),
                        0,
                    );
                }
            }
        }
        1 => {
            for (mat, width) in [(0, 0.0022), (2, 0.006)] {
                let segment = |a: f32, b: f32| {
                    shape(
                        [0., a + (b - a) * 0.22, 0.],
                        [0., 1., 0.],
                        (b - a) * 0.22,
                        (b - a) * 0.78,
                        width,
                    )
                };
                out.push(Element {
                    start: segment(0., 1.),
                    end: segment(0.82, 1.),
                    material: mat,
                });
            }
        }
        2..=4 => {
            // Local +Z points away from the picked surface. Each shard
            // expands at its own rate and shrinks to a point as it expires.
            for i in 0..48 {
                let mut dir = rng.direction(0.84);
                dir[2] += rng.next() * 1.8;
                dir = unit(dir);
                let k = rng.next();
                let (mat, dist, length, radius) = match kind {
                    2 => (
                        if i % 3 == 0 { 0 } else { 1 },
                        0.18 + k * 0.65,
                        0.015 + k * 0.052,
                        0.0025 + k * 0.0035,
                    ),
                    3 => (
                        if i % 3 == 0 { 3 } else { 4 },
                        0.07 + k * 0.34,
                        0.012 + k * 0.011,
                        0.008 + k * 0.010,
                    ),
                    _ => (
                        if i % 4 == 0 { 5 } else { 6 },
                        0.08 + k * 0.54,
                        0.012 + k * 0.043,
                        0.004 + rng.next().powi(2) * 0.022,
                    ),
                };
                let center = mul(dir, dist * (0.07 + 0.12 * rng.next()));
                let start = shape(center, dir, length * 0.48, length, radius);
                let end = [mul(dir, dist); 6];
                out.push(Element {
                    start,
                    end,
                    material: mat,
                });
            }
        }
        _ => {}
    }
    out
}

/// # Safety
/// `dst` must point to `capacity` writable Elements, or be null for a size query.
#[no_mangle]
pub unsafe extern "C" fn vm_fx_geometry(
    kind: u32,
    seed: u32,
    dst: *mut Element,
    capacity: usize,
) -> usize {
    let items = geometry(kind, seed);
    if !dst.is_null() && capacity >= items.len() {
        std::ptr::copy_nonoverlapping(items.as_ptr(), dst, items.len());
    }
    items.len()
}
