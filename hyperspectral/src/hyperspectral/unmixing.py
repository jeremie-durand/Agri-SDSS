"""Noise reduction, endmember extraction, library labels and unmixing.

MNF (Green et al. 1988), VCA (Nascimento & Bioucas-Dias 2005), the spectral
angle (Kruse et al. 1993) and fully constrained least squares. Functions take
pixels as rows of a (pixels, bands) array unless they say they take a cube
(rows, columns, bands).
"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass

import numpy as np
from hyperspectral.reference_library import RESIDUE, ReferenceLibrary
from scipy.linalg import eigh
from scipy.optimize import nnls

MIN_MNF_EIGENVALUE = 2.0
NOISE_RIDGE = 1e-9
ROW_BLOCK = 128
PIXEL_BLOCK = 65536
DEFAULT_ENDMEMBERS = 6
VCA_SEED = 0
MAX_LABEL_ANGLE_RAD = 0.15
UNKNOWN = "unknown"
SUM_TO_ONE_WEIGHT = 1e5


@dataclass
class Mnf:
    """Minimum Noise Fraction transform.

    Attributes:
        mean: Mean spectrum of the pixels the transform was fitted on.
        vectors: Components as columns, by decreasing eigenvalue; they whiten
            the noise, so each component's noise has unit variance.
        eigenvalues: Variance of each component, 1 + its signal-to-noise
            ratio, in decreasing order.
        n_components: Components whose eigenvalue reaches the selection
            threshold.
    """

    mean: np.ndarray
    vectors: np.ndarray
    eigenvalues: np.ndarray
    n_components: int

    def transform(
        self, pixels: np.ndarray, n_components: int | None = None
    ) -> np.ndarray:
        """Return MNF scores, shape (..., components); `n_components` by default."""
        count = self.n_components if n_components is None else n_components
        vectors = self.vectors[:, :count]
        return by_pixel_block(pixels, lambda block: (block - self.mean) @ vectors)


def by_pixel_block(
    values: np.ndarray, function: Callable[[np.ndarray], np.ndarray]
) -> np.ndarray:
    """Apply a per-pixel function to blocks of `PIXEL_BLOCK` pixels.

    Converting a whole float32 window to float64 at once would double its
    memory; a block at a time keeps only the small outputs.

    Args:
        values: Shape (..., bands).
        function: Maps float64 pixels (pixels, bands) to (pixels, outputs).

    Returns:
        Shape (..., outputs).
    """
    values = np.asarray(values)
    flat = values.reshape(-1, values.shape[-1])
    blocks = [
        function(np.asarray(flat[start : start + PIXEL_BLOCK], dtype=float))
        for start in range(0, max(len(flat), 1), PIXEL_BLOCK)
    ]
    result = np.concatenate(blocks)
    return result.reshape(*values.shape[:-1], result.shape[-1])


def _row_blocks(cube: np.ndarray) -> Iterator[slice]:
    for start in range(0, cube.shape[0], ROW_BLOCK):
        yield slice(start, start + ROW_BLOCK)


def _usable(cube: np.ndarray, mask: np.ndarray | None) -> np.ndarray:
    usable = np.isfinite(cube).all(axis=-1)
    return usable if mask is None else usable & mask


def _pixel_covariance(
    cube: np.ndarray, usable: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Mean and covariance of the usable pixels, accumulated by row block."""
    bands = cube.shape[-1]
    count, total, products = 0, np.zeros(bands), np.zeros((bands, bands))
    for rows in _row_blocks(cube):
        pixels = np.asarray(cube[rows][usable[rows]], dtype=float)
        count += len(pixels)
        total += pixels.sum(axis=0)
        products += pixels.T @ pixels
    if count <= bands:
        raise ValueError(f"MNF needs more than {bands} usable pixels, got {count}")
    mean = total / count
    covariance = (products - count * np.outer(mean, mean)) / (count - 1)
    return mean, covariance


def shift_difference_noise(cube: np.ndarray, usable: np.ndarray) -> np.ndarray:
    """Noise covariance from differences between adjacent usable pixels.

    Neighbouring pixels share nearly the same signal, so their difference is
    mostly noise, with twice the noise variance. Horizontal and vertical
    neighbours are both used.

    Args:
        cube: Reflectance, shape (rows, columns, bands).
        usable: Pixels to use, shape (rows, columns); each must be NaN-free.

    Raises:
        ValueError: Fewer neighbouring pairs than bands are usable.
    """
    bands = cube.shape[-1]
    count, products = 0, np.zeros((bands, bands))
    horizontal = (
        (cube[rows, 1:], cube[rows, :-1], usable[rows, 1:] & usable[rows, :-1])
        for rows in _row_blocks(cube)
    )
    vertical = (
        (cube[1:][rows], cube[:-1][rows], usable[1:][rows] & usable[:-1][rows])
        for rows in _row_blocks(cube[1:])
    )
    for first, second, both in (*horizontal, *vertical):
        differences = np.asarray(first[both], dtype=float) - second[both]
        count += len(differences)
        products += differences.T @ differences
    if count <= bands:
        raise ValueError(f"Noise estimate needs more than {bands} pixel pairs")
    return products / (2.0 * count)


def mnf(
    cube: np.ndarray,
    mask: np.ndarray | None = None,
    min_eigenvalue: float = MIN_MNF_EIGENVALUE,
) -> Mnf:
    """Fit the MNF transform on a cube's valid pixels.

    Solves the generalized eigenproblem of the pixel covariance against the
    shift-difference noise covariance (noise whitening, then PCA). Pure-noise
    components have an eigenvalue near 1; the default keeps components whose
    signal variance at least equals their noise variance (eigenvalue 2).

    Args:
        cube: Reflectance, shape (rows, columns, bands); pixels with any NaN
            band are left out.
        mask: Pixels to use, shape (rows, columns), for example valid
            non-green pixels; all pixels by default.
        min_eigenvalue: Selection threshold for `Mnf.n_components`.

    Raises:
        ValueError: Too few usable pixels or neighbouring pairs.
    """
    usable = _usable(cube, mask)
    mean, signal = _pixel_covariance(cube, usable)
    noise = shift_difference_noise(cube, usable)
    noise += NOISE_RIDGE * np.trace(noise) / len(noise) * np.eye(len(noise))
    eigenvalues, vectors = eigh(signal, noise)
    order = np.argsort(eigenvalues)[::-1]
    eigenvalues, vectors = eigenvalues[order], vectors[:, order]
    return Mnf(
        mean=mean,
        vectors=vectors,
        eigenvalues=eigenvalues,
        n_components=int((eigenvalues >= min_eigenvalue).sum()),
    )


def vca(
    scores: np.ndarray, n_endmembers: int = DEFAULT_ENDMEMBERS, seed: int = VCA_SEED
) -> np.ndarray:
    """Return the row indices of the endmember pixels found by VCA.

    Uses the first `n_endmembers - 1` MNF components, lifted by a constant
    coordinate (the affine projection of VCA), and projects the data on
    directions orthogonal to the endmembers already found, keeping the
    extreme pixel each time.

    Args:
        scores: MNF scores of NaN-free pixels, shape (pixels, components).
        n_endmembers: Number of endmembers to extract.
        seed: Random seed of the projection directions.

    Raises:
        ValueError: Fewer than 2 endmembers, fewer pixels than endmembers,
            fewer components than `n_endmembers - 1`, or a non-finite score.
    """
    if n_endmembers < 2:
        raise ValueError("VCA needs at least 2 endmembers")
    if scores.shape[0] < n_endmembers or scores.shape[1] < n_endmembers - 1:
        raise ValueError(
            f"VCA of {n_endmembers} endmembers needs as many pixels and "
            f"{n_endmembers - 1} components, got shape {scores.shape}"
        )
    if not np.isfinite(scores[:, : n_endmembers - 1]).all():
        raise ValueError("VCA scores must be finite: leave out NaN pixels first")
    projected = np.asarray(scores[:, : n_endmembers - 1], dtype=float)
    lift = np.linalg.norm(projected, axis=1).max()
    lifted = np.hstack([projected, np.full((len(projected), 1), lift)])
    rng = np.random.default_rng(seed)
    basis = np.zeros((n_endmembers, n_endmembers))
    basis[-1, 0] = 1.0
    indices = np.empty(n_endmembers, dtype=int)
    for i in range(n_endmembers):
        direction = rng.standard_normal(n_endmembers)
        direction -= basis @ np.linalg.pinv(basis) @ direction
        direction /= np.linalg.norm(direction)
        indices[i] = int(np.argmax(np.abs(lifted @ direction)))
        basis[:, i] = lifted[indices[i]]
    return indices


def spectral_angle(spectra: np.ndarray, references: np.ndarray) -> np.ndarray:
    """Angle in radians between each spectrum and each reference.

    Args:
        spectra: Shape (..., bands); a pixel with any NaN gets NaN angles.
        references: Shape (references, bands).

    Returns:
        Shape (..., references).
    """
    references = np.asarray(references, dtype=float)
    reference_norms = np.linalg.norm(references, axis=-1)

    def angles(block: np.ndarray) -> np.ndarray:
        norms = np.linalg.norm(block, axis=-1, keepdims=True) * reference_norms
        with np.errstate(divide="ignore", invalid="ignore"):
            cosine = (block @ references.T) / norms
        return np.arccos(np.clip(cosine, -1.0, 1.0))

    return by_pixel_block(spectra, angles)


def class_angle(cube: np.ndarray, library: ReferenceLibrary, name: str) -> np.ndarray:
    """Smallest angle from each pixel to the references of one class.

    Thresholding this map gives the SAM class maps (residue at 0.1, 0.3 and
    0.5 rad in the notebook).

    Args:
        cube: Reflectance, shape (..., bands), on the library's bands.
        library: Reference spectra.
        name: Class whose references are compared, one of `CLASSES`.

    Returns:
        Shape (...); NaN for a pixel with any NaN band.

    Raises:
        ValueError: The library has no spectrum of that class.
    """
    return spectral_angle(cube, library.of_class(name)).min(axis=-1)


@dataclass
class EndmemberLabels:
    """Library labels of a scene's endmembers.

    Attributes:
        labels: Class of the nearest reference, or `UNKNOWN` above the
            angle threshold, one per endmember.
        references: Library ID of the nearest reference.
        angles: Angle to that reference, in radians.
        max_angle: Threshold used.
    """

    labels: list[str]
    references: list[str]
    angles: np.ndarray
    max_angle: float

    @property
    def residue(self) -> list[int]:
        """Indices of the endmembers labelled residue."""
        return [i for i, label in enumerate(self.labels) if label == RESIDUE]

    def report(self) -> list[str]:
        """Lines for the run report: unknown endmembers and a missing residue."""
        lines = [
            f"endmember {i} unknown: nearest {self.references[i]} at "
            f"{self.angles[i]:.3f} rad > {self.max_angle} rad"
            for i, label in enumerate(self.labels)
            if label == UNKNOWN
        ]
        if not self.residue:
            lines.append("no endmember labelled residue: residue fraction not computed")
        return lines


def label_endmembers(
    endmembers: np.ndarray,
    library: ReferenceLibrary,
    max_angle: float = MAX_LABEL_ANGLE_RAD,
) -> EndmemberLabels:
    """Label each endmember with the class of its nearest reference spectrum.

    Args:
        endmembers: Reflectance, shape (endmembers, bands), on the library's
            bands.
        library: Reference spectra aligned to the same bands.
        max_angle: Above this smallest angle, the endmember is `UNKNOWN`.
    """
    angles = spectral_angle(endmembers, library.spectra)
    nearest = np.argmin(angles, axis=1)
    smallest = angles[np.arange(len(angles)), nearest]
    return EndmemberLabels(
        labels=[
            library.classes[j] if angle <= max_angle else UNKNOWN
            for j, angle in zip(nearest, smallest, strict=True)
        ],
        references=[library.names[j] for j in nearest],
        angles=smallest,
        max_angle=max_angle,
    )


def fcls(
    pixels: np.ndarray, endmembers: np.ndarray, weight: float = SUM_TO_ONE_WEIGHT
) -> np.ndarray:
    """Fully constrained least squares abundances.

    Non-negative least squares on the bands plus a row of `weight`, so the
    abundances also sum to one. A pixel with any NaN band gets NaN fractions.

    Args:
        pixels: Reflectance, shape (pixels, bands).
        endmembers: Reflectance, shape (endmembers, bands).
        weight: Weight of the sum-to-one row. The sum misses 1 by roughly
            the band misfit times the endmember reflectance over `weight`
            squared, so it must dwarf the misfit of pixels far outside the
            endmember simplex (1e3 missed the 1e-6 tolerance on real EMIT
            pixels).

    Returns:
        Shape (pixels, endmembers).
    """
    system = np.vstack(
        [np.asarray(endmembers, dtype=float).T, np.full(len(endmembers), weight)]
    )
    fractions = np.full((len(pixels), len(endmembers)), np.nan)
    valid = np.isfinite(pixels).all(axis=1)
    for i in np.flatnonzero(valid):
        target = np.append(np.asarray(pixels[i], dtype=float), weight)
        fractions[i] = nnls(system, target)[0]
    return fractions


def residue_fraction(fractions: np.ndarray, labels: EndmemberLabels) -> np.ndarray:
    """Sum of the fractions of the residue endmembers, per pixel.

    Args:
        fractions: FCLS fractions, shape (..., endmembers).
        labels: Labels of the same endmembers.

    Returns:
        Shape (...).

    Raises:
        ValueError: No endmember is labelled residue, so the fraction is not
            computed (see `EndmemberLabels.report`).
    """
    if not labels.residue:
        raise ValueError("No endmember labelled residue")
    return fractions[..., labels.residue].sum(axis=-1)
