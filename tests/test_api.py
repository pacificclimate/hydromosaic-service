import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import patch

import numpy as np
from hydromosaic.database import (
    Base,
    Datafile,
    Model,
    Outlet,
    Scenario,
    Timeseries,
    Variable,
)
from netCDF4 import Dataset

import hms
from hms.api import bulk_downloads
from hms.api.data import basin_name_index_map


class APITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        contexts = ExitStack()
        cls.addClassCleanup(contexts.close)
        cls.directory = Path(
            contexts.enter_context(tempfile.TemporaryDirectory(dir=Path.cwd()))
        )
        contexts.enter_context(patch.object(tempfile, "tempdir", str(cls.directory)))
        for name in ("connexion_app", "flask_app", "app_db"):
            cls.addClassCleanup(setattr, hms, name, getattr(hms, name))
        with patch.dict(
            os.environ,
            HMS_DSN=f"sqlite:///{cls.directory / 'api.sqlite'}",
            SQLALCHEMY_POOL_CLASS="null",
        ):
            app, flask_app, db = hms.create_app()
        with flask_app.app_context():
            engine = db.engine
            cls.addClassCleanup(engine.dispose)
            engine.update_execution_options(schema_translate_map={"hydromosaic": None})
            Base.metadata.create_all(engine)
            cls.seed_database(db.session)
        cls.addClassCleanup(basin_name_index_map.cache_clear)
        cls.client = contexts.enter_context(
            app.test_client(raise_server_exceptions=False)
        )

    @classmethod
    def seed_database(cls, session):
        session.add_all(
            [
                Model(id=1, short_name="model"),
                Scenario(id=1, short_name="scenario"),
                Variable(
                    id=1, standard_name="flow", units="m3/s", long_name="Streamflow"
                ),
            ]
        )
        for file_id, (names, offset) in enumerate(
            [(("A", "B"), 0), (("C", "D"), 100)], start=1
        ):
            values = np.array([[1, 10], [2, 20], [3, 30]]) + offset
            cls.seed_source(session, file_id, 2 * file_id - 1, names, values)
        session.commit()

    @classmethod
    def seed_source(cls, session, file_id, first_outlet_id, names, values):
        source_dir = cls.directory / f"basins-{file_id}"
        source_dir.mkdir()
        path = source_dir / f"source-{file_id}.nc"
        start = date(2000, 1, 1)
        rows = len(values)
        with Dataset(path, "w") as nc:
            nc.createDimension("time", rows)
            nc.createDimension("outlet", len(names))
            time = nc.createVariable("time", "f8", ("time",))
            time.units = f"days since {start} 00:00:00"
            time[:] = np.arange(rows)
            nc.createVariable("basin_name", str, ("outlet",))[:] = np.array(
                names, dtype=object
            )
            flow = nc.createVariable("flow", "f4", ("time", "outlet"), zlib=True)
            flow.units = "m3/s"
            flow[:] = values
        session.add(Datafile(id=file_id, filename=str(path)))
        for outlet_id, name in enumerate(names, start=first_outlet_id):
            session.add(Outlet(id=outlet_id, code=name))
            session.add(
                Timeseries(
                    id=outlet_id,
                    outlet_id=outlet_id,
                    start_time=start,
                    end_time=start + timedelta(days=rows - 1),
                    variable_id=1,
                    datafile_id=file_id,
                    model_id=1,
                    scenario_id=1,
                    num_times=rows,
                )
            )

    def bulk(self, subids, **changes):
        body = {
            "subids": subids,
            "model": "model",
            "scenario": "scenario",
            "variable": "flow",
            "format": "netcdf",
        }
        return self.client.post("/bulk-downloads", json={**body, **changes})

    def assert_csv(self, response, outlet, values):
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["content-type"], "text/csv; charset=utf-8")
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        self.assertEqual(
            response.text.splitlines(),
            [
                "Attribute, Value",
                "Variable, flow",
                f"Outlet, {outlet}",
                "Scenario, scenario",
                "Model, model",
                "",
                "Time, flow (m3/s)",
                *(
                    f"{date(2000, 1, 1) + timedelta(days=day)} 00:00:00, {value:.1f}"
                    for day, value in enumerate(values)
                ),
            ],
        )

    def assert_bulk(self, response, basins, values):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "application/x-netcdf")
        with Dataset("subset.nc", memory=response.content) as nc:
            self.assertEqual(nc.variables["basin_name"][:].tolist(), basins)
            np.testing.assert_array_equal(
                nc.variables["time"][:], np.arange(len(values))
            )
            np.testing.assert_array_equal(nc.variables["flow"][:], values)
            self.assertEqual(nc.variables["flow"].units, "m3/s")

    def test_readiness(self):
        cases = {
            "/readyz": {"status": "ok"},
            "/readyz?verbose=1": {"status": "ok", "db": "ok"},
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), expected)

    def test_outlet_and_variable_metadata(self):
        timeseries = {
            "id": 2,
            "uri": "/outlets/B/timeseries/2",
            "data_uri": "/outlets/B/timeseries/2/data",
            "variable": "flow",
            "variable_uri": "/variables/flow",
            "scenario": "scenario",
            "model": "model",
            "start_time": "2000-01-01",
            "end_time": "2000-01-03",
            "num_times": 3,
        }
        with_outlet = {**timeseries, "outlet": "B", "outlet_uri": "/outlets/B"}
        variable = {
            "id": "flow",
            "uri": "/variables/flow",
            "units": "m3/s",
            "long_name": "Streamflow",
        }
        cases = {
            "/outlets": [{"id": code, "uri": f"/outlets/{code}"} for code in "ABCD"],
            "/outlets/B": {"id": "B", "uri": "/outlets/B", "timeseries": [timeseries]},
            "/outlets/B/timeseries": [with_outlet],
            "/outlets/B/timeseries/2": with_outlet,
            "/variables": [variable],
            "/variables/flow": variable,
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                actual = response.json()
                if path == "/outlets":
                    actual = sorted(actual, key=lambda outlet: outlet["id"])
                self.assertEqual(actual, expected)

    def test_downloads(self):
        self.assert_csv(
            self.client.get("/outlets/B/timeseries/2/data"), "B", [10, 20, 30]
        )
        response = self.bulk(["B", "A"])
        self.assertIn("source-1_subset.nc", response.headers["content-disposition"])
        self.assert_bulk(response, ["B", "A"], [[10, 1], [20, 2], [30, 3]])
        self.assert_no_bulk_files()

    def assert_no_bulk_files(self):
        self.assertEqual(list(self.directory.glob("hms-bulk-*")), [])

    def test_bulk_removes_partial_file_on_error(self):
        def fail_copy(*args):
            self.assertEqual(len(list(self.directory.glob("hms-bulk-*"))), 1)
            raise RuntimeError("synthetic copy failure")

        with patch.object(bulk_downloads, "copy_attributes", side_effect=fail_copy):
            with self.assertLogs("connexion", level="ERROR") as logs:
                response = self.bulk(["A"])
        self.assertEqual(response.status_code, 500)
        self.assertTrue(any("synthetic copy failure" in log for log in logs.output))
        self.assert_no_bulk_files()

    def test_csv_recovers_when_basin_order_differs_from_directory_index(self):
        path = self.directory / "basins-1" / "index.nc"
        self.addCleanup(path.unlink)
        self.addCleanup(basin_name_index_map.cache_clear)
        with Dataset(path, "w") as nc:
            nc.createDimension("outlet", 2)
            nc.createVariable("basin_name", str, ("outlet",))[:] = np.array(
                ["B", "A"], dtype=object
            )
        basin_name_index_map.cache_clear()
        with self.assertLogs(hms.flask_app.logger, level="WARNING") as logs:
            response = self.client.get("/outlets/B/timeseries/2/data")
        self.assertIn("Cached basin index mismatch for subid B", logs.output[0])
        self.assert_csv(response, "B", [10, 20, 30])

    def test_invalid_bulk_requests(self):
        valid_body = {
            "subids": ["A"],
            "model": "model",
            "scenario": "scenario",
            "variable": "flow",
            "format": "netcdf",
        }
        invalid_bodies = {
            "missing field": {
                key: value for key, value in valid_body.items() if key != "model"
            },
            "extra field": {**valid_body, "extra": True},
            "bad subid pattern": {**valid_body, "subids": ["bad/id"]},
            "empty subids": {**valid_body, "subids": []},
            "duplicate subids": {**valid_body, "subids": ["A", "A"]},
            "unsupported format": {**valid_body, "format": "csv"},
        }
        for label, body in invalid_bodies.items():
            with self.subTest(label=label):
                response = self.client.post("/bulk-downloads", json=body)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(
                    response.headers["content-type"], "application/problem+json"
                )

    def test_bulk_requires_a_common_source(self):
        response = self.bulk(["A", "C"])
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.headers["content-type"], "application/json")
        self.assertEqual(
            response.json(), {"detail": "No Datafile contains all requested subids."}
        )
        self.assert_no_bulk_files()

    def test_invalid_timeseries_id(self):
        for suffix in ("", "/data"):
            with self.subTest(suffix=suffix):
                response = self.client.get(
                    f"/outlets/B/timeseries/not-an-integer{suffix}"
                )
                self.assertEqual(response.status_code, 404, response.text)

    def test_missing_resources(self):
        # Characterize the current responses until missing resources return 404.
        cases = {
            "/outlets/missing": {},
            "/outlets/missing/timeseries": [],
            "/outlets/missing/timeseries/2": {},
            "/outlets/B/timeseries/999": {},
            "/variables/missing": {},
        }
        for path, expected in cases.items():
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json(), expected)
        for path in (
            "/outlets/missing/timeseries/2/data",
            "/outlets/B/timeseries/999/data",
        ):
            with self.subTest(path=path):
                with self.assertLogs("connexion", level="ERROR"):
                    response = self.client.get(path)
                self.assertEqual(response.status_code, 500, response.text)

    @unittest.skipUnless(
        os.getenv("HMS_RUN_STRESS_TESTS") == "1", "set HMS_RUN_STRESS_TESTS=1"
    )
    def test_stress_mixed_downloads(self):
        iterations = int(os.getenv("HMS_STRESS_ITERATIONS", "12"))
        self.assertGreater(iterations, 0)
        rows, outlets = 20_000, 32
        first = [f"stress-a-{i}" for i in range(outlets)]
        second = [f"stress-b-{i}" for i in range(outlets)]
        values = np.arange(rows * outlets, dtype=np.float32).reshape(rows, outlets)
        offset = rows * outlets
        self.addCleanup(self.remove_stress_records)
        with hms.flask_app.app_context():
            session = hms.get_app_session()
            self.seed_source(session, 3, 5, first, values)
            self.seed_source(session, 4, 5 + outlets, second, values + offset)
            session.commit()

        with ThreadPoolExecutor(max_workers=4) as executor:
            for _ in range(iterations):
                csv_a = executor.submit(
                    self.client.get, f"/outlets/{first[0]}/timeseries/5/data"
                )
                bulk_a = executor.submit(self.bulk, first[::-1])
                csv_b = executor.submit(
                    self.client.get,
                    f"/outlets/{second[0]}/timeseries/{5 + outlets}/data",
                )
                bulk_b = executor.submit(self.bulk, second)
                # Wait for all HTTP work before opening returned NetCDF files here.
                a_csv, a_bulk, b_csv, b_bulk = [
                    request.result(timeout=60)
                    for request in (csv_a, bulk_a, csv_b, bulk_b)
                ]
                self.assert_csv(a_csv, first[0], values[:, 0])
                self.assert_bulk(a_bulk, first[::-1], values[:, ::-1])
                self.assert_csv(b_csv, second[0], values[:, 0] + offset)
                self.assert_bulk(b_bulk, second, values + offset)
                self.assert_no_bulk_files()

    def remove_stress_records(self):
        with hms.flask_app.app_context():
            session = hms.get_app_session()
            session.query(Timeseries).filter(
                Timeseries.datafile_id.in_([3, 4])
            ).delete()
            session.query(Outlet).filter(Outlet.id >= 5).delete()
            session.query(Datafile).filter(Datafile.id.in_([3, 4])).delete()
            session.commit()
