# /// script
# requires-python = ">=3.11"
# dependencies = ["arkitekt[rekuest,mikro]>=19", "numpy>=1.26", "scikit-image>=0.24"]
# ///
"""An analysis app that counts nuclei in an image.

Run:  uv run --script examples/well_screen/nuclei.py

Start it on a second computer too, and the next screen shares its images between the two.
Nothing else has to change.
"""

from typing import Annotated

import numpy as np
from arkitekt import App, Description, Effects, run
from mikro.arkitekt.specs import SingleChannelImage
from skimage.filters import gaussian, threshold_otsu
from skimage.measure import label, regionprops

app = App("demo-nuclei", "0.1.0")


# Why `SingleChannelImage`: the form offers only images this can handle, and a stack or an
# RGB image is refused before anything runs.
# Why `NONE`: it only reads, so whoever calls knows that running it again is fine.
# Why `parallel`: two images do not get in each other's way, unlike two stage moves.
@app.action(effects=Effects.NONE, concurrency="parallel")
def count_nuclei(
    image: SingleChannelImage,
    min_area_px: Annotated[int, Description("Anything smaller is noise")] = 30,
) -> int:
    """Count Nuclei"""
    pixels = gaussian(np.asarray(image.data).squeeze(), sigma=1)
    objects = regionprops(label(pixels > threshold_otsu(pixels)))
    return sum(1 for nucleus in objects if nucleus.area >= min_area_px)


if __name__ == "__main__":
    run(app)
