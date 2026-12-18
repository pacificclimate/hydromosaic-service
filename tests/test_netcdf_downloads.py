import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import numpy as np
from flask import Flask
from netCDF4 import Dataset

from hms.api import bulk_downloads, data
from hms.api.netcdf import dataset_lock


class NetCDFDownloadTests(unittest.TestCase):
    def setUp(self):
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        directory = contexts.enter_context(tempfile.TemporaryDirectory(dir=Path.cwd()))
        contexts.enter_context(patch.object(tempfile, "tempdir", directory))
        self.addCleanup(data.basin_name_index_map.cache_clear)
        self.source = Path(directory) / "source.nc"
        with Dataset(self.source, "w") as nc:
            nc.createDimension("time", 3)
            nc.createDimension("outlet", 2)
            time = nc.createVariable("time", "f8", ("time",))
            time.units = "days since 2000-01-01 00:00:00"
            time[:] = [0, 1, 2]
            basins = nc.createVariable("basin_name", str, ("outlet",))
            basins[:] = np.array(["A", "B"], dtype=object)
            flow = nc.createVariable(
                "flow", "f4", ("time", "outlet"), zlib=True, fill_value=-999
            )
            flow.units = "m3/s"
            flow[:] = [[1, 10], [2, 20], [3, -999]]

        self.app = Flask(__name__)
        self.app.testing = True
        self.app.add_url_rule("/csv", view_func=lambda: data.timeseries_data("B", 1))

        timeseries_query = Mock()
        timeseries_query.join.return_value = timeseries_query
        timeseries_query.filter.return_value.one.return_value = (
            None,
            "flow",
            "scenario",
            "model",
            str(self.source),
        )
        bulk_query = Mock()
        bulk_query.select_from.return_value = bulk_query
        bulk_query.join.return_value = bulk_query
        bulk_query.filter.return_value.all.return_value = [
            ("A", str(self.source)),
            ("B", str(self.source)),
        ]
        contexts.enter_context(
            patch.object(
                data,
                "get_app_session",
                return_value=Mock(query=Mock(return_value=timeseries_query)),
            )
        )
        contexts.enter_context(
            patch.object(
                bulk_downloads,
                "get_app_session",
                return_value=Mock(query=Mock(return_value=bulk_query)),
            )
        )
        contexts.enter_context(patch.object(bulk_downloads, "CHUNK_SIZE", 2))

    def get_csv(self):
        with self.app.test_client().get("/csv") as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "text/csv")
            self.assertEqual(response.content_length, len(response.data))
            return response.get_data(as_text=True)

    def get_bulk_subset(self):
        with self.app.test_request_context():
            response = bulk_downloads.bulk_downloads(
                {
                    "subids": ["B", "A"],
                    "model": "model",
                    "scenario": "scenario",
                    "variable": "flow",
                    "format": "netcdf",
                }
            )
            with closing(response):
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.mimetype, "application/x-netcdf")
                return b"".join(response.response)

    def locked_dataset(self, *args, **kwargs):
        self.assertTrue(dataset_lock.locked(), "Dataset opened without the shared lock")
        return self.track_dataset(Dataset(*args, **kwargs))

    @contextmanager
    def track_dataset(self, nc):
        try:
            yield nc
        finally:
            try:
                self.assertTrue(
                    dataset_lock.locked(), "Dataset closed without the shared lock"
                )
            finally:
                nc.close()

    def test_timeseries_csv(self):
        with patch.object(data, "Dataset", self.locked_dataset):
            self.assertEqual(
                self.get_csv(),
                "Attribute, Value\n"
                "Variable, flow\n"
                "Outlet, B\n"
                "Scenario, scenario\n"
                "Model, model\n"
                "\n"
                "Time, flow (m3/s)\n"
                "2000-01-01 00:00:00, 10.0\n"
                "2000-01-02 00:00:00, 20.0\n"
                "2000-01-03 00:00:00, --\n",
            )

    def test_bulk_subset_preserves_order_and_mask(self):
        with patch.object(bulk_downloads, "Dataset", self.locked_dataset):
            payload = self.get_bulk_subset()
        with Dataset("subset.nc", memory=payload) as nc:
            self.assertEqual(nc.variables["basin_name"][:].tolist(), ["B", "A"])
            np.testing.assert_array_equal(nc.variables["time"][:], [0, 1, 2])
            flow = nc.variables["flow"]
            self.assertEqual(flow.units, "m3/s")
            self.assertEqual(flow[:].tolist(), [[10, 1], [20, 2], [None, 3]])

    def test_bulk_can_complete_while_csv_formatting_is_paused(self):
        formatting_started = Event()
        resume_formatting = Event()
        time_string = data.time_string

        def pause_formatting(*args):
            self.assertFalse(
                dataset_lock.locked(), "CSV formatting holds the shared lock"
            )
            formatting_started.set()
            self.assertTrue(resume_formatting.wait(10), "CSV formatting never resumed")
            return time_string(*args)

        with (
            patch.object(data, "time_string", side_effect=pause_formatting),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            csv = executor.submit(self.get_csv)
            try:
                self.assertTrue(
                    formatting_started.wait(5), "CSV formatting never started"
                )
                self.assertTrue(executor.submit(self.get_bulk_subset).result(timeout=5))
                self.assertFalse(csv.done())
            finally:
                resume_formatting.set()
            self.assertIn("2000-01-03 00:00:00, --", csv.result(timeout=5))
