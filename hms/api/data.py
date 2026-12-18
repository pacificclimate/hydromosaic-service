import os
import tempfile
from datetime import datetime, timedelta
from functools import lru_cache

from flask import Response, current_app, request
from hydromosaic.database import Outlet, Timeseries, Variable, Scenario, Model, Datafile
from netCDF4 import Dataset
from werkzeug.wsgi import wrap_file
from hms import get_app_session
from hms.api.netcdf import dataset_lock


def time_string(reference, units, increment):
    if units == "hours":
        return (reference + timedelta(hours=increment)).strftime("%Y-%m-%d %H:%M:%S")
    elif units == "days":
        return (reference + timedelta(days=increment)).strftime("%Y-%m-%d %H:%M:%S")
    else:
        raise ValueError(f"Unknown time units: {units}")


def basin_name_string(value):
    if isinstance(value, bytes):
        return value.decode("utf-8").strip()
    return str(value).strip()


def basin_name_index_map_from_values(basin_names):
    return {
        basin_name_string(value): index
        for index, value in enumerate(basin_names[:].tolist())
    }


@lru_cache(maxsize=32)  # 32 directory paths
def basin_name_index_map(parent_dir):
    for entry in sorted(os.scandir(parent_dir), key=lambda item: item.name):
        if not entry.is_file() or not entry.name.endswith((".nc")):
            continue

        with dataset_lock, Dataset(entry.path) as nc:
            basin_names = nc.variables.get("basin_name")
            if basin_names is None:
                continue

            return basin_name_index_map_from_values(basin_names)

    raise ValueError(f"No basin_name variable found in NetCDF files under {parent_dir}")


def time_reference_and_units(time_units_string):
    if "hours since" in time_units_string:
        return (
            datetime.strptime(time_units_string, "hours since %Y-%m-%d %H:%M:%S"),
            "hours",
        )
    elif "days since" in time_units_string:
        return (
            datetime.strptime(time_units_string, "days since %Y-%m-%d %H:%M:%S"),
            "days",
        )
    else:
        raise ValueError(f"Unknown time units: {time_units_string}")


def timeseries_data(subid, ts_id):
    """Return a timeseries in CSV format, one metadata table and one timeseries table"""

    # Get the metadata from the database, build metadata table
    _timeseries, variable_name, scenario_name, model_name, filename = (
        get_app_session()
        .query(
            Timeseries,
            Variable.standard_name,
            Scenario.short_name,
            Model.short_name,
            Datafile.filename,
        )
        .join(Variable, Variable.id == Timeseries.variable_id)
        .join(Scenario, Scenario.id == Timeseries.scenario_id)
        .join(Model, Model.id == Timeseries.model_id)
        .join(Datafile, Datafile.id == Timeseries.datafile_id)
        .join(Outlet, Outlet.id == Timeseries.outlet_id)
        .filter(Outlet.code == subid, Timeseries.id == ts_id)
        .one()
    )

    metadata = (
        f"Attribute, Value\n"
        f"Variable, {variable_name}\n"
        f"Outlet, {subid}\n"
        f"Scenario, {scenario_name}\n"
        f"Model, {model_name}\n"
        f"\n"
    )

    basin_indexes = basin_name_index_map(os.path.dirname(filename))
    with dataset_lock, Dataset(filename) as nc:
        data_variable = nc.variables[variable_name]
        units = data_variable.units
        basin_names = nc.variables["basin_name"]
        outlet_index = basin_indexes[subid]
        basin_name = basin_name_string(basin_names[outlet_index])
        if basin_name != subid:
            current_app.logger.warning(
                "Cached basin index mismatch for subid %s in %s; rebuilding from file",
                subid,
                filename,
            )
            outlet_index = basin_name_index_map_from_values(basin_names)[subid]

        time_variable = nc.variables["time"]
        time_units_string = time_variable.units
        time_values = time_variable[:]
        data_values = data_variable[:, outlet_index]

    reference_time, time_units = time_reference_and_units(time_units_string)
    csv_file = tempfile.TemporaryFile(mode="w+b")
    try:
        csv_file.write(metadata.encode("utf-8"))
        csv_file.write(f"Time, {variable_name} ({units})\n".encode("utf-8"))
        for time_value, data_value in zip(time_values, data_values):
            timestamp = time_string(reference_time, time_units, time_value)
            csv_file.write(f"{timestamp}, {data_value}\n".encode("utf-8"))

        content_length = csv_file.tell()
        csv_file.seek(0)
        response = Response(wrap_file(request.environ, csv_file), mimetype="text/csv")
        response.content_length = content_length
    except BaseException:
        csv_file.close()
        raise
    return response
