"""Write Parquet

Write a DataFrame to a Parquet file. Passes the table through so the
pipeline can continue.

Needs one of the two engines pandas supports, pyarrow or fastparquet —
both come with the 'parquet' extra, and either can be installed from
Tools > Manage Packages. **Engine** picks between them; **auto** prefers
pyarrow and falls back to fastparquet. Install one into a running app and
flograph must be restarted before the node can use it.

Partition columns turn the output into a directory tree with one folder
level per column value (hive-style, e.g. `region=north/`), which the
Read Parquet node's row filters can then skip entirely. Each run replaces
the folders for the values in its table, with all that is in them, and leaves
the others as they are: writing March again does not add March twice and does
not touch February. Two steps that write the same values into one folder
replace each other's rows too: stack their tables first. To partition by other
columns, choose a new folder.

Until all its new files are written, a run leaves the old ones alone. At an
address such as s3:// that can't be done: a run that fails there may leave
rows out until the next one, and only pyarrow replaces folders there.
"""
NODE = {
    "label": "Write Parquet",
    "category": "IO",
    "version": "1.2",
    "inputs": [("table", "dataframe")],
    "outputs": [("table", "dataframe")],
}
PARAMS = [
    {"name": "path", "type": "file_save", "label": "Output file", "default": ""},
    {"name": "index", "type": "bool", "label": "Write index", "default": False},
    {"name": "compression", "type": "choice", "label": "Compression",
     "options": ["snappy", "gzip", "brotli", "zstd", "lz4", "none"],
     "default": "snappy"},
    {"name": "partition_cols", "type": "columns", "label": "Partition by",
     "default": "", "placeholder": "writes a folder per value"},
    {"name": "engine", "type": "choice", "label": "Engine",
     "options": ["auto", "pyarrow", "fastparquet"], "default": "auto"},
]


def run(ctx, table):
    import importlib.util

    from flograph import parquet_folders
    from flograph.core.turns import alone_with
    from flograph.packages import parquet_problem

    p = ctx.params
    problem = parquet_problem(p.get("engine", "auto"))
    if problem:
        raise RuntimeError(problem)

    path = p["path"]
    if not path:
        raise ValueError("no output file set — choose one in the node's properties")

    kwargs = {"index": p.get("index", False)}
    compression = p.get("compression", "snappy")
    if compression != "snappy":
        kwargs["compression"] = None if compression == "none" else compression
    partition_cols = [c.strip() for c in (p.get("partition_cols") or "").split(",")
                      if c.strip()]
    if partition_cols:
        missing = [c for c in partition_cols if c not in table.columns]
        if missing:
            raise ValueError(f"partition columns not in table: {missing}")
        kwargs["partition_cols"] = partition_cols
    if p.get("engine", "auto") != "auto":
        kwargs["engine"] = p["engine"]
    elif partition_cols:
        kwargs["engine"] = ("pyarrow" if importlib.util.find_spec("pyarrow")
                            else "fastparquet")

    with alone_with(path, ctx):
        if partition_cols:
            rows, folders = parquet_folders.write(ctx, table, path, kwargs)
        else:
            table.to_parquet(path, **kwargs)
            rows, folders = len(table), ""
    ctx.log(f"wrote {rows} rows to {path}"
            + (f" partitioned by {', '.join(partition_cols)}"
               if partition_cols else "") + folders)
    return table
