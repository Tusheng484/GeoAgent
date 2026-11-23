from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


class RasterRequestTest(unittest.TestCase):
    def test_unknown_operations_and_bad_values_are_rejected_before_executor(self):
        from geopilot.remote_sensing import RasterProcessingError, run_raster_operation

        with TemporaryDirectory() as directory:
            path = Path(directory)
            with self.assertRaisesRegex(RasterProcessingError, "Unknown raster operation"):
                run_raster_operation("python", {}, path / "output.tif", parameters={})
            for bad in (True, 0, -1, float("nan"), float("inf"), 3, "0.2"):
                with self.subTest(bad=bad), self.assertRaisesRegex(RasterProcessingError, "threshold"):
                    run_raster_operation("ndvi_threshold", {"delta": path / "delta.tif"},
                                         path / "output.tif", parameters={"threshold": bad})
            for bands in ((0, 2), (1, 1), (True, 2), ("1", 2)):
                with self.subTest(bands=bands), self.assertRaisesRegex(RasterProcessingError, "band"):
                    run_raster_operation("ndvi", {"scene": path / "scene.tif"}, path / "output.tif",
                                         parameters={"red_band": bands[0], "nir_band": bands[1]})

    def test_refuses_unstaged_external_masks_instead_of_silently_ignoring_them(self):
        from geopilot.remote_sensing import RasterProcessingError, run_raster_operation

        with TemporaryDirectory() as directory:
            path = Path(directory)
            source = path / "local.tif"
            source.touch()
            source.with_name("local.tif.msk").touch()
            with self.assertRaisesRegex(RasterProcessingError, "sidecars"):
                run_raster_operation("ndvi", {"scene": source}, path / "output.tif",
                                     parameters={"red_band": 1, "nir_band": 2})
