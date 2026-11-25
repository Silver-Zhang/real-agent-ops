"""Metadata and response bounds for disk-backed Worker evidence."""
WORKER_INLINE_PATCH_BYTES = 8 * 1024**2


def check_source_profile(source_profile):
    if source_profile not in ("default", "large-review"):
        raise ValueError("unknown source evidence profile")
