"""Seeded Ziggurat sampling reused from halna-life; no network or model calls."""
import hashlib
import random


# Copied into this standalone program at build time; see sampler.py.
from sampler import normal_count


def stream(seed, label):
    digest = hashlib.sha256(f"{seed}:{label}".encode()).digest()
    return random.Random(int.from_bytes(digest, "big"))


def normal(rng, mean, sigma, low, high):
    # The shared sampler requires nonnegative bounds; shift signed offsets.
    return normal_count(rng, [0, high-low], {"mean": mean-low, "sigma": sigma}) + low


def pick(rng, choices):
    items, weights = zip(*[(item, weight) for item, weight in choices if weight > 0])
    return rng.choices(items, weights=weights, k=1)[0]


def uniform(rng, choices):
    """Equal probability for every eligible choice; persists via the seeded stream."""
    return rng.choice(choices)
