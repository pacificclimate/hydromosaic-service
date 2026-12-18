from threading import Lock

# Serialize NetCDF access across request threads, including open and close.
dataset_lock = Lock()
