"""Keep Tool's seam normal calculation away from nearly parallel edges."""
import numpy as np


def stable_seam_corners(positions, indices, *, reverse_winding=False):
    """Cyclically rotate unstable triangles without changing their vertex data.

    Reach Tool can reject a valid seam when the two normalized edges at its
    first corner round to parallel in single precision. A different starting
    corner of the same oriented triangle avoids that loss of precision.
    Negative object scales reverse the triplet later, making its last index
    the first corner seen by Tool.
    """
    triangles = indices.reshape((-1, 3))
    if not len(triangles):
        return indices
    points = np.asarray(positions, dtype=np.float64)[triangles]
    a = np.roll(points, -1, axis=1) - points
    b = np.roll(points, -2, axis=1) - points
    lengths = np.linalg.norm(a, axis=2) * np.linalg.norm(b, axis=2)
    valid = np.isfinite(points).all(axis=(1, 2)) & (lengths > 0).all(axis=1)
    dots = np.zeros(lengths.shape)
    sines = np.zeros(lengths.shape)
    np.divide(np.einsum('ijk,ijk->ij', a, b), lengths, out=dots, where=lengths > 0)
    np.divide(np.linalg.norm(np.cross(a, b), axis=2), lengths, out=sines, where=lengths > 0)
    parallel = np.abs(dots).astype(np.float32) >= 1
    best = np.argmax(sines, axis=1)
    rows = np.arange(len(triangles))
    first = 2 if reverse_winding else 0
    rotate = valid & parallel[:, first] & ~parallel[rows, best]
    if not rotate.any():
        return indices
    result = triangles.copy()
    order = (np.arange(3)[None, :] + (best[rotate, None] - first)) % 3
    result[rotate] = np.take_along_axis(triangles[rotate], order, axis=1)
    return result.reshape(indices.shape)
