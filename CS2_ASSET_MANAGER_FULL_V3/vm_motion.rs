//! Stateless camera-relative rig motion. Distances in metres, angles in radians.
use std::f64::consts::TAU;
use std::slice;

type Vec3 = [f64; 3];
type Quat = [f64; 4];

fn dot(a: Vec3, b: Vec3) -> f64 {
    a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
}

fn orientation(frame: &[f64]) -> Option<Quat> {
    let q = [frame[3], frame[4], frame[5], frame[6]];
    let norm = q.iter().map(|x| x * x).sum::<f64>().sqrt();
    (norm.is_finite() && norm > 1e-10).then(|| q.map(|x| x / norm))
}

// Columns of the Blender camera-to-world rotation: right, up, back.
fn axes([w, x, y, z]: Quat) -> [Vec3; 3] {
    [
        [
            1.0 - 2.0 * (y * y + z * z),
            2.0 * (x * y + w * z),
            2.0 * (x * z - w * y),
        ],
        [
            2.0 * (x * y - w * z),
            1.0 - 2.0 * (x * x + z * z),
            2.0 * (y * z + w * x),
        ],
        [
            2.0 * (x * z + w * y),
            2.0 * (y * z - w * x),
            1.0 - 2.0 * (x * x + y * y),
        ],
    ]
}

// Shortest rotation vector of conjugate(older) * newer, including across q/-q.
fn rotation([w, x, y, z]: Quat, [a, b, c, d]: Quat) -> Vec3 {
    let real = w * a + x * b + y * c + z * d;
    let v = [
        (w * b - x * a) + (z * c - y * d),
        (w * c - y * a) + (x * d - z * b),
        (w * d - z * a) + (y * b - x * c),
    ];
    let len = dot(v, v).sqrt();
    if len < 1e-12 {
        return [0.0; 3];
    }
    let scale = 2.0 * len.atan2(real.abs()).copysign(real) / len;
    v.map(|x| x * scale)
}

fn smooth(x: f64) -> f64 {
    let t = x.clamp(0.0, 1.0);
    t * t * (3.0 - 2.0 * t)
}

fn soft(x: f64, limit: f64) -> f64 {
    limit * (x / limit).tanh()
}

// Integral of a compact bell kernel. Differences at interval boundaries give
// exact weights for piecewise constant velocities, even at non-integer FPS.
fn weight(age: f64, dt: f64, width: f64) -> f64 {
    smooth((age + dt) / width) - smooth(age / width)
}

// Step response to vertical braking: compression followed by a smaller rebound.
fn impact(age: f64) -> f64 {
    smooth(age / 0.085) - 1.24 * smooth((age - 0.085) / 0.14) + 0.24 * smooth((age - 0.225) / 0.17)
}

#[derive(Default)]
struct Motion {
    speed: f64,
    strafe: f64,
    change: Vec3,
    turn: Vec3,
    lift: f64,
    landing: f64,
}

fn history(frames: &[[f64; 7]], dt: f64) -> Option<Motion> {
    let mut m = Motion::default();
    let mut newer = frames.last()?;
    let mut q = orientation(newer)?;
    let basis = axes(q);
    for (i, older) in frames.iter().rev().skip(1).enumerate() {
        let age = i as f64 * dt;
        if age >= 0.395 {
            break;
        }
        let old_q = orientation(older)?;
        let delta = std::array::from_fn(|j| newer[j] - older[j]);
        let turn = rotation(old_q, q);
        // A cut discards the crossing interval and everything before it.
        if dot(delta, delta).sqrt() > (18.0 * dt).clamp(0.10, 1.25)
            || dot(turn, turn).sqrt() > (14.0 * dt).clamp(0.14, 1.25)
        {
            break;
        }

        let v = delta.map(|x| x / dt);
        let gait = weight(age, dt, 0.26);
        let fast = weight(age, dt, 0.115);
        let transient = fast - weight(age, dt, 0.36);
        let sway = weight(age, dt, 0.16);
        m.speed += gait * v[0].hypot(v[1]);
        m.strafe += gait * dot([v[0], v[1], 0.0], basis[0]);
        for j in 0..3 {
            m.change[j] += transient * dot(v, basis[j]);
            m.turn[j] += sway * turn[j] / dt;
        }
        m.lift += fast * v[2];
        let vertical = v[2].min(0.0) + 0.35 * v[2].max(0.0);
        m.landing += (impact(age + dt) - impact(age)) * vertical;
        newer = older;
        q = old_q;
    }
    // Attenuate the opposite impulse at takeoff while still moving vertically.
    m.landing /= 1.0 + m.lift * m.lift;
    Some(m)
}

fn pose(m: Motion, time: f64, params: [f64; 6], unlimited: bool) -> [f64; 6] {
    let [amount, rate, sway, inertia, breathing, landing] = if unlimited {
        params
    } else {
        params.map(|x| x.clamp(0.0, 8.0))
    };

    // Both gaits have fixed clocks. Crossfade their waveforms instead of
    // multiplying elapsed scene time by the instantaneous travel speed.
    let run = smooth((m.speed - 2.1) / 1.8);
    let envelope = amount * smooth(m.speed / 1.7);
    let walk = envelope * (1.0 - run);
    let sprint = envelope * run * 1.65;
    let clock = TAU * time * rate;
    let a = 0.94 * clock;
    let b = 1.43 * clock + 0.55;
    let side = walk * a.sin() + sprint * b.sin();
    let step = walk * (2.0 * a + 0.42).sin() + sprint * (2.0 * b + 0.28).sin();
    let push = walk * (2.0 * a).cos() + sprint * (2.0 * b).cos();

    let [pitch, yaw, roll] = m.turn.map(|x| sway * soft(x, 3.2));
    let [dx, dy, dz] = m.change.map(|x| inertia * soft(x, 4.0));
    let lean = inertia * (m.strafe / 3.0).tanh();
    let hit = landing * soft(m.landing, 4.0);
    let breath = breathing * (1.0 - 0.65 * smooth(m.speed / 2.0));
    let inhale = breath * (TAU * 0.245 * time).sin();
    let drift = breath * (TAU * 0.245 * time - 0.83).sin();

    let x = 0.0065 * side + 0.005 * yaw - 0.003 * dx - 0.004 * lean + 0.0015 * drift;
    let y = 0.005 * step - 0.005 * pitch - 0.002 * dy - 0.005 * hit + 0.003 * inhale;
    let z = 0.0028 * push - 0.004 * dz + 0.0015 * hit + 0.0018 * drift;
    let rx = 0.007 * push - 0.012 * pitch - 0.004 * dz - 0.007 * hit + 0.004 * inhale;
    let ry = 0.006 * side - 0.014 * yaw + 0.003 * dx - 0.002 * drift;
    let rz = -0.010 * side - 0.031 * lean - 0.011 * roll + 0.004 * yaw + 0.002 * drift;
    if unlimited {
        return [x, y, z, rx, ry, rz];
    }
    [
        soft(x, 0.045),
        soft(y, 0.045),
        soft(z, 0.035),
        soft(rx, 0.085),
        soft(ry, 0.085),
        soft(rz, 0.10),
    ]
}

/// Returns 1 on success, 0 on invalid input (output untouched).
///
/// # Safety
/// Provide aligned, live buffers: `count` consecutive [x,y,z,w,qx,qy,qz]
/// frames oldest first, six parameters [bob, rate, sway, inertia, breath,
/// landing], and six writable doubles for local [x,y,z,rx,ry,rz].
#[no_mangle]
pub unsafe extern "C" fn vm_motion(
    samples: *const f64,
    count: usize,
    dt: f64,
    time: f64,
    params: *const f64,
    out: *mut f64,
) -> i32 {
    unsafe { vm_motion_mode(samples, count, dt, time, params, out, 0) }
}

/// Same buffers as vm_motion. Nonzero mode allows signed gains and removes
/// output saturation, retaining camera cut detection and input smoothing.
///
/// # Safety
/// The caller must meet the buffer requirements of `vm_motion`.
#[no_mangle]
pub unsafe extern "C" fn vm_motion_mode(
    samples: *const f64,
    count: usize,
    dt: f64,
    time: f64,
    params: *const f64,
    out: *mut f64,
    unlimited: i32,
) -> i32 {
    if samples.is_null()
        || params.is_null()
        || out.is_null()
        || !samples.is_aligned()
        || !params.is_aligned()
        || !out.is_aligned()
        || !(1..=65536).contains(&count)
        || !dt.is_finite()
        || dt < 1e-8
        || !time.is_finite()
    {
        return 0;
    }
    let frames = unsafe { slice::from_raw_parts(samples.cast::<[f64; 7]>(), count) };
    let p = unsafe { params.cast::<[f64; 6]>().read() };
    if !frames.iter().flatten().chain(&p).all(|x| x.is_finite()) {
        return 0;
    }
    let Some(m) = history(frames, dt) else {
        return 0;
    };
    let result = pose(m, time, p, unlimited != 0);
    if !result.iter().all(|x| x.is_finite()) {
        return 0;
    }
    unsafe { out.cast::<[f64; 6]>().write(result) };
    1
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::f64::consts::FRAC_1_SQRT_2;

    type Frame = [f64; 7];
    const QUIET: [f64; 6] = [1., 1., 1., 1., 0., 1.];

    // Level camera facing world +Y, then yawed around world Z.
    fn camera(x: f64, y: f64, z: f64, yaw: f64) -> Frame {
        let (s, c) = (yaw * 0.5).sin_cos();
        let (s, c) = (s * FRAC_1_SQRT_2, c * FRAC_1_SQRT_2);
        [x, y, z, c, c, s, s]
    }

    fn eval(frames: &[Frame], dt: f64, time: f64, p: [f64; 6]) -> [f64; 6] {
        let mut out = [f64::NAN; 6];
        let ok = unsafe {
            vm_motion(
                frames.as_ptr().cast(),
                frames.len(),
                dt,
                time,
                p.as_ptr(),
                out.as_mut_ptr(),
            )
        };
        assert_eq!(ok, 1);
        assert!(out.iter().all(|x| x.is_finite()));
        out
    }

    fn sample(fps: f64, t: f64, p: [f64; 6], path: impl Fn(f64) -> Frame) -> [f64; 6] {
        let frames: Vec<_> = (0..=(0.45 * fps).round() as usize)
            .rev()
            .map(|i| path(t - i as f64 / fps))
            .collect();
        eval(&frames, 1.0 / fps, t, p)
    }

    #[test]
    fn stationary_and_single_frame() {
        let f = camera(1., -3., 1.8, 1.2);
        assert_eq!(eval(&[f], 0.04, 1., QUIET), [0.; 6]);
        assert_eq!(eval(&[f; 32], 0.02, -10., QUIET), [0.; 6]);
        let mut p = QUIET;
        p[4] = 0.15;
        assert!(eval(&[f], 0.04, 1., p)[1] > 0.0003);
    }

    #[test]
    fn fps_and_scrubbing() {
        let path = |t: f64| camera(t * t, 1.8 * t, 0.25 * (3. * t).sin(), t * t);
        for t in [0.3, 0.8, 1.2, 1.7] {
            let reference = sample(240., t, QUIET, path);
            for fps in [24., 29.97, 30., 60., 120.] {
                let out = sample(fps, t, QUIET, path);
                for j in 0..6 {
                    let tolerance = if j < 3 { 0.00035 } else { 0.0008 };
                    assert!(
                        (out[j] - reference[j]).abs() < tolerance,
                        "fps={fps} t={t} axis={j}: {out:?} vs {reference:?}"
                    );
                }
            }
            assert_eq!(reference, sample(240., t, QUIET, path));
        }
    }

    #[test]
    fn acceleration_and_braking_late_in_scene() {
        let path = |t: f64| {
            let u = (t - 1800.).clamp(0., 1.);
            camera(0., 2.5 * u * u, 0., 0.)
        };
        let mut last = [0.; 6];
        let mut peak = [0.0_f64; 2];
        for i in 0..=180 {
            let out = sample(120., 1800. + i as f64 / 120., QUIET, path);
            for j in 0..6 {
                let limit = if j < 3 { 0.0025 } else { 0.004 };
                assert!((out[j] - last[j]).abs() < limit, "frame {i} axis {j}");
            }
            for j in 0..2 {
                peak[j] = peak[j].max(out[j].abs());
            }
            last = out;
        }
        assert!(peak[0] > 0.007 && peak[1] > 0.006);
        assert_eq!(last, [0.; 6]);
        let p = [0., 1., 0., 1., 0., 0.];
        assert!(sample(60., 1801.10, p, path)[2] < -0.006);
    }

    #[test]
    fn local_strafe_turn_and_quaternion_sign() {
        let p = [0., 1., 1., 1., 0., 0.];
        let right = sample(60., 1., p, |t| camera(0., 3. * t, 0., TAU / 4.));
        assert!(right[3].abs() < 1e-10 && right[5] < -0.02);
        let frames: Vec<_> = (0..30)
            .map(|i| camera(0., 0., 0., i as f64 / 60.))
            .collect();
        let turn = eval(&frames, 1. / 60., 0., p);
        assert!(turn[0] > 0.004 && turn[4] < -0.01);
        let mut flipped = frames.clone();
        for f in flipped.iter_mut().step_by(2) {
            for x in &mut f[3..] {
                *x = -*x;
            }
        }
        assert_eq!(eval(&flipped, 1. / 60., 0., p), turn);
    }

    #[test]
    fn landing_compresses_rebounds_and_settles() {
        let p = [0., 1., 0., 0., 0., 1.];
        let path = |t: f64| camera(0., 0., (-3. * t).max(0.), 0.);
        for fps in [24., 60., 144.] {
            assert!(sample(fps, 0.10, p, path)[1] < -0.008);
            assert!(sample(fps, 0.23, p, path)[1] > 0.002);
            assert_eq!(sample(fps, 0.45, p, path), [0.; 6]);
        }
    }

    #[test]
    fn cuts_reset_history_and_gains_are_bounded() {
        let tail = [camera(0., 0., 0., 0.), camera(0.06, 0., 0., 0.)];
        for cut in [camera(20., 0., 0., 0.), camera(0., 0., 0., 2.)] {
            let past = [cut, tail[0], tail[1]];
            assert_eq!(eval(&past, 0.02, 2., QUIET), eval(&tail, 0.02, 2., QUIET));
        }
        let out = sample(60., 1., [1e30; 6], |t| camera(6. * t, 4. * t, t, 8. * t));
        assert!(out[..3].iter().all(|x| x.abs() <= 0.045));
        assert!(out[3..].iter().all(|x| x.abs() <= 0.10));
    }

    #[test]
    fn unlocked_motion_is_signed_and_not_saturated() {
        let frame = camera(0., 0., 0., 0.);
        let mut out = [0.; 6];
        for gain in [-100., 100.] {
            let mut p = QUIET;
            p[4] = gain;
            let ok = unsafe {
                vm_motion_mode(frame.as_ptr(), 1, 0.04, 1., p.as_ptr(), out.as_mut_ptr(), 1)
            };
            assert_eq!(ok, 1);
            assert!((out[1] / gain - 0.003 * (TAU * 0.245).sin()).abs() < 1e-10);
            assert!(out[1].abs() > 0.29);
        }
    }

    #[test]
    fn errors_preserve_output() {
        let f = camera(0., 0., 0., 0.);
        let mut out = [7.; 6];
        let mut call =
            |ptr, n, dt| unsafe { vm_motion(ptr, n, dt, 0., QUIET.as_ptr(), out.as_mut_ptr()) };
        assert_eq!(call(std::ptr::null(), 1, 0.04), 0);
        assert_eq!(call(f.as_ptr(), 0, 0.04), 0);
        assert_eq!(call(f.as_ptr(), 1, 0.), 0);
        assert_eq!(call([0.; 7].as_ptr(), 1, 0.04), 0);
        assert_eq!(call([f64::NAN; 7].as_ptr(), 1, 0.04), 0);
        assert_eq!(out, [7.; 6]);
    }
}
