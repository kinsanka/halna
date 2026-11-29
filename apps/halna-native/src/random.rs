//! CPython integer-seeded MT19937 and the existing Ziggurat-128 sampler.
//! Preserves seeded schedules across a language migration; no external RNG dependency.
use sha2::{Digest, Sha256};
pub struct Rng {
    mt: [u32; 624],
    index: usize,
}
impl Rng {
    pub fn new(seed: &str, label: &str) -> Self {
        let digest = Sha256::digest(format!("{seed}:{label}").as_bytes());
        let mut key: Vec<u32> = digest
            .chunks_exact(4)
            .map(|x| u32::from_be_bytes(x.try_into().unwrap()))
            .collect();
        key.reverse();
        let mut r = Self {
            mt: [0; 624],
            index: 624,
        };
        r.mt[0] = 19650218;
        for i in 1..624 {
            r.mt[i] = 1812433253u32
                .wrapping_mul(r.mt[i - 1] ^ (r.mt[i - 1] >> 30))
                .wrapping_add(i as u32);
        }
        let (mut i, mut j) = (1, 0);
        for _ in 0..624 {
            r.mt[i] = (r.mt[i] ^ ((r.mt[i - 1] ^ (r.mt[i - 1] >> 30)).wrapping_mul(1664525)))
                .wrapping_add(key[j])
                .wrapping_add(j as u32);
            i += 1;
            j += 1;
            if i >= 624 {
                r.mt[0] = r.mt[623];
                i = 1;
            }
            if j >= key.len() {
                j = 0;
            }
        }
        for _ in 0..623 {
            r.mt[i] = (r.mt[i] ^ ((r.mt[i - 1] ^ (r.mt[i - 1] >> 30)).wrapping_mul(1566083941)))
                .wrapping_sub(i as u32);
            i += 1;
            if i >= 624 {
                r.mt[0] = r.mt[623];
                i = 1;
            }
        }
        r.mt[0] = 0x80000000;
        r
    }
    pub fn bits(&mut self) -> u32 {
        if self.index >= 624 {
            for i in 0..624 {
                let y = (self.mt[i] & 0x80000000) | (self.mt[(i + 1) % 624] & 0x7fffffff);
                self.mt[i] =
                    self.mt[(i + 397) % 624] ^ (y >> 1) ^ if y & 1 != 0 { 0x9908b0df } else { 0 };
            }
            self.index = 0;
        }
        let mut y = self.mt[self.index];
        self.index += 1;
        y ^= y >> 11;
        y ^= (y << 7) & 0x9d2c5680;
        y ^= (y << 15) & 0xefc60000;
        y ^= y >> 18;
        y
    }
    pub fn unit(&mut self) -> f64 {
        let a = (self.bits() >> 5) as f64;
        let b = (self.bits() >> 6) as f64;
        (a * 67108864.0 + b) / 9007199254740992.0
    }
    pub fn choice(&mut self, n: usize) -> usize {
        assert!(n > 0);
        let k = usize::BITS - n.leading_zeros();
        loop {
            let r = (self.bits() >> (32 - k)) as usize;
            if r < n {
                return r;
            }
        }
    }
    pub fn weighted(&mut self, weights: &[f64]) -> usize {
        let total: f64 = weights.iter().sum();
        let v = self.unit() * total;
        let mut c = 0.;
        for (i, w) in weights.iter().enumerate() {
            c += w;
            if v < c {
                return i;
            }
        }
        weights.len() - 1
    }
    pub fn normal(&mut self, mean: f64, sigma: f64, low: i64, high: i64) -> i64 {
        if sigma == 0. || low == high {
            return (mean + 0.5).floor() as i64;
        }
        static TABLES: std::sync::OnceLock<([u32; 128], [f64; 128], [f64; 128])> =
            std::sync::OnceLock::new();
        let (k, w, h) = TABLES.get_or_init(tables);
        for _ in 0..1024 {
            let v = mean + sigma * self.ziggurat(k, w, h);
            if v >= (low as f64) - 0.5 && v < (high as f64) + 0.5 {
                return (v + 0.5).floor() as i64;
            }
        }
        panic!("normal rejection limit reached")
    }
    fn positive(&mut self) -> f64 {
        loop {
            let x = self.unit();
            if x > 0. {
                return x;
            }
        }
    }
    fn ziggurat(&mut self, k: &[u32; 128], w: &[f64; 128], h: &[f64; 128]) -> f64 {
        loop {
            let bits = self.bits();
            let signed = bits as i32;
            let layer = (bits & 127) as usize;
            let v = (signed as f64) * w[layer];
            if (signed as i64).unsigned_abs() < (k[layer] as u64) {
                return v;
            }
            if layer == 0 {
                loop {
                    let extra = -self.positive().ln() / 3.442619855899;
                    let rejection = -self.positive().ln();
                    if 2. * rejection >= extra * extra {
                        return if signed > 0 {
                            3.442619855899 + extra
                        } else {
                            -3.442619855899 - extra
                        };
                    }
                }
            }
            if h[layer] + self.unit() * (h[layer - 1] - h[layer]) < (-0.5 * v * v).exp() {
                return v;
            }
        }
    }
}
fn tables() -> ([u32; 128], [f64; 128], [f64; 128]) {
    let (mut k, mut w, mut h) = ([0; 128], [0.; 128], [0.; 128]);
    let mut edge: f64 = 3.442619855899;
    let area = 9.91256303526217e-3;
    let scale = 2147483648.;
    let base = area / (-0.5 * edge * edge).exp();
    k[0] = (edge / base * scale) as u32;
    w[0] = base / scale;
    w[127] = edge / scale;
    h[0] = 1.;
    h[127] = (-0.5 * edge * edge).exp();
    let mut previous = edge;
    for layer in (1..=126).rev() {
        edge = (-2. * (area / edge + (-0.5 * edge * edge).exp()).ln()).sqrt();
        k[layer + 1] = (edge / previous * scale) as u32;
        w[layer] = edge / scale;
        h[layer] = (-0.5 * edge * edge).exp();
        previous = edge;
    }
    (k, w, h)
}
