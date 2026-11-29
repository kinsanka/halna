"""Standalone copy of the existing halna-life Ziggurat 128 sampler."""
import math

def normal_tables():
    """128-layer normal Ziggurat, based on Marsaglia & Tsang (2000).

    Algorithm reference: https://www.jstatsoft.org/article/view/v005i08
    The underlying bit stream comes from Python Random, not the paper's SHR3.
    """
    scale = 2 ** 31
    edge = 3.442619855899
    area = 9.91256303526217e-3
    thresholds, widths, heights = [0] * 128, [0.0] * 128, [0.0] * 128
    base_width = area / math.exp(-0.5 * edge * edge)
    thresholds[0] = int(edge / base_width * scale)
    widths[0], widths[127] = base_width / scale, edge / scale
    heights[0], heights[127] = 1.0, math.exp(-0.5 * edge * edge)
    previous = edge
    for layer in range(126, 0, -1):
        edge = math.sqrt(-2 * math.log(area / edge + math.exp(-0.5 * edge * edge)))
        thresholds[layer + 1] = int(edge / previous * scale)
        widths[layer] = edge / scale
        heights[layer] = math.exp(-0.5 * edge * edge)
        previous = edge
    return thresholds, widths, heights


NORMAL_TABLES = normal_tables()


def positive_uniform(rng):
    value = rng.random()
    while value == 0.0:
        value = rng.random()
    return value


def ziggurat_normal(rng):
    """Draw a standard normal from the supplied, independently seeded PRNG."""
    thresholds, widths, heights = NORMAL_TABLES
    tail = 3.442619855899
    while True:
        bits = rng.getrandbits(32)
        signed = bits if bits < 2 ** 31 else bits - 2 ** 32
        layer = bits & 127
        value = signed * widths[layer]
        if abs(signed) < thresholds[layer]:
            return value
        if layer == 0:
            while True:
                extra = -math.log(positive_uniform(rng)) / tail
                rejection = -math.log(positive_uniform(rng))
                if 2 * rejection >= extra * extra:
                    return tail + extra if signed > 0 else -tail - extra
        height = heights[layer] + rng.random() * (heights[layer - 1] - heights[layer])
        if height < math.exp(-0.5 * value * value):
            return value


def normal_count(rng, bounds, parameters):
    """Rounded, truncated normal count; reject tails rather than clamp them."""
    low, high = bounds
    mean, sigma = float(parameters["mean"]), float(parameters["sigma"])
    if not (isinstance(low, int) and isinstance(high, int) and 0 <= low <= high
            and math.isfinite(mean) and math.isfinite(sigma) and low <= mean <= high and sigma >= 0):
        raise ValueError("Normal count needs integer bounds, a mean inside them and nonnegative sigma")
    if sigma == 0 or low == high:
        return int(math.floor(mean + 0.5))
    for _ in range(1024):
        value = mean + sigma * ziggurat_normal(rng)
        if low - 0.5 <= value < high + 0.5:
            return int(math.floor(value + 0.5))
    raise ValueError("Normal count rejection limit reached; reduce sigma")
